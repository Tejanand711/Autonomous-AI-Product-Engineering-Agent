"""Google Gemini adapter (official `google-genai` SDK). This is the ONLY file that knows about Gemini.

The orchestrator talks to any callable  llm(system_prompt, history) -> LLMReply.  Here is the Gemini version:
  * converts our neutral history + tool specs into Gemini `Content` / `FunctionDeclaration` objects
  * calls generate_content with AUTOMATIC function calling DISABLED (our loop must run every tool itself,
    so that RBAC / validation / audit happen in Python before anything executes)
  * parses function calls out of the response, with retries + exponential backoff, and friendly errors.
Config comes from environment variables GEMINI_API_KEY and GEMINI_MODEL (never hardcoded, never logged)."""
import base64, logging, os, random, re, sys, time
from dataclasses import dataclass, field

log = logging.getLogger("agent.gemini")
MAX_ATTEMPTS = 4          # total tries per request (1 + 3 retries)
BASE_DELAY = 1.0          # seconds; doubles each retry: 1, 2, 4 ... (+ up to 25% jitter)
MAX_DELAY = 30.0
TIMEOUT_SECONDS = 60
TEMPERATURE = 0.2         # low = more consistent tool use

class LLMError(Exception):
    """A model/API problem with a message that is safe to show the user (never contains the API key)."""
    def __init__(self, kind, user_message, retryable=False):
        super().__init__(user_message); self.kind, self.user_message, self.retryable = kind, user_message, retryable

class ConfigError(LLMError):
    def __init__(self, message): super().__init__("config", message)

@dataclass
class LLMReply:
    text: str = ""
    calls: list = field(default_factory=list)   # [{"id", "name", "args", "sig"}]
    input_tokens: int = 0
    output_tokens: int = 0

def redact(text, api_key=""):
    """Remove the API key (and anything shaped like a Google key) from any text before it is logged or shown."""
    text = str(text)
    if api_key: text = text.replace(api_key, "***")
    return re.sub(r"AIza[0-9A-Za-z_\-]{20,}", "***", text)

