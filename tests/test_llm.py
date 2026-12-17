"""LLM plumbing with a scripted model: schema retries, tool calls, the critique loop, and record/replay.
The script stands in for the model's text only; every tool call runs real SQL against inventory.db."""
import json

import pytest

from conftest import INVOICES
from invoice_agents.domain import Outcome, Verdict
from invoice_agents.llm import Cassette, CassetteMiss, Reply, ToolCall, run_tool_agent, structured, Tool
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
    llm = Script(call("lookup_inventory", sku="GadgetX"), call("submit", verdict="approve"), call("submit", verdict="approve", stock=5))
    result = run_tool_agent(llm, "sys", "prompt", tools, Tool("submit", "", Final.model_json_schema()), Final)
    assert result.output.stock == 5 and result.retries == 1
    assert result.tool_calls[0]["result"] == '{"stock": 5}'
    assert "failed validation" in llm.requests[2][-1]["content"]


def test_critique_can_change_the_outcome(inventory, ledger):
    """VP approver approves INV-1010; the controller critic objects to the rush premium; the approver reflects and rejects."""
    def by_role(messages):
        system = messages[0]["content"]
        done = any(m["role"] == "tool" for m in messages)
        if "VP of Operations" in system:
            if not done:
                return call("lookup_inventory", sku="WidgetA")
            reflecting = "A reviewer disagrees" in messages[1]["content"]
            return call("submit_decision", verdict="reject" if reflecting else "approve",
                        rationale="Stock and vendor check out." if not reflecting else "Agreed with the controller: the $300 rush price was never authorized.",
                        evidence=["WidgetA stock 15"], concerns=[])
        if not done:
            return call("lookup_inventory", sku="WidgetA")
        return call("submit_critique", agree=False, verdict="reject", issues=["WidgetA rush line billed at $300 vs catalog $250 with no PO authorizing a premium"],
                    rationale="A 20% premium needs buyer sign-off before payment.")

    llm = Script(*([by_role] * 20))
    r = Pipeline(Reference(inventory), ledger, llm).run(INVOICES / "invoice_1010.txt")
    actors = [(d.actor, d.verdict, d.changed_from) for d in r.decisions]
    assert actors == [("vp-approver", Verdict.APPROVE, None), ("critic:controller", Verdict.REJECT, None),
                      ("vp-approver", Verdict.REJECT, Verdict.APPROVE)]
    assert r.outcome is Outcome.REJECTED and r.payment is None


def test_no_consensus_goes_to_a_human(inventory, ledger):
    def stubborn(messages):
        system = messages[0]["content"]
        if "VP of Operations" in system:
            return call("submit_decision", verdict="approve", rationale="Everything checks out against inventory.", evidence=[], concerns=[])
        return call("submit_critique", agree=False, verdict="reject", issues=["premium"], rationale="Premium not authorized by any PO.")

    r = Pipeline(Reference(inventory), ledger, Script(*([stubborn] * 20))).run(INVOICES / "invoice_1010.txt")
    assert r.outcome is Outcome.HUMAN_REVIEW and r.decisions[-1].actor == "policy:no-consensus"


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

    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "1", "name": "lookup_inventory", "arguments": '{"sku": "WidgetA"}'}]},
            {"role": "tool", "content": '{"stock": 15}', "tool_call_id": "1"}]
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
            return {"model": "g", "choices": [{"message": {"content": None, "tool_calls": [
                {"id": "t1", "type": "function", "function": {"name": "lookup_inventory", "arguments": '{"sku": "WidgetA"}'}}]}}]}
        return {"model": "g", "choices": [{"message": {"content": '{"total": 1}'}}]}

    monkeypatch.setattr(llm_mod.GeminiLLM, "_post", fake_post)
    g = llm_mod.GeminiLLM(api_key="k")
    history = [{"role": "user", "content": "x"},
               {"role": "assistant", "content": "", "tool_calls": [{"id": "a", "name": "f", "arguments": "{}"}]},
               {"role": "tool", "content": "{}", "tool_call_id": "a"}]
    reply = g.complete(history, tools=[Tool("lookup_inventory", "d", {"type": "object", "properties": {}})])
    assert reply.tool_calls[0].name == "lookup_inventory" and json.loads(reply.tool_calls[0].arguments) == {"sku": "WidgetA"}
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
