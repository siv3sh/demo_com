"""
Fetch emails via IMAP, create/update tickets, send acknowledgements and support replies.
"""

import os
import time
import email
import imaplib
import smtplib
import logging
import re
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate, make_msgid
from dotenv import load_dotenv
import threading

from services.risk_scoring_service import evaluate_ticket_risk

from database import customers, tickets, agents, admins
from services.customer_assignment_service import get_customer_assigned_agents
from services.email_notification_service import send_email_notification
from services.notification_service import build_ticket_notification, get_agent_emails, get_all_agent_ids
from services.issue_service import IssueService
from ticket_config import PRIORITY_LEVELS

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)

logger = logging.getLogger(__name__)
# Public email domains — never group different addresses under the same company
PUBLIC_EMAIL_DOMAINS = frozenset({
    "gmail.com", "googlemail.com",
    "yahoo.com", "yahoo.in", "yahoo.co.uk", "yahoo.co.in",
    "outlook.com", "hotmail.com", "hotmail.co.uk", "hotmail.in",
    "icloud.com", "live.com", "live.in", "msn.com", "aol.com",
    "protonmail.com", "proton.me", "ymail.com", "mail.com",
    "zoho.com", "gmx.com", "fastmail.com", "me.com",
})

def _is_public_domain(domain):
    """True for consumer providers — each address is a separate person."""
    return domain.lower() in PUBLIC_EMAIL_DOMAINS

EMAIL_ADDRESS = os.getenv("EMAIL_ADDRESS")
EMAIL_PASSWORD = os.getenv("EMAIL_PASSWORD")

IMAP_SERVER = os.getenv("IMAP_SERVER", "imap.gmail.com")
SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))

CHECK_INTERVAL = int(os.getenv("EMAIL_POLL_INTERVAL", "10"))
AUTO_REPLY_ENABLED = os.getenv("AUTO_REPLY_ENABLED", "true").lower() in ("true", "1", "yes")

def normalize_msg_id(value):
    if not value:
        return None
    return value.strip().replace("<", "").replace(">", "")


def parse_message_ids(header_value):
    """Split References/In-Reply-To by whitespace or comma; return list of normalized ids."""
    if not header_value or not str(header_value).strip():
        return []
    parts = re.split(r"[\s,]+", str(header_value).strip())
    return [normalize_msg_id(p) for p in parts if p and normalize_msg_id(p)]

def get_next_sequence(prefix, collection, pad=3):

    last_doc = collection.find_one(
        {"_id": {"$regex": f"^{prefix}-A"}},
        sort=[("_id", -1)]
    )

    if not last_doc:
        return f"{prefix}-A{1:0{pad}d}"

    try:
        last_num = int(last_doc["_id"].split("A")[1])
        return f"{prefix}-A{last_num + 1:0{pad}d}"
    except:
        return f"{prefix}-A{1:0{pad}d}"

def get_next_contact_id():
    """
    Generate a unique contact_id by scanning ALL embedded contacts.
    Cannot use get_next_sequence() because contact IDs live inside
    the contacts[] array, not as top-level MongoDB _id fields.
    get_next_sequence("CUS", customers) always returns CUS-A001
    causing customer_id collisions — this function fixes that.
    """
    highest = 0
    for doc in customers.find({}, {"contacts.customer_id": 1}):
        for contact in (doc.get("contacts") or []):
            cid = str(contact.get("customer_id") or "")
            if cid.startswith("CUS-A"):
                try:
                    n = int(cid[5:])
                    if n > highest:
                        highest = n
                except ValueError:
                    pass
    return f"CUS-A{highest + 1:03d}"
# email processing
def get_body(msg):
    body = ""

    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" and not part.get_filename():
                body = part.get_payload(decode=True).decode(errors="ignore")
                break
    else:
        body = msg.get_payload(decode=True).decode(errors="ignore")

    body = body.replace("\r\n", "\n")

    if "\nOn " in body and " wrote:" in body:
        body = body.split("\nOn ")[0]

    return body.strip()


def extract_attachments(msg):
    attachments = []

    for part in msg.walk():
        filename = part.get_filename()
        if filename:
            file_data = part.get_payload(decode=True)
            attachments.append({
                "filename": filename,
                "content_type": part.get_content_type(),
                "size_in_bytes": len(file_data)
            })

    return attachments


