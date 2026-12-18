"""End to end, the way a client runs it: clone the repository, run ./run.sh with no API key, open the results page
in a real browser, and check what a reader sees for each invoice.

  python -m pytest e2e -s

Every test makes its own fresh clone of the committed repository, so uncommitted changes are not tested.
CI runs this inside a network namespace with no route out, with pip pointed at a local wheel folder
(PIP_NO_INDEX=1 PIP_FIND_LINKS=...), so the whole run, install included, happens offline.
Set E2E_ARTIFACTS to a folder to keep screenshots of the page.
"""

import json
import os
import sqlite3
import subprocess
from pathlib import Path

import pytest
from playwright.sync_api import Page, expect, sync_playwright

from e2e.cases import CASES, UNREACHABLE_BY_RUN_SH, Case
from invoice_agents.domain import SEVERITY, Outcome, Severity, gate, read_field_by_field
from invoice_agents.orchestrator import Pipeline, collect
from invoice_agents.store import Ledger, Reference
from seed_inventory import seed

REPO = Path(__file__).resolve().parents[1]
LABEL = {"paid": "Paid", "held": "Held for review", "rejected": "Rejected"}
STEPS = ("read", "extract", "validate", "approve", "pay")
KEYS = ("XAI_API_KEY", "GEMINI_API_KEY", "LLM_PROVIDER")
BRIEF_EDGE_CASES = {
    "duplicate",
    "negative quantity",
    "unknown vendor",
    "non-USD",
    "early due date",
    "unparseable file",
    "empty input folder",
    "second run",
}


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        b = p.chromium.launch(executable_path=os.environ.get("CHROMIUM_PATH") or None)
        yield b
        b.close()


def fresh_clone(tmp_path: Path) -> Path:
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "--quiet", str(REPO), str(clone)], check=True)
    return clone


def run_sh(clone: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if k not in KEYS} | {"NO_OPEN": "1"}
    run = subprocess.run(["./run.sh", *args], cwd=clone, env=env, capture_output=True, text=True, timeout=900)
    assert run.returncode == 0, run.stdout + run.stderr
    return run.stdout


def bank_transfers(clone: Path) -> list[str]:
    if not (clone / "var/ap_state.db").exists():
        return []
    with sqlite3.connect(clone / "var/ap_state.db") as c:
        return sorted(r[0] for r in c.execute("SELECT transfer_id FROM bank_transfers"))


def open_page(browser, clone: Path) -> Page:
    page = browser.new_page(viewport={"width": 1280, "height": 900}, device_scale_factor=2)
    page.goto((clone / "var/dashboard.html").as_uri())
    expect(page.locator("h1")).to_have_text("Invoice results")
    return page


def open_card(page: Page, file: str):
    """Open one invoice the way a reader does, by its row's link: it shows alone, beside the file it came from."""
    card = page.locator(f".inv[data-file='{file}']")
    expect(card).to_have_count(1)
    page.evaluate("id => { location.hash = id }", card.get_attribute("id"))
    expect(card).to_be_visible()
    expect(page.get_by_test_id("queue")).to_be_hidden()
    expect(card.get_by_test_id("original")).to_be_visible()
    return card


def check_card(page: Page, file: str, decision: str, rule=None, no_rules=False) -> str:
    """What a reader sees on one invoice's card: the decision, a reason, a next step, and the check behind it."""
    card = open_card(page, file)
    expect(card.get_by_test_id("decision")).to_have_text(LABEL[decision])
    reason = card.get_by_test_id("reason").inner_text().strip()
    step = card.get_by_test_id("next").locator("li").first.inner_text().strip()
    assert reason, f"{file}: no reason on the page"
    assert step, f"{file}: no next step on the page"
    expect(card.get_by_test_id("next").locator("li .who").first).not_to_be_empty()
    pipe = card.get_by_test_id("pipeline")
    states = [pipe.locator(f"[data-step={s}]").get_attribute("data-state") for s in STEPS]
    assert states.count("stopped") == (decision != "paid"), f"{file}: steps {states}"
    expect(card.get_by_test_id("who-next")).not_to_be_empty()
    card.locator("summary").first.click()
    if rule is not None:
        expect(card.locator(f"[data-rule='{rule}']").first).to_be_visible()
    if no_rules:
        expect(card.locator("[data-rule]")).to_have_count(0)
    print(f"  {file:20} {LABEL[decision]:16} rule={rule or '-':22} why: {reason[:70]} | next: {step[:60]}")
    return reason


