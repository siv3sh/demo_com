import os
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("EMAIL_ADDRESS")
SMTP_PASSWORD = os.getenv("EMAIL_PASSWORD")


def _parse_notification_to_html(text, subject):
    """Convert the plain text notification message into clean HTML card rows."""
    rows = []
    for line in text.strip().splitlines():
        line = line.strip()
        if not line:
            continue
        # Header line like "🎫 *New ticket created*"
        if line.startswith("🎫") or line.startswith("👤"):
            clean = line.replace("*", "")
            rows.append(
                f'<div style="font-size:15px;font-weight:700;color:#0f172a;'
                f'padding:0 0 12px;border-bottom:1px solid #e2e8f0;margin-bottom:12px;">'
                f'{clean}</div>'
            )
        # Footer line
        elif line.startswith("👉"):
            rows.append(
                f'<div style="margin-top:16px;padding-top:12px;border-top:1px solid #e2e8f0;'
                f'font-size:13px;color:#0d9488;">{line}</div>'
            )
        # Key: value lines like "*Ticket:*  `TCK-001`"
        elif line.startswith("*") and ":*" in line:
            parts = line.split(":*", 1)
            key   = parts[0].replace("*", "").strip()
            value = parts[1].strip().replace("`", "").strip() if len(parts) > 1 else ""
            # Add icons for status and priority
            if key.lower() == "status":
                icon_map = {"open": "🔓", "pending": "⏳", "closed": "✅"}
                icon = icon_map.get(value.lower(), "📌")
                value = f"{icon} {value}"
            elif key.lower() == "priority":
                icon_map = {"high": "🔴", "medium": "🟡", "low": "🟢"}
                icon = icon_map.get(value.lower(), "⚪")
                value = f"{icon} {value}"
            rows.append(
                f'<div style="display:flex;gap:8px;padding:8px 0;'
                f'border-bottom:1px solid #f1f5f9;font-size:14px;">'
                f'<span style="color:#64748b;min-width:90px;flex-shrink:0;">{key}</span>'
                f'<span style="color:#0f172a;font-weight:500;">{value}</span>'
                f'</div>'
            )
        else:
            rows.append(
                f'<div style="font-size:14px;color:#334155;padding:4px 0;">{line}</div>'
            )
    return "\n".join(rows)


def send_email_notification(to_emails, subject, message):
    """
    Send a formatted HTML email notification to one or more recipients.
    Falls back to plain text if HTML rendering fails.
    Returns True on success, False on failure.
    """
    if not to_emails:
        return False

    recipients = [e.strip().lower() for e in to_emails if e and str(e).strip()]
    if not recipients:
        return False

    try:
        msg = MIMEMultipart("alternative")
        msg["From"] = SMTP_USER
        msg["To"] = ", ".join(recipients)
        msg["Subject"] = subject

        # Plain text fallback
        msg.attach(MIMEText(message, "plain"))

        # HTML version — clean card layout matching the old format
        html_rows = _parse_notification_to_html(message, subject)

        html_body = f"""
        <div style="font-family:Arial,sans-serif;max-width:520px;margin:32px auto;
                    border:1px solid #e2e8f0;border-radius:10px;overflow:hidden;
                    box-shadow:0 2px 8px rgba(0,0,0,0.06);">

          <!-- Header -->
          <div style="background:#0d9488;padding:18px 24px;">
            <h2 style="color:#fff;margin:0;font-size:15px;font-weight:600;">
              {subject}
            </h2>
          </div>

          <!-- Body -->
          <div style="padding:24px;background:#fff;">
            {html_rows}
          </div>

          <!-- Footer -->
          <div style="padding:12px 24px;background:#f8fafc;
                      font-size:12px;color:#94a3b8;text-align:center;
                      border-top:1px solid #e2e8f0;">
            Support Ticket System &middot; automated notification
          </div>

        </div>
        """

        msg.attach(MIMEText(html_body, "html"))

        with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
            server.starttls()
            server.login(SMTP_USER, SMTP_PASSWORD)
            server.sendmail(SMTP_USER, recipients, msg.as_string())

        print(f"[Email] Sent to {recipients}")
        return True

    except Exception as e:
        print(f"[Email] Notification failed: {e}")
        return False