def extract_sender_email(from_header):
    if not from_header:
        return None

    s = from_header.strip()

    if "<" in s and ">" in s:
        return s.split("<")[1].split(">")[0].strip().lower()

    return s.lower()

def resolve_and_update_customer(sender_email):

    if not sender_email or "@" not in sender_email:
        logger.info("Invalid sender email - Skipping customer resolution")
        return None, None

    domain = sender_email.split("@")[1].lower()
    now = datetime.now(timezone.utc)

    # ── PRIORITY 1: Exact contact email match (most specific) ────────────
    # Handles manually-created customers and prevents public-domain collisions.
    # garikipatilokesh7@gmail.com must never map to siv3sh@gmail.com's company.
    contact_match = customers.find_one({"contacts.email": sender_email})
    if contact_match:
        for contact in contact_match.get("contacts", []):
            if contact.get("email") == sender_email:
                logger.info(
                    f"Matched by contact email → company: {contact_match['_id']} "
                    f"contact: {contact.get('customer_id')}"
                )
                return contact_match["_id"], contact.get("customer_id")

    # ── PRIORITY 2: Public domain → one customer per email address ────────
    # Never group gmail/yahoo users together — they are different people.
    if _is_public_domain(domain):
        company_id = get_next_sequence("CMP", customers)
        contact_id = get_next_contact_id()          # ← fixed: no more CUS-A001 collision

        new_customer = {
            "_id": company_id,
            "company_name": sender_email,           # use full email as name for public domains
            "domain": domain,
            "address": None,
            "created_at": now,
            "contacts": [{
                "customer_id": contact_id,
                "name": None,
                "email": sender_email,
                "contact": None,
                "agent_id": None,
                "created_at": now
            }]
        }
        customers.insert_one(new_customer)
        logger.info(f"New public-domain customer → {company_id} ({sender_email})")
        return company_id, contact_id

    # ── PRIORITY 3: Business domain → group by domain ────────────────────
    customer = customers.find_one({"domain": domain})

    if not customer:
        company_id = get_next_sequence("CMP", customers)
        contact_id = get_next_contact_id()          # ← fixed

        new_customer = {
            "_id": company_id,
            "company_name": domain.split(".")[0],
            "domain": domain,
            "address": None,
            "created_at": now,
            "contacts": [{
                "customer_id": contact_id,
                "name": None,
                "email": sender_email,
                "contact": None,
                "agent_id": None,
                "created_at": now
            }]
        }
        customers.insert_one(new_customer)
        logger.info(f"New business customer → {company_id} ({domain})")
        return company_id, contact_id

    # Business domain exists — check contacts
    for contact in customer.get("contacts", []):
        if contact.get("email") == sender_email:
            return customer["_id"], contact.get("customer_id")

    # New contact under existing business company
    contact_id = get_next_contact_id()              # ← fixed
    new_contact = {
        "customer_id": contact_id,
        "name": None,
        "email": sender_email,
        "contact": None,
        "agent_id": None,
        "created_at": now
    }
    customers.update_one(
        {"_id": customer["_id"]},
        {"$push": {"contacts": new_contact}}
    )
    logger.info(f"Existing company {customer['_id']} — new contact {contact_id} ({sender_email})")
    return customer["_id"], contact_id

# fetch email
def fetch_emails():
    all_emails = []

    try:
        mail = imaplib.IMAP4_SSL(IMAP_SERVER)
        mail.login(EMAIL_ADDRESS, EMAIL_PASSWORD)
        mail.select("Inbox")

        status, message = mail.uid('search', None, 'UNSEEN')
        email_uids = message[0].split()

        if not email_uids:
            mail.logout()
            return []

        logger.info(f" Found {len(email_uids)} new email(s)")

        for uid in email_uids:
            status, data = mail.uid('fetch', uid, '(RFC822 X-GM-THRID)')
            raw_mail = data[0][1]
            msg = email.message_from_bytes(raw_mail)

            thrid = None
            response_info = data[0][0].decode()
            if "X-GM-THRID" in response_info:
                thrid = response_info.split("X-GM-THRID")[1].split()[0]

            email_data = {
                "subject": msg.get("Subject"),
                "from": msg.get("From"),
                "to": msg.get("To"),
                "message_id": msg.get("Message-ID"),
                "in_reply_to": msg.get("In-Reply-To"),
                "references": msg.get("References"),
                "body": get_body(msg),
                "thrid": thrid,
                "uid": uid.decode(),
                "attachments": extract_attachments(msg)
            }

            all_emails.append(email_data)

        mail.logout()
        return all_emails

    except Exception as e:
        logger.error(f"Error fetching emails: {e}")
        return []


