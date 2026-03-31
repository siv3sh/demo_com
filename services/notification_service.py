from database import agents, users, admins
from bson.objectid import ObjectId
from datetime import datetime


def get_agent_emails(agent_ids):
    """
    Fetch email addresses for given agent IDs.
    Checks both users collection (ObjectId _id) and
    agents collection (string _id like AGT-001).
    Deduplicates by email.
    """
    emails = []
    seen = set()

    for aid in agent_ids:
        aid_str = str(aid).strip()
        if not aid_str:
            continue

        doc = None

        # 1. Try users collection with ObjectId (new users added via UI)
        try:
            doc = users.find_one({"_id": ObjectId(aid_str)})
        except Exception:
            pass

        # 2. Try users collection with string ID
        if not doc:
            doc = users.find_one({"_id": aid_str})

        # 3. Try legacy agents collection with string ID (AGT-001 etc)
        if not doc:
            doc = agents.find_one({"_id": aid_str})

        # 4. Try legacy agents collection with ObjectId
        if not doc:
            try:
                doc = agents.find_one({"_id": ObjectId(aid_str)})
            except Exception:
                pass

        if doc and doc.get("email"):
            email = doc["email"].strip().lower()
            if email not in seen:
                seen.add(email)
                emails.append(email)

    return emails


def get_all_agent_ids():
    """
    Return all active agent IDs from both users and agents collections.
    Deduplicates by email to avoid sending to same person twice.
    """
    ids = []
    seen_emails = set()

    # New users collection (role=agent)
    for u in users.find({"role": "agent", "is_active": {"$ne": False}}):
        email = (u.get("email") or "").strip().lower()
        if email and email not in seen_emails:
            seen_emails.add(email)
            ids.append(str(u["_id"]))

    # Legacy agents collection
    for a in agents.find({"is_active": {"$ne": False}}):
        email = (a.get("email") or "").strip().lower()
        if email and email not in seen_emails:
            seen_emails.add(email)
            ids.append(str(a["_id"]))

    return ids


def build_ticket_notification(ticket, action):
    return {
        "ticket_id": ticket.get("_id"),
        "subject":   ticket.get("subject"),
        "status":    ticket.get("status"),
        "action":    action,
        "time":      datetime.utcnow().isoformat()
    }

def get_all_admin_emails():
    """
    Return all active admin emails from both users and admins collections.
    """
    emails = []
    seen = set()

    # New users collection (role=admin)
    for u in users.find({"role": "admin", "is_active": {"$ne": False}}):
        email = (u.get("email") or "").strip().lower()
        if email and email not in seen:
            seen.add(email)
            emails.append(email)

    # Legacy admins collection
    for a in admins.find({"is_active": {"$ne": False}}):
        email = (a.get("email") or "").strip().lower()
        if email and email not in seen:
            seen.add(email)
            emails.append(email)

    return emails
