from database import customers, agents, users
from bson.objectid import ObjectId


def get_customer_assigned_agents(customer_id):
    """
    Get agent IDs assigned to a customer.
    Returns only agents explicitly assigned to this customer.
    Returns an empty list if no agents are assigned — does NOT fall back to all agents.
    This prevents new tickets from being auto-assigned to every agent.
    """
    if not customer_id:
        return []   # ← FIXED: was _get_all_agent_ids()

    customer = customers.find_one({"_id": customer_id}) or {}
    raw_ids = customer.get("assigned_agents") or []

    if not raw_ids:
        return []   # ← FIXED: was _get_all_agent_ids()

    # Verify each stored ID actually exists in users or agents collection
    verified = []
    for aid in raw_ids:
        aid_str = str(aid)
        # Try users collection with string ID
        doc = users.find_one({"_id": aid_str})
        if not doc:
            # Try users collection with ObjectId
            try:
                doc = users.find_one({"_id": ObjectId(aid_str)})
            except Exception:
                pass
        if not doc:
            # Try legacy agents collection
            doc = agents.find_one({"_id": aid_str})
        if doc and doc.get("is_active", True):
            verified.append(aid_str)

    if verified:
        return verified

    return []   # ← FIXED: was _get_all_agent_ids()


def _get_all_agent_ids():
    """
    Return all active agent IDs from both collections.
    This is intentionally NOT called by get_customer_assigned_agents anymore.
    Kept here in case other parts of the codebase use it directly.
    """
    ids = []
    seen_emails = set()

    for u in users.find({"role": "agent", "is_active": {"$ne": False}}):
        email = u.get("email", "")
        if email not in seen_emails:
            seen_emails.add(email)
            ids.append(str(u["_id"]))

    for a in agents.find({"is_active": {"$ne": False}}):
        email = a.get("email", "")
        if email and email not in seen_emails:
            seen_emails.add(email)
            ids.append(str(a["_id"]))

    return ids