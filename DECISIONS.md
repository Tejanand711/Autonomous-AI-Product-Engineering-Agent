# Decision log
| # | Decision | Alternatives considered / rejected | Why |
|---|---|---|---|
| 1 | One LLM tool loop | LangGraph / state machine | Fewer layers, fully dynamic, easy to explain. Trade-off: less deterministic, so guardrails live in tools. |
| 2 | RBAC in `run_tool()` | Prompt-only rules | A prompt can be talked around; code cannot. Role derived from users table, never message text. |
| 3 | SQLite + local git; mocks for Jira/Slack/GitHub | Real integrations | Simple, testable offline; swap tool bodies later. Labelled as mocks. |
| 4 | Classification `confirmed` is computed by code | Trusting the model's own label | Uncertain guesses must not become facts. |
| 5 | Fixed PRD sections as the allowed keys | Free-form keys | Makes "implementation-ready" and "missing sections" checkable. |
| 6 | Conflicts are queued, PM resolves | Last-write-wins; model decides | Assignment forbids silent overwrite. |
| 7 | New branch per attempt; delete on failure | Reuse one branch | Reopened cases must not destroy an earlier PR. |
| 8 | Agent cannot merge; engineer `review_pr` merges and re-tests | Auto-merge on green tests | Human review is a hard requirement. |
| 9 | Repeated-question guard: facts in prompt + difflib check + one nudge | Embeddings similarity | Simple, explainable, measurable. |
| 10 | Keyword-overlap knowledge search with status/source/feedback | Vector DB | No dependency; measurable improvement from feedback and status. Revisit if recall is poor. |
| 11 | Follow-ups run manually/cron, not a daemon | Background scheduler thread | Reliable in Streamlit; no extra infrastructure. |
| 12 | Scripted-model "harness" evals plus separate live evals | Only live evals | Live evals need a key, cost money and vary. Harness evals prove machinery deterministically. They are labelled so they are not mistaken for model-quality evidence. |
| 13 | Sandbox `baseline/` is restored on every seed | Commit whatever is on disk | **Bug found while testing:** a merged fix leaked into later runs and removed the planted bug, making results depend on run order. |
| 14 | `propose_patch` rolls back even if the test runner crashes | Rollback only on failed tests | Never leave the working tree dirty. |
| 15 | Migrate Claude -> Gemini via ONE adapter module (`gemini_client.py`) behind `llm(system, history) -> LLMReply` | Sprinkle SDK calls through the orchestrator | Only one file knows the provider; tests can swap the model; future migrations are cheap. |
| 16 | Provider-neutral stored history + load-time conversion of old cases | Wipe old data / keep Anthropic block format | Old cases keep working; no vendor types in the database. |
| 17 | Disable SDK automatic function calling; run the loop ourselves | Let the SDK call Python functions | RBAC, validation, audit and attempt limits must run in our code before any tool executes. |
| 18 | `GEMINI_MODEL` has no default; helper `--list-models` | Hardcode a "free" model name | Free-tier model availability changes; a wrong hardcoded name would fail for the user. |
| 19 | Argument validation (`validate_args`) between RBAC and execution | Trust the model's arguments | Gemini sends floats for ints and can invent/omit args; failures return to the model as readable errors. |
| 20 | Free-form dict `facts` became a list of `{key,value}` pairs; tickets declare properties | Keep `{"type":"object"}` | Gemini function schemas require declared object properties. Static test guards this. |
| 21 | Save history with INTERRUPTED placeholders BEFORE running tools | Save once at the end | Protects against hard kills; avoids silently repeating side-effecting tools. Found by a mutation test that the first version of the test did not catch. |
| 22 | Mock the google-genai CLIENT (not our adapter) in tests; plus one test with the real SDK over a mocked HTTP transport | Mock our own LLM interface only | Exercises real request-building/parsing/retry code deterministically with no paid API access. Does not prove the live API accepts our schemas; hence the separate live tests. |

