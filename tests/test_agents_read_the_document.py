"""The approval agents read the document, and a replay miss holds.
The scripted model stands in for the LLM's text; tools run real SQL."""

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
