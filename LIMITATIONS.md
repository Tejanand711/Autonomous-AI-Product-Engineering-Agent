# Known limitations (read before the evaluation)
**Not verified in this build environment**
- **No live Gemini call was made here** (no API key). Everything that touches Google's servers - that your key and model work, that Gemini accepts our 17 tool declarations, and the quality of its decisions - is untested until you run `python -m agent.gemini_client --check` and `python -m evals.run_evals` with your key. The 4 live evals are SKIPPED in EVAL_REPORT.md; skipped is not passed.
- What IS verified offline: request building/response parsing with the real `google-genai` SDK (wire-level test over a mocked HTTP transport), function-call parsing, the multi-step tool loop, validation, retries, error mapping, memory, RBAC, rollback.
- Gemini-specific risks to watch on first live run: free-tier rate limits (a message can use up to 12 model calls, so 429s are possible); a model that does not support function calling (you will get an `unsupported_model` message); models that call tools less reliably than larger ones (the loop and guards handle bad calls, but decision quality will vary).

**Design limits**
- Login is a **demo selector**; no passwords or sessions. Roles are enforced correctly once the user is known, but anyone can pick any user in the sidebar.
- A requester can trigger autonomous patching in the sandbox (by design: resolve before engineers); production should require approval.
- Jira, Slack and GitHub are mocks (tables + local git). Notifications are rows, nobody is actually messaged.
- Follow-ups run only when triggered (button/CLI/cron); there is no always-on scheduler.
- Knowledge search is keyword overlap (no embeddings); duplicate detection is the same method plus the model's judgement.
- Feedback adjusts ranking/status of knowledge entries; it does not retrain or change prompts.
- Single SQLite file, single process; no concurrent-writer safety. The sandbox is one tiny app with one planted bug and one compliance rule.
- `query_db` is read-only but can read all sandbox tables; no per-role data masking.
- Retries cap at 4 attempts per request; no currency budget cap, only step/time/attempt limits and token logging (Audit tab "Usage").
- Old cases (Anthropic-format history) are converted on load; tool-result names for very old histories fall back to "unknown" if the matching call is missing.
