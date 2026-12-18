"""LLM plumbing with a scripted model: schema retries, tool calls, the critique loop, and record/replay.
The script stands in for the model's text only; every tool call runs real SQL against inventory.db."""

import json

import pytest
from conftest import INVOICES

from invoice_agents.domain import Outcome, Verdict
from invoice_agents.llm import Cassette, CassetteMiss, Reply, Tool, ToolCall, run_tool_agent, structured
from invoice_agents.orchestrator import Pipeline
from invoice_agents.store import Reference


class Script:
    """Returns queued replies; records every request it saw."""

    label = "script"

    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests = []

    def complete(self, messages, tools=None, schema=None):
        self.requests.append(list(messages))
        reply = self.replies.pop(0)
        return reply(messages) if callable(reply) else reply


def call(name, **args):
    return Reply(tool_calls=[ToolCall(id=f"c{name}", name=name, arguments=json.dumps(args))])


def test_structured_output_retries_with_validation_errors():
    from pydantic import BaseModel

    class Shape(BaseModel):
        total: float

    llm = Script(Reply(content='{"total": "lots"}'), Reply(content='```json\n{"total": 12.5}\n```'))
    out, retries = structured(llm, [{"role": "user", "content": "x"}], Shape)
    assert out.total == 12.5 and retries == 1
    assert "failed schema validation" in llm.requests[1][-1]["content"]


def test_tool_agent_runs_tools_and_retries_invalid_final_answer(inventory):
    from pydantic import BaseModel

    class Final(BaseModel):
        verdict: str
        stock: int

    ref = Reference(inventory)
    tools = {"lookup_inventory": (Tool("lookup_inventory", "", {}), lambda sku: {"stock": ref.item(sku).stock})}
    llm = Script(
        call("lookup_inventory", sku="GadgetX"),
        call("submit", verdict="approve"),
        call("submit", verdict="approve", stock=5),
    )
    result = run_tool_agent(llm, "sys", "prompt", tools, Tool("submit", "", Final.model_json_schema()), Final)
    assert result.output.stock == 5 and result.retries == 1
    assert result.tool_calls[0]["result"] == '{"stock": 5}'
    assert "failed validation" in llm.requests[2][-1]["content"]


def test_critique_can_change_the_outcome(inventory, ledger):
    """VP approver approves clean INV-1015; the controller critic objects; the approver reflects and rejects."""

    def by_role(messages):
        system = messages[0]["content"]
        done = any(m["role"] == "tool" for m in messages)
        if "VP of Operations" in system:
            if not done:
                return call("lookup_inventory", sku="WidgetA")
            reflecting = "A reviewer disagrees" in messages[1]["content"]
            return call(
                "submit_decision",
                verdict="reject" if reflecting else "approve",
                rationale="Stock and vendor check out."
                if not reflecting
                else "Agreed with the controller: there is no purchase order behind this.",
                evidence=["WidgetA stock 15"],
                concerns=[],
            )
        if not done:
            return call("lookup_inventory", sku="WidgetA")
        return call(
            "submit_critique",
            agree=False,
            verdict="reject",
            issues=["No purchase order on file for 2 GadgetX"],
            rationale="Payment needs a matching purchase order first.",
        )

    llm = Script(*([by_role] * 20))
    r = Pipeline(Reference(inventory), ledger, llm).run(INVOICES / "invoice_1015.csv")
    actors = [(d.actor, d.verdict, d.changed_from) for d in r.decisions]
    assert actors == [
        ("vp-approver", Verdict.APPROVE, None),
        ("critic:controller", Verdict.REJECT, None),
        ("vp-approver", Verdict.REJECT, Verdict.APPROVE),
        ("policy:ai-objection", Verdict.NEEDS_HUMAN, None),
    ]
    # Only the rules reject an invoice; the AI's objection, with its reasons, goes to a person.
    assert r.outcome is Outcome.HELD and r.payment is None
    assert "no purchase order behind this" in r.decisions[-1].rationale


def test_no_consensus_goes_to_a_human(inventory, ledger):
    def stubborn(messages):
        system = messages[0]["content"]
        if "VP of Operations" in system:
            return call(
                "submit_decision",
                verdict="approve",
                rationale="Everything checks out against inventory.",
                evidence=[],
                concerns=[],
            )
        return call(
            "submit_critique",
            agree=False,
            verdict="reject",
            issues=["premium"],
            rationale="Premium not authorized by any PO.",
        )

    r = Pipeline(Reference(inventory), ledger, Script(*([stubborn] * 20))).run(INVOICES / "invoice_1015.csv")
    assert r.outcome is Outcome.HELD and r.decisions[-1].actor == "policy:no-consensus"


def test_cassette_records_then_replays_identically(tmp_path):
    inner = Script(Reply(content="hello", model="grok-test"))
    msgs = [{"role": "user", "content": "hi"}]
    recorded = Cassette(tmp_path, inner=inner).complete(msgs)
    replayed = Cassette(tmp_path).complete(msgs)
    assert recorded == replayed
    with pytest.raises(CassetteMiss):
        Cassette(tmp_path).complete([{"role": "user", "content": "different"}])


