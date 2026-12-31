"""Email waiting notices to customers through any SMTP server."""
import os
import smtplib
from email.message import EmailMessage


def send_waiting(carrier, connect=None):
    """Send each unsent notice once, oldest first. Returns how many went out."""
    rows = carrier.all("SELECT n.*, a.email FROM notices n JOIN accounts a ON a.id=n.account WHERE n.sent=0 ORDER BY n.id")
    if not rows:
        return 0
    smtp, sent = (connect or _connect)(), 0
    try:
        for n in rows:
            m = EmailMessage()
            m["From"], m["To"] = os.environ.get("BW_MAIL_FROM", "no-reply@localhost"), n["email"]
            m["Subject"] = f"{carrier.cfg['carrier_name']}: {n['kind'].replace('_', ' ')}"
            m.set_content(n["text"])
            try:
                smtp.send_message(m)
            except (smtplib.SMTPResponseException, smtplib.SMTPRecipientsRefused):
                continue   # stays unsent, so the next run tries it again
            with carrier.tx() as db:
                db.execute("UPDATE notices SET sent=? WHERE id=?", (carrier.now(), n["id"]))
            sent += 1
    finally:
        smtp.quit()
    return sent


def _connect():
    s = smtplib.SMTP(os.environ["BW_SMTP_HOST"], int(os.environ.get("BW_SMTP_PORT", "587")), timeout=30)
    s.starttls()
    if os.environ.get("BW_SMTP_USER"):
        s.login(os.environ["BW_SMTP_USER"], os.environ["BW_SMTP_PASSWORD"])
    return s
