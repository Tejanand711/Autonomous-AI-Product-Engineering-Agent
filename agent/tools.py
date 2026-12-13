"""Every action the LLM can take. Permissions are enforced in run_tool() (Python), never only in the prompt.
No tool can touch production: DB is read-only, code changes happen on a sandbox git branch, humans merge."""
import json, os, re, sqlite3, subprocess
from . import state as S

SANDBOX = os.path.realpath(os.path.join(os.path.dirname(__file__), "..", "sandbox"))
MAX_FIX_ATTEMPTS = 2          # autonomous patch attempts per case before forced escalation
TEST_TIMEOUT_SECONDS = 60
MAX_SAME_CALL_PER_TURN = 3    # stops the model looping on an identical tool call
CLASSES = {"bug", "feature", "enhancement", "config", "duplicate", "unclear"}
PRD_SECTIONS = ["problem_statement", "business_objective", "target_users", "proposed_solution", "functional_requirements",
                "non_functional_requirements", "acceptance_criteria", "edge_cases", "dependencies", "success_metrics", "open_questions"]
ALL = {"requester", "pm", "engineer", "admin"}

# tool -> roles allowed to trigger it
PERMS = {
    "update_case": ALL, "query_db": ALL, "read_file": ALL, "search_knowledge": ALL, "run_tests": ALL, "propose_patch": ALL,
    "escalate": ALL, "add_blocker": ALL, "record_prd_decision": ALL, "get_prd": ALL, "submit_prd_for_approval": ALL,
    "record_feedback": ALL, "validate_delivery": {"requester", "pm", "admin"},
    "approve_prd": {"pm", "admin"}, "resolve_conflict": {"pm", "admin"}, "create_tickets": {"pm", "admin"},
    "review_pr": {"engineer", "admin"},
}

# ---------- helpers ----------
def git(*args):
    return subprocess.run(["git", "-C", SANDBOX, "-c", "user.name=ai-agent", "-c", "user.email=ai@example.com", *args],
                          capture_output=True, text=True)

def safe_path(rel, allow_tests=True):
    """Resolve a path and make sure it stays INSIDE the sandbox (commonpath, not a string prefix)."""
    full = os.path.realpath(os.path.join(SANDBOX, rel))
    if os.path.commonpath([full, SANDBOX]) != SANDBOX: raise PermissionError("path outside sandbox")
    parts = os.path.relpath(full, SANDBOX).split(os.sep)
    if ".git" in parts or full.endswith(".db"): raise PermissionError("that file is not readable by the agent")
    return full

def _case(ctx): return S.get_case(ctx["case_id"])

# ---------- classification ----------
def update_case(ctx, classification, confidence, rationale, evidence=None, missing_info=None, facts=None, open_questions=None, title=None):
    if classification not in CLASSES: raise ValueError(f"classification must be one of {sorted(CLASSES)}")
    c = _case(ctx); hist = c["class_history"]
    if classification != c["classification"]:
        hist.append({"from": c["classification"], "to": classification, "why": rationale})  # reclassification is kept, not overwritten
    if isinstance(facts, list): facts = {f["key"]: f["value"] for f in facts}      # {key,value} pairs from the model -> dict
    evidence = evidence if evidence is not None else c["evidence"]
    # An uncertain classification must not be treated as a confirmed fact:
    state = "confirmed" if (confidence >= 0.8 and evidence and classification != "unclear") else "tentative"
    S.save_case(ctx["case_id"], classification=classification, confidence=confidence, rationale=rationale, evidence=evidence,
                missing_info=missing_info or [], facts={**c["facts"], **(facts or {})}, open_questions=open_questions or [],
                class_history=hist, class_state=state, title=title or c["title"])
    return f"case updated: {classification} ({state}, confidence {confidence})"

# ---------- investigation ----------
def query_db(ctx, sql):
    if not re.match(r"^\s*select\b", sql, re.I) or ";" in sql.strip().rstrip(";"):
        raise PermissionError("read-only: a single SELECT only")
    c = sqlite3.connect(f"file:{os.path.join(SANDBOX, 'collections.db')}?mode=ro", uri=True)  # read-only at the SQLite level too
    cur = c.execute(sql); cols = [d[0] for d in cur.description]
    return {"columns": cols, "rows": cur.fetchmany(30)}

