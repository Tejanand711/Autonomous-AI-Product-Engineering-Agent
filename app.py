"""Streamlit UI. Chat on the left, case details on the right. All actions go through run_tool() so RBAC/audit still apply."""
import json, os
import streamlit as st
from agent import state as S
from agent.orchestrator import run_turn, normalize_history
from agent.tools import run_tool, PRD_SECTIONS
from agent.followups import run_followups, progress_summary

S.init()
st.set_page_config(layout="wide", page_title="AI Product & Engineering Agent")
BADGE = {"open": "🟡", "investigating": "🔎", "pr_awaiting_review": "🟣", "escalated": "🔴", "prd_draft": "📝", "prd_pending_approval": "⏳",
         "prd_approved": "✅", "tickets_created": "🎫", "awaiting_validation": "🧪", "resolved": "🟢", "reopened": "🔁"}

# ---- sidebar: who am I, which case ----
users = {u["name"]: u["role"] for u in S.rows("SELECT * FROM users")}
user = st.sidebar.selectbox("Signed in as (DEMO login)", list(users))
role = users[user]                                   # role comes from the DB, not a free dropdown
st.sidebar.caption(f"Role: **{role}**  ·  demo-only login, no passwords")
if os.environ.get("GEMINI_API_KEY") and os.environ.get("GEMINI_MODEL"):
    st.sidebar.success(f"Gemini model: {os.environ['GEMINI_MODEL']}")          # model name only - the key is never shown
else:
    st.sidebar.warning("Gemini is not configured. Set GEMINI_API_KEY and GEMINI_MODEL (see README) and restart.")
def ctx_for(cid): return {"case_id": cid, "user": user, "role": role}
if st.sidebar.button("➕ New case"): st.session_state.cid = S.new_case(user)
cases = S.rows("SELECT id,status,classification,title FROM cases" + (" WHERE requester=?" if role == "requester" else "") + " ORDER BY id DESC", (user,) if role == "requester" else ())
ids = [c["id"] for c in cases]
if ids:
    label = {c["id"]: f"{BADGE.get(c['status'], '•')} #{c['id']} {c['title'] or c['classification'] or 'new'}" for c in cases}
    default = ids.index(st.session_state.cid) if st.session_state.get("cid") in ids else 0
    st.session_state.cid = st.sidebar.selectbox("Case", ids, index=default, format_func=label.get)
if role in ("pm", "engineer", "admin") and st.sidebar.button("🔔 Run follow-ups"):
    st.sidebar.success(f"{len(run_followups())} reminder(s) sent (mock notifications)")
if not ids: st.info("Create a case in the sidebar to start."); st.stop()
cid = st.session_state.cid; c = S.get_case(cid)
def act(tool, **args):                                 # button helper: show errors instead of hiding them
    out = run_tool(tool, args, ctx_for(cid)); (st.error if out.startswith("ERROR") else st.success)(out[:300]); st.rerun() if not out.startswith("ERROR") else None

left, right = st.columns([5, 4])
with left:
    st.subheader(f"{BADGE.get(c['status'], '•')} Case #{cid}: {c['title'] or 'new request'}")
    for m in normalize_history(c["messages"]):
        if m["role"] == "user" and not m["text"].startswith("SYSTEM:"): st.chat_message("user").write(m["text"])
        elif m["role"] == "assistant":
            if m.get("calls"): st.caption("🔧 agent used: " + ", ".join(x["name"] for x in m["calls"]))      # visible agent actions
            elif m.get("text"): st.chat_message("assistant").write(m["text"])
    if p := st.chat_input("Describe your problem or answer the agent..."):
        with st.spinner("Agent working..."):
            try: run_turn(cid, user, p)
            except Exception as e: st.error(f"{type(e).__name__}: {e}")
        st.rerun()

