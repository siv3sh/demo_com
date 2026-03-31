import os
import requests

WEBHOOK_GROUP = os.getenv("GOOGLE_CHAT_WEBHOOK_GROUP")
WEBHOOK_AGENT = os.getenv("GOOGLE_CHAT_WEBHOOK_AGENT")
SERVICE_ACCOUNT_FILE = os.getenv("GOOGLE_CHAT_SERVICE_ACCOUNT_FILE")


def _send_webhook(message: str, webhook_url: str) -> bool:
    if not webhook_url:
        print("[GoogleChat] Webhook URL not configured")
        return False
    try:
        resp = requests.post(webhook_url, json={"text": message}, timeout=10)
        if resp.status_code == 200:
            print(f"[GoogleChat] Webhook OK")
            return True
        else:
            print(f"[GoogleChat] Webhook error {resp.status_code}: {resp.text[:200]}")
            return False
    except Exception as exc:
        print(f"[GoogleChat] Webhook exception: {exc}")
        return False


def notify_group_chat(message: str) -> bool:
    """Send message to support team group space."""
    return _send_webhook(message, WEBHOOK_GROUP)


def notify_agent_chat(message: str) -> bool:
    """Send message to agent webhook space (fallback)."""
    return _send_webhook(message, WEBHOOK_AGENT)


def notify_agent(agent_email: str, message: str) -> bool:
    """
    Notify a specific agent.
    Falls back to group webhook since DM requires domain-wide delegation.
    """
    if agent_email and SERVICE_ACCOUNT_FILE:
        try:
            return _send_dm_to_agent(agent_email, message)
        except Exception as e:
            print(f"[GoogleChat] DM failed for {agent_email}: {e}")
    return notify_agent_chat(message)


def _send_dm_to_agent(agent_email: str, message: str) -> bool:
    from google.oauth2 import service_account
    import google.auth.transport.requests as ga_requests

    creds = service_account.Credentials.from_service_account_file(
        SERVICE_ACCOUNT_FILE,
        scopes=["https://www.googleapis.com/auth/chat.bot"],
    )
    creds.refresh(ga_requests.Request())
    token = creds.token

    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }

    setup_resp = requests.post(
        "https://chat.googleapis.com/v1/spaces:setup",
        headers=headers,
        json={
            "space": {"spaceType": "DIRECT_MESSAGE"},
            "memberships": [
                {"member": {"name": f"users/{agent_email}", "type": "HUMAN"}}
            ],
        },
        timeout=10,
    )

    if setup_resp.status_code not in (200, 201):
        return notify_agent_chat(f"[DM failed for {agent_email}]\n{message}")

    space_name = setup_resp.json().get("name")
    if not space_name:
        return False

    msg_resp = requests.post(
        f"https://chat.googleapis.com/v1/{space_name}/messages",
        headers=headers,
        json={"text": message},
        timeout=10,
    )
    return msg_resp.status_code in (200, 201)