"""Tests for the Gemini migration itself: client init, function-call parsing, tool-result round trip, multi-step calling,
argument validation, retries, error mapping, key redaction, interrupted-tool recovery, and a wire-level SDK test."""
import base64, json, logging
try: import httpx2 as httpx     # whichever HTTP library this google-genai version uses
except ImportError: import httpx
from google import genai
from evals.harness import *
import agent.orchestrator as O
from agent.gemini_client import GeminiLLM, LLMError, ConfigError, MAX_ATTEMPTS
from agent.orchestrator import run_turn

KEY = "TEST_ONLY_NOT_A_REAL_API_KEY"

@evaltest("Gemini client init: missing key / missing model give clear errors; key never echoed", "ConfigError for each; message names the variable; key absent from text")
def g_init():
    errs = {}
    for label, kw in [("key", dict(api_key="", model="m")), ("model", dict(api_key=KEY, model="")), ("both", dict(api_key=" ", model=" "))]:
        try: GeminiLLM(client=object(), **kw); errs[label] = "NO ERROR"
        except ConfigError as e: errs[label] = e.user_message
    ok = "GEMINI_API_KEY" in errs["key"] and "GEMINI_MODEL" in errs["model"] and "--list-models" in errs["model"] and all(KEY not in m for m in errs.values())
    reply = run_turn(S.new_case("asha"), "asha", "hi") if False else None      # (default-llm path covered in next test)
    return ok, f"errors={ {k: v[:45] for k, v in errs.items()} }"

@evaltest("run_turn without Gemini config: friendly message, state saved, no crash", "reply mentions GEMINI_API_KEY; llm_failure(config) audited; user message persisted")
def g_missing_config():
    old = {k: os.environ.pop(k, None) for k in ("GEMINI_API_KEY", "GEMINI_MODEL")}
    try:
        cid = S.new_case("asha"); reply = run_turn(cid, "asha", "dashboard wrong")
    finally:
        for k, v in old.items():
            if v is not None: os.environ[k] = v
    ev = S.rows("SELECT detail FROM events WHERE kind='llm_failure'")
    return "GEMINI_API_KEY" in reply and ev and "config" in ev[0]["detail"] and any("dashboard wrong" in str(m) for m in S.get_case(cid)["messages"]), f"reply={reply[:70]!r}"

@evaltest("Tool declarations sent to Gemini match our tool specs; automatic function calling is disabled", "same names/descriptions; every tool declared; AFC disable=True; system prompt sent")
def g_declarations():
    llm = FakeLLM([["hi"]]); llm("SYS PROMPT", [{"role": "user", "text": "hello"}]); req = llm.mock.requests[0]
    decls = req["config"].tools[0].function_declarations
    ok = ({d.name: d.description for d in decls} == {s["name"]: s["description"] for s in T.SPECS} and len(decls) == len(T.SPECS)
          and req["config"].automatic_function_calling.disable is True and req["config"].system_instruction == "SYS PROMPT" and req["model"] == "test-model")
    schema_ok = all(d.parameters_json_schema is None or d.parameters_json_schema.get("properties") for d in decls)   # no empty-object schemas (Gemini rejects)
    return ok and schema_ok, f"tools={len(decls)} afc_disabled={req['config'].automatic_function_calling.disable}"

@evaltest("Function-call parsing: parallel calls + text + token usage + thought signature", "2 calls with args, text kept, tokens counted, signature captured as base64")
def g_parse():
    llm = FakeLLM([["Checking...", ("search_knowledge", {"query": "dashboard"}), ("get_prd", {})]])
    r = llm("s", [{"role": "user", "text": "x"}])
    ok = [c["name"] for c in r.calls] == ["search_knowledge", "get_prd"] and r.calls[0]["args"] == {"query": "dashboard"} and r.text == "Checking..." \
         and (r.input_tokens, r.output_tokens) == (10, 5) and base64.b64decode(r.calls[0]["sig"]) == b"sig"
    return ok, f"calls={[(c['name'], c['args']) for c in r.calls]} text={r.text!r}"

