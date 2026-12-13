"""Persistent state: cases, PRD, conflicts, tickets, PRs, knowledge, notifications, audit log.
Everything the agent 'remembers' lives in this one SQLite file."""
import sqlite3, json, os, time
DB = os.environ.get("AGENT_DB", "agent.db")

# DEMO-ONLY users. Roles come from this table, never from chat text. (See LIMITATIONS.md)
USERS = [("asha", "requester"), ("ops2", "requester"), ("pm1", "pm"), ("eng1", "engineer"), ("admin1", "admin")]

def conn():
    c = sqlite3.connect(DB); c.row_factory = sqlite3.Row; return c

def _add_column(c, table, column, decl):
    """Tiny migration helper so an older agent.db keeps working."""
    cols = [r["name"] for r in c.execute(f"PRAGMA table_info({table})")]
    if column not in cols: c.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")

def init():
    c = conn()
    c.executescript("""
    CREATE TABLE IF NOT EXISTS users(name TEXT PRIMARY KEY, role TEXT);
    CREATE TABLE IF NOT EXISTS cases(id INTEGER PRIMARY KEY, requester TEXT, status TEXT DEFAULT 'open',
      classification TEXT, confidence REAL, rationale TEXT, facts TEXT DEFAULT '{}', open_questions TEXT DEFAULT '[]',
      class_history TEXT DEFAULT '[]', messages TEXT DEFAULT '[]', attempts INT DEFAULT 0, created REAL);
    CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, ts REAL, case_id INT, actor TEXT, kind TEXT, detail TEXT);
    CREATE TABLE IF NOT EXISTS tickets(id INTEGER PRIMARY KEY, case_id INT, title TEXT, body TEXT, status TEXT DEFAULT 'open');
    CREATE TABLE IF NOT EXISTS prs(id INTEGER PRIMARY KEY, case_id INT, branch TEXT, summary TEXT, status TEXT DEFAULT 'awaiting_review');
    CREATE TABLE IF NOT EXISTS prd(case_id INT, key TEXT, value TEXT, status TEXT, author TEXT, PRIMARY KEY(case_id,key));
    CREATE TABLE IF NOT EXISTS conflicts(id INTEGER PRIMARY KEY, case_id INT, key TEXT, existing TEXT, proposed TEXT,
      proposer TEXT, status TEXT DEFAULT 'open', resolution TEXT);
    CREATE TABLE IF NOT EXISTS knowledge(id INTEGER PRIMARY KEY, title TEXT, text TEXT, resolution TEXT, superseded INT DEFAULT 0);
    CREATE TABLE IF NOT EXISTS feedback(id INTEGER PRIMARY KEY, case_id INT, note TEXT);
    CREATE TABLE IF NOT EXISTS notifications(id INTEGER PRIMARY KEY, ts REAL, case_id INT, to_user TEXT, kind TEXT, message TEXT);  -- MOCK Slack/email
    CREATE TABLE IF NOT EXISTS blockers(id INTEGER PRIMARY KEY, case_id INT, description TEXT, owner TEXT, status TEXT DEFAULT 'open');
    """)
    for table, col, decl in [("cases", "title", "TEXT"), ("cases", "evidence", "TEXT DEFAULT '[]'"),
                             ("cases", "missing_info", "TEXT DEFAULT '[]'"), ("cases", "class_state", "TEXT DEFAULT 'none'"),
                             ("cases", "last_activity", "REAL"), ("cases", "asked", "TEXT DEFAULT '[]'"),
                             ("knowledge", "source_case", "INT"), ("knowledge", "status", "TEXT DEFAULT 'confirmed'"),
                             ("knowledge", "topic", "TEXT"), ("knowledge", "feedback_score", "INT DEFAULT 0"),
                             ("knowledge", "source", "TEXT DEFAULT 'seed'")]:
        _add_column(c, table, col, decl)
    for name, role in USERS: c.execute("INSERT OR IGNORE INTO users VALUES(?,?)", (name, role))
    if not c.execute("SELECT 1 FROM knowledge").fetchone():
        c.execute("INSERT INTO knowledge(title,text,resolution,topic,source) VALUES(?,?,?,?,?)",
          ("Dashboard total too high", "collection dashboard numbers incorrect do not match bank report totals",
           "Past cause: reversed/failed payments were included in SUM. Filter status='success'.", "dashboard_totals", "seed: ops wiki"))
        c.execute("INSERT INTO knowledge(title,text,resolution,topic,source) VALUES(?,?,?,?,?)",
          ("Calling hours rule", "agents cannot call customers after 7 PM dialer blocked",
           "Intentional compliance rule in sandbox/config.json calling_hours (locked_by compliance). Not a bug; owner is Compliance.", "calling_hours", "seed: compliance policy"))
    c.commit(); c.close()

