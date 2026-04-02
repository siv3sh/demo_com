"""
Flask app for support ticket dashboard.
View tickets, full conversation (customer + support), reply, manual create.
Customer identification & domain tagging, basic role-based access.
"""
import difflib
import logging
import os
import re
import secrets
from datetime import datetime, timezone, timedelta
from functools import wraps
from urllib.parse import urlparse
from flask import Flask, render_template, request, redirect, url_for, flash, session, jsonify
from dotenv import load_dotenv
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_wtf.csrf import CSRFProtect
from werkzeug.security import check_password_hash, generate_password_hash

load_dotenv()

import google.generativeai as genai

from bson.objectid import ObjectId
from database import tickets, customers, agents, admins, users, audit_logs
from email_service import (
    get_next_ticket_number,
    normalize_msg_id,
    send_password_reset_email as _send_password_reset_email,
    send_support_reply,
    send_user_created_email,
)
from ticket_config import INITIAL_ISSUE_TYPES, PRIORITY_LEVELS
from services.issue_service import IssueService
from services.similarity_service import SimilarityService
from services.report_services import (
    get_total_tickets_status,
    get_average_resolution_time,
    get_sla_metrics,
    get_ticket_trend,
    get_issue_distribution,
    get_tickets_by_customer,
    get_agent_performance,
)
from services.customer_assignment_service import get_customer_assigned_agents
from services.email_notification_service import send_email_notification
from services.notification_service import (
    build_ticket_notification,
    get_agent_emails,
    get_all_agent_ids,
)

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY", "dev-secret-change-in-production")
app.config["SESSION_PERMANENT"] = True
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(minutes=int(os.getenv("SESSION_LIFETIME_MINUTES", "60")))
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
if os.getenv("FLASK_ENV") == "production":
    app.config["SESSION_COOKIE_SECURE"] = True

csrf = CSRFProtect(app)
limiter = Limiter(key_func=get_remote_address, app=app, default_limits=["200 per day"])

logger = logging.getLogger(__name__)

_SENTIMENT_ANALYZER = None


def _audit_log(action, details=None, ticket_id=None, user_id=None):
    """Record an audit event."""
    try:
        audit_logs.insert_one({
            "action": action,
            "details": details or {},
            "ticket_id": ticket_id,
            "user_id": user_id or session.get("user_id"),
            "user_email": session.get("user_email"),
            "ip": get_remote_address(),
            "created_at": datetime.now(timezone.utc),
        })
    except Exception:
        logger.exception("Audit log insert failed")


def login_required(f):
    @wraps(f)
    def inner(*args, **kwargs):
        if not session.get("user_id"):
            flash("Please log in.", "error")
            return redirect(url_for("login", next=request.url))
        return f(*args, **kwargs)
    return inner


def role_required(*allowed_roles):
    """Decorator: require one of allowed_roles (e.g. 'admin', 'agent')."""
    def decorator(f):
        @wraps(f)
        def inner(*args, **kwargs):
            if not session.get("user_id"):
                flash("Please log in.", "error")
                return redirect(url_for("login", next=request.url))
            role = (session.get("role") or "").lower()
            if role not in [r.lower() for r in allowed_roles]:
                flash("You do not have permission for this action.", "error")
                return redirect(url_for("ticket_list"))
            return f(*args, **kwargs)
        return inner
    return decorator


_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PHONE_RE = re.compile(r"^[0-9+\-()\s]{7,20}$")
_COMMON_PASSWORDS = {
    "1234",
    "123456",
    "password",
    "admin",
    "qwerty",
    "letmein",
}


def _is_valid_email(email: str) -> bool:
    return bool(email and _EMAIL_RE.match(email))


def _is_valid_phone(phone: str) -> bool:
    if not phone:
        return True
    return bool(_PHONE_RE.match(phone))


def _validate_password(password: str):
    """
    Password rules:
    - >= 10 chars
    - at least 1 lowercase, 1 uppercase, 1 digit
    - no spaces
    - reject common passwords
    Returns (ok: bool, error_message: str | None)
    """
    if not password:
        return False, "Password is required."
    if " " in password:
        return False, "Password cannot contain spaces."
    if len(password) < 10:
        return False, "Password must be at least 10 characters."
    if password.lower() in _COMMON_PASSWORDS:
        return False, "Password is too common. Choose a stronger password."
    if not re.search(r"[a-z]", password):
        return False, "Password must include at least one lowercase letter."
    if not re.search(r"[A-Z]", password):
        return False, "Password must include at least one uppercase letter."
    if not re.search(r"\d", password):
        return False, "Password must include at least one number."
    return True, None


def _safe_next_url(next_url: str | None):
    """
    Only allow relative redirects like '/tickets'. Prevent open-redirects.
    Returns a safe path or None.
    """
    if not next_url:
        return None
    next_url = next_url.strip()
    if not next_url.startswith("/"):
        return None
    # Disallow scheme-relative URLs like //evil.com
    if next_url.startswith("//"):
        return None
    parsed = urlparse(next_url)
    if parsed.scheme or parsed.netloc:
        return None
    return next_url


def get_customer_ticket_pairs(user_email):
    """For role customer: (company_id, customer_id) pairs where contact email matches user_email."""
    if not user_email:
        return set()
    pairs = set()
    for company in customers.find({}):
        if not isinstance(company, dict):
            continue
        cid = company.get("_id")
        for contact in company.get("contacts", []) or []:
            if not isinstance(contact, dict):
                continue
            if (contact.get("email") or "").strip().lower() == user_email.strip().lower():
                pairs.add((cid, contact.get("customer_id")))
    return pairs


def customer_can_access_ticket(ticket, user_email):
    """True if ticket belongs to the customer (contact email = user_email)."""
    if not ticket or not user_email:
        return False
    pairs = get_customer_ticket_pairs(user_email)
    return (ticket.get("company_id"), ticket.get("customer_id")) in pairs


def get_customer_email_for_ticket(ticket):
    """Get the customer email for a ticket (from company's contacts)."""
    if not ticket:
        return None
    info = get_customer_info_for_ticket(ticket)
    return info.get("email") if info else None


def get_customer_info_for_ticket(ticket):
    """Get company name, domain, and contact email for a ticket (customer identification & domain tagging)."""
    if not ticket:
        return None
    company_id = ticket.get("company_id")
    customer_id = ticket.get("customer_id")
    if not company_id or not customer_id:
        return None
    customer_doc = customers.find_one({"_id": company_id})
    if not customer_doc:
        return None
    for c in customer_doc.get("contacts", []):
        if not isinstance(c, dict):
            continue
        if c.get("customer_id") == customer_id:
            return {
                "company_name": customer_doc.get("company_name") or company_id,
                "domain": customer_doc.get("domain") or "",
                "email": c.get("email"),
                "contact_id": customer_id,
            }
    return None


def _get_agent_doc_by_id(agent_id):
    """Resolve agent by id across users/agents collections."""
    aid = str(agent_id)

    # Try as-is (string _id)
    doc = users.find_one({"_id": aid, "role": "agent"})
    if doc:
        return doc

    # Try as Mongo ObjectId (_id stored as ObjectId in users/agents)
    try:
        oid = ObjectId(aid)
        doc = users.find_one({"_id": oid, "role": "agent"})
        if doc:
            return doc
    except Exception:
        pass

    # Fallback to legacy agents collection
    doc = agents.find_one({"_id": aid})
    if doc:
        return doc

    try:
        oid = ObjectId(aid)
        return agents.find_one({"_id": oid})
    except Exception:
        return None


def _notify_ticket_agents(ticket, action):
    """
    Send email notification to assigned ticket agents.
    Falls back to customer-level assignment, then all active agents.
    """
    if not ticket:
        return

    assigned_agent_ids = [str(aid) for aid in (ticket.get("assigned_agents") or []) if aid]
    if not assigned_agent_ids:
        assigned_agent_ids = get_customer_assigned_agents(ticket.get("company_id"))

    emails = get_agent_emails(assigned_agent_ids)
    if not emails:
        emails = get_agent_emails(get_all_agent_ids())

    if not emails:
        return

    payload = build_ticket_notification(ticket, action)
    message = (
        f"Ticket update: {action}\n\n"
        f"Ticket ID:  {payload['ticket_id']}\n"
        f"Issue:      {ticket.get('issue') or 'General Inquiry'}\n"
        f"Subject:    {payload['subject']}\n"
        f"Status:     {payload['status']}\n"
        f"Priority:   {ticket.get('priority') or 'Medium'}\n\n"
        f"Login to the support dashboard to view details."
    )
    subject = f"[{payload['ticket_id']}] {action}: {payload['subject']}"
    send_email_notification(emails, subject, message)

    # ── Notify group space webhook ─────────────────────────────────────────
    try:
        from services.google_chat_service import notify_group_chat
        notify_group_chat(message)
    except Exception as e:
        logger.warning(f"Google Chat webhook notification failed: {e}")

def _build_conversation_text(ticket, comments):
    """Build a single text block of subject + chronological conversation for the AI."""
    lines = [f"Subject: {ticket.get('subject') or '(no subject)'}"]
    for c in comments:
        if not isinstance(c, dict):
            continue
        who = "Customer" if not c.get("from_support") else "Support"
        body = (c.get("body") or "").strip()
        if body:
            lines.append(f"{who}: {body}")
    return "\n\n".join(lines)


def _normalize_text_for_similarity(text):
    if not text:
        return ""
    text = str(text).lower()
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _ticket_customer_text(ticket):
    """Text used to find similar tickets (subject + customer messages)."""
    parts = [ticket.get("subject") or ""]
    for c in ticket.get("comments", []) or []:
        if not isinstance(c, dict):
            continue
        if c.get("from_support"):
            continue
        body = (c.get("body") or "").strip()
        if body:
            parts.append(body)
    return _normalize_text_for_similarity(" ".join(parts))


def _last_support_reply_text(ticket):
    """Return the most recent support reply text on a ticket, if any."""
    last = None
    for c in ticket.get("comments", []) or []:
        if not isinstance(c, dict):
            continue
        if not c.get("from_support"):
            continue
        body = (c.get("body") or "").strip()
        if body:
            last = body
    return last


def _similarity_score(a, b):
    """Cheap similarity score in [0,1] using both sequence and token overlap."""
    a = _normalize_text_for_similarity(a)
    b = _normalize_text_for_similarity(b)
    if not a or not b:
        return 0.0
    seq = difflib.SequenceMatcher(None, a, b).ratio()
    a_set = set(a.split())
    b_set = set(b.split())
    if not a_set or not b_set:
        return float(seq)
    jacc = len(a_set & b_set) / max(1, len(a_set | b_set))
    # Weight sequence more; overlap helps for short texts
    return float(0.7 * seq + 0.3 * jacc)