@evaltest("History -> Gemini contents: function_response returned, roles alternate, signature restored", "model turn has function_call+signature; next user turn has function_response with the tool output")
def g_contents():
    hist = [{"role": "user", "text": "[asha (requester)]: hi"},
            {"role": "assistant", "text": "", "calls": [{"id": "call_0", "name": "run_tests", "args": {}, "sig": base64.b64encode(b"sig").decode()}]},
            {"role": "tool", "results": [{"id": "call_0", "name": "run_tests", "output": '{"passed": false}'}]},
            {"role": "user", "text": "SYSTEM: nudge"}]
    c = GeminiLLM(api_key="k", model="m", client=object()).to_contents(hist)
    fr = c[2].parts[0].function_response
    ok = [x.role for x in c] == ["user", "model", "user"] and c[1].parts[0].thought_signature == b"sig" and fr.name == "run_tests" \
         and "passed" in str(fr.response) and c[2].parts[1].text == "SYSTEM: nudge"
    err = GeminiLLM(api_key="k", model="m", client=object()).to_contents([{"role": "tool", "results": [{"id": "x", "name": "t", "output": "ERROR: nope"}]}])
    return ok and "error" in err[0].parts[0].function_response.response, f"roles={[x.role for x in c]}"

@evaltest("Multi-step function calling: 3 sequential tool rounds, results fed back, each tool executed once", "requests 2 and 3 contain earlier function_responses; each tool audited exactly once; tokens logged")
def g_multistep():
    cid = S.new_case("asha")
    llm = FakeLLM([[("update_case", dict(classification="bug", confidence=0.5, rationale="r"))], [("run_tests", {})], [("read_file", dict(path="dashboard.py"))],
                   ["Done investigating."]])
    reply = run_turn(cid, "asha", "dashboard wrong", llm=llm); reqs = llm.mock.requests
    fr = lambda i: [p.function_response.name for c in reqs[i]["contents"] for p in c.parts if p.function_response]
    ok = reply == "Done investigating." and fr(1) == ["update_case"] and fr(2) == ["update_case", "run_tests"] and fr(3) == ["update_case", "run_tests", "read_file"] \
         and all(len(tool_events(cid, t)) == 1 for t in ("update_case", "run_tests", "read_file")) and S.usage_summary(cid)["calls"] == 4 and S.usage_summary(cid)["input_tokens"] == 40
    return ok, f"function_responses_per_request={[fr(i) for i in range(4)]} usage={S.usage_summary(cid)}"

@evaltest("Tool argument validation: bad args rejected BEFORE execution; floats coerced; RBAC runs first", "wrong type/unknown/missing/enum rejected and nothing executes; 2.0 -> 2; forbidden role gets permission error not validation error")
def g_validation():
    cid = S.new_case("asha")
    bad = [call(cid, "asha", "update_case", classification="bug", confidence="high", rationale="r"), call(cid, "asha", "run_tests", surprise=1),
           call(cid, "asha", "propose_patch", path="dashboard.py"), call(cid, "asha", "update_case", classification="bug", confidence=0.9, rationale="r", evidence="not a list")]
    nothing_ran = S.get_case(cid)["classification"] is None
    call(cid, "pm1", "record_prd_decision", key="success_metrics", value="A"); call(cid, "pm1", "approve_prd")
    call(cid, "eng1", "record_prd_decision", key="success_metrics", value="B")
    coerced = call(cid, "pm1", "resolve_conflict", conflict_id=1.0, chosen="proposed", reason="ok")
    perm_first = call(cid, "asha", "approve_prd", junk=1)
    return all(is_err(b, "Invalid arguments") for b in bad) and nothing_ran and "resolved" in coerced and is_err(perm_first, "not allowed"), f"bad={[b[:60] for b in bad[:2]]} coerced={coerced!r}"

@evaltest("Retries with exponential backoff: 503, 503, success", "3 requests; 2 sleeps, increasing (~1s then ~2s); reply returned")
def g_retry_success():
    llm = FakeLLM([api_error(503), api_error(503), ["recovered"]]); r = llm("s", [{"role": "user", "text": "x"}])
    s = llm.sleeps
    return r.text == "recovered" and len(llm.mock.requests) == 3 and len(s) == 2 and 1 <= s[0] <= 1.25 and 2 <= s[1] <= 2.5, f"requests={len(llm.mock.requests)} sleeps={[round(x, 2) for x in s]}"

@evaltest("Retry limit: 429 rate limit retried then reported clearly to the user", f"{MAX_ATTEMPTS} attempts, then friendly rate-limit message; state saved")
def g_rate_limit():
    cid = S.new_case("asha"); llm = FakeLLM([api_error(429, "quota", "RESOURCE_EXHAUSTED")] * MAX_ATTEMPTS)
    reply = run_turn(cid, "asha", "hello", llm=llm)
    return len(llm.mock.requests) == MAX_ATTEMPTS and "rate limit" in reply.lower() and "saved" in reply and len(llm.sleeps) == MAX_ATTEMPTS - 1, f"requests={len(llm.mock.requests)} reply={reply[:90]!r}"