class GeminiLLM:
    def __init__(self, api_key=None, model=None, client=None, sleep=time.sleep):
        self.api_key = (os.environ.get("GEMINI_API_KEY", "") if api_key is None else api_key).strip()
        self.model = (os.environ.get("GEMINI_MODEL", "") if model is None else model).strip()
        if not self.api_key:
            raise ConfigError("GEMINI_API_KEY is not set. Create a free key in Google AI Studio and set it (see README, PowerShell section).")
        if not self.model:
            raise ConfigError("GEMINI_MODEL is not set. Run `python -m agent.gemini_client --list-models` to see models your key can use, then set GEMINI_MODEL.")
        self.sleep = sleep
        if client is None:
            from google import genai
            from google.genai import types
            client = genai.Client(api_key=self.api_key, http_options=types.HttpOptions(timeout=TIMEOUT_SECONDS * 1000))
        self.client = client

    # ---------- request building ----------
    def declarations(self):
        """Our tool specs -> Gemini FunctionDeclarations (names, descriptions, JSON-schema parameters are preserved)."""
        from google.genai import types
        from .tools import SPECS
        decls = []
        for s in SPECS:
            schema = s["parameters"]
            if not schema.get("properties"):     # no-argument tool: Gemini wants NO parameters block rather than an empty object
                decls.append(types.FunctionDeclaration(name=s["name"], description=s["description"])); continue
            schema = {k: v for k, v in schema.items() if not (k == "required" and not v)}
            decls.append(types.FunctionDeclaration(name=s["name"], description=s["description"], parameters_json_schema=schema))
        return decls

    def to_contents(self, history):
        """Neutral history -> Gemini Contents. Adjacent same-role turns are merged (Gemini wants clean alternation)."""
        from google.genai import types
        contents = []
        def add(role, parts):
            if not parts: return
            if contents and contents[-1].role == role: contents[-1].parts.extend(parts)
            else: contents.append(types.Content(role=role, parts=parts))
        for h in history:
            if h["role"] == "user": add("user", [types.Part(text=h["text"])])
            elif h["role"] == "assistant":
                parts = [types.Part(text=h["text"])] if h.get("text") else []
                for c in h.get("calls", []):
                    sig = base64.b64decode(c["sig"]) if c.get("sig") else None
                    parts.append(types.Part(function_call=types.FunctionCall(name=c["name"], args=c["args"]), thought_signature=sig))
                add("model", parts)
            elif h["role"] == "tool":
                add("user", [types.Part(function_response=types.FunctionResponse(
                    name=r["name"], response=({"error": r["output"]} if str(r["output"]).startswith("ERROR") else {"result": r["output"]})))
                    for r in h["results"]])
        return contents

    # ---------- response parsing ----------
    def parse(self, response):
        cands = getattr(response, "candidates", None) or []
        if not cands or not cands[0].content or not cands[0].content.parts:
            fb = getattr(response, "prompt_feedback", None)
            if fb and getattr(fb, "block_reason", None):
                raise LLMError("blocked", f"Gemini blocked this request ({fb.block_reason}). Rephrase and try again.")
            reason = str(getattr(cands[0], "finish_reason", "")) if cands else "no candidates"
            raise LLMError("empty_response", f"Gemini returned an empty or malformed response ({reason}).", retryable=True)
        if "MALFORMED_FUNCTION_CALL" in str(cands[0].finish_reason):
            raise LLMError("bad_function_call", "Gemini produced a malformed function call.", retryable=True)
        reply = LLMReply(); u = getattr(response, "usage_metadata", None)
        reply.input_tokens = (getattr(u, "prompt_token_count", 0) or 0) if u else 0
        reply.output_tokens = (getattr(u, "candidates_token_count", 0) or 0) if u else 0
        texts = []
        for i, p in enumerate(cands[0].content.parts):
            if p.function_call:
                reply.calls.append({"id": f"call_{i}", "name": p.function_call.name, "args": dict(p.function_call.args or {}),
                                    "sig": base64.b64encode(p.thought_signature).decode() if p.thought_signature else None})
            elif p.text and not getattr(p, "thought", False): texts.append(p.text)
        reply.text = "\n".join(texts).strip()
        return reply

    # ---------- error mapping ----------
    def classify(self, e):
        """Exception -> (kind, user-friendly message, retryable)."""
        from google.genai import errors
        libs = []                                   # the SDK uses `httpx` or `httpx2` depending on its version: handle either
        for name in ("httpx", "httpx2"):
            try: libs.append(__import__(name))
            except ImportError: pass
        if isinstance(e, errors.APIError):
            code, msg = e.code, redact(getattr(e, "message", "") or e, self.api_key)
            if code == 429: return "rate_limit", "Gemini rate limit / free-tier quota exceeded. Wait a minute and retry, or choose another model.", True
            if code in (500, 502, 503, 504): return "service_error", f"Gemini service is temporarily unavailable ({code}).", True
            if code == 408: return "timeout", "Gemini request timed out.", True
            if code == 404: return "unsupported_model", f"Model '{self.model}' was not found or does not support function calling. Run `python -m agent.gemini_client --list-models` and set GEMINI_MODEL.", False
            if code in (401, 403) or (code == 400 and "api key" in msg.lower()):
                return "invalid_key", "Gemini rejected the API key (invalid, expired, or not allowed for this model). Check GEMINI_API_KEY.", False
            if code == 400: return "invalid_request", f"Gemini rejected the request (invalid arguments or function declarations): {msg[:300]}", False
            return "request_error", f"Gemini request failed ({code}): {msg[:300]}", False
        if isinstance(e, TimeoutError) or any(isinstance(e, l.TimeoutException) for l in libs):
            return "timeout", f"Gemini did not respond within {TIMEOUT_SECONDS}s.", True
        if any(isinstance(e, l.TransportError) for l in libs): return "network", "Could not reach Gemini (network problem).", True
        return "unexpected", f"Unexpected error talking to Gemini: {type(e).__name__}", False

    # ---------- the call ----------
    def __call__(self, system, history):
        from google.genai import types
        config = types.GenerateContentConfig(
            system_instruction=system, tools=[types.Tool(function_declarations=self.declarations())], temperature=TEMPERATURE,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True))   # WE run the tools, not the SDK
        contents = self.to_contents(history); last = None
        for attempt in range(MAX_ATTEMPTS):
            try:
                return self.parse(self.client.models.generate_content(model=self.model, contents=contents, config=config))
            except LLMError as e: last = e                                   # parse() problems
            except Exception as e:
                kind, msg, retry = self.classify(e); last = LLMError(kind, msg, retry)
                log.warning("Gemini call failed (%s): %s", kind, redact(e, self.api_key)[:200])
            if not last.retryable: raise last
            if attempt < MAX_ATTEMPTS - 1:
                delay = min(MAX_DELAY, BASE_DELAY * 2 ** attempt); delay += random.uniform(0, delay * 0.25)
                log.warning("retry %d/%d in %.1fs", attempt + 1, MAX_ATTEMPTS - 1, delay); self.sleep(delay)
        raise LLMError(last.kind, f"{last.user_message} (gave up after {MAX_ATTEMPTS} attempts)")

# ---------- helper CLI:  python -m agent.gemini_client --list-models | --check ----------

if __name__ == "__main__":
    key = os.environ.get("GEMINI_API_KEY", "")
    if not key:
        sys.exit("GEMINI_API_KEY is not set.")

    from google import genai

    client = genai.Client(api_key=key)

    try:
        if "--list-models" in sys.argv:
            for m in client.models.list():
                if "generateContent" in (m.supported_actions or []):
                    print(m.name.replace("models/", ""))

        elif "--check" in sys.argv:
            llm = GeminiLLM()
            r = llm(
                "Always answer by calling a tool.",
                [{"role": "user", "text": "Search the knowledge base for 'dashboard totals'."}]
            )
            print(
                "OK, function calls:",
                [(c["name"], c["args"]) for c in r.calls] or "none",
                "tokens:",
                r.input_tokens,
                r.output_tokens
            )
        else:
            print("usage: python -m agent.gemini_client --list-models | --check")

    except Exception as e:
        sys.exit(f"Could not use Gemini: {redact(e, key)[:300]}")

    finally:
        client.close()