def test_xai_message_translation_builds_valid_protos():
    pytest.importorskip("xai_sdk")
    from invoice_agents.llm import _to_proto

    msgs = [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "u"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "1", "name": "lookup_inventory", "arguments": '{"sku": "WidgetA"}'}],
        },
        {"role": "tool", "content": '{"stock": 15}', "tool_call_id": "1"},
    ]
    protos = [_to_proto(m) for m in msgs]
    assert protos[2].tool_calls[0].function.name == "lookup_inventory"
    assert protos[3].tool_call_id == "1"


def test_gemini_round_trip_translates_tools_and_falls_back_from_json_schema(monkeypatch):
    from invoice_agents import llm as llm_mod

    sent = []

    def fake_post(self, body, attempts=5):
        sent.append(body)
        if body.get("response_format", {}).get("type") == "json_schema":
            raise llm_mod._BadRequest("schema feature not supported")
        if body.get("tools"):
            return {
                "model": "g",
                "choices": [
                    {
                        "message": {
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "t1",
                                    "type": "function",
                                    "function": {"name": "lookup_inventory", "arguments": '{"sku": "WidgetA"}'},
                                }
                            ],
                        }
                    }
                ],
            }
        return {"model": "g", "choices": [{"message": {"content": '{"total": 1}'}}]}

    monkeypatch.setattr(llm_mod.GeminiLLM, "_post", fake_post)
    g = llm_mod.GeminiLLM(api_key="k")
    history = [
        {"role": "user", "content": "x"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "a", "name": "f", "arguments": "{}"}]},
        {"role": "tool", "content": "{}", "tool_call_id": "a"},
    ]
    reply = g.complete(history, tools=[Tool("lookup_inventory", "d", {"type": "object", "properties": {}})])
    assert reply.tool_calls[0].name == "lookup_inventory" and json.loads(reply.tool_calls[0].arguments) == {
        "sku": "WidgetA"
    }
    assert sent[0]["messages"][1]["tool_calls"][0]["function"]["name"] == "f"
    assert sent[0]["messages"][2]["tool_call_id"] == "a"

    reply = g.complete([{"role": "user", "content": "x"}], schema={"type": "object"})
    assert reply.content == '{"total": 1}'
    assert sent[-1]["response_format"] == {"type": "json_object"} and "schema" in sent[-1]["messages"][-1]["content"]


def test_auto_mode_picks_the_provider_whose_key_is_set(monkeypatch, tmp_path):
    from invoice_agents import llm as llm_mod

    monkeypatch.delenv("XAI_API_KEY", raising=False)
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    assert isinstance(llm_mod.make_llm("auto", tmp_path), llm_mod.GeminiLLM)
    monkeypatch.delenv("GEMINI_API_KEY")
    assert llm_mod.make_llm("auto", tmp_path) is None


def test_parser_and_llm_disagreeing_on_a_key_field_holds_the_invoice(inventory, ledger, monkeypatch):
    """The only way LOW_CONFIDENCE fires: the rules parser and the LLM read a key field differently."""
    from invoice_agents import orchestrator
    from invoice_agents.domain import FlagCode

    monkeypatch.setattr(orchestrator, "reading_gaps", lambda inv: ["forced by the test"])
    read = {
        "invoice_number": "INV-1001",
        "vendor_name": "Widgets Inc.",
        "invoice_date": "2026-01-15",
        "due_date": "2026-01-31",
        "due_date_as_printed": None,
        "currency": "USD",
        "payment_terms": "Net 15",
        "subtotal": "5000.00",
        "tax": "0.00",
        "shipping": None,
        "total": "5000.00",
        "notes": None,
        "corrections": [],
        "line_items": [
            {"description": "WidgetA", "quantity": "10", "unit_price": "250.00", "amount": "2500.00", "note": None},
            {"description": "WidgetB", "quantity": "5", "unit_price": "500.00", "amount": "2500.00", "note": None},
        ],
    }
    r = Pipeline(Reference(inventory), ledger, Script(Reply(content=json.dumps(read)))).run(
        INVOICES / "invoice_1001.txt"
    )
    low = next(f for f in r.flags if f.code is FlagCode.LOW_CONFIDENCE)
    assert low.field == "due_date" and r.outcome is Outcome.HELD and r.payment is None


def test_the_llm_is_asked_only_when_the_rules_reading_has_a_gap(inventory, ledger, tmp_path):
    complete = Script()  # any call would fail: Script has no replies
    r = Pipeline(Reference(inventory), ledger, complete).run(INVOICES / "invoice_1011.pdf")
    assert r.outcome is Outcome.PAID and complete.requests == []

    gap = tmp_path / "no_lines.txt"
    gap.write_text("INVOICE INV-7001\nVendor: Widgets Inc.\nDate: 2026-01-15\nDue: 2026-01-30\nTotal: $500.00\n")
    asked = Script(Reply(content="{not json"), Reply(content="{not json"), Reply(content="{not json"))
    r = Pipeline(Reference(inventory), ledger, asked).run(gap)
    assert len(asked.requests) >= 1 and r.outcome is Outcome.HELD and r.payment is None