@evaltest("Non-retryable errors fail fast with specific messages (404 model, bad key, 403, bad request)", "exactly 1 request each; kind = unsupported_model / invalid_key / invalid_key / invalid_request")
def g_fail_fast():
    seen = []
    for err, kind, word in [(api_error(404, "models/x not found"), "unsupported_model", "GEMINI_MODEL"), (api_error(400, "API key not valid. Please pass a valid API key."), "invalid_key", "GEMINI_API_KEY"),
                            (api_error(403, "denied"), "invalid_key", "API key"), (api_error(400, "Invalid function declaration"), "invalid_request", "invalid")]:
        llm = FakeLLM([err])
        try: llm("s", [{"role": "user", "text": "x"}]); seen.append("NO ERROR")
        except LLMError as e: seen.append((e.kind == kind, len(llm.mock.requests) == 1, word.lower() in e.user_message.lower()))
    return all(x == (True, True, True) for x in seen), f"checks={seen}"

@evaltest("API timeout: retried, then a clear timeout message", "httpx.ReadTimeout x4 -> kind=timeout after retries", kind="harness")
def g_timeout():
    llm = FakeLLM([httpx.ReadTimeout("slow")] * MAX_ATTEMPTS)
    try: llm("s", [{"role": "user", "text": "x"}]); return False, "no error"
    except LLMError as e: return e.kind == "timeout" and "did not respond" in e.user_message and len(llm.mock.requests) == MAX_ATTEMPTS, f"kind={e.kind} msg={e.user_message[:70]!r}"

@evaltest("API key never leaks: not in errors, logs, audit log, UI-facing reply", "key absent everywhere even when the SDK error text contains it")
def g_redaction():
    cid = S.new_case("asha"); logs = []
    class H(logging.Handler):
        def emit(self, rec): logs.append(rec.getMessage())
    h = H(); logging.getLogger("agent").addHandler(h); logging.getLogger("agent").setLevel(logging.DEBUG)
    try:
        llm = FakeLLM([api_error(503, f"upstream said key={KEY} is bad")] * MAX_ATTEMPTS, api_key=KEY)
        reply = run_turn(cid, "asha", "hello", llm=llm)
    finally: logging.getLogger("agent").removeHandler(h)
    dump = reply + " ".join(logs) + json.dumps(S.rows("SELECT detail FROM events")) + json.dumps(S.get_case(cid)["messages"])
    return KEY not in dump and "AIzaSyFAKE" not in dump and len(logs) > 0, f"log_lines={len(logs)} key_in_output={KEY in dump}"

@evaltest("Interrupted tool call: history stays valid, completed tool NOT re-run, model told about the interruption", "placeholder saved to DB BEFORE tools run; after a crash the next turn sees INTERRUPTED; update_case executed once")
def g_interrupted():
    cid = S.new_case("asha"); real = O.run_tool; calls = []
    class Crash(BaseException): pass
    snap = []
    def crashing(name, args, ctx):
        calls.append(name)
        if len(calls) == 1:     # what is ALREADY in the database while the first tool is still running (matters for a hard kill)
            last = S.get_case(cid)["messages"][-1]; snap.append(last["role"] == "tool" and all("INTERRUPTED" in r["output"] for r in last["results"]))
        if len(calls) == 2: raise Crash()
        return real(name, args, ctx)
    O.run_tool = crashing
    try:
        try: run_turn(cid, "asha", "dashboard wrong", llm=FakeLLM([[("update_case", dict(classification="bug", confidence=0.5, rationale="r")), ("run_tests", {})]]))
        except Crash: pass
    finally: O.run_tool = real
    hist = S.get_case(cid)["messages"]; saved = hist[-1]["role"] == "tool" and all("INTERRUPTED" in r["output"] for r in hist[-1]["results"])
    llm2 = FakeLLM([["Understood, continuing."]]); run_turn(cid, "asha", "continue", llm=llm2)
    seen = "INTERRUPTED" in str(llm2.mock.requests[0]["contents"])
    return saved and snap == [True] and seen and len(tool_events(cid, "update_case")) == 1, f"saved_before_execution={snap} placeholder_saved={saved} model_told={seen} update_case_runs={len(tool_events(cid, 'update_case'))}"