def mark_emails_as_seen(processed_uids):
    try:
        mail = imaplib.IMAP4_SSL(IMAP_SERVER)
        mail.login(EMAIL_ADDRESS, EMAIL_PASSWORD)
        mail.select("Inbox")

        for uid in processed_uids:
            mail.uid('store', uid.encode(), '+FLAGS', '\\Seen')

        mail.logout()

    except Exception as e:
        logger.error(f"Error marking emails seen: {e}")

def detect_issue(subject, body):
    text = f"{subject or ''} {body or ''}".lower()
    
    # Get dynamic issues
    all_issues = IssueService.get_all_issue_types()
    
    # Check for keywords in dynamic issues (simplified logic for email detection)
    for issue in all_issues:
        if issue.lower() in text:
            return issue

    return "General Inquiry"

# ticket logic
def get_next_ticket_number():

    last_ticket = tickets.find_one(sort=[("_id", -1)])

    if not last_ticket:
        return "TCK-0001"

    try:
        last_num = int(last_ticket["_id"].split("-")[1])
        next_num = last_num + 1
        return f"TCK-{next_num:04d}"
    except:
        # fallback safety (rare edge case)
        return f"TCK-{int(time.time())}"

def resolve_or_create_ticket(email_data):

    in_reply_to_ids = parse_message_ids(email_data.get("in_reply_to"))
    ref_ids = parse_message_ids(email_data.get("references"))
    all_ref_ids = list(dict.fromkeys(in_reply_to_ids + ref_ids))
    thrid = email_data.get("thrid")

    # 1. In-Reply-To / References: match by comment or ack_message_id so reply-after-ack finds ticket
    for ref in all_ref_ids:
        existing = tickets.find_one({"comments.message_id": ref})
        if existing:
            logger.info(f"Matched via In-Reply-To/References (comment) → {existing['_id']}")
            return existing["_id"], False
        existing = tickets.find_one({"ack_message_id": ref})
        if existing:
            logger.info(f"Matched via reply to ack → {existing['_id']}")
            return existing["_id"], False

    # 2. Gmail Thread ID
    if thrid:
        existing = tickets.find_one({"thread_id": thrid})
        if existing:
            logger.info(f"Matched via Thread ID → {existing['_id']}")
            return existing["_id"], False

    # 3. Subject line: "Re: Support Request [TCK-0001]" — some clients don't set In-Reply-To
    subject = (email_data.get("subject") or "") or ""
    match = re.search(r"\[?(TCK-\d+)\]?", subject, re.I)
    if match:
        ticket_id_from_subject = match.group(1)
        existing = tickets.find_one({"_id": ticket_id_from_subject})
        if existing:
            logger.info(f"Matched via subject ticket ID → {existing['_id']}")
            return existing["_id"], False

    # 4. New Ticket
    new_ticket_id = get_next_ticket_number()
    logger.info(f"Creating NEW ticket → {new_ticket_id}")

    return new_ticket_id, True

def persist_ticket_and_message(ticket_id, is_new, email_data, company_id, customer_id):

    now = datetime.now(timezone.utc)

    message_id = normalize_msg_id(email_data.get("message_id"))

    issue = detect_issue(email_data.get("subject"), email_data.get("body"))

    # PRIORITY RULE
    priority = "High" if issue == "Payment Issue" else "Medium"
    if priority not in PRIORITY_LEVELS:
        priority = "Medium"

    comment = {
        "comment_id": message_id,
        "message_id": message_id,
        "body": email_data.get("body"),
        "created_at": now,
        "from_support": False
    }

    if is_new:
        assigned_agents = get_customer_assigned_agents(company_id)

        tickets.insert_one({
            "_id": ticket_id,
            "thread_id": email_data.get("thrid"),
            "company_id": company_id,
            "customer_id": customer_id,
            "subject": email_data.get("subject"),
            "issue": issue,
            "status": "Open",
            "priority": priority,
            "assigned_agents": assigned_agents,
            "created_at": now,
            "updated_at": now,
            "comments": [comment]
        })

        logger.info(f"Ticket CREATED → {ticket_id} | Issue: {issue} | Priority: {priority}")
        _notify_assigned_agents_for_ticket(
            {
                "_id": ticket_id,
                "subject": email_data.get("subject"),
                "status": "Open",
                "assigned_agents": assigned_agents,
                "company_id": company_id,
            },
            "Ticket created from customer email",
        )

    else:

        duplicate = tickets.find_one({
            "_id": ticket_id,
            "comments.message_id": message_id
        })

        if duplicate:
            logger.info("Duplicate reply → Ignored")
            return

        tickets.update_one(
            {"_id": ticket_id},
            {
                "$push": {"comments": comment},
                "$set": {"updated_at": now}
            }
        )

        logger.info(f"Ticket UPDATED → {ticket_id}")


