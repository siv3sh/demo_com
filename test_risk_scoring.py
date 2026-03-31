import os
from database import tickets
from services.risk_scoring_service import evaluate_ticket_risk

def test_auto_escalation():
    print("Running AI Auto-Escalation Test...")
    
    # 1. First, find a recent ticket we can add a frustrated comment to
    # Or create a mock ticket if none exist
    ticket = tickets.find_one({}, sort=[("created_at", -1)])
    if not ticket:
        print("ERROR: No tickets found in the database. Please create a ticket in the UI first.")
        return
        
    ticket_id = ticket["_id"]
    print(f"Using Ticket: {ticket_id} ({ticket.get('subject')})")
    
    # 2. Add an extremely frustrated customer comment to trigger the AI
    frustrated_comment = {
        "comment_id": "test-escalation-1",
        "message_id": "test-escalation-1",
        "body": "I am absolutely furious! This has been broken for days. It is STILL NOT FIXED after all my emails. Why does this happen AGAIN?! I demand a refund immediately, this is terrible service.",
        "created_at": ticket.get("created_at"), # Just use ticket creation time
        "from_support": False
    }
    
    print("\nPushing a high-frustration customer comment to the database...")
    tickets.update_one(
        {"_id": ticket_id},
        {"$push": {"comments": frustrated_comment}, "$set": {"escalation_status": None}}
    )
    
    # 3. Trigger the AI evaluation!
    print("Triggering Gemini AI risk evaluation...")
    evaluate_ticket_risk(ticket_id)
    
    # 4. Check the result
    updated_ticket = tickets.find_one({"_id": ticket_id})
    if updated_ticket.get("escalation_status") == "At Risk":
        print("\nSUCCESS: The AI detected the frustration, marked the ticket as 'At Risk', and sent out the Admin/Agent alerts.")
        print(f"Reason recorded by AI: {updated_ticket.get('escalation_reason')}")
        print("\nNext: refresh your Dashboard UI now. You should see the At Risk badge, and someone should have received an email.")
    else:
        print("\nERROR: Failed to escalate. The AI might not have triggered properly.")
        print("Check if you have a valid GEMINI_API_KEY inside your .env file.")

if __name__ == "__main__":
    test_auto_escalation()