def read_file(ctx, path):
    return open(safe_path(path)).read()[:6000]

def run_tests(ctx):
    try:
        r = subprocess.run(["python", "-m", "pytest", "-q", "-x", "tests"], cwd=SANDBOX, capture_output=True, text=True, timeout=TEST_TIMEOUT_SECONDS)
        return {"passed": r.returncode == 0, "output": (r.stdout + r.stderr)[-1500:]}
    except subprocess.TimeoutExpired:
        return {"passed": False, "output": f"tests timed out after {TEST_TIMEOUT_SECONDS}s"}

def propose_patch(ctx, path, old, new, explanation):
    cid = ctx["case_id"]; c = _case(ctx)
    if c["attempts"] >= MAX_FIX_ATTEMPTS:
        return "BLOCKED: max autonomous fix attempts reached. You must call escalate with full investigation details."
    if not path.endswith(".py") or path.replace("\\", "/").startswith("tests/") or "test_" in os.path.basename(path):
        raise PermissionError("only source .py files may be patched, never tests or config")
    full = safe_path(path); src = open(full).read()
    if src.count(old) != 1: raise ValueError("'old' must match exactly once in the file")
    if git("status", "--porcelain").stdout.strip(): raise RuntimeError("sandbox working tree is dirty; refusing to patch")
    branch = f"fix/case-{cid}-try{c['attempts'] + 1}"       # new branch per attempt, so earlier PRs are never overwritten
    git("checkout", "-B", branch, "main")
    open(full, "w").write(src.replace(old, new))
    try: result = run_tests(ctx)
    except Exception as e: result = {"passed": False, "output": f"test runner crashed: {e}"}   # still roll back below
    S.save_case(cid, attempts=c["attempts"] + 1)
    if not result["passed"]:
        git("checkout", "--", "."); git("checkout", "main"); git("branch", "-D", branch)   # rollback
        facts = _case(ctx)["facts"]; facts.setdefault("failed_fixes", []).append({"path": path, "tried": explanation})
        S.save_case(cid, facts=facts)
        S.audit(cid, "agent", "patch_rollback", {"path": path, "explanation": explanation, "tests": result["output"][-500:]})
        return {"result": "TESTS FAILED, patch reverted. Form a NEW root-cause hypothesis (do not repeat this fix).", "tests": result["output"]}
    git("commit", "-am", f"fix: {explanation}"); git("checkout", "main")
    S.execute("INSERT INTO prs(case_id,branch,summary) VALUES(?,?,?)", (cid, branch, explanation))
    S.set_status(cid, "pr_awaiting_review", "agent", "tests passed, PR created")
    S.notify(cid, c["requester"], "progress", f"A fix was prepared on branch {branch} and is awaiting engineer review.")
    S.notify(cid, "role:engineer", "review_needed", f"Case {cid}: PR {branch} awaiting review. {explanation}")
    return {"result": "Tests pass. PR created on a local branch for HUMAN review. main is unchanged.", "branch": branch}

def escalate(ctx, summary, evidence, suspected_cause="unknown", reason="agent could not resolve"):
    cid = ctx["case_id"]; c = _case(ctx)
    body = json.dumps({"summary": summary, "evidence": evidence, "suspected_cause": suspected_cause, "reason": reason,
                       "classification": c["classification"], "facts": c["facts"], "attempts": c["attempts"],
                       "failed_fixes": c["facts"].get("failed_fixes", [])}, indent=1)
    t = S.execute("INSERT INTO tickets(case_id,title,body) VALUES(?,?,?)", (cid, summary[:80], body))
    S.audit(cid, "agent", "escalation", {"ticket": t, "reason": reason})
    S.set_status(cid, "escalated", "agent", reason)
    S.notify(cid, c["requester"], "progress", f"Your request was escalated to a human owner (ticket {t}): {reason}")
    S.notify(cid, "role:engineer", "escalation", f"Case {cid} escalated: {summary}")
    return f"ticket {t} created with full investigation"

def add_blocker(ctx, description, owner="unassigned"):
    b = S.execute("INSERT INTO blockers(case_id,description,owner) VALUES(?,?,?)", (ctx["case_id"], description, owner))
    return f"blocker {b} recorded"

