import difflib
from database import issue_types
from ticket_config import INITIAL_ISSUE_TYPES

class IssueService:
    @staticmethod
    def get_all_issue_types():
        """Retrieve all issue types from dynamic collection and merge with initial ones."""
        db_issues = [it["name"] for it in issue_types.find().sort("name", 1)]
        all_issues = sorted(list(set(INITIAL_ISSUE_TYPES + db_issues)))
        return all_issues

    @staticmethod
    def add_issue_type(name):
        """Add a new issue type to the database, ensuring it's capitalized."""
        if not name:
            return
        # Capitalize first letter as requested
        name = name.strip()
        if name:
            name = name[0].upper() + name[1:]
        
        if not issue_types.find_one({"name": name}) and name not in INITIAL_ISSUE_TYPES:
            issue_types.insert_one({"name": name})

    @staticmethod
    def check_similarity(name, threshold=0.7):
        """Check if a similar issue type exists. Returns (is_similar, similar_name)."""
        if not name:
            return False, None
        
        all_issues = IssueService.get_all_issue_types()
        name_lower = name.lower().strip()
        
        for existing in all_issues:
            existing_lower = existing.lower().strip()
            # 1. Exact match
            if existing_lower == name_lower:
                return True, existing
            
            # 2. Token overlap (catch multi-word similarities like 'Payment issue' vs 'Payment problem')
            name_tokens = set(name_lower.split())
            existing_tokens = set(existing_lower.split())
            overlap = name_tokens & existing_tokens
            if overlap and (len(overlap) / min(len(name_tokens), len(existing_tokens))) >= 0.7:
                return True, existing

            # 3. Fuzzy match (catch typos)
            score = difflib.SequenceMatcher(None, name_lower, existing_lower).ratio()
            if score >= threshold:
                return True, existing
        
        return False, None