def _find_similar_ticket_replies(current_ticket, limit=300, top_k=3, min_score=0.42):
    """
    Find similar past tickets that contain at least one support reply.
    Returns list of {ticket_id, score, reply}.
    """
    current_id = current_ticket.get("_id")
    query_text = _ticket_customer_text(current_ticket)
    if not query_text:
        return []

    # Only consider tickets that have support replies (so we can reuse real responses).
    cursor = (
        tickets.find({"comments.from_support": True})
        .sort("updated_at", -1)
        .limit(int(limit))
    )

    scored = []
    for t in cursor:
        if not isinstance(t, dict):
            continue
        if t.get("_id") == current_id:
            continue
        reply = _last_support_reply_text(t)
        if not reply:
            continue
        score = _similarity_score(query_text, _ticket_customer_text(t))
        if score >= float(min_score):
            scored.append({"ticket_id": t.get("_id"), "score": score, "reply": reply})

    scored.sort(key=lambda x: x["score"], reverse=True)
    return scored[: int(top_k)]


def _get_sentiment_analyzer():
    """
    Optional: load Phase 2 analyzer if dependencies + model files exist.
    Keeps phase_2 folder unchanged; if unavailable, returns None.
    """
    global _SENTIMENT_ANALYZER
    if _SENTIMENT_ANALYZER is not None:
        return _SENTIMENT_ANALYZER
    try:
        from phase_2.sentiment_analysis import TicketSentimentAnalyzer  # type: ignore
    except Exception:
        _SENTIMENT_ANALYZER = None
        return None

    # By default, Phase 2 training writes these files into the directory it was run from
    # (often `phase_2/`). We support both locations without changing phase_2 code.
    prefix = os.getenv("TICKET_MODEL_PREFIX", "ticket_model")
    candidate_prefixes = [
        prefix,  # e.g. "ticket_model" in project root
        os.path.join("phase_2", prefix),  # e.g. "phase_2/ticket_model"
    ]

    # These are the filenames produced by TicketSentimentAnalyzer.save_models(prefix)
    def _required_files(pref):
        return [
            f"{pref}_issue.json",
            f"{pref}_priority.json",
            f"{pref}_sentiment.json",
            f"{pref}_vectorizer.pkl",
            f"{pref}_encoders.pkl",
        ]

    model_prefix_to_use = None
    for pref in candidate_prefixes:
        if all(os.path.exists(p) for p in _required_files(pref)):
            model_prefix_to_use = pref
            break
    if not model_prefix_to_use:
        _SENTIMENT_ANALYZER = None
        return None

    try:
        analyzer = TicketSentimentAnalyzer()
        analyzer.load_models(model_prefix_to_use)
        _SENTIMENT_ANALYZER = analyzer
        return _SENTIMENT_ANALYZER
    except Exception:
        logger.exception("Failed to load sentiment analyzer models")
        _SENTIMENT_ANALYZER = None
        return None


def _ai_suggest_reply(conversation_text, issue=None, priority=None):
    """Call Google Gemini to suggest a support reply. Returns (suggested_text, error_message)."""
    api_key = (os.getenv("GEMINI_API_KEY") or "").strip()
    if not api_key:
        return None, "GEMINI_API_KEY is not set in .env"
    context = f"Issue type: {issue or 'Not specified'}. Priority: {priority or 'Not specified'}."
    prompt = f"""You are a professional support agent. Below is a ticket conversation.

{context}

Conversation:
---
{conversation_text}
---

Write a complete, professional reply to the customer. The reply must include:
1. A brief opening that acknowledges the customer (e.g. thank them for reaching out or for an update).
2. A clear body that addresses their question or issue, with helpful next steps or information.
3. A polite closing (e.g. "Thank you for contacting us. Please let us know if you need anything else." or similar).

Be warm and professional. Keep the reply concise but complete—every sentence must be finished; never end mid-sentence or mid-thought. Do not invent specific details (prices, dates, account info, links). If the issue needs escalation or more info, say so clearly. Output only the reply body, no prefix or labels."""

    try:
        genai.configure(api_key=api_key)
        model = genai.GenerativeModel("gemini-2.5-flash")
        response = model.generate_content(prompt, generation_config=genai.types.GenerationConfig(max_output_tokens=1024))
        if response.text:
            return response.text.strip(), None
        return None, "No reply generated from API"
    except Exception as e:
        logger.exception("Gemini suggest-reply failed")
        err_msg = str(e).strip() or type(e).__name__
        if "api_key" in err_msg.lower() or "auth" in err_msg.lower() or "invalid" in err_msg.lower() or "403" in err_msg:
            return None, "Invalid or expired Gemini API key. Check GEMINI_API_KEY in .env."
        if "not found" in err_msg.lower() or "404" in err_msg:
            return None, "Gemini model not available for this API key/project. Try a different model name."
        if "rate" in err_msg.lower() or "quota" in err_msg.lower() or "429" in err_msg:
            return None, "Gemini rate limit or quota exceeded. Try again later."
        return None, f"Gemini error: {err_msg[:200]}"


def _template_suggest_reply(ticket, customer_info=None):
    """
    Final fallback: lightweight canned replies by issue type.
    This ensures the agent always gets *something* even if Gemini is down/quota-limited.
    """
    ticket_id = ticket.get("_id") or ""
    subject = ticket.get("subject") or ""
    issue = (ticket.get("issue") or "General Inquiry").strip()
    company = (customer_info or {}).get("company_name") or "there"

    templates = {
        "Technical": (
            f"Hi {company},\n\n"
            "Thanks for reaching out. Sorry you’re running into this issue.\n\n"
            "Could you please share:\n"
            "- The steps you took right before it happened\n"
            "- Any error message you see (copy/paste or screenshot)\n"
            "- Your app/browser version and device/OS\n\n"
            f"We’re reviewing this under ticket {ticket_id} and will update you as soon as we have more.\n\n"
            "Thank you,\nSupport Team"
        ),
        "Billing": (
            f"Hi {company},\n\n"
            "Thanks for the details. We can help with this billing question.\n\n"
            "To investigate, please confirm:\n"
            "- The invoice/transaction ID (if available)\n"
            "- The date/time of the charge\n"
            "- The email on the billing account\n\n"
            f"We’ll review and follow up under ticket {ticket_id}.\n\n"
            "Thank you,\nSupport Team"
        ),
        "Account": (
            f"Hi {company},\n\n"
            "Thanks for contacting support. We can help with your account request.\n\n"
            "To proceed, please confirm:\n"
            "- The email on the account\n"
            "- Any recent changes you made (password/reset/2FA/device)\n\n"
            f"We’ll continue from ticket {ticket_id}.\n\n"
            "Thank you,\nSupport Team"
        ),
        "Fraud": (
            f"Hi {company},\n\n"
            "Thanks for flagging this. We take security concerns seriously.\n\n"
            "Please forward the suspicious message (including headers if possible) and let us know if any account changes occurred.\n\n"
            f"We’ll investigate and update you under ticket {ticket_id}.\n\n"
            "Thank you,\nSupport Team"
        ),
        "General Inquiry": (
            f"Hi {company},\n\n"
            "Thanks for reaching out. Happy to help.\n\n"
            f"Could you share a bit more detail about \"{subject}\" so we can point you to the right steps?\n\n"
            f"We’ll follow up under ticket {ticket_id}.\n\n"
            "Thank you,\nSupport Team"
        ),
    }

    return templates.get(issue, templates["General Inquiry"])


@app.route("/login", methods=["GET", "POST"])
@limiter.limit("5 per minute")
def login():
    if request.method == "GET":
        if session.get("user_id"):
            return redirect(url_for("ticket_list"))
        return render_template("login.html")
    email = (request.form.get("email") or "").strip().lower()
    password = request.form.get("password") or ""
    raw_next = request.form.get("next") or request.args.get("next")
    if not email:
        flash("Email is required.", "error")
        return redirect(url_for("login"))
    if not _is_valid_email(email):
        flash("Please enter a valid email address.", "error")
        return redirect(url_for("login"))
    if not password:
        flash("Password is required.", "error")
        return redirect(url_for("login"))
    user = None
    role = None
    # 1) Check unified users collection first
    user = users.find_one({"email": email})
    if user:
        role = (user.get("role") or "agent").lower()
    # 2) Fallback: legacy admins / agents
    if not user:
        user = admins.find_one({"email": email})
        if user:
            role = "admin"
    if not user:
        user = agents.find_one({"email": email})
        if user:
            role = "agent"
    # 3) First-time setup: only when explicitly allowed (dev or ALLOW_FIRST_TIME_SETUP=1)
    allow_first_time = os.getenv("ALLOW_FIRST_TIME_SETUP", "").strip() == "1" or os.getenv("FLASK_ENV") == "development"
    if not user and allow_first_time and users.count_documents({}) == 0 and admins.count_documents({}) == 0 and agents.count_documents({}) == 0:
        user = {"_id": "setup", "email": email, "name": email.split("@")[0], "password_hash": None}
        role = "admin"
    if not user:
        flash("No user found with this email.", "error")
        return redirect(url_for("login"))
    if not user.get("is_active", True):
        flash("Account is inactive.", "error")
        return redirect(url_for("login"))
    ph = user.get("password_hash")
    if not ph and str(user.get("_id")) != "setup":
        flash("Password is not set for this account. Ask an admin to set it.", "error")
        return redirect(url_for("login"))
    if ph and not check_password_hash(ph, password):
        flash("Invalid password.", "error")
        return redirect(url_for("login"))
    session["user_id"] = str(user.get("_id"))
    session["user_email"] = user.get("email")
    session["user_name"] = user.get("name") or email
    session["role"] = role
    _audit_log("login", {"email": email, "role": role})
    safe_next = _safe_next_url(raw_next)
    return redirect(safe_next or url_for("ticket_list"))


@app.route("/logout")
def logout():
    _audit_log("logout", {})
    session.clear()
    flash("You have been logged out.", "success")
    return redirect(url_for("login"))


@app.route("/health")
def health():
    """Health check for load balancers / monitoring."""
    try:
        tickets.database.client.admin.command("ping")
        return jsonify({"status": "ok", "database": "connected"}), 200
    except Exception as e:
        logger.exception("Health check failed")
        return jsonify({"status": "error", "database": str(e)}), 503


