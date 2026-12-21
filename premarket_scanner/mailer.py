"""Gmail SMTP sender for the pre-market scanner (reads GitHub secrets from env)."""
import logging
import os
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

log = logging.getLogger("premarket_scanner")

GMAIL_USER = os.environ.get("GMAIL_USER")
GMAIL_APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD")
MAIL_TO = os.environ.get("MAIL_TO")


def send_email(html_body, subject="סריקת קפיצות טרום-מסחר - NASDAQ"):
    if not (GMAIL_USER and GMAIL_APP_PASSWORD and MAIL_TO):
        log.warning("Missing GMAIL_USER / GMAIL_APP_PASSWORD / MAIL_TO — printing report instead of emailing.")
        print(html_body)
        return

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = GMAIL_USER
    msg["To"] = MAIL_TO
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    with smtplib.SMTP("smtp.gmail.com", 587, timeout=30) as server:
        server.starttls()
        server.login(GMAIL_USER, GMAIL_APP_PASSWORD)
        server.sendmail(GMAIL_USER, MAIL_TO.split(","), msg.as_string())

    log.info("Email sent.")