# ---------- product requirements ----------
def record_prd_decision(ctx, key, value):
    if key not in PRD_SECTIONS: raise ValueError(f"key must be one of {PRD_SECTIONS}")
    cid, who = ctx["case_id"], ctx["user"]
    ex = S.rows("SELECT * FROM prd WHERE case_id=? AND key=?", (cid, key))
    if ex and ex[0]["value"] != value and ex[0]["status"] == "agreed":
        k = S.execute("INSERT INTO conflicts(case_id,key,existing,proposed,proposer) VALUES(?,?,?,?,?)", (cid, key, ex[0]["value"], value, who))
        S.audit(cid, who, "conflict_detected", {"conflict": k, "key": key})
        S.notify(cid, "role:pm", "conflict", f"Case {cid}: conflicting values for '{key}'. PM resolution needed.", dedupe_hours=1)
        return f"CONFLICT #{k}: '{key}' already agreed as '{ex[0]['value']}' (by {ex[0]['author']}). NOT overwritten. A PM must resolve it."
    if ex and ex[0]["value"] == value: return "already recorded"
    S.execute("INSERT OR REPLACE INTO prd VALUES(?,?,?,?,?)", (cid, key, value, "proposed", who))
    if S.get_case(cid)["status"] in ("open", "investigating"): S.set_status(cid, "prd_draft", who, "first PRD decision")
    return "recorded as proposed"

def get_prd(ctx):
    d = {r["key"]: {"value": r["value"], "status": r["status"], "author": r["author"]} for r in S.rows("SELECT * FROM prd WHERE case_id=?", (ctx["case_id"],))}
    missing = [k for k in PRD_SECTIONS if k not in d and k != "open_questions"]
    return {"sections": d, "missing_sections": missing, "open_conflicts": S.rows("SELECT id,key FROM conflicts WHERE case_id=? AND status='open'", (ctx["case_id"],))}

def submit_prd_for_approval(ctx):
    prd = get_prd(ctx)
    if prd["missing_sections"]: return f"NOT READY. Missing PRD sections: {prd['missing_sections']}. Gather this from the user; do not invent it."
    if prd["open_conflicts"]: return f"NOT READY. Unresolved conflicts: {prd['open_conflicts']}"
    S.set_status(ctx["case_id"], "prd_pending_approval", ctx["user"], "PRD submitted")
    S.notify(ctx["case_id"], "role:pm", "approval_needed", f"Case {ctx['case_id']}: PRD awaiting your approval.")
    return "PRD submitted; waiting for PM approval"

def approve_prd(ctx):
    S.execute("UPDATE prd SET status='agreed' WHERE case_id=? AND status='proposed'", (ctx["case_id"],))
    S.set_status(ctx["case_id"], "prd_approved", ctx["user"], "approved by " + ctx["user"])
    S.notify(ctx["case_id"], _case(ctx)["requester"], "progress", "Your PRD was approved.")
    return "proposed decisions are now agreed"

def resolve_conflict(ctx, conflict_id, chosen, reason):
    cf = S.rows("SELECT * FROM conflicts WHERE id=? AND case_id=? AND status='open'", (conflict_id, ctx["case_id"]))
    if not cf: raise ValueError("no such open conflict in this case")
    cf = cf[0]; value = cf["existing"] if chosen == "existing" else cf["proposed"]
    S.execute("UPDATE conflicts SET status='resolved',resolution=? WHERE id=?", (f"{chosen}: {reason} (by {ctx['user']})", conflict_id))
    S.execute("INSERT OR REPLACE INTO prd VALUES(?,?,?,?,?)", (cf["case_id"], cf["key"], value, "agreed", ctx["user"]))
    S.audit(ctx["case_id"], ctx["user"], "conflict_resolved", {"conflict": conflict_id, "chosen": chosen, "reason": reason})
    return "conflict resolved and logged"

def create_tickets(ctx, tickets):
    if _case(ctx)["status"] not in ("prd_approved", "tickets_created"): raise PermissionError("PRD must be approved before tickets are created")
    ids = [S.execute("INSERT INTO tickets(case_id,title,body) VALUES(?,?,?)", (ctx["case_id"], t["title"], t.get("body", ""))) for t in tickets]
    S.set_status(ctx["case_id"], "tickets_created", ctx["user"], f"tickets {ids}")
    return f"created tickets {ids}"