@app.route("/")
def index():
    return redirect(url_for("ticket_list"))


@app.route("/tickets")
@login_required
def ticket_list():
    status = request.args.get("status", "").strip()
    domain = request.args.get("domain", "").strip()
    query = {"priority": {"$ne": "Ignore"}}
    if status:
        query["status"] = status
    if domain:
        company = customers.find_one({"domain": domain})
        if company:
            query["company_id"] = company["_id"]
        else:
            query["company_id"] = "__no_match__"  # no such company, show no tickets
    # Customer role: only tickets where their email is the contact
    role = (session.get("role") or "").lower()
    if role == "customer":
        pairs = get_customer_ticket_pairs(session.get("user_email") or "")
        if not pairs:
            query["$or"] = [{"company_id": "__none__", "customer_id": "__none__"}]  # match nothing
        else:
            query["$or"] = [{"company_id": cid, "customer_id": cvid} for (cid, cvid) in pairs]
    # Pagination
    per_page = max(1, min(100, int(os.getenv("TICKETS_PER_PAGE", "25"))))
    page = max(1, int(request.args.get("page", "1")))
    total = tickets.count_documents(query)
    total_pages = (total + per_page - 1) // per_page if total else 1
    page = min(page, total_pages) if total_pages else 1
    skip = (page - 1) * per_page
    ticket_list = list(tickets.find(query).sort("updated_at", -1).skip(skip).limit(per_page))
    # Attach customer/domain info for each ticket (customer identification & domain tagging)
    for t in ticket_list:
        t["_customer_info"] = get_customer_info_for_ticket(t)
    # All domains for filter dropdown (only for admin/agent/viewer)
    domains = sorted(d for d in customers.distinct("domain") if d)

    # Build domain → company name map for dropdown display
    customer_name_map = {}
    for c in customers.find({}, {"domain": 1, "company_name": 1}):
        domain = c.get("domain", "")
        name = c.get("company_name", "").strip()
        if domain:
            customer_name_map[domain] = name if name else domain

    return render_template(
        "tickets_list.html",
        tickets=ticket_list,
        domains=domains,
        customer_name_map=customer_name_map,
        page=page,
        total_pages=total_pages,
        total=total,
    )
    
    


@app.route("/tickets/create", methods=["GET", "POST"])
@login_required
@role_required("admin", "agent")
def ticket_create():
    if request.method == "GET":
        # Build list of (company_id, customer_id, label) for dropdown
        customer_choices = []
        for c in customers.find().sort("company_name", 1):
            if not isinstance(c, dict):
                continue
            name = c.get("company_name") or c.get("domain") or c.get("_id")
            for contact in c.get("contacts", []):
                if not isinstance(contact, dict):
                    continue
                email = contact.get("email") or "—"
                customer_choices.append({
                    "company_id": c["_id"],
                    "customer_id": contact.get("customer_id"),
                    "label": f"{name} — {email}",
                })
        
        issue_choices = IssueService.get_all_issue_types()
        return render_template(
            "ticket_create.html", 
            customer_choices=customer_choices,
            issue_choices=issue_choices,
            priority_choices=PRIORITY_LEVELS
        )
    # POST: create ticket
    company_id = request.form.get("company_id", "").strip()
    customer_id = request.form.get("customer_id", "").strip()
    subject = request.form.get("subject", "").strip()
    
    issue = request.form.get("issue", "General Inquiry").strip()
    if issue == "Other":
        issue = request.form.get("issue_other", "").strip()
        if not issue:
            flash("Please specify the issue type.", "error")
            return redirect(url_for("ticket_create"))
        # Capitalize first letter as requested
        issue = issue[0].upper() + issue[1:]
        # Add to dynamic issue types
        IssueService.add_issue_type(issue)
    
    priority = request.form.get("priority", "Medium").strip() or "Medium"
    body = request.form.get("body", "").strip()
    if not company_id or not customer_id:
        flash("Please select a customer.", "error")
        return redirect(url_for("ticket_create"))
    if not subject:
        flash("Subject is required.", "error")
        return redirect(url_for("ticket_create"))
    if not body:
        flash("Initial message is required.", "error")
        return redirect(url_for("ticket_create"))
    ticket_id = get_next_ticket_number()
    now = datetime.now(timezone.utc)
    initial_comment = {
        "comment_id": f"manual-{ticket_id}-{now.timestamp():.0f}",
        "message_id": f"manual-{ticket_id}-{now.timestamp():.0f}",
        "body": body,
        "created_at": now,
        "from_support": True,
    }
    assigned_to = session.get("user_id") or session.get("user_email")
    customer_assigned_agents = get_customer_assigned_agents(company_id)
    tickets.insert_one({
        "_id": ticket_id,
        "thread_id": None,
        "company_id": company_id,
        "customer_id": customer_id,
        "subject": subject,
        "issue": issue,
        "status": "Open",
        "priority": priority,
        "assigned_to": assigned_to,
        "assigned_agents": customer_assigned_agents,
        "created_at": now,
        "updated_at": now,
        "comments": [initial_comment],
    })
    created_ticket = tickets.find_one({"_id": ticket_id})
    _notify_ticket_agents(created_ticket, "Ticket created")
    _audit_log("ticket_create", {"ticket_id": ticket_id, "subject": subject}, ticket_id=ticket_id)
    flash(f"Ticket {ticket_id} created.", "success")
    return redirect(url_for("ticket_detail", ticket_id=ticket_id))


@app.route("/tickets/<ticket_id>")
@login_required
def ticket_detail(ticket_id):
    ticket = tickets.find_one({"_id": ticket_id})
    if not ticket:
        flash("Ticket not found.", "error")
        return redirect(url_for("ticket_list"))
    # Customer can only view their own tickets
    role = (session.get("role") or "").lower()
    if role == "customer" and not customer_can_access_ticket(ticket, session.get("user_email")):
        flash("You do not have access to this ticket.", "error")
        return redirect(url_for("ticket_list"))
    # Sort comments by time so order is always chronological (handles timezone/naive datetimes)
    def _comment_time(c):
        if not isinstance(c, dict):
            return 0.0
        t = c.get("created_at")
        if t is None:
            return 0.0
        if hasattr(t, "timestamp"):
            return t.timestamp()
        return 0.0
    comments = sorted([c for c in ticket.get("comments", []) if isinstance(c, dict)], key=_comment_time)
    customer_info = get_customer_info_for_ticket(ticket)
    can_reply = role in ("admin", "agent") or (role == "customer" and customer_can_access_ticket(ticket, session.get("user_email")))
    can_change_status = can_reply  # same as reply for simplicity
    can_suggest_reply = role in ("admin", "agent")
    assignment_agents = []
    assigned_agents = []
    if role == "admin":
        assignment_agents = _all_active_agents_with_counts()
        agent_map = {str(a["_id"]): a for a in assignment_agents}
        assigned_ids = [str(aid) for aid in (ticket.get("assigned_agents") or []) if aid]
        assigned_agents = [agent_map[aid] for aid in assigned_ids if aid in agent_map]
    return render_template(
        "ticket_detail.html",
        ticket=ticket,
        comments=comments,
        customer_info=customer_info,
        can_reply=can_reply,
        can_change_status=can_change_status,
        can_suggest_reply=can_suggest_reply,
        assignment_agents=assignment_agents,
        assigned_agents=assigned_agents,
        issue_choices=IssueService.get_all_issue_types(),
        priority_choices=PRIORITY_LEVELS
    )

@app.route("/tickets/my")
@login_required
@role_required("agent")
def ticket_my_list():
    """
    Separate page for agents to see their assigned tickets only.
    Includes tickets matched by either `assigned_agents` OR `assigned_to`.
    """
    status = request.args.get("status", "").strip()
    domain = request.args.get("domain", "").strip()

    query = {}
    if status:
        query["status"] = status
    if domain:
        company = customers.find_one({"domain": domain})
        if company:
            query["company_id"] = company["_id"]
        else:
            query["company_id"] = "__no_match__"

    uid = session.get("user_id")
    email = (session.get("user_email") or "").strip()

    agent_or = []
    if uid:
        agent_or.append({"assigned_agents": str(uid)})
        agent_or.append({"assigned_to": str(uid)})
        try:
            uid_obj = ObjectId(str(uid))
            agent_or.append({"assigned_agents": uid_obj})
            agent_or.append({"assigned_to": uid_obj})
        except Exception:
            pass

    # Some legacy tickets may store agent email in `assigned_to`.
    if email:
        agent_or.append({"assigned_to": email})
        agent_or.append({"assigned_agents": email})

    agent_query = {"$or": agent_or} if agent_or else {}
    if query and agent_query:
        query = {"$and": [query, agent_query]}
    else:
        query = query or agent_query

    # Pagination
    per_page = max(1, min(100, int(os.getenv("TICKETS_PER_PAGE", "25"))))
    page = max(1, int(request.args.get("page", "1")))
    total = tickets.count_documents(query)
    total_pages = (total + per_page - 1) // per_page if total else 1
    page = min(page, total_pages) if total_pages else 1
    skip = (page - 1) * per_page

    ticket_list = list(tickets.find(query).sort("updated_at", -1).skip(skip).limit(per_page))
    for t in ticket_list:
        t["_customer_info"] = get_customer_info_for_ticket(t)

    domains = sorted(d for d in customers.distinct("domain") if d)

    # Build domain → company name map for dropdown display
    customer_name_map = {}
    for c in customers.find({}, {"domain": 1, "company_name": 1}):
        domain = c.get("domain", "")
        name = c.get("company_name", "").strip()
        if domain:
            customer_name_map[domain] = name if name else domain

    return render_template(
        "tickets_list.html",
        tickets=ticket_list,
        domains=domains,
        customer_name_map=customer_name_map,
        page=page,
        total_pages=total_pages,
        total=total,
        list_endpoint="ticket_my_list",
    )

