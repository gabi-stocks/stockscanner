#!/usr/bin/env python3
"""
Pre-market Gap + News Scanner
==============================
Scans NASDAQ-listed stocks for:
  1. Pre-market gap >= GAP_THRESHOLD_PCT
  2. Market cap >= MIN_MARKET_CAP
  3. Recent news matching one of the defined catalyst categories:
       - FDA approval / regulatory clearance
       - New signed contract
       - Technological breakthrough
       - Successful / significant research results

Sends a Hebrew RTL HTML email report via Gmail SMTP, matching the
existing onestockbreakup / stockscanner project conventions.

Required GitHub Secrets (same names as other scanners in this account):
  GMAIL_USER, GMAIL_APP_PASSWORD, MAIL_TO

Data sources (all free tier):
  - Ticker universe: NASDAQ Trader symbol directory (public, no key)
  - Price / pre-market / market cap: yfinance
  - News: yfinance .news (falls back gracefully if empty)

KNOWN LIMITATIONS (read before relying on this in production):
  - yfinance pre-market fields are unofficial/scraped from Yahoo and can be
    missing, stale, or rate-limited for some tickers. This is the main
    reliability risk in the whole pipeline.
  - The FULL NASDAQ list is scanned. To stay fast and avoid rate limits, a
    cheap bulk pre-filter (yf.download in chunks, 5-minute bars incl.
    pre-market) finds gap candidates first; only those get the expensive
    per-ticker get_info() + news calls. (Earlier versions cut the list to the
    first 800 symbols alphabetically, so most of the market was never checked.)
  - News classification here is keyword-based (fast, free, no extra key).
    It will have false positives/negatives. See classify_news() to swap in
    an LLM-based classifier (e.g. Claude API) for higher precision later.
"""

import os
import re
import time
import logging
from datetime import datetime, timezone

from datetime import time as dtime

import pandas as pd
import requests
import yfinance as yf

# email sending lives in mailer.py (same folder)
from mailer import send_email

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("premarket_scanner")

# ----------------------------- CONFIG ---------------------------------

GAP_THRESHOLD_PCT = 50.0          # minimum pre-market gap %
MIN_MARKET_CAP = 100_000_000      # $100M

NASDAQ_LISTED_URL = "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt"

# Bulk pre-filter: tickers per yf.download call, and pause between calls.
BULK_CHUNK = 100
BULK_SLEEP = 1.0
# Pre-filter threshold is a bit looser than the final one, because 5-minute
# bars and Yahoo's preMarketPrice can differ slightly. The exact gap is
# re-checked per ticker with get_info().
PREFILTER_FACTOR = 0.8
# If more than this share of chunks fail, the data source is probably blocked -
# say so in the email instead of reporting "no stocks found".
MAX_CHUNK_FAIL_RATIO = 0.3

# Pause after each per-ticker (get_info / news) request.
PER_TICKER_SLEEP = 0.4

# Total time budget for the scan loop. When exceeded, the scan stops and a
# partial report is emailed (the workflow itself has timeout-minutes: 25).
SCAN_TIME_BUDGET_SEC = 15 * 60

# Keyword rules per catalyst category (case-insensitive, matched against
# news title + summary). Expand these lists as you see misses.
NEWS_CATEGORIES = {
    "FDA / רגולציה": [
        # "approval" alone also catches shareholder/board approvals - require a
        # regulator in the same phrase.
        r"\bfda\b", r"\bema\b", r"510\(k\)", r"de novo",
        r"(regulatory|marketing|fda|ema) (approval|clearance|authori[sz]ation)",
        r"approv(al|ed|es) (by|from) (the )?(fda|ema|regulators?|health canada|pmda|nmpa)",
        r"breakthrough therapy designation", r"orphan drug designation",
        r"emergency use authorization", r"\beua\b", r"\bce mark\b",
    ],
    "חוזה חדש": [
        r"signs? (a |an )?(new |multi-year )?contract",
        r"signs? (a |an )?agreement", r"awarded (a |an )?contract",
        r"partnership with", r"strikes deal", r"secures? (a |an )?deal",
        r"purchase order",
    ],
    "פריצת דרך טכנולוגית": [
        # "unveils" / "next-generation" removed - they match almost any product PR.
        r"breakthrough", r"first-in-(the-)?world", r"world'?s first",
        r"patent (granted|issued)",
    ],
    "תוצאות מחקר מוצלחות": [
        r"positive (top-?line )?results", r"met (its |the )?primary endpoint",
        r"statistically significant", r"successful trial",
        r"phase (1|2|3|i|ii|iii).{0,30}(results|success|met)",
        r"study (shows|demonstrates)",
    ],
}

