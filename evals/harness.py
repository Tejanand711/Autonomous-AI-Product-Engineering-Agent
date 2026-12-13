"""Shared test infrastructure. FakeLLM is the REAL GeminiLLM adapter talking to a MOCK google-genai client,
so tests exercise our real request-building / response-parsing / retry code and only the network is faked."""
import os, sys, subprocess
ROOT = os.path.realpath(os.path.join(os.path.dirname(__file__), ".."))
os.chdir(ROOT)
import logging
logging.getLogger("agent").addHandler(logging.NullHandler())   # keep retry warnings out of test output
from google.genai import types, errors
from agent import state as S
from agent import tools as T
from agent.tools import run_tool
from agent.gemini_client import GeminiLLM

class MockGeminiClient:
    """Stands in for google.genai.Client. `script` steps: an Exception (raised), or a list of "text" / ("tool_name", {args}).
    Every request is recorded in .requests so tests can inspect exactly what we sent to Gemini."""
    def __init__(self, script):
        self.script, self.requests, self.models = list(script), [], self
    def generate_content(self, *, model, contents, config):
        self.requests.append(dict(model=model, contents=contents, config=config))
        step = self.script.pop(0)
        if isinstance(step, BaseException): raise step
        parts = [types.Part(text=x) if isinstance(x, str) else
                 types.Part(function_call=types.FunctionCall(name=x[0], args=x[1]), thought_signature=b"sig") for x in step]
        return types.GenerateContentResponse(
            candidates=[types.Candidate(content=types.Content(role="model", parts=parts), finish_reason=types.FinishReason.STOP)],
            usage_metadata=types.GenerateContentResponseUsageMetadata(prompt_token_count=10, candidates_token_count=5))

class FakeLLM(GeminiLLM):
    def __init__(self, script, api_key="test-key", sleeps=None):
        self.mock = MockGeminiClient(script); self.sleeps = [] if sleeps is None else sleeps
        super().__init__(api_key=api_key, model="test-model", client=self.mock, sleep=self.sleeps.append)
    @property
    def systems(self): return [r["config"].system_instruction for r in self.mock.requests]

def api_error(code, message="boom", status="X"):
    return errors.APIError(code, {"error": {"code": code, "message": message, "status": status}})

def fresh_env():
    """Brand-new agent DB and a freshly seeded sandbox repo, so tests cannot affect each other."""
    S.DB = os.path.join(ROOT, "eval.db")
    if os.path.exists(S.DB): os.remove(S.DB)
    subprocess.run([sys.executable, "-m", "sandbox.seed"], check=True, capture_output=True, cwd=ROOT)
    S.init()

def call(case, user, tool, **args):
    return run_tool(tool, args, {"case_id": case, "user": user, "role": S.get_role(user)})
def kv(**d): return [{"key": k, "value": v} for k, v in d.items()]     # facts are sent to the model as key/value pairs
def is_err(out, text=""): return out.startswith("ERROR") and text in out
def sandbox_file(name): return open(os.path.join(T.SANDBOX, name)).read()
def sandbox_clean(): return T.git("status", "--porcelain").stdout.strip() == ""
def tool_events(case, name): return S.rows("SELECT detail FROM events WHERE case_id=? AND kind=?", (case, "tool:" + name))

FIX = dict(path="dashboard.py", old='FROM payments")', new="FROM payments WHERE status='success'\")", explanation="exclude reversed/failed payments")
WRONG1 = dict(path="dashboard.py", old="COALESCE(SUM(amount),0)", new="COALESCE(SUM(amount),1)", explanation="guess: default should be 1")
WRONG2 = dict(path="dashboard.py", old="return c.execute(", new="return c.execut(", explanation="guess: typo in call")
PRD_FULL = {"problem_statement": "Agents waste time on manual notes", "business_objective": "Cut handling time", "target_users": "Collection agents",
            "proposed_solution": "Auto call summary", "functional_requirements": "Summarise call", "non_functional_requirements": "<2s latency",
            "acceptance_criteria": "Summary matches call in 90% of audits", "edge_cases": "Noisy audio", "dependencies": "Dialer API", "success_metrics": "AHT -15%"}

TESTS = []
def evaltest(name, expected, kind="harness"):
    def deco(fn): TESTS.append((name, expected, kind, fn)); return fn
    return deco
