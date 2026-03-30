import difflib
from database import tickets, customers
from bson.objectid import ObjectId

class SimilarityService:
    @staticmethod
    def normalize_text(text):
        if not text:
            return ""
        import re
        text = str(text).lower()
        text = re.sub(r"\s+", " ", text).strip()
        return text

    @staticmethod
    def get_ticket_text(ticket):
        """Extract subject and all comments for a comprehensive context."""
        parts = [ticket.get("subject") or ""]
        for c in ticket.get("comments", []) or []:
            if not isinstance(c, dict):
                continue
            body = (c.get("body") or "").strip()
            if body:
                parts.append(body)
        return SimilarityService.normalize_text(" ".join(parts))

    @staticmethod
    def similarity_score(a, b):
        """A robust score combining sequence matching, Jaccard, and Containment."""
        a = SimilarityService.normalize_text(a)
        b = SimilarityService.normalize_text(b)
        if not a or not b:
            return 0.0
        
        a_tokens = set(a.split())
        b_tokens = set(b.split())
        if not a_tokens or not b_tokens:
            return 0.0

        # 1. SequenceMatcher (Sequence Similarity)
        seq = difflib.SequenceMatcher(None, a, b).ratio()
        
        # 2. Jaccard (Overall Overlap)
        jacc = len(a_tokens & b_tokens) / len(a_tokens | b_tokens)
        
        # 3. Containment (Sub-match Detection)
        # Ratio of common tokens to the size of the *shorter* set
        containment = len(a_tokens & b_tokens) / min(len(a_tokens), len(b_tokens))
        
        # Combined Score:
        # High score if they share sequences (typos)
        # Greatly increased by containment (catch "Login" in "Trouble with Login")
        return float(0.2 * seq + 0.3 * jacc + 0.5 * containment)

    @staticmethod
    def find_similar_tickets(current_ticket, scope="all", limit=500, top_k=8, min_score=0.1):
        """Scan up to 500 existing tickets to find similarities. Excludes ignored ones."""
        current_id = current_ticket.get("_id")
        query_text = SimilarityService.get_ticket_text(current_ticket)
        if not query_text:
            return []

        query = {"priority": {"$ne": "Ignore"}}
        if scope == "domain":
            query["company_id"] = current_ticket.get("company_id")
        query["_id"] = {"$ne": current_id}
        
        # Increased limit drastically to scan more history
        cursor = tickets.find(query).sort("updated_at", -1).limit(limit)
        
        results = []
        for t in cursor:
            score = SimilarityService.similarity_score(query_text, SimilarityService.get_ticket_text(t))
            if score >= min_score:
                results.append({
                    "ticket_id": str(t["_id"]),
                    "subject": t.get("subject") or "(no subject)",
                    "status": t.get("status") or "Open",
                    "score": round(score, 2)
                })
        
        results.sort(key=lambda x: x["score"], reverse=True)
        return results[:top_k]
