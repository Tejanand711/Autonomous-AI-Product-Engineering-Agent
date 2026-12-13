# Architecture
```
user message -> run_turn(): role looked up from users table; user message saved
   loop (max 12 model calls / 120 s):
      prompt = SYSTEM rules + CASE STATE (facts, classification, evidence, asked questions...) from SQLite
      GeminiLLM: neutral history -> Gemini Contents; generate_content (automatic function calling DISABLED; retries+backoff)
      function_calls? -> save history with INTERRUPTED placeholders -> for each: run_tool() (RBAC -> validate args -> repeat-guard
                         -> execute -> audit) -> save real results -> send as function_responses on the next model call
      plain text?     -> repeat-question check -> save -> show user
   finally: save conversation (even after errors)
```
**Not a fixed workflow.** Python never decides "next, ask question 3". Gemini chooses which function to call (or to answer); Python enforces limits, permissions and safety.

## Gemini function calling (how it works here)
| Concept | Implementation |
|---|---|
| Tool declaration | each entry of `tools.SPECS` (name, description, JSON-schema parameters) becomes a `FunctionDeclaration(parameters_json_schema=...)`; no-argument tools omit the parameters block |
| Who runs the tools | **our loop**, not the SDK: `AutomaticFunctionCallingConfig(disable=True)`, so every call passes RBAC + validation + audit in Python first |
| Model asks for a tool | response parts with `function_call` -> `LLMReply.calls` (several per response are supported) |
| Tool result back to model | `Part(function_response=FunctionResponse(name, response={"result": ...}))`; tool errors go back as `{"error": ...}` so the model can adapt |
| Thought signatures | captured from the response (base64 in history) and re-sent unchanged, as Gemini requires for multi-step calling |
| Argument safety | `validate_args()` checks types/enums/required/unknown args after the permission check and before execution; Gemini's float numbers are coerced (2.0 -> 2) |
| Schema restrictions | Gemini rejects free-form objects with no declared properties, so `facts` is a list of `{key, value}` pairs and `tickets` items declare `title`/`body` |
| History format | provider-neutral (`user` / `assistant+calls` / `tool`), stored in SQLite. Cases saved in the older Anthropic-style format are converted on load. |

**Differences from the previous (Anthropic) version:** function calls have no server-issued ids (we number them and match results by position/name); system prompt goes in `system_instruction`; numbers arrive as floats; thought signatures must round-trip; error taxonomy is Google's (429/503/404/400-API-key...), mapped to friendly messages in `GeminiLLM.classify()`.

## Failure handling
- Retries: up to 4 attempts, exponential backoff (1s, 2s, 4s + jitter) for 429, 5xx, timeouts, network errors, empty/malformed responses. Not retried: invalid key (401/403/400-key), unknown model (404), invalid request (400). Messages name the environment variable to fix.
- A failed model call never loses data: the user message is saved before the first call, tool results after each round, and the case state is untouched.
- Interrupted tool calls: before running tools the history is saved with `INTERRUPTED` placeholder results; if the app dies mid-execution the next model call sees that and checks the state instead of blindly repeating. Retried API calls never re-run completed tools (retries wrap only the request).
- The API key is redacted from every log line, error message, audit entry and UI string.

## Memory
- `cases` row: facts (accumulate), classification + `class_state` (confirmed/tentative), evidence, missing info, classification history, asked questions, attempts, full message history.
- The state is re-read and put into the prompt on every step, so a new conversation turn (or a new session) continues where it left off.
- `knowledge` (resolved cases + rules, each with source, status, topic, feedback score), `feedback`, `prd`, `conflicts`, `tickets`, `prs`, `blockers`, `notifications`, `events`.

## Classification
bug | feature | enhancement | config | duplicate | unclear, with confidence, rationale, evidence, missing info. Code (not the model) marks it `confirmed` only if confidence >= 0.8 AND evidence exists AND it is not `unclear`; otherwise `tentative`. Reclassification appends to `class_history`; nothing is overwritten.

## Bug path
search_knowledge -> query_db (read-only) -> run_tests (reproduce) -> read_file -> `propose_patch`:
new branch `fix/case-N-tryK` from main -> edit one source .py -> run tests -> pass: commit + PR row + notify; fail: revert, delete branch, record failed hypothesis + `patch_rollback` event. After 2 attempts the tool answers BLOCKED and the model must `escalate` (ticket with evidence, failed fixes, reason). A **human** engineer merges (`review_pr`); the requester then confirms (`validate_delivery`); failure reopens the case (attempt budget reset) and success writes a knowledge entry with its source case.

## PRD path
Eleven fixed sections (problem, objective, users, solution, functional, non-functional, acceptance criteria, edge cases, dependencies, success metrics, open questions). `record_prd_decision` never overwrites an *agreed* value: it queues a conflict for a PM. `submit_prd_for_approval` refuses while sections are missing or conflicts are open. Tickets can only be created after PM approval.

## RBAC & safety (all in Python)
| Role | Extra powers |
|---|---|
| requester | own cases only; validate delivery |
| pm | approve PRD, resolve conflicts, create tickets, validate |
| engineer | review/merge PRs |
| admin | pm + engineer powers |
Safety: DB opened read-only; patches only to non-test `.py` files in the sandbox repo; paths checked with `commonpath`; `.db` and `.git` unreadable; dirty-tree check; attempt limit; no tool merges or touches production; identical tool call limited to 3 per turn.

## Observability & failure handling
Append-only `events`: messages, every tool call (args, ok, result), LLM latency + tokens, status changes, rollbacks, escalations, conflicts, blocked repeats. LLM calls retry with backoff; on failure the case is saved and the user is told. Tool errors return to the model as text. Step and time limits stop runaway loops.

## Follow-ups
`run_followups()` (manual button / CLI; can be put on cron) finds stale cases, pending PRD approvals, pending PR reviews, awaiting validation, stale escalations and open blockers, and writes deduplicated reminders to `notifications` (**mock** Slack/email).

## Evaluation
See EVAL_REPORT.md. `harness` tests drive the real code and the real Gemini adapter with a mocked google-genai client (one test runs the real SDK against a mocked HTTP transport); `live` tests call the real Gemini API. Verified by mutation testing: deliberately breaking safeguards (permissions, no-overwrite rule, argument validation, AFC-disable, key redaction, pre-execution save) made the matching tests fail.
