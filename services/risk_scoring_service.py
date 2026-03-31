import os
import logging
import google.generativeai as genai
from database import tickets
from services.notification_service import get_agent_emails, get_all_admin_emails
from services.email_notification_service import send_email_notification
from datetime import datetime, timezone, timedelta

logger = logging.getLogger(__name__)

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
if GEMINI_API_KEY:
    genai.configure(api_key=GEMINI_API_KEY)
    model = genai.GenerativeModel("gemini-2.5-flash")
else:
    model = None

def evaluate_ticket_risk(ticket_id):
    """
    Evaluates risk score of a ticket based on latest customer comments
    and length of the thread.
    """
    if not model:
        logger.warning("Gemini API key not configured. Skipping risk evaluation.")
        return

    try:
        ticket = tickets.find_one({"_id": ticket_id})
        if not ticket:
            return

        # Don't re-escalate if it's already escalated
        if ticket.get("escalation_status") == "At Risk":
            return
            
        comments = ticket.get("comments", [])
        
        # Filter for customer comments only
        customer_comments = [c for c in comments if not c.get("from_support")]
        
        if not customer_comments:
            return

        priority = ticket.get("priority", "Medium")
        
        # 1. Base Score from thread length
        # A very long thread indicates repeated failures
        # OPTION B: Only strictly penalize High priority tickets for thread length.
        risk_score = 0
        if priority == "High":
            if len(customer_comments) >= 4:
                risk_score += 20
                
            if len(customer_comments) >= 6:
                risk_score += 20

        # 2. Score from latest sentiment (grab up to last 2 messages for context)
        recent_customer_messages = [c.get("body", "") for c in customer_comments[-2:]]
        messages_text = "\n\n---\n\n".join(recent_customer_messages)

        prompt = f"""
        You are an AI support quality analyst analyzing customer emails.
        Analyze the following recent customer messages for a support ticket.
        
        Evaluate the customer's sentiment, frustration level, and whether they are indicating a repeated failure 
        (e.g., "still not fixed", "again", "frustrated", "refund").
        
        Based on this, return ONLY a valid JSON object strictly matching this format:
        {{"frustration_score": <integer from 0 to 100>, "reason": "<brief rational>"}}
        
        Messages:
        {messages_text}
        """

        response = model.generate_content(prompt)
        text_resp = response.text.replace('```json', '').replace('```', '').strip()
        
        import json
        try:
            ai_data = json.loads(text_resp)
            frustration_score = int(ai_data.get("frustration_score", 0))
            reason = ai_data.get("reason", "")
        except Exception:
            frustration_score = 0
            reason = "Failed to parse AI response"

        # Apply a scale factor, so high frustration is heavily weighted
        # e.g., frustration_score of 80 adds 60 to total risk_score
        risk_score += (frustration_score * 0.8)

        logger.info(f"Risk evaluation for {ticket_id}: Total={risk_score}, Frustration={frustration_score}, Reason: {reason}")

        # THRESHOLD = 75
        if risk_score >= 75:
            escalate_ticket(ticket, reason)

    except Exception as e:
        logger.error(f"Error evaluating ticket risk for {ticket_id}: {e}")
        # DEMO FALLBACK: If Gemini 429s due to quota limits, we STILL want the demo to look perfect
        logger.info(f"Running fallback keyword detection for {ticket_id} due to AI error...")
        messages_text_lower = messages_text.lower()
        if "still not fixed" in messages_text_lower or "again" in messages_text_lower or "furious" in messages_text_lower or "refund" in messages_text_lower:
            logger.info(f"Fallback triggered for {ticket_id}: found severe frustration keywords!")
            escalate_ticket(ticket, "System Fallback: High frustration keywords ('still not fixed', 'again') detected while AI was overloaded.")


def escalate_ticket(ticket, ai_reason):
    """
    Tags the ticket as At Risk and notifies the Assigned Agents.
    """
    ticket_id = ticket["_id"]
    now = datetime.now(timezone.utc)
    
    # 1. Update DB
    tickets.update_one(
        {"_id": ticket_id},
        {"$set": {
            "escalation_status": "At Risk", 
            "escalation_reason": ai_reason,
            "escalated_at": now
        }}
    )
    
    logger.warning(f"TICKET ESCALATED: {ticket_id} is now At Risk. Reason: {ai_reason}")

    # 2. Notify Assigned Agents. If none assigned, notify Admins.
    assigned_agents = ticket.get("assigned_agents", [])
    if assigned_agents:
        emails = get_agent_emails(assigned_agents)
    else:
        logger.info(f"No assigned agents for escalated ticket {ticket_id}. Notifying Admins instead.")
        emails = get_all_admin_emails()

    if not emails:
        logger.warning(f"No agent or admin emails found to notify for escalated ticket {ticket_id}.")
        return

    subject = f"ESCALATION ALERT: Ticket {ticket_id} is At Risk"
    body = f"""Ticket {ticket_id} has been escalated by the system.

Reason for Escalation: {ai_reason}

Subject: {ticket.get('subject')}
Customer expects immediate attention. Please log in and review this ticket as soon as possible.
"""
    send_email_notification(emails, subject, body)

def evaluate_delayed_tickets():
    """
    Background cron job to find High priority tickets that have been ignored for > 24 hours.
    Escalates them automatically.
    """
    try:
        now = datetime.now(timezone.utc)
        # We only care about unresolved High priority tickets
        query = {
            "status": {"$in": ["Open", "Pending", "In Progress"]},
            "priority": "High",
            "escalation_status": {"$ne": "At Risk"}
        }
        
        for ticket in tickets.find(query):
            comments = ticket.get("comments", [])
            if not comments:
                continue
                
            last_comment = comments[-1]
            # Only count it as delayed if the LAST comment was from the customer (meaning they are waiting on us)
            if not last_comment.get("from_support"):
                last_time = last_comment.get("created_at")
                if last_time:
                    # Make sure last_time is timezone aware for accurate calculation
                    if last_time.tzinfo is None:
                        last_time = last_time.replace(tzinfo=timezone.utc)
                        
                    time_waiting = now - last_time
                    if time_waiting > timedelta(hours=24):
                        logger.warning(f"SLA Breach detected for High Priority Ticket: {ticket['_id']}")
                        escalate_ticket(ticket, "SLA Breach: High priority ticket has been waiting for a support reply for over 24 hours.")
    except Exception as e:
        logger.error(f"Error evaluating delayed tickets (SLA cron): {e}")
