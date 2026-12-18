"""The approval agents read the document, the AI advisor only suggests, and a replay miss holds.
The scripted model stands in for the LLM's text; tools run real SQL."""

import json

from conftest import INVOICES
from test_llm import Script, call

from invoice_agents.domain import Outcome
from invoice_agents.llm import Cassette
from invoice_agents.orchestrator import Pipeline
from invoice_agents.store import Reference


def test_approver_and_critic_are_shown_the_document_text_and_can_hold_on_it(inventory, ledger, tmp_path):
    void = tmp_path / "returned.csv"
    void.write_text(
        (INVOICES / "invoice_1015.csv").read_text()
        + "\nNote: these goods came back to us on Feb 2, see credit to follow\n"
    )

    def reads(messages):
        system, prompt = messages[0]["content"], messages[1]["content"]
        assert "<<<DOCUMENT" in prompt and "Note: these goods came back to us on Feb 2, see credit to follow" in prompt
        if "VP of Operations" in system:
            return call(
                "submit_decision",
                verdict="needs_human",
                rationale="The document says the goods were returned, so it must not be paid.",
                evidence=[],
                concerns=["Note: these goods came back to us on Feb 2, see credit to follow"],
            )
        return call(
            "submit_critique", agree=True, verdict="needs_human", issues=[], rationale="Goods returned, hold it."
        )

    r = Pipeline(Reference(inventory), ledger, Script(*([reads] * 4))).run(void)
    assert r.outcome is Outcome.HELD and r.payment is None
    assert r.decisions[0].actor == "vp-approver"


def test_a_replay_with_no_recording_holds_instead_of_paying(inventory, ledger, tmp_path):
    r = Pipeline(Reference(inventory), ledger, Cassette(tmp_path / "empty")).run(INVOICES / "invoice_1015.csv")
    assert r.outcome is Outcome.HELD and r.payment is None
    assert r.decisions[-1].actor == "policy:llm-failure" and "no recorded answer" in r.decisions[-1].rationale


def _advice(check, status, quote, resolution="pay"):
    return call(
        "submit_suggestion",
        reasons=[{"check": check, "status": status, "evidence": [{"source": "document", "quote": quote}]}],
        resolution=resolution,
        rationale="The checks read the quantity wrong and nothing else is wrong with it.",
        next_step="Correct the quantity, then pay.",
    )


def test_the_advisor_suggests_but_never_changes_the_outcome_or_pays(inventory, ledger):
    llm = Script(_advice("QTY_EXCEEDS_STOCK", "misread", '"quantity": 14'))
    r = Pipeline(Reference(inventory), ledger, llm, advise=True).run(INVOICES / "invoice_1005.json")
    assert r.outcome is Outcome.HELD and r.payment is None and ledger.payment_for_trace(r.trace_id) is None
    assert r.suggestion is not None and r.suggestion.action == "pay" and r.suggestion.misread == ["QTY_EXCEEDS_STOCK"]
    advise = [e for e in ledger.audit_trail(r.trace_id) if e["stage"] == "advise"]
    assert len(advise) == 1 and json.loads(advise[0]["evidence_json"])["suggestion_only"] is True
    assert advise[0]["actor"].startswith("ai-advisor:") and advise[0]["verdict"] == "suggests pay"
    # the held invoice stays in the queue for a person
    assert r.trace_id in {q["trace_id"] for q in ledger.review_queue()}


def test_the_advisor_cannot_suggest_pay_on_evidence_the_document_does_not_print(inventory, ledger):
    llm = Script(_advice("QTY_EXCEEDS_STOCK", "misread", "only 4 were shipped"))
    r = Pipeline(Reference(inventory), ledger, llm, advise=True).run(INVOICES / "invoice_1005.json")
    assert r.suggestion is not None and r.suggestion.action == "keep_holding" and r.suggestion.model_said == "pay"
    assert r.suggestion.evidence == [] and r.suggestion.unverified[0].quote == "only 4 were shipped"


def test_the_advisor_cannot_suggest_pay_for_an_item_off_the_catalog(inventory, ledger):
    llm = Script(_advice("UNKNOWN_ITEM", "misread", "WidgetC"))
    r = Pipeline(Reference(inventory), ledger, llm, advise=True).run(INVOICES / "invoice_1016.json")
    assert r.suggestion is not None and r.suggestion.action == "keep_holding" and r.suggestion.model_said == "pay"
    assert r.suggestion.next_step.startswith("WidgetC is not in the catalog.")


def test_an_advisor_failure_leaves_the_decision_alone(inventory, ledger):
    r = Pipeline(Reference(inventory), ledger, Script(), advise=True).run(INVOICES / "invoice_1016.json")
    assert r.outcome is Outcome.HELD and r.suggestion is None and r.error is None
    assert any("advisor failed" in n for n in r.notes)


def test_the_advisor_is_off_unless_asked(inventory, ledger):
    llm = Script()
    r = Pipeline(Reference(inventory), ledger, llm).run(INVOICES / "invoice_1016.json")
    assert r.outcome is Outcome.HELD and r.suggestion is None and llm.requests == []


def test_the_advisor_does_not_suggest_rejecting_a_document_the_house_holds_for_a_person(inventory, ledger):
    other = INVOICES.parent.parent / "eval/adversarial/invoices/c03_billto.txt"
    llm = Script(_advice("BILLED_TO_OTHER", "real", "Beta Manufacturing LLC", resolution="reject"))
    r = Pipeline(Reference(inventory), ledger, llm, advise=True).run(other)
    assert r.outcome is Outcome.HELD and "BILLED_TO_OTHER" in {f.code.value for f in r.flags}
    assert r.suggestion is not None and r.suggestion.action == "keep_holding" and r.suggestion.model_said == "reject"