# --------------------------- UNIVERSE -----------------------------------

def fetch_nasdaq_universe():
    """Pull the official NASDAQ-listed symbol directory (free, no key).
    Columns: Symbol|Security Name|Market Category|Test Issue|Financial Status|
             Round Lot Size|ETF|NextShares
    Keeps common symbols only: no test issues, no ETFs, normal financial status."""
    resp = requests.get(NASDAQ_LISTED_URL, timeout=20)
    resp.raise_for_status()
    lines = resp.text.splitlines()
    header = lines[0].split("|")
    col = {name: i for i, name in enumerate(header)}
    i_test, i_etf, i_fin = col.get("Test Issue", 3), col.get("ETF", 6), col.get("Financial Status", 4)

    tickers = []
    for line in lines[1:]:
        parts = line.split("|")
        if len(parts) <= max(i_test, i_etf, i_fin):
            continue  # also skips the "File Creation Time" footer line
        symbol = parts[0]
        if not re.match(r"^[A-Z]{1,5}$", symbol):
            continue
        if parts[i_test] != "N" or parts[i_etf] != "N":
            continue
        # N = normal; D/E/H/... = deficient / delinquent / bankrupt etc.
        if parts[i_fin] not in ("N", ""):
            continue
        tickers.append(symbol)
    log.info(f"NASDAQ universe: {len(tickers)} common-stock symbols (full list, no cut)")
    if len(tickers) < 1500:
        raise RuntimeError(f"NASDAQ universe suspiciously small ({len(tickers)}) - aborting")
    return tickers


# ------------------------- BULK PRE-FILTER ---------------------------------

def _gap_from_bars(close: pd.Series):
    """From 5-minute bars (with pre/post market, New York time) return
    (prev_regular_close, latest_price, gap_pct) or None."""
    s = close.dropna()
    if s.empty:
        return None
    idx = s.index
    if idx.tz is None:
        idx = idx.tz_localize("UTC")
    idx = idx.tz_convert("America/New_York")
    s = pd.Series(s.values, index=idx)

    today = s.index[-1].date()
    today_bars = s[s.index.date == today]
    prev = s[s.index.date < today]
    if today_bars.empty or prev.empty:
        return None
    t = prev.index.time
    prev_regular = prev[(t >= dtime(9, 30)) & (t < dtime(16, 0))]
    if prev_regular.empty:
        return None
    prev_close = float(prev_regular.iloc[-1])
    last = float(today_bars.iloc[-1])
    if prev_close <= 0:
        return None
    return prev_close, last, (last - prev_close) / prev_close * 100