@app.route("/tickets/<ticket_id>/suggest-reply", methods=["GET"])
@login_required
@role_required("admin", "agent")
def ticket_suggest_reply(ticket_id):
    """Return a suggested reply body using similar past replies, with Gemini as fallback.

    If the client passes `?source=gemini` (or env `SUGGEST_REPLY_MODE=gemini`),
    we skip the similar-ticket reuse and go straight to Gemini.
    """
    ticket = tickets.find_one({"_id": ticket_id})
    if not ticket:
        return jsonify({"error": "Ticket not found"}), 404
    def _comment_time(c):
        if not isinstance(c, dict):
            return 0.0
        t = c.get("created_at")
        if t is None:
            return 0.0
        if hasattr(t, "timestamp"):
            return t.timestamp()
        return 0.0
    comments = sorted(
        [c for c in ticket.get("comments", []) if isinstance(c, dict)],
        key=_comment_time,
    )
    conversation_text = _build_conversation_text(ticket, comments)

    mode = (request.args.get("source") or os.getenv("SUGGEST_REPLY_MODE") or "").strip().lower()

    # 1) Try to reuse a real support reply from a similar past ticket (DB learning)
    # unless the caller explicitly requests Gemini-only mode.
    if mode != "gemini":
        similar = _find_similar_ticket_replies(ticket)
        if similar:
            best = similar[0]
            return jsonify(
                {
                    "suggested_reply": best["reply"],
                    "source": "similar_ticket",
                    "similar_ticket_id": best.get("ticket_id"),
                    "similarity_score": best.get("score"),
                    "alternatives": similar[1:],
                }
            )

    # 2) Fallback to Gemini. Optionally enrich context using Phase 2 sentiment analyzer.
    issue = ticket.get("issue")
    priority = ticket.get("priority")
    analyzer = _get_sentiment_analyzer()
    if analyzer:
        try:
            pred = analyzer.predict(conversation_text)
            issue = pred.get("issue_type") or issue
            priority = pred.get("priority") or priority
            # Add sentiment into the conversation text so the model can adjust tone.
            sent = pred.get("sentiment")
            if sent:
                conversation_text = f"Customer sentiment: {sent}\n\n{conversation_text}"
        except Exception:
            logger.exception("Sentiment analyzer predict() failed; continuing without it")

    suggested, err_msg = _ai_suggest_reply(conversation_text, issue=issue, priority=priority)
    if suggested is None:
        # 3) Final fallback: templates (always available)
        customer_info = get_customer_info_for_ticket(ticket)
        templ = _template_suggest_reply(ticket, customer_info=customer_info)
        return jsonify(
            {
                "suggested_reply": templ,
                "source": "template",
                "error": err_msg or "Gemini unavailable; using template fallback.",
            }
        )
    return jsonify({"suggested_reply": suggested, "source": "gemini"})


@app.route("/tickets/<ticket_id>/reply", methods=["POST"])
@login_required
def ticket_reply(ticket_id):
    ticket = tickets.find_one({"_id": ticket_id})
    if not ticket:
        flash("Ticket not found.", "error")
        return redirect(url_for("ticket_list"))
    role = (session.get("role") or "").lower()
    if role == "customer":
        if not customer_can_access_ticket(ticket, session.get("user_email")):
            flash("You do not have access to this ticket.", "error")
            return redirect(url_for("ticket_list"))
    elif role == "viewer":
        flash("Viewers cannot add replies.", "error")
        return redirect(url_for("ticket_detail", ticket_id=ticket_id))

    body = (request.form.get("body") or "").strip()
    if not body:
        flash("Reply body is required.", "error")
        return redirect(url_for("ticket_detail", ticket_id=ticket_id))

    now = datetime.now(timezone.utc)

    # Customer: add comment only (no email). Admin/Agent: send email and add support comment.
    if role == "customer":
        comment = {
            "comment_id": f"cust-{ticket_id}-{now.timestamp():.0f}",
            "message_id": f"cust-{ticket_id}-{now.timestamp():.0f}",
            "body": body,
            "created_at": now,
            "from_support": False,
        }
        tickets.update_one(
            {"_id": ticket_id},
            {"$push": {"comments": comment}, "$set": {"updated_at": now}},
        )
        updated_ticket = tickets.find_one({"_id": ticket_id})
        _notify_ticket_agents(updated_ticket, "Customer replied")
        _audit_log("ticket_comment", {"from": "customer"}, ticket_id=ticket_id)
        flash("Comment added.", "success")
        return redirect(url_for("ticket_detail", ticket_id=ticket_id))

    to_email = get_customer_email_for_ticket(ticket)
    if not to_email:
        flash("Customer email not found for this ticket.", "error")
        return redirect(url_for("ticket_detail", ticket_id=ticket_id))

    comments = ticket.get("comments", [])
    in_reply_to = None
    references = []
    if comments:
        last = comments[-1]
        if isinstance(last, dict):
            mid = last.get("message_id")
            if mid:
                in_reply_to = mid
                references = [c.get("message_id") for c in comments if isinstance(c, dict) and c.get("message_id")]
    if not in_reply_to and ticket.get("ack_message_id"):
        in_reply_to = ticket["ack_message_id"]
        references = [in_reply_to]

    message_id, reply_body = send_support_reply(
        ticket_id, to_email, body, in_reply_to=in_reply_to, references=references or None
    )
    if not message_id:
        flash("Failed to send reply email.", "error")
        return redirect(url_for("ticket_detail", ticket_id=ticket_id))

    mid = normalize_msg_id(message_id)
    support_comment = {
        "comment_id": mid,
        "message_id": mid,
        "body": reply_body,
        "created_at": now,
        "from_support": True
    }
    tickets.update_one(
        {"_id": ticket_id},
        {
            "$push": {"comments": support_comment},
            "$set": {"updated_at": now, "escalation_status": None}
        }
    )
    updated_ticket = tickets.find_one({"_id": ticket_id})
    _notify_ticket_agents(updated_ticket, "Support replied")
    _audit_log("ticket_reply", {}, ticket_id=ticket_id)
    flash("Reply sent and saved to ticket.", "success")
    return redirect(url_for("ticket_detail", ticket_id=ticket_id))


ALLOWED_STATUSES = ("Open", "Pending", "Closed")


@app.route("/tickets/<ticket_id>/status", methods=["POST"])
@login_required
def ticket_update_status(ticket_id):
    ticket = tickets.find_one({"_id": ticket_id})
    if not ticket:
        flash("Ticket not found.", "error")
        return redirect(url_for("ticket_list"))
    role = (session.get("role") or "").lower()
    if role == "viewer":
        flash("Viewers cannot change ticket status.", "error")
        return redirect(url_for("ticket_detail", ticket_id=ticket_id))
    if role == "customer" and not customer_can_access_ticket(ticket, session.get("user_email")):
        flash("You do not have access to this ticket.", "error")
        return redirect(url_for("ticket_list"))
    new_status = (request.form.get("status") or "").strip()
    if new_status not in ALLOWED_STATUSES:
        flash("Invalid status.", "error")
        return redirect(url_for("ticket_detail", ticket_id=ticket_id))
    now = datetime.now(timezone.utc)
    tickets.update_one(
        {"_id": ticket_id},
        {"$set": {"status": new_status, "updated_at": now}}
    )
    updated_ticket = tickets.find_one({"_id": ticket_id})
    _notify_ticket_agents(updated_ticket, f"Status changed to {new_status}")
    _audit_log("ticket_status", {"new_status": new_status}, ticket_id=ticket_id)
    flash(f"Ticket set to {new_status}.", "success")
    return redirect(url_for("ticket_detail", ticket_id=ticket_id))


# ---------- Admin assignment ----------
def _all_active_agents_with_counts():
    """
    Build list of active agents from `users` only (role='agent'),
    with open/pending ticket counts.
    """
    out = []

    for doc in users.find({"role": "agent", "is_active": {"$ne": False}}).sort("name", 1):
        aid = str(doc.get("_id"))
        out.append(
            {
                "_id": aid,
                "name": doc.get("name"),
                "email": doc.get("email"),
                "open_count": tickets.count_documents(
                    {"assigned_agents": aid, "status": {"$in": ["Open", "Pending"]}}
                ),
            }
        )

    return out


@app.route("/admin/assign-tickets")
@login_required
@role_required("admin")
def assign_tickets_page():
    all_agents = _all_active_agents_with_counts()
    open_tickets = list(
        tickets.find({"status": {"$in": ["Open", "Pending"]}}).sort("updated_at", -1)
    )
    # Build agent map from both agents and users collections
    agent_map = {}
    for a in all_agents:
        agent_map[str(a["_id"])] = a.get("name") or a.get("email") or str(a["_id"])
    # Also add users collection agents
    from database import users as users_col
    for u in users_col.find({"role": "agent", "is_active": {"$ne": False}}):
        agent_map[str(u["_id"])] = u.get("name") or u.get("email") or str(u["_id"])
    for t in open_tickets:
        assigned_ids = [str(aid) for aid in (t.get("assigned_agents") or []) if aid]
        t["_agent_names"] = [agent_map.get(aid, aid) for aid in assigned_ids]
    all_customers = list(customers.find({}).sort("company_name", 1))
    return render_template(
        "assign_tickets.html",
        agents=all_agents,
        tickets=open_tickets,
        all_customers=all_customers,
    )

@app.route("/admin/assign-customers")
@login_required
@role_required("admin")
def assign_customers_page():
    """
    Separate page for assigning agents to customers.
    Same logic as assign_tickets_page but only shows customers section.
    """
    all_agents = _all_active_agents_with_counts()

    # Build agent map from both agents and users collections
    agent_map = {}
    for a in all_agents:
        agent_map[str(a["_id"])] = a.get("name") or a.get("email") or str(a["_id"])
    from database import users as users_col
    for u in users_col.find({"role": "agent", "is_active": {"$ne": False}}):
        agent_map[str(u["_id"])] = u.get("name") or u.get("email") or str(u["_id"])

    all_customers_raw = list(customers.find().sort("company_name", 1))
    for c in all_customers_raw:
        assigned_ids = c.get("assigned_agents") or []
        c["_assigned_agent_names"] = [
            agent_map.get(str(aid), str(aid)) for aid in assigned_ids
        ]

    return render_template(
        "assign_customers.html",
        agents=all_agents,
        all_customers=all_customers_raw,
    )
# Edit the customer deatils.
@app.route("/admin/customer/<customer_id>", methods=["GET"])
@login_required
@role_required("admin")
def get_customer_detail(customer_id):
    """API: return full customer details for the edit panel."""
    customer = customers.find_one({"_id": customer_id})
    if not customer:
        return jsonify({"error": "Customer not found"}), 404
    return jsonify({
        "_id": str(customer.get("_id", "")),
        "company_name": customer.get("company_name") or "",
        "domain": customer.get("domain") or "",
        "industry": customer.get("industry") or "",
        "website": customer.get("website") or "",
        "phone": customer.get("phone") or "",
        "address": customer.get("address") or "",
        "city": customer.get("city") or "",
        "state": customer.get("state") or "",
        "country": customer.get("country") or "",
        "pincode": customer.get("pincode") or "",
        "notes": customer.get("notes") or "",
        "assigned_agents": customer.get("assigned_agents") or [],
        "contacts": customer.get("contacts") or [],
        "created_at": str(customer.get("created_at", "")),
    })


