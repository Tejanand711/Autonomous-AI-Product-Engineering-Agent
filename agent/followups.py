"""Ownership & follow-ups. Manually triggered (button in the UI or `python -m agent.followups`).
Notifications go to the `notifications` table = a clearly labelled MOCK of Slack/email."""
import time
from . import state as S

STALE_HOURS = 24
ACTIVE = ("open", "investigating", "prd_draft", "reopened")   # waiting on the agent/requester

def run_followups(now=None, stale_hours=STALE_HOURS):
    """Scan all cases, create reminders (deduplicated), and return what was sent. `now` lets tests simulate time passing."""
    now = now or time.time(); sent = []
    def send(case, to, kind, msg):
        if S.notify(case["id"], to, kind, msg, dedupe_hours=stale_hours): sent.append({"case": case["id"], "to": to, "kind": kind})
    for c in S.rows("SELECT * FROM cases WHERE status NOT IN ('resolved')"):
        age_h = (now - (c["last_activity"] or c["created"])) / 3600
        if age_h < stale_hours: continue
        s = c["status"]; who = c["requester"]
        if s in ACTIVE: send(c, who, "stale_info_needed", f"Case {c['id']} has had no activity for {age_h:.0f}h. Missing info: {c['missing_info'] or 'please reply'}")
        elif s == "prd_pending_approval": send(c, "role:pm", "pending_approval", f"Case {c['id']}: PRD approval pending for {age_h:.0f}h")
        elif s == "pr_awaiting_review": send(c, "role:engineer", "pending_review", f"Case {c['id']}: PR review pending for {age_h:.0f}h")
        elif s == "awaiting_validation": send(c, who, "validation_needed", f"Case {c['id']}: please confirm if the delivered fix solved your problem")
        elif s == "escalated": send(c, "role:engineer", "escalation_stale", f"Case {c['id']}: escalated ticket unresolved for {age_h:.0f}h")
        for b in S.rows("SELECT * FROM blockers WHERE case_id=? AND status='open'", (c["id"],)):
            send(c, b["owner"] if b["owner"] != "unassigned" else "role:pm", "blocker", f"Case {c['id']} blocked: {b['description']}")
    return sent

def progress_summary(case_id):
    """What the requester sees as a progress update."""
    c = S.get_case(case_id)
    return {"status": c["status"], "classification": f"{c['classification']} ({c['class_state']})", "open_questions": c["open_questions"],
            "prs": S.rows("SELECT id,branch,status FROM prs WHERE case_id=?", (case_id,)),
            "tickets": S.rows("SELECT id,title,status FROM tickets WHERE case_id=?", (case_id,)),
            "open_blockers": S.rows("SELECT description,owner FROM blockers WHERE case_id=? AND status='open'", (case_id,))}

if __name__ == "__main__":
    S.init(); print(run_followups())
