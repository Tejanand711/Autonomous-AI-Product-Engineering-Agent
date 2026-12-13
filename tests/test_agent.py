from evals.run_evals import run_all

def test_eval_suite():
    """Runs every harness eval (live-model evals are SKIPPED without an API key). Any FAIL fails pytest."""
    failed = [r for r in run_all(write_report=False) if r["result"] == "FAIL"]
    assert not failed, "\n".join(f"{r['name']}: {r['actual']}" for r in failed)
