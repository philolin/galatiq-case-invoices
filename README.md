# Acme invoice pipeline

Acme loses **$2M a year** to manual invoice processing, with a **30% error rate** and **5-day delays**. This system reads each invoice, checks it against inventory and the vendor master, routes it through VP or CFO approval agents, and pays it exactly once. It does this in milliseconds per invoice. Every invoice it cannot decide safely goes to a human with the reason and the fields to check.

What was measured, all rerunnable with the commands below:

- **Sample invoices (`data/invoices`, 20 files):** 20 of 20 decisions match the hand-labeled gold file. 15 were decided with no human (7 paid, 8 rejected with a reason) and 5 went to review. No invoice was paid twice. Duplicates that came in as another format, as a revision, or as the same file twice were all held. The parser was written against these files, so treat this as a regression check, not an accuracy claim.
- **Held-out set (59 generated cases, scored once):** on layout families the parser knows, it got 209/209 fields and 23/24 flags. On 19 invoices in layouts it had never seen, field accuracy fell to **36.36%**. Those invoices went to the review queue and none of them were paid wrongly. Across all 59 cases there was **1 wrong payment**, a renumbered duplicate whose original was unreadable. [The decision log](docs/decision-log.md#11-held-out-methodology) explains it and names the fix.
- **Independent code review:** it reproduced 9 bugs, including 4 that paid money a check should have stopped: decimal-comma amounts read 100x too high, `$-500.00` credit memos paid as +$500, a resubmission with a leading-zero invoice number, and shipping with no ceiling. All 9 are fixed, each with a regression test in `tests/test_money_safety.py`. Rerunning the held-out set afterwards (no longer blind): wrong payments are still 1, decisions went from 46/59 to 45/59, and flag precision went from 60/156 to 60/168, because a new resubmission rule holds 5 near-identical invoices that the generator made from one base. Details are in [the decision log](docs/decision-log.md#12-independent-review-and-what-changed).
- **Speed:** 20 invoices in 54–122 ms in rules-only mode, measured on this build machine, including SQLite writes. With a live LLM, VP and CFO tier invoices will take seconds each; that has not been measured yet.

> **Status of the LLM path.** Two providers are built: xAI Grok through the current `xai-sdk`, and Google Gemini through its OpenAI-compatible endpoint, whose free tier needs no card. `fixtures/llm/` holds **36 recorded Gemini responses** (`gemini-3.5-flash-lite`, recorded 2026-12-17) covering every LLM call for the 20 sample invoices, so `--llm=auto` with no key replays them, offline, in CI. Scored on that replay: fields 216/220, flags 37/37, tiers 20/20, decisions **18/20**, wrong payments 0. The rules-only path (`--llm=off`) scores 220/220 and 20/20. The 2 decision misses are INV-1010 and INV-1014: the LLM approvers sent them to review where the gold says pay, which costs touchless rate but no money. The 4 field misses are subtotals: on 4 documents that print no subtotal the LLM filled the gap with the sum of the lines instead of null. To re-record, set `XAI_API_KEY` or `GEMINI_API_KEY` (free at aistudio.google.com), delete `fixtures/llm/`, and run `python main.py --llm=record --reset --invoice_path=data/invoices`; record mode reuses responses already on disk, so an interrupted run resumes. `LLM_PROVIDER=xai|gemini` picks one when both are set, and `XAI_MODEL` / `GEMINI_MODEL` override the model.

## Run it

```bash
pip install -r requirements.txt
python seed_inventory.py                                   # creates inventory.db (main.py also does this if it is missing)
python main.py --invoice_path=data/invoices/invoice_1004.json
python main.py --reset --invoice_path=data/invoices        # the whole folder, in filename order, on an empty ledger
python main.py --replay <trace_id>                         # audit trail plus re-derivation of the decision
python main.py --queue                                     # open review items
python dashboard.py                                        # http://127.0.0.1:8765
python -m eval.score                                       # score against eval/gold.json
python -m eval.score --gold eval/heldout/gold.json --invoices eval/heldout/invoices
python -m pytest -q
```

The ledger in `var/ap_state.db` persists between runs. Running the same invoice twice is therefore caught as a duplicate, which is the intended behavior. Use `--reset` for a clean slate. `--llm` accepts `auto` (the default), `live`, `record`, `replay` or `off`.

## Architecture

```mermaid
flowchart LR
    F[invoice file<br/>pdf txt json csv xml] --> I[Ingest<br/>pypdf, format parsers]
    I --> X{text or PDF<br/>and LLM on?}
    X -- yes --> L[Extraction agent<br/>Grok, JSON schema, retries]
    L --> R[Reconcile<br/>parser wins, conflicts lower confidence]
    X -- no --> V
    R --> V[Validation<br/>inventory.db, vendor master,<br/>math, terms, fraud, ledger duplicates]
    V --> G{Policy gate<br/>domain.SEVERITY}
    G -- block --> RJ[Rejected<br/>reason logged]
    G -- review --> Q[Human review queue<br/>flagged fields + confidence]
    G -- clear --> T{Tier by amount<br/>plus escalations}
    T -- under $5K --> P
    T -- VP / CFO --> A[Approver agent<br/>tools: inventory, vendor,<br/>history, policy]
    A --> C[Critic agent<br/>CFO tier: two critics]
    C -- disagrees --> A
    C -- agrees --> D{verdict}
    D -- approve --> P[Payment<br/>idempotency key, mock bank]
    D -- reject --> RJ
    D -- needs human / no consensus --> Q
    P --> LD[(Ledger: runs, audit events,<br/>payments, review queue)]
    RJ --> LD
    Q --> LD
```

Money math and business rules are plain code in `domain.py` and `validation.py`. The LLM agents read messy input and reason about approval. They cannot change an amount, skip a blocking check, or approve an invoice the gate has already held. Every stage writes an audit event with the stage, actor, verdict, evidence, timestamp and trace id. `--replay` prints the trail and re-derives the outcome from it; CI does this for every invoice.

## What it looks like

A held duplicate and a rejection. Each card has the outcome, a one-sentence reason, the next step, what was extracted, every check, and the approval trail:

![CLI cards](docs/img/cli_cards.png)

The batch summary:

![CLI summary](docs/img/cli_summary.png)

The dashboard shows the review queue first, then every invoice. Each row expands to its checks, approval trail and audit log:

![Dashboard](docs/img/dashboard.png)
![Dashboard detail](docs/img/dashboard_detail.png)

## Proof for each requirement

| requirement | where to see it |
|---|---|
| Scoring against the gold file: field accuracy, P/R per flag | `python -m eval.score`. Gold labels with a reason per invoice are in `eval/gold.json`. |
| Held-out set from mutations, scored separately | `eval/mutate.py` (18 single-field mutations plus 2 duplicate patterns, rendered by 14 renderers in 3 layout families, plus 3 corrupt files). Results are in `eval/results/heldout_seed11_final_rules.txt`. |
| Fresh clone, all of `data/invoices`, no key, no network | `.github/workflows/ci.yml` runs every pipeline step inside `unshare --net` and first proves that `api.x.ai` is unreachable. |
| Tool calls, schema-validated retries, critique that changes a decision | `agents.py` and `llm.py`. The critique-changes-outcome behavior is shown by `tests/test_llm.py::test_critique_can_change_the_outcome`. There, INV-1010 is approved by the VP agent, the controller critic objects to the $300 rush price against the $250 catalog price, and the approver reflects and rejects. The model text in that test is scripted; the tool calls run real SQL. A recorded live example is INV-1015 (Gemini): the VP agent held it as a "new vendor", the controller critic pointed to the `lookup_vendor` result showing the vendor in the master as V011, and the approver flipped to approve; the gold label is paid. See `python main.py --llm=replay --reset --invoice_path=data/invoices`, then `--replay <trace>` for INV-1015, and [the decision log](docs/decision-log.md#14-recorded-gemini-run-and-a-critique-that-changed-a-decision). |
| Paying twice is impossible | CI runs INV-1004 twice, then the revision, and asserts exactly 1 bank transfer. `tests/test_payment.py` calls `pay()` directly, bypassing duplicate detection, and simulates a crash between reserving the key and calling the bank. Duplicates are matched on file bytes, vendor plus invoice number (leading zeros ignored), vendor plus date plus total, or vendor plus identical line items plus total within 21 days. The known gap: a copy whose original could not be read at all (see the held-out finding). |
| Audit and replay; a bad invoice never crashes a batch | `tests/test_batch.py` mixes truncated, empty, binary and broken-JSON files into a batch, and injects an exception inside validation. The audit table rejects UPDATE and DELETE through triggers. `--replay` re-derives the outcome from the validate, approve and pay events and checks that the paid amount matches the extracted total. |

## Key decisions

The full reasoning and measurements are in [docs/decision-log.md](docs/decision-log.md).

- **pypdf for PDFs.** It tied pdfplumber on accuracy, is pure Python and was the fastest. PyMuPDF's default mode broke 2 of 3 tables.
- **A plain state machine instead of LangGraph.** LangGraph brings 40 dependencies and a 500 ms import, and its checkpointing duplicates the audit log.
- **Deterministic parsers first, LLM as gap-filler.** The LLM cannot overwrite a value the parser found; it can only fill gaps or lower confidence. The tradeoff is that unseen layouts depend on the LLM, and with no LLM they land in review. The held-out numbers show this.
- **Review is the default for anything unclear.** Missing vendor, OCR repairs, duplicates and math mismatches never reach an approver. This costs touchless rate (8 held-out invoices that should have been paid were held instead) in exchange for payment safety.
- **One idempotency key per vendor and invoice number**, enforced by a database constraint and honored by the mock bank.

## What I cut and why

- **OCR for scanned PDFs.** It needs Tesseract, which is not available offline. Image-only PDFs go to review as unreadable.
- **Currency conversion.** There are no FX rates offline. Non-USD invoices escalate and skip the catalog price check.
- **Resolving items from the review queue.** The queue is read-only in the CLI and dashboard. This is the gap behind the one held-out wrong payment, because resolving an item should re-run duplicate detection.
- **European number formats and semicolon CSV.** The held-out set includes them on purpose. They are left for the LLM path or a later parser change.
- **Vendor onboarding, bank details, partial payments and credit memos.** Each of these goes to review with a reason.
- **Recorded Grok responses.** This is blocked on network access, not on code.

## Layout

```
main.py                 CLI entry point (--invoice_path, --replay, --queue)
dashboard.py            local dashboard (standard library HTTP server)
seed_inventory.py       creates inventory.db: inventory with catalog prices, vendor master, aliases
invoice_agents/
  domain.py             types, flag severities, tiers, policy gate
  ingest.py             file -> text or structure -> Invoice (JSON/CSV/XML/text/PDF)
  normalize.py          dates, money, OCR repairs, SKUs, invoice numbers
  validation.py         validation agent: every deterministic check
  agents.py             LLM extraction, approver and critic agents, approval loop
  llm.py                xAI client, record/replay cassettes, schema retries, tool loop
  payment.py            idempotent payment and mock bank
  orchestrator.py       runs one invoice end to end, audits each stage
  render.py             rich terminal output and replay view
  store.py              SQLite reference data and ledger
eval/                   gold.json, score.py, mutate.py, heldout/, results/
experiments/            PDF library and orchestration prototypes
docs/                   decision log, original case brief, screenshots
```