def get_role(user):
    r = rows("SELECT role FROM users WHERE name=?", (user,))
    if not r: raise PermissionError(f"unknown user '{user}'")
    return r[0]["role"]

def audit(case_id, actor, kind, detail):
    """Append-only: nothing in this codebase updates or deletes events."""
    c = conn(); c.execute("INSERT INTO events(ts,case_id,actor,kind,detail) VALUES(?,?,?,?,?)",
                          (time.time(), case_id, actor, kind, json.dumps(detail, default=str)[:4000]))
    if kind in ("user_message", "status_change"): c.execute("UPDATE cases SET last_activity=? WHERE id=?", (time.time(), case_id))
    c.commit(); c.close()

def new_case(requester):
    c = conn(); cur = c.execute("INSERT INTO cases(requester,created,last_activity) VALUES(?,?,?)", (requester, time.time(), time.time()))
    c.commit(); i = cur.lastrowid; c.close(); audit(i, requester, "case_created", {}); return i

JSON_FIELDS = ("facts", "open_questions", "class_history", "messages", "evidence", "missing_info", "asked")

def get_case(i):
    c = conn(); r = c.execute("SELECT * FROM cases WHERE id=?", (i,)).fetchone(); c.close()
    if r is None: raise ValueError(f"case {i} not found")
    d = dict(r)
    for k in JSON_FIELDS: d[k] = json.loads(d[k] or "[]")
    return d

def save_case(i, **f):
    c = conn()
    for k, v in f.items():
        c.execute(f"UPDATE cases SET {k}=? WHERE id=?", (json.dumps(v) if isinstance(v, (dict, list)) else v, i))
    c.commit(); c.close()

def set_status(case_id, status, actor="system", reason=""):
    old = get_case(case_id)["status"]; save_case(case_id, status=status)
    audit(case_id, actor, "status_change", {"from": old, "to": status, "reason": reason})

def notify(case_id, to_user, kind, message, dedupe_hours=0):
    """MOCK notification (stands in for Slack/email). to_user may be a name or 'role:pm'."""
    if dedupe_hours and rows("SELECT 1 FROM notifications WHERE case_id=? AND to_user=? AND kind=? AND ts>?",
                             (case_id, to_user, kind, time.time() - dedupe_hours * 3600)): return False
    execute("INSERT INTO notifications(ts,case_id,to_user,kind,message) VALUES(?,?,?,?,?)", (time.time(), case_id, to_user, kind, message))
    return True

def rows(sql, args=()):
    c = conn(); r = [dict(x) for x in c.execute(sql, args).fetchall()]; c.close(); return r

def execute(sql, args=()):
    c = conn(); cur = c.execute(sql, args); c.commit(); i = cur.lastrowid; c.close(); return i

def usage_summary(case_id):
    """Total LLM calls / tokens / latency for a case (cost + latency awareness)."""
    tot = {"calls": 0, "input_tokens": 0, "output_tokens": 0, "total_ms": 0}
    for e in rows("SELECT detail FROM events WHERE case_id=? AND kind='llm_call'", (case_id,)):
        d = json.loads(e["detail"]); tot["calls"] += 1; tot["input_tokens"] += d.get("in", 0)
        tot["output_tokens"] += d.get("out", 0); tot["total_ms"] += d.get("ms", 0)
    return tot