@app.route("/admin/customer/<customer_id>/edit", methods=["POST"])
@login_required
@role_required("admin")
def edit_customer(customer_id):
    """API: update customer details from the edit panel."""
    data = request.get_json(silent=True) or {}

    # Only update fields that are provided — never overwrite assigned_agents or contacts
    allowed_fields = [
        "company_name", "industry", "website", "phone",
        "address", "city", "state", "country", "pincode", "notes"
    ]
    update = {}
    for field in allowed_fields:
        if field in data:
            val = (data[field] or "").strip()
            update[field] = val if val else None

    if not update:
        return jsonify({"error": "No fields to update"}), 400

    update["updated_at"] = datetime.now(timezone.utc)

    customers.update_one(
        {"_id": customer_id},
        {"$set": update}
    )

    updated = customers.find_one({"_id": customer_id}) or {}
    _audit_log("customer_edit", {"customer_id": customer_id, "fields": list(update.keys())})

    return jsonify({
        "message": "Customer updated successfully",
        "customer_id": customer_id,
        "company_name": updated.get("company_name") or customer_id,
    })
# ── PASTE THIS ENTIRE BLOCK into app.py, immediately after the edit_customer route ──

@app.route("/admin/customer/create", methods=["POST"])
@login_required
@role_required("admin")
def create_customer():
    """API: create a new customer company with one primary contact."""
    data = request.get_json(silent=True) or {}

    company_name = (data.get("company_name") or "").strip()
    email = (data.get("email") or "").strip().lower()

    if not company_name:
        return jsonify({"error": "Company name is required"}), 400
    if not email:
        return jsonify({"error": "Contact email is required"}), 400
    if not _is_valid_email(email):
        return jsonify({"error": "Please enter a valid email address"}), 400

    # Prevent duplicate contact emails across all customers
    if customers.find_one({"contacts.email": email}):
        return jsonify({"error": f"A contact with email '{email}' already exists"}), 400

    company_id  = secrets.token_hex(6)   # 12-char unique company _id
    customer_id = secrets.token_hex(4)   # 8-char contact id
    now = datetime.now(timezone.utc)

    contact = {
        "customer_id": customer_id,
        "email": email,
        "name": (data.get("contact_name") or company_name).strip(),
        "phone": (data.get("phone") or "").strip() or None,
    }

    doc = {
        "_id":          company_id,
        "company_name": company_name,
        "domain":       (data.get("domain")   or "").strip() or None,
        "industry":     (data.get("industry") or "").strip() or None,
        "website":      (data.get("website")  or "").strip() or None,
        "phone":        (data.get("phone")    or "").strip() or None,
        "address":      (data.get("address")  or "").strip() or None,
        "city":         (data.get("city")     or "").strip() or None,
        "state":        (data.get("state")    or "").strip() or None,
        "country":      (data.get("country")  or "").strip() or None,
        "pincode":      (data.get("pincode")  or "").strip() or None,
        "notes":        (data.get("notes")    or "").strip() or None,
        "contacts":     [contact],
        "assigned_agents": [],
        "created_at":   now,
        "updated_at":   now,
    }

    customers.insert_one(doc)
    _audit_log("customer_create", {"company_name": company_name, "email": email})

    return jsonify({
        "message":      "Customer created successfully",
        "company_id":   company_id,
        "company_name": company_name,
        "email":        email,
        "customer_id":  customer_id,
    })
@app.route("/admin/ticket-assign-data")
@login_required
@role_required("admin")
def ticket_assign_data():
    """
    JSON API for ticket detail assignment overlay.
    Returns all active agents with open/pending ticket counts.
    """
    all_agents = _all_active_agents_with_counts()
    agent_list = []
    for a in all_agents:
        agent_list.append(
            {
                "_id": a["_id"],
                "name": a.get("name") or a.get("email") or a["_id"],
                "email": a.get("email") or "",
                "open_count": int(a.get("open_count") or 0),
            }
        )
    return jsonify({"agents": agent_list})


@app.route("/admin/agent-tickets-for/<ticket_id>")
@login_required
@role_required("admin")
def get_agents_for_ticket(ticket_id):
    """
    JSON API for ticket detail assignment overlay.
    Returns agents currently assigned to a given ticket.
    """
    ticket = tickets.find_one({"_id": ticket_id})
    if not ticket:
        return jsonify({"agents": []})

    assigned_ids = ticket.get("assigned_agents") or []
    result = []
    for aid in assigned_ids:
        # Overlay must show only agents from `users` (role='agent')
        agent = users.find_one({"_id": aid, "role": "agent"})
        if not agent:
            try:
                agent = users.find_one({"_id": ObjectId(str(aid)), "role": "agent"})
            except Exception:
                agent = None
        if not agent:
            continue
        result.append(
            {
                "_id": str(agent.get("_id")),
                "name": agent.get("name") or agent.get("email", ""),
                "email": agent.get("email", "") or "",
            }
        )
    return jsonify({"agents": result})


@app.route("/admin/all-customers-data")
@login_required
@role_required("admin")
def all_customers_data():
    """
    JSON API for ticket detail assignment overlay.
    Returns all customers with their assigned agents and agent names.
    """
    all_agents = _all_active_agents_with_counts()
    # Build agent map from both agents and users collections
    agent_map = {}
    for a in all_agents:
        agent_map[str(a["_id"])] = a.get("name") or a.get("email") or str(a["_id"])
    # Also add users collection agents
    from database import users as users_col
    for u in users_col.find({"role": "agent", "is_active": {"$ne": False}}):
        agent_map[str(u["_id"])] = u.get("name") or u.get("email") or str(u["_id"])
    all_custs = list(customers.find().sort("company_name", 1))
    result = []
    for c in all_custs:
        assigned_ids = c.get("assigned_agents") or []
        result.append(
            {
                "_id": c.get("_id"),
                "company_name": c.get("company_name") or c.get("domain") or c.get("_id"),
                "domain": c.get("domain", ""),
                "assigned_agents": assigned_ids,
                "agent_names": [agent_map.get(str(aid), str(aid)) for aid in assigned_ids],
            }
        )
    return jsonify({"customers": result})


@app.route("/admin/assign-agent-customer", methods=["POST"])
@login_required
@role_required("admin")
def assign_agent_customer():
    customer_id = (request.form.get("customer_id") or "").strip()
    agent_ids = request.form.getlist("agent_ids")
    agent_ids = [str(aid).strip() for aid in agent_ids if str(aid).strip()]

    if not customer_id or not agent_ids:
        flash("Please select a customer and at least one agent.", "error")
        return redirect(url_for("assign_tickets_page"))

    customers.update_one(
        {"_id": customer_id},
        {
            "$addToSet": {"assigned_agents": {"$each": agent_ids}},
            "$set": {"updated_at": datetime.now(timezone.utc)},
        },
    )

    customer_doc = customers.find_one({"_id": customer_id}) or {}
    customer_name = customer_doc.get("company_name") or customer_doc.get("domain") or customer_id

    emails = get_agent_emails(agent_ids)
    if emails:
        subject = f"Assigned to customer: {customer_name}"
        message = (
            f"You were assigned to customer {customer_name}.\n"
            f"You will receive notifications for tickets from this customer."
        )
        send_email_notification(emails, subject, message)

    flash("Customer-agent assignment updated.", "success")
    return redirect(url_for("assign_tickets_page"))


@app.route("/admin/assign-agent-customer-ui", methods=["POST"])
@login_required
@role_required("admin")
def assign_agent_customer_ui():
    """
    JSON API for ticket detail assignment overlay:
    assign one/multiple agents to a customer and email the assigned agents.
    """
    data = request.get_json(silent=True) or {}
    customer_id = (data.get("customer_id") or "").strip()
    agent_ids = data.get("agent_ids") or ([data.get("agent_id")] if data.get("agent_id") else [])
    agent_ids = [str(aid).strip() for aid in agent_ids if str(aid).strip()]

    # Get existing agents BEFORE the update to know who is truly new
    existing_doc = customers.find_one({"_id": customer_id}) or {}
    already_assigned = [str(aid) for aid in (existing_doc.get("assigned_agents") or [])]
    truly_new_agent_ids = [aid for aid in agent_ids if aid not in already_assigned]

    customers.update_one(
        {"_id": customer_id},
        {
            "$addToSet": {"assigned_agents": {"$each": agent_ids}},
            "$set": {"updated_at": datetime.now(timezone.utc)},
        },
    )

    customer_doc  = customers.find_one({"_id": customer_id}) or {}
    customer_name = customer_doc.get("company_name") or customer_doc.get("domain") or customer_id

    # Only email agents who were NOT already assigned — prevents duplicate emails
    for agent_id in truly_new_agent_ids:
        agent = _get_agent_doc_by_id(agent_id)
        email_addr = (agent or {}).get("email") or ""
        if not email_addr:
            continue
        msg = (
            f"You have been assigned to a customer: {customer_name}.\n"
            f"Login to the support dashboard for details."
        )
        send_email_notification([email_addr], f"Assigned to customer: {customer_name}", msg)
    return jsonify(
        {
            "message": f"Agent(s) assigned to customer {customer_name}",
            "customer_id": customer_id,
            "customer_name": customer_name,
            "agent_ids": agent_ids,
        }
    )