def bulk_gap_prefilter(universe, min_gap_pct):
    """Download 5-minute bars (incl. pre-market) for the whole universe in
    chunks and return (candidate_tickers, chunks_failed, chunks_total)."""
    candidates = []
    chunks = [universe[i:i + BULK_CHUNK] for i in range(0, len(universe), BULK_CHUNK)]
    failed = 0
    for n, chunk in enumerate(chunks, 1):
        try:
            df = yf.download(chunk, period="5d", interval="5m", prepost=True,
                             group_by="ticker", progress=False, threads=True,
                             auto_adjust=False)
        except Exception as e:
            log.warning(f"chunk {n}/{len(chunks)} failed: {e}")
            failed += 1
            time.sleep(BULK_SLEEP * 3)
            continue
        if df is None or df.empty:
            failed += 1
            continue
        for tk in chunk:
            try:
                close = df[tk]["Close"] if isinstance(df.columns, pd.MultiIndex) else df["Close"]
            except KeyError:
                continue
            res = _gap_from_bars(close)
            if res and res[2] >= min_gap_pct:
                candidates.append(tk)
        if n % 5 == 0:
            log.info(f"...pre-filter {n}/{len(chunks)} chunks, {len(candidates)} gap candidates so far")
        time.sleep(BULK_SLEEP)
    return candidates, failed, len(chunks)


# ------------------------------ SCAN -------------------------------------

def get_premarket_snapshot(ticker):
    """Return dict with pre-market price, prev close, gap %, market cap -
    or None if data unavailable/incomplete for this ticker."""
    try:
        t = yf.Ticker(ticker)
        info = t.get_info()
        pre_price = info.get("preMarketPrice")
        prev_close = info.get("regularMarketPreviousClose") or info.get("previousClose")
        market_cap = info.get("marketCap")

        if not pre_price or not prev_close or not market_cap:
            return None

        gap_pct = (pre_price - prev_close) / prev_close * 100
        return {
            "ticker": ticker,
            "name": info.get("shortName", ticker),
            "pre_price": pre_price,
            "prev_close": prev_close,
            "gap_pct": gap_pct,
            "market_cap": market_cap,
        }
    except Exception as e:
        log.debug(f"{ticker}: skipped ({e})")
        return None


def classify_news(title, summary=""):
    """Keyword match against NEWS_CATEGORIES. Returns list of matched
    category names (can be more than one)."""
    text = f"{title} {summary}".lower()
    matched = []
    for category, patterns in NEWS_CATEGORIES.items():
        if any(re.search(p, text) for p in patterns):
            matched.append(category)
    return matched


def get_matching_news(ticker, max_items=10):
    """Pull recent news for a ticker and return items matching our
    catalyst categories."""
    try:
        news_items = yf.Ticker(ticker).news or []
    except Exception as e:
        log.debug(f"{ticker}: news fetch failed ({e})")
        return []

    matches = []
    for item in news_items[:max_items]:
        content = item.get("content", item)
        title = content.get("title", "")
        summary = content.get("summary", "")
        link = content.get("canonicalUrl", {}).get("url") if isinstance(
            content.get("canonicalUrl"), dict) else content.get("link", "")

        categories = classify_news(title, summary)
        if categories:
            matches.append({
                "title": title,
                "link": link,
                "categories": categories,
            })
    return matches


def scan(max_seconds=SCAN_TIME_BUDGET_SEC):
    """Returns (candidates, checked_count, total_count)."""
    universe = fetch_nasdaq_universe()
    start = time.time()
    gap_list, chunks_failed, chunks_total = bulk_gap_prefilter(
        universe, GAP_THRESHOLD_PCT * PREFILTER_FACTOR)
    log.info(f"Pre-filter done in {time.time() - start:.0f}s: {len(gap_list)} candidates "
             f"({chunks_failed}/{chunks_total} chunks failed)")
    if chunks_total and chunks_failed / chunks_total > MAX_CHUNK_FAIL_RATIO:
        raise RuntimeError(f"{chunks_failed}/{chunks_total} data chunks failed - "
                           "Yahoo is probably blocking; results would be misleading")

    candidates = []
    checked = 0
    for i, ticker in enumerate(gap_list):
        if time.time() - start > max_seconds:
            log.warning(f"Time budget hit at {i}/{len(gap_list)} - sending partial report")
            break

        snap = get_premarket_snapshot(ticker)
        checked = i + 1
        time.sleep(PER_TICKER_SLEEP)   # throttle every ticker, not only matches

        if not snap:
            continue
        if snap["gap_pct"] < GAP_THRESHOLD_PCT:
            continue
        if snap["market_cap"] < MIN_MARKET_CAP:
            continue

        news_matches = get_matching_news(ticker)
        if not news_matches:
            continue

        snap["news"] = news_matches
        candidates.append(snap)
        log.info(f"MATCH: {ticker} gap={snap['gap_pct']:.1f}% cap=${snap['market_cap']/1e6:.0f}M "
                  f"categories={[c for m in news_matches for c in m['categories']]}")

    # coverage: the whole universe went through the pre-filter; "checked" here
    # counts how many gap candidates got the detailed check.
    return candidates, checked, len(gap_list), len(universe)