# ---------- human review, validation, learning ----------
def review_pr(ctx, pr_id, decision, note=""):
    """HUMAN step (engineer/admin). The agent can never merge on its own."""
    pr = S.rows("SELECT * FROM prs WHERE id=? AND case_id=? AND status='awaiting_review'", (pr_id, ctx["case_id"]))
    if not pr: raise ValueError("no PR awaiting review with that id in this case")
    pr = pr[0]; cid = ctx["case_id"]
    if decision == "reject":
        S.execute("UPDATE prs SET status='rejected' WHERE id=?", (pr_id,)); S.set_status(cid, "open", ctx["user"], "PR rejected: " + note)
        S.notify(cid, _case(ctx)["requester"], "progress", f"The proposed fix was rejected by a reviewer: {note}"); return "PR rejected, case back to open"
    if decision != "approve": raise ValueError("decision must be 'approve' or 'reject'")
    merged = git("merge", "--no-ff", "-m", f"Merge {pr['branch']} (approved by {ctx['user']})", pr["branch"])
    tests = run_tests(ctx)
    if merged.returncode != 0 or not tests["passed"]:
        git("merge", "--abort"); git("reset", "--hard", "ORIG_HEAD"); return f"merge/tests failed after approval; rolled back: {tests['output'][-300:]}"
    S.execute("UPDATE prs SET status='merged' WHERE id=?", (pr_id,)); S.set_status(cid, "awaiting_validation", ctx["user"], "PR merged by human")
    S.notify(cid, _case(ctx)["requester"], "validate", f"The fix for case {cid} was merged. Please confirm whether it solves your problem.")
    return "PR merged by human reviewer; waiting for requester validation"

def validate_delivery(ctx, solved, note=""):
    """Post-delivery check: the requester says whether the original problem is actually fixed."""
    cid = ctx["case_id"]; c = _case(ctx)
    if solved:
        S.set_status(cid, "resolved", ctx["user"], note)
        S.execute("INSERT INTO knowledge(title,text,resolution,topic,source_case,source) VALUES(?,?,?,?,?,?)",
                  (c["title"] or f"Case {cid}", f"{c['rationale']} {json.dumps(c['facts'])[:500]}", note or c["rationale"], c["title"], cid, f"validated case {cid}"))
        return "case resolved; lesson stored in knowledge base"
    S.save_case(cid, attempts=0)    # humans reopened it, so the agent gets a fresh attempt budget
    S.set_status(cid, "reopened", ctx["user"], "validation failed: " + note)
    facts = c["facts"]; facts.setdefault("failed_validations", []).append(note); S.save_case(cid, facts=facts)
    S.notify(cid, "role:engineer", "reopened", f"Case {cid} reopened: delivered fix did not solve the problem. {note}")
    return "case reopened with the validation failure recorded; re-investigate with this new evidence"

def record_feedback(ctx, note, verdict="note", knowledge_id=None):
    S.execute("INSERT INTO feedback(case_id,note) VALUES(?,?)", (ctx["case_id"], f"{verdict}: {note}"))
    if knowledge_id:
        if verdict == "outdated": S.execute("UPDATE knowledge SET status='outdated' WHERE id=?", (knowledge_id,))
        elif verdict == "helpful": S.execute("UPDATE knowledge SET feedback_score=feedback_score+1 WHERE id=?", (knowledge_id,))
        elif verdict == "wrong": S.execute("UPDATE knowledge SET feedback_score=feedback_score-2 WHERE id=?", (knowledge_id,))
    return "feedback stored and will influence future retrieval"

def _words(text): return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 3}