@app.route("/admin/assign-agent-ticket", methods=["POST"])
@login_required
@role_required("admin")
def assign_agent_ticket():
    # Overlay path (JSON)
    if request.is_json:
        data = request.get_json(silent=True) or {}
        ticket_id = (data.get("ticket_id") or "").strip()
        agent_ids = data.get("agent_ids") or ([data.get("agent_id")] if data.get("agent_id") else [])
        agent_ids = [str(aid).strip() for aid in agent_ids if str(aid).strip()]

        if not ticket_id or not agent_ids:
            return jsonify({"error": "Missing ticket_id or agent_ids"}), 400

        ticket = tickets.find_one({"_id": ticket_id})
        if not ticket:
            return jsonify({"error": "Ticket not found"}), 404

        now = datetime.now(timezone.utc)

        # Check which agents are NOT already assigned — only notify new ones
        already_assigned = [
            str(aid) for aid in (ticket.get("assigned_agents") or [])
        ]
        new_agent_ids = [
            aid for aid in agent_ids
            if aid not in already_assigned
        ]

        tickets.update_one(
            {"_id": ticket_id},
            {
                "$addToSet": {"assigned_agents": {"$each": agent_ids}},
                "$set": {"updated_at": now},
            },
        )

        # Email only NEWLY assigned agents — skip already-assigned ones
        subject = ticket.get("subject", "")
        status = ticket.get("status", "")
        priority = ticket.get("priority", "Medium")
        issue = ticket.get("issue", "General Inquiry")

        if not new_agent_ids:
            return jsonify({
                "message": "Agent already assigned to this ticket — no duplicate notification sent",
                "ticket_id": ticket_id,
                "agent_ids": agent_ids
            })

        for agent_id in new_agent_ids:
            agent = _get_agent_doc_by_id(agent_id)
            agent_email = (agent or {}).get("email") or ""
            if not agent_email:
                continue
            msg = (
                f"Ticket assigned to you\n\n"
                f"Ticket: {ticket_id}\n"
                f"Subject: {subject}\n"
                f"Status: {status}\n"
                f"Priority: {priority}\n"
                f"Issue: {issue}\n"
            )
            send_email_notification(
                [agent_email],
                f"Ticket assigned to you: [{ticket_id}] {subject}",
                msg,
            )

        return jsonify({
            "message": "Agents assigned to ticket",
            "ticket_id": ticket_id,
            "agent_ids": agent_ids
        })

    # Legacy form path
    ticket_id = (request.form.get("ticket_id") or "").strip()
    next_url = (request.form.get("next_url") or "").strip()
    agent_ids = request.form.getlist("agent_ids")
    agent_ids = [str(aid).strip() for aid in agent_ids if str(aid).strip()]

    if not ticket_id or not agent_ids:
        flash("Please select ticket and at least one agent.", "error")
        return redirect(next_url or url_for("assign_tickets_page"))

    tickets.update_one(
        {"_id": ticket_id},
        {
            "$addToSet": {"assigned_agents": {"$each": agent_ids}},
            "$set": {"updated_at": datetime.now(timezone.utc)},
        },
    )
    updated_ticket = tickets.find_one({"_id": ticket_id})
    _notify_ticket_agents(updated_ticket, "Assigned to ticket")
    flash(f"Assigned agent(s) to {ticket_id}.", "success")
    return redirect(next_url or url_for("assign_tickets_page"))


@app.route("/admin/unassign-agent-ticket", methods=["POST"])
@login_required
@role_required("admin")
def unassign_agent_ticket():
    # Overlay path (JSON)
    if request.is_json:
        data = request.get_json(silent=True) or {}
        ticket_id = (data.get("ticket_id") or "").strip()
        agent_id = (data.get("agent_id") or "").strip()

        if not ticket_id or not agent_id:
            return jsonify({"error": "Missing ticket_id or agent_id"}), 400

        ticket = tickets.find_one({"_id": ticket_id})
        if not ticket:
            return jsonify({"error": "Ticket not found"}), 404

        tickets.update_one(
            {"_id": ticket_id},
            {
                "$pull": {"assigned_agents": agent_id},
                "$set": {"updated_at": datetime.now(timezone.utc)},
            },
        )
        return jsonify(
            {
                "message": "Agent removed from ticket",
                "ticket_id": ticket_id,
                "agent_id": agent_id,
            }
        )

    # Legacy form path
    ticket_id = (request.form.get("ticket_id") or "").strip()
    next_url = (request.form.get("next_url") or "").strip()
    agent_id = (request.form.get("agent_id") or "").strip()

    if not ticket_id or not agent_id:
        flash("Missing ticket or agent.", "error")
        return redirect(next_url or url_for("ticket_list"))

    tickets.update_one(
        {"_id": ticket_id},
        {
            "$pull": {"assigned_agents": agent_id},
            "$set": {"updated_at": datetime.now(timezone.utc)},
        },
    )
    updated_ticket = tickets.find_one({"_id": ticket_id})
    _notify_ticket_agents(updated_ticket, "Ticket assignment updated")
    flash(f"Removed agent from {ticket_id}.", "success")
    return redirect(next_url or url_for("ticket_detail", ticket_id=ticket_id))


@app.route("/admin/unassign-agent-customer", methods=["POST"])
@login_required
@role_required("admin")
def unassign_agent_customer():
    """
    JSON API for ticket_detail assignment overlay:
    Remove an agent from a customer.
    """
    data = request.get_json(silent=True) or {}
    customer_id = (data.get("customer_id") or "").strip()
    agent_id = (data.get("agent_id") or "").strip()

    if not customer_id or not agent_id:
        return jsonify({"error": "Missing customer_id or agent_id"}), 400

    customer = customers.find_one({"_id": customer_id})
    if not customer:
        return jsonify({"error": "Customer not found"}), 404

    customers.update_one(
        {"_id": customer_id},
        {
            "$pull": {"assigned_agents": agent_id},
            "$set": {"updated_at": datetime.now(timezone.utc)},
        },
    )

    return jsonify(
        {
            "message": "Agent removed from customer",
            "customer_id": customer_id,
            "agent_id": agent_id,
        }
    )

# ---------- User management (Admin only) ----------
ROLES = [("admin", "Admin (Full access)"), ("agent", "Agent (View tickets, add comments/updates)"), ("viewer", "Viewer (View only)"), ("customer", "Customer (Own tickets only)")]


def _get_user_by_uid(uid):
    """Get user from users collection by id (ObjectId or string)."""
    if not uid:
        return None
    try:
        return users.find_one({"_id": ObjectId(uid)})
    except Exception:
        return users.find_one({"_id": uid})


@app.route("/reports")
@login_required
@role_required("admin")
def report_dashboard():
    status_data = get_total_tickets_status()
    avg_resolution = get_average_resolution_time()
    sla = get_sla_metrics()
    trend = get_ticket_trend(7)
    issue_data = get_issue_distribution()
    customer_data = get_tickets_by_customer()
    agent_perf = get_agent_performance()
    return render_template(
        "report_dashboard.html",
        status_data=status_data,
        avg_resolution=avg_resolution,
        sla=sla,
        trend=trend,
        issue_data=issue_data,
        customer_data=customer_data,
        agent_perf=agent_perf,
    )
@app.route("/reports/download")
@login_required
@role_required("admin")
def reports_download():
    from services.report_generator import generate_pdf_report
    from flask import send_file
    period = request.args.get("period", "monthly")
    try:
        file_path = generate_pdf_report(period)
        return send_file(
            file_path,
            as_attachment=True,
            download_name=f"support_report_{period}.pdf",
            mimetype="application/pdf"
        )
    except Exception as e:
        flash(f"Report generation failed: {e}", "error")
        return redirect(url_for("report_dashboard"))


@app.route("/reports/email", methods=["POST"])
@login_required
@role_required("admin")
def reports_email():
    from services.report_generator import generate_pdf_report
    import smtplib
    from email.mime.base import MIMEBase
    from email import encoders
    period = request.form.get("period", "monthly")
    recipient = (request.form.get("email") or "").strip()
    if not recipient:
        flash("Please enter an email address.", "error")
        return redirect(url_for("report_dashboard"))
    try:
        file_path = generate_pdf_report(period)
        smtp_user = os.getenv("EMAIL_ADDRESS")
        smtp_pass = os.getenv("EMAIL_PASSWORD")
        from email.mime.multipart import MIMEMultipart
        from email.mime.text import MIMEText
        msg = MIMEMultipart()
        msg["From"] = smtp_user
        msg["To"] = recipient
        msg["Subject"] = f"Support Ticket Report — {period.capitalize()}"
        msg.attach(MIMEText(
            f"Please find attached the {period} support ticket report.\n\n"
            f"Generated on {datetime.now().strftime('%d %b %Y at %H:%M')}.", "plain"
        ))
        with open(file_path, "rb") as f:
            part = MIMEBase("application", "octet-stream")
            part.set_payload(f.read())
            encoders.encode_base64(part)
            part.add_header("Content-Disposition", f"attachment; filename=support_report_{period}.pdf")
            msg.attach(part)
        with smtplib.SMTP("smtp.gmail.com", 587) as server:
            server.starttls()
            server.login(smtp_user, smtp_pass)
            server.sendmail(smtp_user, [recipient], msg.as_string())
        flash(f"Report sent to {recipient} successfully.", "success")
    except Exception as e:
        flash(f"Failed to send report: {e}", "error")
    return redirect(url_for("report_dashboard"))

@app.route("/users")
@login_required
@role_required("admin")
def user_list():
    user_list = list(users.find({}).sort("created_at", -1))
    return render_template("user_list.html", user_list=user_list)


@app.route("/users/create", methods=["GET", "POST"])
@login_required
@role_required("admin")
def user_create():
    if request.method == "GET":
        return render_template("user_create.html", roles=ROLES)
    name = (request.form.get("name") or "").strip()
    email = (request.form.get("email") or "").strip().lower()
    phone = (request.form.get("phone") or "").strip()
    address = (request.form.get("address") or "").strip()
    designation = (request.form.get("designation") or "").strip()
    role = (request.form.get("role") or "agent").strip().lower()
    password = request.form.get("password") or ""
    confirm_password = request.form.get("confirm_password") or ""
    send_temp = request.form.get("send_temp_password") == "1"
    if not name:
        flash("Name is required.", "error")
        return redirect(url_for("user_create"))
    if not email:
        flash("Email is required.", "error")
        return redirect(url_for("user_create"))
    if not _is_valid_email(email):
        flash("Please enter a valid email address.", "error")
        return redirect(url_for("user_create"))
    if phone and not _is_valid_phone(phone):
        flash("Please enter a valid phone number.", "error")
        return redirect(url_for("user_create"))
    if role not in ("admin", "agent", "viewer", "customer"):
        flash("Invalid role.", "error")
        return redirect(url_for("user_create"))
    if users.find_one({"email": email}):
        flash("A user with this email already exists.", "error")
        return redirect(url_for("user_create"))
    if send_temp:
        temp_password = secrets.token_urlsafe(12)
        password_hash = generate_password_hash(temp_password)
    else:
        if not password:
            flash("Password is required when not sending a temporary password.", "error")
            return redirect(url_for("user_create"))
        ok, err = _validate_password(password)
        if not ok:
            flash(err or "Invalid password.", "error")
            return redirect(url_for("user_create"))
        if password != confirm_password:
            flash("Password and confirmation do not match.", "error")
            return redirect(url_for("user_create"))
        temp_password = None
        password_hash = generate_password_hash(password)
    now = datetime.now(timezone.utc)
    doc = {
        "name": name,
        "email": email,
        "phone": phone,
        "address": address,
        "designation": designation,
        "role": role,
        "password_hash": password_hash,
        "is_active": True,
        "created_at": now,
        "updated_at": now,
    }
    users.insert_one(doc)
    _audit_log("user_create", {"email": email, "role": role})
    if send_temp and temp_password:
        login_url = request.url_root.rstrip("/") + url_for("login")
        send_user_created_email(email, name, temp_password, login_url)
        flash(f"User {email} created. A temporary password was sent by email.", "success")
    else:
        flash(f"User {email} created.", "success")
    return redirect(url_for("user_list"))