def check_steps(page: Page, file: str, stopped_at: str | None, why: str, who: str) -> None:
    """The card's five steps: done up to the step that stopped it, that step says why, the rest not reached,
    and who acts next."""
    pipe = page.locator(f".inv[data-file='{file}']").get_by_test_id("pipeline")
    for s in STEPS:
        want = (
            "done"
            if stopped_at is None or STEPS.index(s) < STEPS.index(stopped_at)
            else "stopped"
            if s == stopped_at
            else "not_reached"
        )
        expect(pipe.locator(f"[data-step={s}]")).to_have_attribute("data-state", want)
    if stopped_at:
        expect(pipe.locator(f"[data-step={stopped_at}]").get_by_test_id("step-why")).to_have_text(why)
    expect(pipe.get_by_test_id("who-next")).to_contain_text(who)
    print(
        f"  steps {file:20} "
        + " ".join(f"{s}={pipe.locator(f'[data-step={s}]').get_attribute('data-state')}" for s in STEPS)
        + f" | next: {who}"
    )


@pytest.mark.parametrize(
    "case",
    [c for c in CASES if any(e.rule and SEVERITY[e.rule] is not Severity.INFO for e in c.expect.values())],
    ids=lambda c: c.name,
)
def test_the_rule_named_by_each_case_is_what_decides_it(case: Case, tmp_path):
    """Without its rule the invoice would end differently, so the browser check really tests that rule."""
    folder = tmp_path / "invoices"
    folder.mkdir()
    for name, body in case.files.items():
        (folder / name).write_bytes(body if isinstance(body, bytes) else body.encode())
    seed(tmp_path / "inventory.db")
    pipeline = Pipeline(Reference(tmp_path / "inventory.db"), Ledger(tmp_path / "state.db"))
    if case.earlier:
        earlier = tmp_path / "earlier"
        earlier.mkdir()
        for name, body in case.earlier.items():
            (earlier / name).write_bytes(body if isinstance(body, bytes) else body.encode())
        pipeline.run_batch(collect(earlier))
    results = {r.file: r for r in pipeline.run_batch(collect(folder))}
    for file, e in case.expect.items():
        if not e.rule or SEVERITY[e.rule] is Severity.INFO:
            continue
        r = results[file]
        assert r.outcome.value == e.decision and e.rule in {f.code for f in r.flags}
        without = gate([f for f in r.flags if f.code != e.rule], read_field_by_field(r.file, r.kind)) or Outcome.PAID
        assert without.value != e.decision, f"{file}: {e.rule} is not what made it {e.decision}"


def test_every_rule_and_edge_case_has_a_case():
    covered = {e.rule for c in CASES for e in c.expect.values() if e.rule}
    assert set(SEVERITY) - covered - set(UNREACHABLE_BY_RUN_SH) == set(), "rules with no e2e case"
    assert covered.isdisjoint(UNREACHABLE_BY_RUN_SH)
    assert {name for c in CASES for name in c.covers} >= BRIEF_EDGE_CASES


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.name)
def test_case(case: Case, tmp_path, browser):
    clone = fresh_clone(tmp_path)
    folder = tmp_path / "invoices"
    folder.mkdir()
    for name, body in case.files.items():
        (folder / name).write_bytes(body if isinstance(body, bytes) else body.encode())

    print(f"\n[{case.name}]")
    if case.earlier:
        other = tmp_path / "earlier"
        other.mkdir()
        for name, body in case.earlier.items():
            (other / name).write_bytes(body if isinstance(body, bytes) else body.encode())
        run_sh(clone, str(other))
    transfers_before = len(bank_transfers(clone))
    out = run_sh(clone, str(folder))
    paid_after_first = bank_transfers(clone)
    for _ in range(case.runs - 1):
        out = run_sh(clone, str(folder))
        assert bank_transfers(clone) == paid_after_first, "a second run sent another bank transfer"
        assert "already decided by an earlier run" in " ".join(out.split())
        with sqlite3.connect(clone / "var/ap_state.db") as c:
            decided = c.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
        assert decided == len(case.files) + len(case.earlier), "a second run recorded new decisions"
        print(
            f"  run {_ + 2}: {len(paid_after_first)} bank transfers before and after; {decided} decisions in the "
            f"ledger for {len(case.files)} files"
        )

    page = open_page(browser, clone)
    expect(page.locator(".inv")).to_have_count(len(case.expect))
    if not case.files:
        expect(page.get_by_test_id("empty")).to_be_visible()
        print(f"  empty folder: {page.get_by_test_id('empty').inner_text()}")
    for decision in LABEL:
        expect(page.get_by_test_id(f"tile-{decision}").locator(".n")).to_have_text(
            str(sum(e.decision == decision for e in case.expect.values()))
        )
    for file, e in case.expect.items():
        check_card(page, file, e.decision, e.rule, e.no_rules)
    assert len(bank_transfers(clone)) - transfers_before == sum(e.decision == "paid" for e in case.expect.values())
    page.close()