# ------------------------------ EMAIL -------------------------------------

def build_html_report(candidates, checked=None, total=None, universe_size=None):
    now_str = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")

    coverage = ""
    if checked is not None and total and checked < total:
        coverage = (f"<p style='color:#b45309;'><b>דוח חלקי:</b> נבדקו לעומק {checked} מתוך {total} "
                    f"מועמדות (הסריקה נעצרה בגלל מגבלת זמן).</p>")
    if universe_size:
        coverage += f"<p style='color:#555;'>נסרקו {universe_size} מניות נאסד\"ק (כל הרשימה).</p>"

    if not candidates:
        rows = "<p>לא נמצאו מניות שעומדות בקריטריונים הבוקר.</p>"
    else:
        rows = ""
        for c in candidates:
            news_html = "<ul>"
            for n in c["news"]:
                cats = ", ".join(n["categories"])
                news_html += (
                    f"<li><a href='{n['link']}'>{n['title']}</a> "
                    f"<b>[{cats}]</b></li>"
                )
            news_html += "</ul>"

            rows += f"""
            <div style='border:1px solid #ccc; border-radius:8px; padding:12px; margin-bottom:12px;'>
                <h3>{c['ticker']} — {c['name']}</h3>
                <p>קפיצה בטרום מסחר: <b>{c['gap_pct']:.1f}%</b>
                   (${c['prev_close']:.2f} → ${c['pre_price']:.2f})</p>
                <p>שווי שוק: <b>${c['market_cap']/1e6:,.0f}M</b></p>
                {news_html}
            </div>
            """

    return f"""
    <html dir="rtl" lang="he">
    <body style="font-family: Arial, sans-serif;">
        <h2>סריקת קפיצות טרום-מסחר — {now_str}</h2>
        <p>קריטריונים: gap ≥ {GAP_THRESHOLD_PCT}% | שווי שוק ≥ ${MIN_MARKET_CAP/1e6:.0f}M |
           חדשות: FDA/רגולציה, חוזה חדש, פריצת דרך טכנולוגית, תוצאות מחקר מוצלחות</p>
        {coverage}
        {rows}
    </body>
    </html>
    """


# ------------------------------ MAIN ---------------------------------------

if __name__ == "__main__":
    log.info("Starting pre-market gap + news scan...")
    try:
        results, checked, total, universe_size = scan()
    except Exception as e:
        # A broken run must not look like "no stocks found"
        log.error(f"Scan failed: {e}")
        send_email(f"""<html dir="rtl" lang="he"><body style="font-family: Arial, sans-serif;">
            <h2>⚠️ סריקת הקפיצות נכשלה</h2><p>{e}</p>
            <p>הדוח לא הופק הבוקר. ייתכן שמקור הנתונים חסם את הריצה.</p></body></html>""",
                   subject="⚠️ סריקת קפיצות טרום-מסחר נכשלה")
        raise SystemExit(1)
    html = build_html_report(results, checked, total, universe_size)
    send_email(html)
    log.info(f"Done. {len(results)} candidate(s) found ({checked}/{total} gap candidates checked, "
             f"universe {universe_size}).")