with right:
    tabs = st.tabs(["Overview", "PRD", "Work", "Follow-ups", "Audit"])
    with tabs[0]:
        st.metric("Status", c["status"])
        st.write(f"**Classification:** {c['classification'] or '—'} · **{c['class_state']}** · confidence {c['confidence'] or 0:.2f}")
        if c["class_state"] == "tentative": st.warning("Tentative hypothesis, not a confirmed fact.")
        st.write("**Reasoning:**", c["rationale"] or "—"); st.write("**Evidence:**", c["evidence"] or "—")
        st.write("**Missing info:**", c["missing_info"] or "—"); st.write("**Open questions:**", c["open_questions"] or "—")
        with st.expander("Collected facts"): st.json(c["facts"])
        with st.expander("Classification history"): st.json(c["class_history"])
        st.caption(f"Fix attempts used: {c['attempts']}")
        st.write("**Agent actions (latest first)**")
        acts = S.rows("SELECT detail,kind FROM events WHERE case_id=? AND kind LIKE 'tool:%' ORDER BY id DESC LIMIT 12", (cid,))
        st.dataframe([{"tool": a["kind"][5:], "ok": json.loads(a["detail"])["ok"], "result": str(json.loads(a["detail"])["out"])[:90]} for a in acts])
    with tabs[1]:
        prd = {r["key"]: r for r in S.rows("SELECT * FROM prd WHERE case_id=?", (cid,))}
        for k in PRD_SECTIONS:
            r = prd.get(k); st.write(f"**{k.replace('_', ' ').title()}** " + (f"({r['status']}, {r['author']}): {r['value']}" if r else "— _missing_"))
        for cf in S.rows("SELECT * FROM conflicts WHERE case_id=? ORDER BY id DESC", (cid,)):
            st.warning(f"Conflict #{cf['id']} on '{cf['key']}' [{cf['status']}]: agreed='{cf['existing']}' vs proposed='{cf['proposed']}' (by {cf['proposer']})")
            if cf["status"] == "open" and role in ("pm", "admin"):
                why = st.text_input("Reason", key=f"why{cf['id']}"); a, b = st.columns(2)
                if a.button("Keep existing", key=f"ke{cf['id']}"): act("resolve_conflict", conflict_id=cf["id"], chosen="existing", reason=why or "n/a")
                if b.button("Use proposed", key=f"up{cf['id']}"): act("resolve_conflict", conflict_id=cf["id"], chosen="proposed", reason=why or "n/a")
        if c["status"] == "prd_pending_approval" and role in ("pm", "admin") and st.button("✅ Approve PRD"): act("approve_prd")
    with tabs[2]:
        for pr in S.rows("SELECT * FROM prs WHERE case_id=?", (cid,)):
            st.write(f"PR #{pr['id']} `{pr['branch']}` — **{pr['status']}** — {pr['summary']}")
            if pr["status"] == "awaiting_review" and role in ("engineer", "admin"):
                a, b = st.columns(2)
                if a.button("Approve & merge", key=f"ap{pr['id']}"): act("review_pr", pr_id=pr["id"], decision="approve")
                if b.button("Reject", key=f"rj{pr['id']}"): act("review_pr", pr_id=pr["id"], decision="reject", note="rejected in UI")
        st.dataframe(S.rows("SELECT id,title,status FROM tickets WHERE case_id=?", (cid,)))
        st.write("**Blockers**"); st.dataframe(S.rows("SELECT description,owner,status FROM blockers WHERE case_id=?", (cid,)))
        if c["status"] == "awaiting_validation" and role in ("requester", "pm", "admin"):
            st.info("A fix was merged. Does it solve your problem?"); note = st.text_input("Note", key="vnote"); a, b = st.columns(2)
            if a.button("✅ Solved"): act("validate_delivery", solved=True, note=note)
            if b.button("❌ Not solved — reopen"): act("validate_delivery", solved=False, note=note or "not solved")
    with tabs[3]:
        st.json(progress_summary(cid))
        mine = S.rows("SELECT ts,to_user,kind,message FROM notifications WHERE case_id=? AND (to_user IN (?,?) OR ?) ORDER BY id DESC", (cid, user, f"role:{role}", role == "admin"))
        st.write("**Notifications (MOCK Slack/email)**"); st.dataframe(mine)
    with tabs[4]:
        st.write("Usage:", S.usage_summary(cid)); st.dataframe(S.rows("SELECT ts,actor,kind,detail FROM events WHERE case_id=? ORDER BY id DESC LIMIT 100", (cid,)))
