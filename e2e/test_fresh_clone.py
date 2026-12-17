"""End to end, the way a client runs it: clone the repository, run ./run.sh with no API key, open the
results page in a real browser, and check that every invoice is there with the hand-checked decision.

  python -m pytest e2e -s

CI runs this inside a network namespace with no route out, with pip pointed at a local wheel folder
(PIP_NO_INDEX=1 PIP_FIND_LINKS=...), so the whole run, install included, happens offline.
Set E2E_ARTIFACTS to a folder to keep screenshots of the page.
"""
import json
import os
import subprocess
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

REPO = Path(__file__).resolve().parents[1]
LABEL = {"paid": "Paid", "held": "Held for review", "rejected": "Rejected"}
KEYS = ("XAI_API_KEY", "GEMINI_API_KEY", "LLM_PROVIDER")


def test_run_sh_on_a_fresh_clone_shows_every_invoice_with_the_expected_decision(tmp_path):
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "--quiet", str(REPO), str(clone)], check=True)
    env = {k: v for k, v in os.environ.items() if k not in KEYS} | {"NO_OPEN": "1"}

    run = subprocess.run(["./run.sh"], cwd=clone, env=env, capture_output=True, text=True, timeout=900)
    print(run.stdout[-1500:])
    assert run.returncode == 0, run.stdout + run.stderr

    gold = json.loads((clone / "eval/gold.json").read_text())["invoices"]
    page_file = clone / "var/dashboard.html"
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("CHROMIUM_PATH") or None)
        page = browser.new_page(viewport={"width": 1280, "height": 900}, device_scale_factor=2)
        page.goto(page_file.as_uri())
        expect(page.locator("h1")).to_have_text("Invoice results")
        expect(page.locator("article.inv")).to_have_count(len(gold))
        for decision in LABEL:
            expect(page.get_by_test_id(f"tile-{decision}").locator(".n")).to_have_text(str(sum(g["decision"] == decision for g in gold)))

        print(f"\n{'file':28} {'expected':16} {'on the page':16} next step")
        for g in gold:
            card = page.locator(f"article.inv[data-file='{g['file']}']")
            expect(card).to_have_count(1)
            shown = card.get_by_test_id("decision").inner_text()
            first_step = card.get_by_test_id("next").locator("li").first.inner_text()
            print(f"{g['file']:28} {LABEL[g['decision']]:16} {shown:16} {first_step[:70]}")
            expect(card.get_by_test_id("decision")).to_have_text(LABEL[g["decision"]])
            assert card.get_by_test_id("reason").inner_text().strip(), f"{g['file']} has no reason"
            assert first_step.strip(), f"{g['file']} has no next step"

        if os.environ.get("E2E_ARTIFACTS"):
            out = Path(os.environ["E2E_ARTIFACTS"])
            out.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=out / "dashboard_top.png")
            page.screenshot(path=out / "dashboard_full.png", full_page=True)
            for name, file in (("rejected", "invoice_1003.txt"), ("paid", "invoice_1015.csv"), ("held", "invoice_1012.pdf")):
                card = page.locator(f"article.inv[data-file='{file}']")
                card.locator("summary").click()
                card.screenshot(path=out / f"dashboard_{name}_card.png")
        browser.close()