def check_reader(page: Page, clone: Path, gold: list) -> None:
    """One invoice at a time: the original file sits beside the decision, and Next, Previous and Esc move through
    the table in its current order."""
    order = page.get_by_test_id("queue").locator("tr[data-file]").evaluate_all("rs => rs.map(r => r.dataset.file)")
    assert sorted(order) == sorted(g["file"] for g in gold)
    i = order.index("invoice_1005.json")
    expect(page.get_by_test_id("reader-pos")).to_contain_text(f"Invoice {i + 1} of {len(order)}")
    original = page.locator(".inv[data-file='invoice_1005.json']").get_by_test_id("original")
    assert original.locator("pre").inner_text() == (clone / "data/invoices/invoice_1005.json").read_text()
    page.get_by_test_id("reader-next").click()
    assert page.evaluate("location.hash") == f"#card-{order[i + 1]}"
    page.keyboard.press("ArrowLeft")
    assert page.evaluate("location.hash") == "#card-invoice_1005.json"
    pdf = open_card(page, "invoice_1012.pdf").get_by_test_id("original").locator("iframe")
    assert pdf.get_attribute("src").startswith("blob:")
    page.keyboard.press("Escape")
    expect(page.get_by_test_id("queue")).to_be_visible()
    expect(page.locator(".inv[data-file='invoice_1012.pdf']")).to_be_hidden()


def test_sample_invoices_match_the_hand_checked_gold(tmp_path, browser):
    clone = fresh_clone(tmp_path)
    print("\n" + run_sh(clone)[-600:])
    gold = json.loads((clone / "eval/gold.json").read_text())["invoices"]
    page = open_page(browser, clone)
    expect(page.locator(".inv")).to_have_count(len(gold))
    for decision in LABEL:
        expect(page.get_by_test_id(f"tile-{decision}").locator(".n")).to_have_text(
            str(sum(g["decision"] == decision for g in gold))
        )
    for g in gold:
        check_card(page, g["file"], g["decision"])
    check_steps(page, "invoice_1015.csv", stopped_at=None, why="", who="No one")
    check_steps(page, "invoice_1005.json", stopped_at="validate", why="Quantity over stock", who="Purchasing")
    check_steps(page, "invoice_1003.txt", stopped_at="validate", why="Not a product we buy", who="Security")
    queue = page.get_by_test_id("queue")
    expect(queue.locator("tr[data-file]")).to_have_count(len(gold))
    expect(queue.locator("tr[data-file='invoice_1005.json']")).to_contain_text("Quantity over stock")
    page.get_by_test_id("reader-back").click()
    queue.locator("tr[data-file='invoice_1005.json'] a").click()
    assert page.evaluate("location.hash") == "#card-invoice_1005.json"
    check_reader(page, clone, gold)

    if os.environ.get("E2E_ARTIFACTS"):
        out = Path(os.environ["E2E_ARTIFACTS"])
        out.mkdir(parents=True, exist_ok=True)
        page.goto(page.url.split("#")[0])
        page.evaluate("window.scrollTo(0, 0)")
        page.screenshot(path=out / "dashboard_top.png")
        page.screenshot(path=out / "dashboard_full.png", full_page=True)
        page.get_by_test_id("queue").screenshot(path=out / "dashboard_queue.png")
        for name, file in (
            ("rejected", "invoice_1003.txt"),
            ("paid", "invoice_1015.csv"),
            ("held", "invoice_1012.pdf"),
        ):
            open_card(page, file)
            page.screenshot(path=out / f"dashboard_{name}_card.png")
    page.close()


def test_run_sh_ends_on_a_page_where_a_held_invoice_is_paid(tmp_path, browser):
    """Without NO_OPEN, the one command serves the results page, and a reviewer pays a held invoice there."""
    clone = fresh_clone(tmp_path)
    env = {k: v for k, v in os.environ.items() if k not in KEYS and k != "NO_OPEN"} | {"PORT": "0", "BROWSER": "true"}
    run = subprocess.Popen(["./run.sh"], cwd=clone, env=env, stdout=subprocess.PIPE, text=True)
    try:
        assert run.stdout is not None
        url = next(line.split(": ", 1)[1].strip() for line in run.stdout if line.startswith("Results page: http"))
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(url)
        card = open_card(page, "invoice_1010.txt")
        form = card.get_by_test_id("resolve-form")
        form.get_by_test_id("by").fill("A. Reviewer")
        form.get_by_test_id("note").fill("Rush order confirmed")
        form.get_by_test_id("approve").click()
        expect(page.get_by_test_id("confirm-amount")).to_have_text("$7,185.00")
        page.get_by_test_id("confirm-pay").click()
        expect(page.locator(".inv[data-file='invoice_1010.txt']").get_by_test_id("decision")).to_have_text(
            "Paid after review"
        )
        page.close()
    finally:
        run.terminate()
        run.wait()
    assert len(bank_transfers(clone)) == 5  # the four paid by the run, and this one
