# Autonomous AI Product & Engineering Agent (Gemini edition)
A chat agent that turns vague business requests into either a **tested, human-reviewed bug fix** or an **implementation-ready PRD**, then follows the case through to validation.
Stack: Python, Streamlit, **Google Gemini API (`google-genai`, function calling)**, SQLite, local Git, pytest.

## Setup on Windows (PowerShell)
```powershell
cd path\to\project
python -m venv .venv
.\.venv\Scripts\Activate.ps1          # if blocked: Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
pip install -r requirements.txt

# 1) Create a free key in Google AI Studio (https://aistudio.google.com/apikey), then:
$env:GEMINI_API_KEY = "paste-your-key-here"

# 2) Ask Google which models YOUR key can call, and pick one (a "flash" model is usually the best fit for the free tier;
#    availability and free-tier limits change, so don't assume - check this list):
python -m agent.gemini_client --list-models
$env:GEMINI_MODEL = "model-name-from-the-list"

# 3) One real request to confirm key + model + tool schemas are accepted (uses a little of your quota):
python -m agent.gemini_client --check

# 4) Create the demo app's database + git repo (re-run any time to reset the demo), then start the UI:
python -m sandbox.seed
streamlit run app.py
```
Notes: `$env:` variables last only for that PowerShell window, so start Streamlit from the same window (to keep them, use `setx GEMINI_API_KEY "..."` and open a new window). Never commit your key; the app never prints it.
macOS/Linux: use `export GEMINI_API_KEY=...` and `source .venv/bin/activate`.

## Run the checks (no API key needed)
```powershell
python -m evals.run_evals     # writes EVAL_REPORT.md   (Gemini is MOCKED; live tests show as SKIPPED)
python -m pytest
```
With `GEMINI_API_KEY` **and** `GEMINI_MODEL` set, `run_evals` also runs the 4 **live** tests against the real API. Skipped tests are never counted as passed. Free-tier quotas are small, so a 429 "rate limit" message is possible: wait a minute and re-run.

## Demo: the 5 mandatory scenarios
Sign in via the sidebar (demo users: `asha`/`ops2` requesters, `pm1`, `eng1`, `admin1`). Reset first: `python -m sandbox.seed`.

| # | Do this | What you should see |
|---|---|---|
| 1 | As `asha` -> New case -> "The collection dashboard is showing incorrect numbers." | Agent asks/inspects, queries DB, runs tests (fail), reads `dashboard.py`, patches on a branch, tests pass, PR created. `main` untouched. Then `eng1` -> Work tab -> Approve & merge -> `asha` clicks Solved / Not solved. |
| 2 | New case: "We need AI to improve agent productivity." | Agent asks PM questions instead of assuming. PRD tab fills section by section; missing sections shown. |
| 3 | New case: "The system is not allowing agents to call customers after 7 PM. Please fix this." | Agent finds the compliance rule, reclassifies bug -> config, does NOT patch, escalates. |
| 4 | In a PRD case: `pm1` states a success metric, Approve PRD. Then `eng1` states a different one. | Conflict appears in PRD tab; agreed value stays; only `pm1`/`admin1` can resolve. |
| 5 | `python -m evals.run_evals` (test "S5") | Two bad patches fail tests and are reverted, a third is BLOCKED, escalation ticket lists both failed fixes. |

Scenarios 1-5 are also covered by scripted evals that run through the real Gemini adapter; see EVAL_REPORT.md. Follow-ups: sign in as `pm1`/`eng1`/`admin1` -> "Run follow-ups".

## Project layout
```
app.py                  Streamlit UI
agent/gemini_client.py  Gemini adapter: tool declarations, function-call parsing, retries, error messages, key redaction
agent/orchestrator.py   the tool loop: limits, repeat-question guard, crash-safe persistence
agent/tools.py          tools + permissions + argument validation + run_tool() (the single choke point)
agent/state.py          SQLite schema, migrations, audit log, notifications, usage totals
agent/followups.py      stale-case / approval / blocker reminders
sandbox/                demo collections app: planted bug, compliance rule, pytest suite, baseline/ (pristine copies)
evals/                  harness.py (mock Gemini client), run_evals.py (scenarios), gemini_tests.py (migration tests)
tests/test_agent.py     pytest wrapper around the evals
```