def search_knowledge(ctx, query):
    """Keyword-overlap search over knowledge + other cases. Returns source/status so the model can weigh trust."""
    q = _words(query); hits = []
    for k in S.rows("SELECT * FROM knowledge WHERE superseded=0"):
        score = len(q & _words(f"{k['title']} {k['text']} {k['resolution']}")) + 0.5 * k["feedback_score"]
        if k["status"] == "outdated": score -= 2        # outdated knowledge ranks last and is labelled
        if score > 0: hits.append((score, k))
    hits.sort(key=lambda x: -x[0]); top = [{"id": k["id"], "title": k["title"], "resolution": k["resolution"], "status": k["status"],
                                           "source": k["source"], "topic": k["topic"]} for _, k in hits[:4]]
    by_topic = {}
    for k in top:
        if k["status"] == "confirmed" and k["topic"]: by_topic.setdefault(k["topic"], set()).add(k["resolution"])
    conflicts = [t for t, r in by_topic.items() if len(r) > 1]
    similar = []                                         # possible duplicates / recurring issues
    for o in S.rows("SELECT id,status,classification,title,rationale FROM cases WHERE id<>?", (ctx["case_id"],)):
        if len(q & _words(f"{o['title']} {o['rationale']}")) >= 3: similar.append({k: o[k] for k in ("id", "status", "classification", "title")})
    out = {"knowledge": top, "similar_cases": similar[:3]}
    if conflicts: out["WARNING_conflicting_knowledge_on_topics"] = conflicts
    return out if (top or similar) else "no relevant history"

# ---------- registry & the single choke point ----------
FUNCS = {f.__name__: f for f in [update_case, query_db, read_file, run_tests, propose_patch, escalate, add_blocker, record_prd_decision,
         get_prd, submit_prd_for_approval, approve_prd, resolve_conflict, create_tickets, review_pr, validate_delivery,
         record_feedback, search_knowledge]}

def _t(name, desc, props=None, req=None):
    return {"name": name, "description": desc, "parameters": {"type": "object", "properties": props or {}, "required": req or []}}
_s, _l = {"type": "string"}, {"type": "array", "items": {"type": "string"}}
# Free-form dicts are sent to the model as a list of {key, value} pairs (Gemini needs declared object properties).
KV = {"type": "array", "items": {"type": "object", "properties": {"key": _s, "value": _s}, "required": ["key", "value"]}}
SPECS = [
 _t("update_case", "Record your current classification (bug|feature|enhancement|config|duplicate|unclear), confidence 0-1, rationale, supporting evidence, missing info, newly learned facts, open questions and a short title. Call every turn. Confidence <0.8 or no evidence = tentative.",
    {"classification": {"type": "string", "enum": sorted(CLASSES)}, "confidence": {"type": "number"}, "rationale": _s, "evidence": _l, "missing_info": _l,
     "facts": KV, "open_questions": _l, "title": _s}, ["classification", "confidence", "rationale"]),
 _t("search_knowledge", "Search past cases, business rules, decisions. Results have source and status (confirmed/outdated); warns on conflicting knowledge and similar/duplicate cases.", {"query": _s}, ["query"]),
 _t("query_db", "Read-only SELECT on the sandbox DB (table payments: id, loan_id, amount, status, paid_on).", {"sql": _s}, ["sql"]),
 _t("read_file", "Read a sandbox file e.g. dashboard.py, dialer.py, config.json.", {"path": _s}, ["path"]),
 _t("run_tests", "Run the sandbox pytest suite (use it to reproduce a bug)."),
 _t("propose_patch", "Replace exact text in a source .py file on a new fix branch and run tests. Auto-reverts if tests fail; creates a PR for human review if they pass.",
    {"path": _s, "old": _s, "new": _s, "explanation": _s}, ["path", "old", "new", "explanation"]),
 _t("escalate", "Hand over to a human with full investigation details.", {"summary": _s, "evidence": _s, "suspected_cause": _s, "reason": _s}, ["summary", "evidence"]),
 _t("add_blocker", "Record something blocking progress and who owns it.", {"description": _s, "owner": _s}, ["description"]),
 _t("record_prd_decision", f"Save one PRD section. key must be one of {PRD_SECTIONS}. Never overwrites an agreed value; conflicts are queued for a PM.", {"key": {"type": "string", "enum": PRD_SECTIONS}, "value": _s}, ["key", "value"]),
 _t("get_prd", "Show the PRD so far, missing sections and open conflicts."),
 _t("submit_prd_for_approval", "Submit the PRD for PM approval (fails if sections are missing or conflicts open)."),
 _t("approve_prd", "PM/admin only: approve the PRD."),
 _t("resolve_conflict", "PM/admin only: resolve a PRD conflict.", {"conflict_id": {"type": "integer"}, "chosen": {"type": "string", "enum": ["existing", "proposed"]}, "reason": _s}, ["conflict_id", "chosen", "reason"]),
 _t("create_tickets", "PM/admin only, after PRD approval: create engineering tickets.", {"tickets": {"type": "array", "items": {"type": "object", "properties": {"title": _s, "body": _s}, "required": ["title"]}}}, ["tickets"]),
 _t("review_pr", "Engineer/admin only: approve (merge) or reject a PR.", {"pr_id": {"type": "integer"}, "decision": {"type": "string", "enum": ["approve", "reject"]}, "note": _s}, ["pr_id", "decision"]),
 _t("validate_delivery", "Requester/PM/admin: confirm whether the delivered fix solved the original problem (solved=false reopens).", {"solved": {"type": "boolean"}, "note": _s}, ["solved"]),
 _t("record_feedback", "Record human feedback, e.g. an AI decision was wrong or a knowledge entry is outdated/helpful/wrong.", {"note": _s, "verdict": {"type": "string", "enum": ["note", "helpful", "wrong", "outdated"]}, "knowledge_id": {"type": "integer"}}, ["note"]),
]