def _notify_assigned_agents_for_ticket(ticket, action):
    """
    Notify ONLY agents assigned to this ticket or customer.
    Never falls back to all agents — unassigned tickets stay silent
    until manually assigned in the dashboard.
    Also fires Google Chat group webhook.
    """
    assigned_agent_ids = [str(aid) for aid in (ticket.get("assigned_agents") or []) if aid]

    if not assigned_agent_ids:
        assigned_agent_ids = get_customer_assigned_agents(ticket.get("company_id"))

    if not assigned_agent_ids:
        logger.info(
            f"Ticket {ticket.get('_id')}: no agents assigned to company "
            f"{ticket.get('company_id')} — skipping notification"
        )
        return

    emails = get_agent_emails(assigned_agent_ids)
    if not emails:
        logger.warning(
            f"Ticket {ticket.get('_id')}: agent IDs {assigned_agent_ids} "
            f"resolved to no valid emails — skipping notification"
        )
        return

    payload = build_ticket_notification(ticket, action)
    message = (
        f"Ticket notification\n\n"
        f"Ticket: {payload['ticket_id']}\n"
        f"Subject: {payload['subject']}\n"
        f"Status: {payload['status']}\n"
        f"Action: {payload['action']}\n"
        f"Time: {payload['time']}\n"
    )
    subject = f"[Ticket {payload['ticket_id']}] {action}"
    send_email_notification(emails, subject, message)

    # ── Google Chat group space webhook ───────────────────────────────────
    try:
        from services.google_chat_service import notify_group_chat
        import threading
        threading.Thread(
            target=notify_group_chat,
            args=(message,),
            daemon=True
        ).start()
    except Exception as exc:
        logger.warning(f"Google Chat webhook failed: {exc}")

def find_similar_customer_tickets(company_id, subject, body, top_k=3, min_score=0.20):
    """
    Find top-K similar CLOSED tickets from the same customer (company_id).
    Similarity is scored by keyword overlap between current subject+body
    and past ticket subject+comments.
    Returns list of dicts: {ticket_id, subject, issue, resolution_snippet}
    Returns empty list if customer is new or no matches found.
    """
    if not company_id:
        return []

    # Only search closed tickets of this customer
    past_tickets = list(
        tickets.find(
            {"company_id": company_id, "status": "Closed"},
            {"_id": 1, "subject": 1, "issue": 1, "comments": 1}
        ).sort("updated_at", -1).limit(100)
    )

    if not past_tickets:
        return []

    # Build query text from current ticket
    query_text = _normalize_for_similarity(f"{subject or ''} {body or ''}")
    if not query_text:
        return []

    scored = []
    for t in past_tickets:
        
        past_parts = [t.get("subject") or "", t.get("issue") or ""]
        for c in (t.get("comments") or []):
            if isinstance(c, dict) and not c.get("from_support"):
                body_text = (c.get("body") or "").strip()
                if body_text:
                    past_parts.append(body_text)
        past_text = _normalize_for_similarity(" ".join(past_parts))

        score = _similarity_score_simple(query_text, past_text)
        if score >= min_score:
            # Get last support reply as resolution snippet
            resolution = ""
            for c in reversed(t.get("comments") or []):
                if isinstance(c, dict) and c.get("from_support"):
                    body_text = (c.get("body") or "").strip()
                    if body_text:
                        # Take first 200 chars
                        resolution = body_text[:200] + ("…" if len(body_text) > 200 else "")
                        break
            scored.append({
                "ticket_id": t["_id"],
                "subject": t.get("subject") or "—",
                "issue": t.get("issue") or "General Inquiry",
                "resolution_snippet": resolution,
                "score": score,
            })

    scored.sort(key=lambda x: x["score"], reverse=True)
    return scored[:top_k]