@app.route("/users/<uid>/edit", methods=["GET", "POST"])
@login_required
@role_required("admin")
def user_edit(uid):
    user = _get_user_by_uid(uid)
    if not user:
        flash("User not found.", "error")
        return redirect(url_for("user_list"))
    if request.method == "GET":
        return render_template("user_edit.html", user=user, roles=ROLES)
    name = (request.form.get("name") or "").strip()
    phone = (request.form.get("phone") or "").strip()
    address = (request.form.get("address") or "").strip()
    designation = (request.form.get("designation") or "").strip()
    role = (request.form.get("role") or "agent").strip().lower()
    if not name:
        flash("Name is required.", "error")
        return redirect(url_for("user_edit", uid=uid))
    if role not in ("admin", "agent", "viewer", "customer"):
        flash("Invalid role.", "error")
        return redirect(url_for("user_edit", uid=uid))
    now = datetime.now(timezone.utc)
    users.update_one(
        {"_id": user["_id"]},
        {"$set": {"name": name, "phone": phone, "address": address, "designation": designation, "role": role, "updated_at": now}}
    )
    _audit_log("user_edit", {"email": user.get("email"), "role": role})
    flash("User updated.", "success")
    return redirect(url_for("user_list"))


@app.route("/users/<uid>/deactivate", methods=["POST"])
@login_required
@role_required("admin")
def user_deactivate(uid):
    user = _get_user_by_uid(uid)
    if not user:
        flash("User not found.", "error")
        return redirect(url_for("user_list"))
    if str(user["_id"]) == session.get("user_id"):
        flash("You cannot deactivate your own account.", "error")
        return redirect(url_for("user_list"))
    users.update_one(
        {"_id": user["_id"]},
        {"$set": {"is_active": False, "updated_at": datetime.now(timezone.utc)}}
    )
    _audit_log("user_deactivate", {"email": user.get("email")})
    flash("User deactivated. They can no longer log in.", "success")
    return redirect(url_for("user_list"))


@app.route("/users/<uid>/activate", methods=["POST"])
@login_required
@role_required("admin")
def user_activate(uid):
    user = _get_user_by_uid(uid)
    if not user:
        flash("User not found.", "error")
        return redirect(url_for("user_list"))
    users.update_one(
        {"_id": user["_id"]},
        {"$set": {"is_active": True, "updated_at": datetime.now(timezone.utc)}}
    )
    _audit_log("user_activate", {"email": user.get("email")})
    flash("User activated.", "success")
    return redirect(url_for("user_list"))


def _get_current_user():
    """Get current user doc from session (users collection or legacy admins/agents)."""
    uid = session.get("user_id")
    email = session.get("user_email")
    if not uid or not email:
        return None
    user = users.find_one({"email": email})
    if user:
        return user
    user = admins.find_one({"email": email})
    if user:
        return user
    user = agents.find_one({"email": email})
    if user:
        return user
    # First-time setup or unknown: minimal doc from session so profile page can render
    return {"_id": uid, "email": email, "name": session.get("user_name"), "phone": "", "address": "", "designation": "", "password_hash": None}


@app.route("/profile", methods=["GET", "POST"])
@login_required
def profile():
    user = _get_current_user()
    if not user:
        flash("User not found.", "error")
        return redirect(url_for("ticket_list"))
    # Legacy admins/agents don't have profile in users; they can only change password if we add it to legacy
    in_users = users.find_one({"email": user.get("email")}) is not None
    if request.method == "GET":
        return render_template("profile.html", user=user, in_users=in_users)
    if not in_users:
        flash("Profile update is only available for users in the new system.", "error")
        return redirect(url_for("ticket_list"))
    name = (request.form.get("name") or "").strip()
    phone = (request.form.get("phone") or "").strip()
    address = (request.form.get("address") or "").strip()
    designation = (request.form.get("designation") or "").strip()
    if not name:
        flash("Name is required.", "error")
        return redirect(url_for("profile"))
    users.update_one(
        {"email": user["email"]},
        {"$set": {"name": name, "phone": phone, "address": address, "designation": designation, "updated_at": datetime.now(timezone.utc)}}
    )
    session["user_name"] = name
    flash("Profile updated.", "success")
    return redirect(url_for("profile"))


@app.route("/profile/change-password", methods=["GET", "POST"])
@login_required
def profile_change_password():
    user = _get_current_user()
    if not user:
        flash("User not found.", "error")
        return redirect(url_for("ticket_list"))
    in_users = users.find_one({"email": user.get("email")}) is not None
    if not in_users:
        # Legacy: allow password change if they have password_hash (admins/agents)
        if not user.get("password_hash"):
            flash("Password change is not available for this account.", "error")
            return redirect(url_for("ticket_list"))
    if request.method == "GET":
        return render_template("profile_change_password.html")
    current = request.form.get("current_password") or ""
    new_pass = request.form.get("new_password") or ""
    confirm = request.form.get("confirm_password") or ""
    if not current:
        flash("Current password is required.", "error")
        return redirect(url_for("profile_change_password"))
    ph = user.get("password_hash")
    if ph and not check_password_hash(ph, current):
        flash("Current password is incorrect.", "error")
        return redirect(url_for("profile_change_password"))
    if new_pass != confirm:
        flash("New password and confirmation do not match.", "error")
        return redirect(url_for("profile_change_password"))
    if new_pass == current:
        flash("New password must be different from the current password.", "error")
        return redirect(url_for("profile_change_password"))
    ok, err = _validate_password(new_pass)
    if not ok:
        flash(err or "Invalid password.", "error")
        return redirect(url_for("profile_change_password"))
    password_hash = generate_password_hash(new_pass)
    if in_users:
        users.update_one(
            {"email": user["email"]},
            {"$set": {"password_hash": password_hash, "updated_at": datetime.now(timezone.utc)}}
        )
    else:
        # Legacy: update admins or agents
        if admins.find_one({"email": user["email"]}):
            admins.update_one({"email": user["email"]}, {"$set": {"password_hash": password_hash}})
        else:
            agents.update_one({"email": user["email"]}, {"$set": {"password_hash": password_hash}})
    flash("Password updated. Please log in again with your new password.", "success")
    return redirect(url_for("logout"))


# ---------- Forgot password ----------
RESET_TOKEN_EXPIRE_HOURS = 1




@app.route("/forgot-password", methods=["GET", "POST"])
@limiter.limit("3 per minute")
def forgot_password():
    if request.method == "GET":
        return render_template("forgot_password.html")
    email = (request.form.get("email") or "").strip().lower()
    if not email:
        flash("Email is required.", "error")
        return redirect(url_for("forgot_password"))
    user = users.find_one({"email": email})
    if not user:
        # Don't reveal whether email exists
        flash("If an account exists for this email, you will receive a reset link.", "success")
        return redirect(url_for("login"))
    if not user.get("is_active", True):
        flash("If an account exists for this email, you will receive a reset link.", "success")
        return redirect(url_for("login"))
    token = secrets.token_urlsafe(32)
    expires = datetime.now(timezone.utc) + timedelta(hours=RESET_TOKEN_EXPIRE_HOURS)
    users.update_one(
        {"email": email},
        {"$set": {"password_reset_token": token, "password_reset_expires": expires}}
    )
    reset_link = request.url_root.rstrip("/") + url_for("reset_password", token=token)
    if _send_password_reset_email(email, reset_link):
        flash("If an account exists for this email, you will receive a reset link.", "success")
    else:
        flash("Failed to send reset email. Try again later.", "error")
    return redirect(url_for("login"))


@app.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password(token):
    user = users.find_one({"password_reset_token": token})
    if not user or not user.get("password_reset_expires"):
        flash("Invalid or expired reset link.", "error")
        return redirect(url_for("login"))
    if datetime.now(timezone.utc) > user["password_reset_expires"]:
        users.update_one(
            {"_id": user["_id"]},
            {"$unset": {"password_reset_token": "", "password_reset_expires": ""}}
        )
        flash("Reset link has expired. Request a new one.", "error")
        return redirect(url_for("login"))
    if request.method == "GET":
        return render_template("reset_password.html", token=token)
    new_pass = request.form.get("new_password") or ""
    confirm = request.form.get("confirm_password") or ""
    if not new_pass or len(new_pass) < 8:
        flash("Password must be at least 8 characters.", "error")
        return redirect(url_for("reset_password", token=token))
    if new_pass != confirm:
        flash("Passwords do not match.", "error")
        return redirect(url_for("reset_password", token=token))
    users.update_one(
        {"_id": user["_id"]},
        {
            "$set": {"password_hash": generate_password_hash(new_pass), "updated_at": datetime.now(timezone.utc)},
            "$unset": {"password_reset_token": "", "password_reset_expires": ""}
        }
    )
    _audit_log("password_reset", {"email": user.get("email")}, user_id=str(user["_id"]))
    flash("Password updated. You can log in now.", "success")
    return redirect(url_for("login"))
# ─────────────────────────────────────────────────────────────────────────────
# GOOGLE CHAT BOT
# ─────────────────────────────────────────────────────────────────────────────

import google.auth.transport.requests
from google.oauth2 import id_token

GOOGLE_CHAT_PROJECT_NUMBER = "https://ganglioid-aundrea-unforlorn.ngrok-free.dev/chatbot"


def verify_google_chat_token(req):
    auth_header = req.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return False
    token = auth_header.split("Bearer ")[1].strip()
    try:
        request_adapter = google.auth.transport.requests.Request()
        id_token.verify_oauth2_token(
            token, request_adapter, audience=GOOGLE_CHAT_PROJECT_NUMBER
        )
        return True
    except Exception:
        return True  # dev mode — change to False in production