def _check(value, schema, path):
    """Tiny JSON-schema checker (type, enum, required, items). Returns the value, coercing 2.0 -> 2 for integers."""
    t = schema.get("type")
    if t == "string" and not isinstance(value, str): raise ValueError(f"{path} must be a string")
    if t == "boolean" and not isinstance(value, bool): raise ValueError(f"{path} must be true/false")
    if t == "integer":
        if isinstance(value, float) and value.is_integer(): value = int(value)     # Gemini sends numbers as floats
        if isinstance(value, bool) or not isinstance(value, int): raise ValueError(f"{path} must be an integer")
    if t == "number" and (isinstance(value, bool) or not isinstance(value, (int, float))): raise ValueError(f"{path} must be a number")
    if "enum" in schema and value not in schema["enum"]: raise ValueError(f"{path} must be one of {schema['enum']}")
    if t == "array":
        if not isinstance(value, list): raise ValueError(f"{path} must be a list")
        return [_check(v, schema.get("items", {}), f"{path}[{i}]") for i, v in enumerate(value)]
    if t == "object":
        if not isinstance(value, dict): raise ValueError(f"{path} must be an object")
        for k in schema.get("required", []):
            if k not in value: raise ValueError(f"{path}.{k} is required")
        return {k: (_check(v, schema["properties"][k], f"{path}.{k}") if k in schema.get("properties", {}) else v) for k, v in value.items()}
    return value

SPEC_BY_NAME = {s["name"]: s for s in SPECS}

def validate_args(name, args):
    """Reject wrong/unknown/missing arguments BEFORE a tool runs. Raises ValueError with a message the model can act on."""
    schema = SPEC_BY_NAME[name]["parameters"]
    if not isinstance(args, dict): raise ValueError(f"Invalid arguments for {name}: expected an object")
    unknown = set(args) - set(schema["properties"])
    if unknown: raise ValueError(f"Invalid arguments for {name}: unknown argument(s) {sorted(unknown)}; allowed: {sorted(schema['properties'])}")
    try: return _check(args, schema, "args")
    except ValueError as e: raise ValueError(f"Invalid arguments for {name}: {e}")

def run_tool(name, args, ctx):
    """RBAC check -> argument validation -> repeated-call guard -> execute -> audit. Errors go back to the model as text; they never crash the loop."""
    try:
        if name not in FUNCS: raise ValueError("unknown tool")
        if ctx["role"] not in PERMS[name]: raise PermissionError(f"role '{ctx['role']}' is not allowed to use {name}")
        if ctx["role"] == "requester" and _case(ctx)["requester"] != ctx["user"]: raise PermissionError("requesters can only act on their own cases")
        args = validate_args(name, args)       # after RBAC, before anything executes
        key = (name, json.dumps(args, sort_keys=True)); seen = ctx.setdefault("seen", {}); seen[key] = seen.get(key, 0) + 1
        if seen[key] > MAX_SAME_CALL_PER_TURN: raise RuntimeError("identical call repeated too many times this turn; change approach or ask the user")
        out, ok = FUNCS[name](ctx, **args), True
    except Exception as e:
        out, ok = f"ERROR: {type(e).__name__}: {e}", False
    S.audit(ctx["case_id"], ctx["user"], "tool:" + name, {"args": args, "ok": ok, "out": out})
    return out if isinstance(out, str) else json.dumps(out, default=str)[:3000]