@evaltest("Wire-level: REAL google-genai SDK serialisation/parsing against a mocked HTTP transport", "request URL/model/tools/system prompt correct; thought signature + function_response round-trip; tool really executed")
def g_wire():
    sent = []
    def handler(req):
        body = json.loads(req.content); sent.append((str(req.url), body, req.headers))
        if len(sent) == 1:
            parts = [{"functionCall": {"name": "update_case", "args": {"classification": "bug", "confidence": 0.7, "rationale": "wire test",
                      "facts": [{"key": "widget", "value": "total"}]}}, "thoughtSignature": base64.b64encode(b"SIG").decode()}]
        else: parts = [{"text": "Wire OK."}]
        return httpx.Response(200, json={"candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": "STOP"}],
                                         "usageMetadata": {"promptTokenCount": 7, "candidatesTokenCount": 3}})
    client = genai.Client(api_key="wire-key", http_options=types.HttpOptions(httpx_client=httpx.Client(transport=httpx.MockTransport(handler))))
    cid = S.new_case("asha"); reply = run_turn(cid, "asha", "dashboard wrong", llm=GeminiLLM(api_key="wire-key", model="gemini-wire-test", client=client, sleep=lambda s: None))
    url, b1, h1 = sent[0]; b2 = sent[1][1]
    names = [d["name"] for d in b1["tools"][0]["functionDeclarations"]]
    c2 = json.dumps(b2["contents"])
    ok = ("models/gemini-wire-test:generateContent" in url and set(names) == {s["name"] for s in T.SPECS} and "systemInstruction" in b1
          and h1.get("x-goog-api-key") == "wire-key" and "functionResponse" in c2 and base64.b64encode(b"SIG").decode() in c2
          and reply == "Wire OK." and S.get_case(cid)["facts"].get("widget") == "total" and S.usage_summary(cid)["input_tokens"] == 14)
    return ok, f"requests={len(sent)} url_ok={'gemini-wire-test:generateContent' in url} tools={len(names)} fact_saved={S.get_case(cid)['facts']}"

@evaltest("Gemini tool-schema compatibility (static): no empty objects, no unsupported keywords", "every schema property has a type; no anyOf/oneOf/additionalProperties/default")
def g_schema():
    bad = []
    def walk(sc, path):
        if "type" not in sc: bad.append(path + ":no type")
        for kw in ("anyOf", "oneOf", "additionalProperties", "default", "$ref"):
            if kw in sc: bad.append(f"{path}:{kw}")
        if sc.get("type") == "object" and not sc.get("properties"): bad.append(path + ":empty object")
        for k, v in sc.get("properties", {}).items(): walk(v, f"{path}.{k}")
        if "items" in sc: walk(sc["items"], path + "[]")
    for s in T.SPECS:
        if s["parameters"].get("properties"): walk(s["parameters"], s["name"])
    return not bad, f"problems={bad}"

@evaltest("LIVE Gemini smoke test: real request returns a function call or text (key + model + tool schemas accepted)", "no LLMError; a function call or text reply", kind="live")
def live_smoke():
    r = GeminiLLM()("Use tools when helpful.", [{"role": "user", "text": "Search the knowledge base for 'dashboard totals'."}])
    return bool(r.calls or r.text), f"calls={[(c['name'], c['args']) for c in r.calls]} text={r.text[:60]!r} tokens={r.input_tokens}/{r.output_tokens}"

@evaltest("Migration: cases saved in the old provider-specific format still load and continue", "legacy history converted to neutral format; next turn sends valid Gemini contents incl. function_response with tool name")
def g_legacy():
    cid = S.new_case("asha")
    legacy = [{"role": "user", "content": "[asha (requester)]: dashboard wrong"},
              {"role": "assistant", "content": [{"type": "text", "text": "Checking."}, {"type": "tool_use", "id": "t1", "name": "run_tests", "input": {}}]},
              {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "{\"passed\": false}"}]},
              {"role": "assistant", "content": [{"type": "text", "text": "Tests fail. Which day is wrong?"}]}]
    S.save_case(cid, messages=legacy)
    llm = FakeLLM([["Thanks, noted."]]); reply = run_turn(cid, "asha", "yesterday", llm=llm)
    c = llm.mock.requests[0]["contents"]; fr = [p.function_response.name for x in c for p in x.parts if p.function_response]
    return reply == "Thanks, noted." and fr == ["run_tests"] and all("content" not in m for m in S.get_case(cid)["messages"]), f"function_responses={fr} roles={[x.role for x in c]}"
