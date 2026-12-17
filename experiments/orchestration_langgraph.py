"""Prototype: the pipeline's control flow (ingest -> validate -> approve <-> critique -> pay/reject) in LangGraph."""
import time
t0 = time.perf_counter()
from typing import TypedDict
from langgraph.graph import END, StateGraph
t_import = time.perf_counter() - t0


class S(TypedDict, total=False):
    total: float
    flags: list
    verdict: str
    rounds: int
    log: list


def ingest(s): return {"log": s.get("log", []) + ["ingest"]}
def validate(s): return {"flags": ["QTY"] if s["total"] < 0 else [], "log": s["log"] + ["validate"]}
def approve(s): return {"verdict": "approve", "rounds": s.get("rounds", 0), "log": s["log"] + ["approve"]}
def critique(s): return {"verdict": "reject" if s["total"] > 9000 else s["verdict"], "rounds": s["rounds"] + 1, "log": s["log"] + ["critique"]}
def pay(s): return {"log": s["log"] + ["pay"]}
def reject(s): return {"log": s["log"] + ["reject"]}


g = StateGraph(S)
for name, fn in [("ingest", ingest), ("validate", validate), ("approve", approve), ("critique", critique), ("pay", pay), ("reject", reject)]:
    g.add_node(name, fn)
g.set_entry_point("ingest")
g.add_edge("ingest", "validate")
g.add_conditional_edges("validate", lambda s: "reject" if s["flags"] else "approve")
g.add_edge("approve", "critique")
g.add_conditional_edges("critique", lambda s: "critique" if s["rounds"] < (2 if s["total"] > 25000 else 1) else ("pay" if s["verdict"] == "approve" else "reject"))
g.add_edge("pay", END)
g.add_edge("reject", END)
app = g.compile()

t1 = time.perf_counter()
for total in [100.0, 9500.0, 30000.0, -5.0] * 250:
    out = app.invoke({"total": total})
t_run = (time.perf_counter() - t1) / 1000
print(f"langgraph import_ms={t_import*1000:.0f} per_invoice_us={t_run*1e6:.0f} last={out['log']}")
