"""A bad invoice never crashes a batch, and every run leaves an audit trail that replays."""

import os
import shutil

from conftest import INVOICES

from invoice_agents.domain import FlagCode, Outcome
from invoice_agents.orchestrator import collect


def test_corrupt_files_go_to_review_and_batch_completes(pipeline, tmp_path, ledger):
    folder = tmp_path / "batch"
    folder.mkdir()
    shutil.copy(INVOICES / "invoice_1011.pdf", folder / "a_good.pdf")
    (folder / "b_truncated.pdf").write_bytes((INVOICES / "invoice_1012.pdf").read_bytes()[:300])
    (folder / "c_empty.txt").write_text("")
    (folder / "d_broken.json").write_text('{"invoice_number": "INV-1", ')
    (folder / "e_binary.txt").write_bytes(b"\x00\x01\x02garbage")
    shutil.copy(INVOICES / "invoice_1006.csv", folder / "f_good.csv")
    results = pipeline.run_batch(collect(folder))
    by = {r.file: r for r in results}
    assert by["a_good.pdf"].outcome is Outcome.PAID
    assert by["f_good.csv"].outcome is Outcome.PAID
    for bad in ("b_truncated.pdf", "c_empty.txt", "d_broken.json", "e_binary.txt"):
        assert by[bad].outcome is Outcome.HELD, bad
        assert by[bad].flags[0].code is FlagCode.UNREADABLE_DOCUMENT, bad
    assert len(ledger.review_queue()) == 4


def test_internal_error_is_contained(pipeline, monkeypatch, ledger):
    import invoice_agents.orchestrator as orch

    def boom(*a, **k):
        raise RuntimeError("validator exploded")

    monkeypatch.setattr(orch, "validate", boom)
    r = pipeline.run(INVOICES / "invoice_1001.txt")
    assert r.outcome is Outcome.HELD and "validator exploded" in r.error
    stages = [e["stage"] for e in ledger.audit_trail(r.trace_id)]
    assert "error" in stages and stages[-1] == "decision"


def test_every_run_is_audited_and_replays(pipeline, ledger):
    from rich.console import Console

    from invoice_agents.render import replay

    results = pipeline.run_batch(collect(INVOICES))
    for r in results:
        trail = ledger.audit_trail(r.trace_id)
        assert {"ingest", "extract", "validate", "approve", "decision"} <= {e["stage"] for e in trail}, r.file
        assert all(e["ts"] and e["evidence_json"] for e in trail)
        with open(os.devnull, "w") as sink:
            assert replay(Console(file=sink), ledger.run(r.trace_id), trail), r.file


def test_every_rule_has_a_severity_and_a_short_label():
    """A rule missing from either table crashed ./run.sh's summary (POSSIBLE_DUPLICATE, found by the e2e suite)."""
    from invoice_agents.domain import SEVERITY, FlagCode
    from invoice_agents.render import SHORT

    assert set(SEVERITY) == set(SHORT) == set(FlagCode)