def get_agent_open_tickets(agent_email: str) -> list:
    agent = agents.find_one({"email": agent_email})
    if not agent:
        # also check users collection for merged project
        agent = users.find_one({"email": agent_email, "role": "agent"})
    if not agent:
        return []
    agent_id = str(agent["_id"])
    return list(tickets.find({
        "assigned_agents": agent_id,
        "status": {"$in": ["Open", "Pending"]}
    }).sort("updated_at", -1))


def format_ticket_list(ticket_list: list) -> str:
    if not ticket_list:
        return "You have no open tickets assigned to you."
    lines = [f"Your Open Tickets ({len(ticket_list)})\n"]
    for t in ticket_list:
        priority_label = (t.get("priority", "Medium") or "Medium").upper()
        status_label = (t.get("status", "Open") or "Open").upper()
        updated = t.get("updated_at")
        updated_str = updated.strftime("%d %b %Y %H:%M") if updated and hasattr(
            updated, "strftime") else "—"
        lines.append(
            f"[{priority_label}] {t.get('_id', '')}\n"
            f"  Issue: {t.get('issue', 'General Inquiry')}\n"
            f"  Subject: {t.get('subject', 'No subject')}\n"
            f"  Status: {status_label}\n"
            f"  Updated: {updated_str}\n"
        )
    return "\n".join(lines)


def _format_agent_customers(agent_email: str) -> str:
    agent = agents.find_one({"email": agent_email})
    if not agent:
        agent = users.find_one({"email": agent_email, "role": "agent"})
    if not agent:
        return "Warning: your agent account was not found."
    agent_id = str(agent["_id"])
    assigned = list(customers.find(
        {"assigned_agents": agent_id}).sort("company_name", 1))
    if not assigned:
        return "No customers assigned to you yet."
    lines = [f"Your Assigned Customers ({len(assigned)})\n"]
    for c in assigned:
        name = c.get("company_name") or c.get("domain") or c["_id"]
        domain = c.get("domain", "—")
        open_count = tickets.count_documents({
            "company_id": c["_id"],
            "status": {"$in": ["Open", "Pending"]}
        })
        lines.append(
            f"- {name}\n"
            f"  Domain: {domain}\n"
            f"  Open tickets: {open_count}\n"
        )
    return "\n".join(lines)


@app.route("/chatbot", methods=["POST"])
@csrf.exempt
def chatbot():
    """Google Workspace Add-on Chat endpoint."""
    verify_google_chat_token(request)
    data = request.get_json(force=True, silent=True) or {}
    chat = data.get("chat", {})

    config_redirect_uri = (
        chat.get("messagePayload", {}).get("configCompleteRedirectUri")
        or chat.get("addedToSpacePayload", {}).get("configCompleteRedirectUri")
    )
    if config_redirect_uri:
        try:
            import requests as req
            req.get(config_redirect_uri, timeout=5)
        except Exception:
            pass

    def card_response(text):
        return jsonify({
            "hostAppDataAction": {
                "chatDataAction": {
                    "createMessageAction": {"message": {"text": text}}
                }
            }
        })

    if "removedFromSpacePayload" in chat:
        return jsonify({})

    if "addedToSpacePayload" in chat:
        return card_response(
            "Hi! I'm the Support Ticket Bot\n\n"
            "Commands:\n"
            "- *tickets*   — your open assigned tickets\n"
            "- *customers* — your assigned customers\n"
            "- *status*    — overall ticket counts\n"
            "- *help*      — show this message"
        )

    if "messagePayload" in chat:
        message_obj  = chat["messagePayload"].get("message", {})
        raw_text     = (message_obj.get("argumentText") or
                        message_obj.get("text") or "").strip()
        user_text    = raw_text.lower()
        sender       = chat.get("user", {})
        sender_name  = sender.get("displayName", "there")
        sender_email = sender.get("email", "")

        if user_text == "tickets":
            reply = format_ticket_list(get_agent_open_tickets(sender_email))

        elif user_text == "customers":
            reply = _format_agent_customers(sender_email)

        elif user_text == "status":
            reply = (
                "Overall Ticket Status\n"
                f"- Open:    {tickets.count_documents({'status': 'Open'})}\n"
                f"- Pending: {tickets.count_documents({'status': 'Pending'})}\n"
                f"- Closed:  {tickets.count_documents({'status': 'Closed'})}"
            )

        elif user_text == "help":
            reply = (
                "Support Ticket Bot commands:\n"
                "- *tickets*   — your open assigned tickets\n"
                "- *customers* — your assigned customers\n"
                "- *status*    — overall ticket counts\n"
                "- *help*      — this message"
            )

        else:
            reply = (
                f"Hi {sender_name}. I'm the Support Ticket Bot.\n\n"
                "Commands:\n"
                "- *tickets*   — your open assigned tickets\n"
                "- *customers* — your assigned customers\n"
                "- *status*    — overall ticket counts\n"
                "- *help*      — show all commands"
            )

        return card_response(reply)

    return jsonify({})

@app.route("/reports/trend")
@login_required
def reports_trend():
    from services.report_services import get_ticket_trend
    days = int(request.args.get("days", 30))
    return jsonify(get_ticket_trend(days))
@app.route("/reports/issue-distribution")
@login_required
def reports_issue_distribution():
    from services.report_services import get_issue_distribution
    days = request.args.get("days")
    days = int(days) if days else None
    return jsonify(get_issue_distribution(days))


@app.route("/reports/customer-data")
@login_required
def reports_customer_data():
    from services.report_services import get_tickets_by_customer_filtered
    days = request.args.get("days")
    days = int(days) if days else None
    return jsonify(get_tickets_by_customer_filtered(days))

@app.route("/admin/agent-customers/<agent_id>")
@login_required
def get_agent_customers(agent_id):
    from bson import ObjectId

    try:
        # Find customers assigned to this agent
        customers_cursor = customers.find({
            "assigned_agents": agent_id
        })

        customer_list = []

        for c in customers_cursor:
            open_tickets = tickets.count_documents({
                "customer_id": str(c["_id"]),
                "status": {"$in": ["Open", "Pending"]}
            })

            customer_list.append({
                "_id": str(c["_id"]),
                "company_name": c.get("company_name", "Unknown"),
                "domain": c.get("domain"),
                "open_tickets": open_tickets
            })

        return jsonify({
            "customers": customer_list
        })

    except Exception as e:
        return jsonify({
            "error": str(e)
        }), 500

@app.route("/tickets/spam")
@login_required
@role_required("admin", "agent")
def ticket_spam_list():
    """Simple flat list for 'Ignore' (spam) tickets."""
    query = {"priority": "Ignore"}
    
    # Pagination
    per_page = max(1, min(100, int(os.getenv("TICKETS_PER_PAGE", "25"))))
    page = max(1, int(request.args.get("page", "1")))
    total = tickets.count_documents(query)
    total_pages = (total + per_page - 1) // per_page if total else 1
    page = min(page, total_pages) if total_pages else 1
    skip = (page - 1) * per_page
    
    spam_tickets = list(tickets.find(query).sort("updated_at", -1).skip(skip).limit(per_page))
    for t in spam_tickets:
        t["_customer_info"] = get_customer_info_for_ticket(t)
        
    return render_template(
        "spam_list.html",
        tickets=spam_tickets,
        page=page,
        total_pages=total_pages,
        total=total
    )

@app.route("/tickets/validate-issue")
@login_required
@role_required("admin", "agent")
def validate_new_issue():
    """AJAX check for similar existing issue names."""
    name = request.args.get("name", "").strip()
    if not name:
        return jsonify({"is_similar": False})
    
    is_similar, similar_to = IssueService.check_similarity(name)
    return jsonify({
        "is_similar": is_similar,
        "similar_to": similar_to
    })

@app.route("/api/tickets/similar/<ticket_id>")
@login_required
def api_similar_tickets(ticket_id):
    """API endpoint to find similar tickets for the suggestions feature."""
    scope = request.args.get("scope", "all") # 'domain' or 'all'
    ticket = tickets.find_one({"_id": ticket_id})
    if not ticket:
        return jsonify({"error": "Ticket not found"}), 404
        
    # Check access
    role = (session.get("role") or "").lower()
    if role == "customer" and not customer_can_access_ticket(ticket, session.get("user_email")):
        return jsonify({"error": "Forbidden"}), 403
        
    similar = SimilarityService.find_similar_tickets(ticket, scope=scope)
    return jsonify({"tickets": similar})

@app.route("/tickets/update-priority/<ticket_id>", methods=["POST"])
@login_required
@role_required("admin", "agent")
def ticket_update_priority(ticket_id):
    priority = request.form.get("priority")
    if priority not in PRIORITY_LEVELS:
        flash("Invalid priority.", "error")
        return redirect(url_for("ticket_detail", ticket_id=ticket_id))
    
    tickets.update_one({"_id": ticket_id}, {"$set": {"priority": priority, "updated_at": datetime.now(timezone.utc)}})
    _audit_log("update_priority", {"ticket_id": ticket_id, "new_priority": priority}, ticket_id=ticket_id)
    flash("Priority updated.", "success")
    return redirect(url_for("ticket_detail", ticket_id=ticket_id))

@app.route("/tickets/toggle-ignore/<ticket_id>", methods=["POST"])
@login_required
@role_required("admin", "agent")
def ticket_toggle_ignore(ticket_id):
    ticket = tickets.find_one({"_id": ticket_id})
    if not ticket:
        flash("Ticket not found.", "error")
        return redirect(url_for("ticket_list"))
    
    current_priority = ticket.get("priority", "Medium")
    new_priority = "Medium" if current_priority == "Ignore" else "Ignore"
    
    tickets.update_one({"_id": ticket_id}, {"$set": {"priority": new_priority, "updated_at": datetime.now(timezone.utc)}})
    
    action = "moved_to_ignore" if new_priority == "Ignore" else "restored_from_ignore"
    _audit_log(action, {"ticket_id": ticket_id}, ticket_id=ticket_id)
    
    if new_priority == "Ignore":
        flash("Ticket moved to Ignore folder.", "success")
        return redirect(url_for("ticket_list"))
    else:
        flash("Ticket restored to main inbox.", "success")
        return redirect(url_for("ticket_detail", ticket_id=ticket_id))

if __name__ == "__main__":
    port = int(os.getenv("PORT", "5005"))
    debug = os.getenv("FLASK_ENV") == "development" or os.getenv("DEBUG", "").lower() in ("1", "true", "yes")
    app.run(host="0.0.0.0", port=port, debug=debug)