def _normalize_for_similarity(text):
    """Lowercase, remove punctuation, collapse whitespace."""
    if not text:
        return ""
    text = str(text).lower()
    text = re.sub(r"[^\w\s]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _similarity_score_simple(a, b):
    """
    Token-based Jaccard similarity + sequential match.
    Returns float in [0, 1].
    """
    if not a or not b:
        return 0.0

    # Token overlap (Jaccard)
    a_tokens = set(a.split())
    b_tokens = set(b.split())
    if not a_tokens or not b_tokens:
        return 0.0
    intersection = len(a_tokens & b_tokens)
    union = len(a_tokens | b_tokens)
    jaccard = intersection / union if union else 0.0

    # Sequential similarity for phrase matching
    import difflib
    seq = difflib.SequenceMatcher(None, a, b).ratio()

    # Weighted blend — Jaccard catches keyword overlap, seq catches phrase order
    return round(0.6 * jaccard + 0.4 * seq, 4)

# notification — send ack and return (message_id, body) so caller can store in DB
def send_ticket_ack(ticket_id, to_email, ticket_subject=None, ticket_body=None, company_id=None):
    """
    Send acknowledgement email to customer when ticket is created.
    Includes top-3 similar closed tickets from the same customer if available.
    Returns (ack_message_id, body_text) on success, (None, None) on failure.
    """
    if not AUTO_REPLY_ENABLED or not to_email:
        return None, None

    email_subject = f"Re: Support Request [{ticket_id}]"

    # ── Find similar past tickets ──────────────────────────────────────────
    similar_tickets = find_similar_customer_tickets(
        company_id=company_id,
        subject=ticket_subject,
        body=ticket_body,
        top_k=3,
        min_score=0.20,
    )

    # ── Build similar tickets section ──────────────────────────────────────
    similar_section_plain = ""
    similar_section_html  = ""

    if similar_tickets:
        lines = ["\n──────────────────────────────────────────────"]
        lines.append("SIMILAR TICKETS FROM YOUR PREVIOUS REQUESTS")
        lines.append("──────────────────────────────────────────────")
        lines.append("We found similar issues that were previously resolved.")
        lines.append("These may help for your current issue:\n")

        html_cards = []
        for i, t in enumerate(similar_tickets, 1):
            lines.append(f"{i}. {t['ticket_id']} {t['subject']}")
            lines.append(f"   Issue type: {t['issue']}")
            if t["resolution_snippet"]:
                lines.append(f"   Previous resolution: {t['resolution_snippet']}")
            lines.append("")

            snippet_html = (
                f'<div style="margin-top:6px;font-size:12px;color:#475569;">'
                f'<strong>Previous resolution:</strong> {t["resolution_snippet"]}</div>'
                if t["resolution_snippet"] else ""
            )
            html_cards.append(f"""
            <div style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;
                        padding:12px 14px;margin-bottom:10px;">
              <div style="font-size:13px;font-weight:600;color:#0f172a;">
                [{t['ticket_id']}] {t['subject']}
              </div>
              <div style="font-size:12px;color:#64748b;margin-top:3px;">
                Issue type: {t['issue']}
              </div>
              {snippet_html}
            </div>""")

        similar_section_plain = "\n".join(lines)
        similar_section_html  = f"""
        <div style="margin-top:20px;padding-top:16px;border-top:1px solid #e2e8f0;">
          <div style="font-size:13px;font-weight:700;color:#0f172a;margin-bottom:8px;">
             Similar tickets from your previous requests
          </div>
          <div style="font-size:12px;color:#64748b;margin-bottom:12px;">
            These were previously resolved and may help while we investigate.
          </div>
          {"".join(html_cards)}
        </div>"""

    # ── Build plain text body ──────────────────────────────────────────────
    plain_body = f"""Thank you for reaching out to us.

Your support ticket has been created successfully.

  Ticket ID  :  {ticket_id}
  Subject    :  {ticket_subject or '—'}
  Status     :  Open — under review

Our team is currently working on your issue and will get back to you as soon as possible.

To add more information or follow up, simply reply to this email.
Please do not change the subject line so your reply is linked to the correct ticket.
{similar_section_plain}
──────────────────────────────────────────────
Support Team
"""

    # ── Build HTML body ────────────────────────────────────────────────────
    html_body = f"""
    <div style="font-family:Arial,sans-serif;max-width:560px;margin:32px auto;
                border:1px solid #e2e8f0;border-radius:12px;overflow:hidden;
                box-shadow:0 2px 10px rgba(0,0,0,0.07);">

      <!-- Header -->
      <div style="background:#0d9488;padding:20px 28px;">
        <h2 style="color:#fff;margin:0;font-size:16px;font-weight:600;">
           Ticket received — we're on it
        </h2>
        <div style="color:#ccfbf1;font-size:13px;margin-top:4px;">
          Ticket ID: <strong>{ticket_id}</strong>
        </div>
      </div>

      <!-- Body -->
      <div style="padding:24px 28px;background:#fff;">
        <p style="margin:0 0 16px;font-size:14px;color:#334155;">
          Thank you for contacting us. Your support request has been received and
          our team is currently reviewing it.
        </p>

        <!-- Ticket details card -->
        <div style="background:#f0fdf4;border:1px solid #86efac;border-radius:8px;
                    padding:14px 16px;margin-bottom:16px;">
          <div style="display:flex;gap:8px;padding:5px 0;font-size:13px;">
            <span style="color:#64748b;min-width:80px;">Ticket ID</span>
            <span style="color:#0f172a;font-weight:700;">{ticket_id}</span>
          </div>
          <div style="display:flex;gap:8px;padding:5px 0;font-size:13px;
                      border-top:1px solid #d1fae5;">
            <span style="color:#64748b;min-width:80px;">Subject</span>
            <span style="color:#0f172a;font-weight:500;">{ticket_subject or '—'}</span>
          </div>
          <div style="display:flex;gap:8px;padding:5px 0;font-size:13px;
                      border-top:1px solid #d1fae5;">
            <span style="color:#64748b;min-width:80px;">Status</span>
            <span style="color:#047857;font-weight:500;"> Open — under review</span>
          </div>
        </div>

        <p style="margin:0 0 12px;font-size:13px;color:#64748b;">
          To add more details or follow up, simply <strong>reply to this email</strong>.
          Do not change the subject line.
        </p>

        {similar_section_html}
      </div>

      <!-- Footer -->
      <div style="padding:14px 28px;background:#f8fafc;
                  font-size:12px;color:#94a3b8;text-align:center;
                  border-top:1px solid #e2e8f0;">
        Support Team &middot; This is an automated acknowledgement
      </div>
    </div>
    """

    # ── Build and send email ───────────────────────────────────────────────
    ack_message_id = make_msgid()

    msg = MIMEMultipart("alternative")
    msg["Subject"] = email_subject
    msg["From"]    = formataddr(("Support", EMAIL_ADDRESS))
    msg["To"]      = to_email
    msg["Date"]    = formatdate(localtime=False)
    msg["Message-ID"] = ack_message_id

    msg.attach(MIMEText(plain_body, "plain"))
    msg.attach(MIMEText(html_body,  "html"))

    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
            server.starttls()
            server.login(EMAIL_ADDRESS, EMAIL_PASSWORD)
            server.sendmail(EMAIL_ADDRESS, [to_email], msg.as_string())

        logger.info(f"Ack sent with {len(similar_tickets)} similar ticket(s) → {to_email}")
        return ack_message_id, plain_body

    except Exception as e:
        logger.error(f"Ack failed: {e}")
        return None, None

# Send a support reply email; returns (message_id, body) on success so caller can store in DB
def send_support_reply(ticket_id, to_email, body, subject=None, in_reply_to=None, references=None):
    if not to_email or not body:
        return None, None
    subject = subject or f"Re: Support Request [{ticket_id}]"
    reply_message_id = make_msgid()
    msg = MIMEMultipart()
    msg["Subject"] = subject
    msg["From"] = formataddr(("Support", EMAIL_ADDRESS))
    msg["To"] = to_email
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = reply_message_id
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to if in_reply_to.startswith("<") else f"<{in_reply_to}>"
    if references:
        ref_str = " ".join(r if r.startswith("<") else f"<{r}>" for r in references)
        msg["References"] = ref_str
    msg.attach(MIMEText(body.strip(), "plain"))
    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
            server.starttls()
            server.login(EMAIL_ADDRESS, EMAIL_PASSWORD)
            server.sendmail(EMAIL_ADDRESS, [to_email], msg.as_string())
        logger.info(f"Support reply sent - {to_email}")
        return reply_message_id, body.strip()
    except Exception as e:
        logger.error(f"Support reply failed: {e}")
        return None, None


def send_user_created_email(to_email, name, temp_password, login_url):
    """Send email to new user with temporary password. Returns True on success."""
    if not to_email or not temp_password:
        return False
    subject = "Your support portal account"
    body = f"""Hi {name or 'there'},

Your account has been created.

Email: {to_email}
Temporary password: {temp_password}

Log in here: {login_url}

Please change your password after your first login (Profile → Change password).

— Support Team
"""
    msg = MIMEMultipart()
    msg["Subject"] = subject
    msg["From"] = formataddr(("Support", EMAIL_ADDRESS))
    msg["To"] = to_email
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = make_msgid()
    msg.attach(MIMEText(body.strip(), "plain"))
    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
            server.starttls()
            server.login(EMAIL_ADDRESS, EMAIL_PASSWORD)
            server.sendmail(EMAIL_ADDRESS, [to_email], msg.as_string())
        logger.info(f"User created email sent to {to_email}")
        return True
    except Exception as e:
        logger.error(f"User created email failed: {e}")
        return False


def send_password_reset_email(to_email, reset_link):
    """Send password reset link. Returns True on success."""
    if not to_email or not reset_link:
        return False
    subject = "Reset your support portal password"
    body = f"""Hi,

You requested a password reset.

Click the link below to set a new password (valid for 1 hour):

{reset_link}

If you didn't request this, you can ignore this email.

— Support Team
"""
    msg = MIMEMultipart()
    msg["Subject"] = subject
    msg["From"] = formataddr(("Support", EMAIL_ADDRESS))
    msg["To"] = to_email
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = make_msgid()
    msg.attach(MIMEText(body.strip(), "plain"))
    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
            server.starttls()
            server.login(EMAIL_ADDRESS, EMAIL_PASSWORD)
            server.sendmail(EMAIL_ADDRESS, [to_email], msg.as_string())
        logger.info(f"Password reset email sent to {to_email}")
        return True
    except Exception as e:
        logger.error(f"Password reset email failed: {e}")
        return False


# pipeline
def process_one_email(email_data):

    if not email_data.get("message_id"):
        email_data["message_id"] = f"reply-{email_data.get('uid', '')}-{time.time():.0f}"
        logger.warning(f"No Message-ID — using fallback so reply is still saved")

    sender = extract_sender_email(email_data.get("from"))

    company_id, customer_id = resolve_and_update_customer(sender)

    ticket_id, is_new = resolve_or_create_ticket(email_data)

    persist_ticket_and_message(ticket_id, is_new, email_data, company_id, customer_id)
    
    # Run the AI risk evaluation in the background without blocking email polling
    threading.Thread(target=evaluate_ticket_risk, args=(ticket_id,)).start()

    if is_new:
        ack_message_id, ack_body = send_ticket_ack(
            ticket_id,
            sender,
            ticket_subject=email_data.get("subject"),
            ticket_body=email_data.get("body"),
            company_id=company_id,
        )
        if ack_message_id:
            mid = normalize_msg_id(ack_message_id)
            now = datetime.now(timezone.utc)
            support_comment = {
                "comment_id": mid,
                "message_id": mid,
                "body": ack_body or "",
                "created_at": now,
                "from_support": True
            }
            tickets.update_one(
                {"_id": ticket_id},
                {
                    "$set": {"ack_message_id": mid, "updated_at": now},
                    "$push": {"comments": support_comment}
                }
            )

    return True

def run_pipeline():

    emails = fetch_emails()

    if not emails:
        logger.info("No new emails")
        return

    processed_uids = []

    for email_data in emails:
        success = process_one_email(email_data)
        if success:
            processed_uids.append(email_data["uid"])

    if processed_uids:
        mark_emails_as_seen(processed_uids)

# main
if __name__ == "__main__":

    logger.info(" Email - Ticket System Started")

    while True:
        try:
            run_pipeline()
            time.sleep(CHECK_INTERVAL)
        except KeyboardInterrupt:
            logger.info(" ... ")
            break
