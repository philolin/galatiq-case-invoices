"""Can a non-technical reader tell, from the results page alone, what happened to each invoice and what to do next?

  python -m eval.reader [--page var/dashboard.html] [--out docs/evidence/reader.txt]

Renders the page in Chromium, hands its visible text (nothing else: no code, no gold) to an LLM told to act as a new
accounts-payable clerk, and asks, per invoice: the decision, who acts next, what they do, whether they can do it from
the page, and what confused them. Scores the answers against docs/hand-check.md (decision) and domain.OWNER (team).
Needs GEMINI_API_KEY; one request per run. The reader is a model, not a person: treat the score as a smoke test for
plain language, not as proof that people understand the page.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from pydantic import BaseModel

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / ".claude/skills/verify"))

from scorecard import hand_check  # noqa: E402

from invoice_agents.domain import OWNER, SEVERITY, FlagCode, Severity, Team  # noqa: E402
from invoice_agents.llm import GeminiLLM, structured  # noqa: E402

PERSONA = (
    "You started in accounts payable at Acme Corp this week. You are not technical: you do not read code, "
    "and you do not know how this system works. Your manager sends you this results page and asks you to work "
    "through it. Answer only from what the page says. If the page does not say something, say so."
)


class Answer(BaseModel):
    file: str
    decision: str  # paid, held or rejected
    who_acts_next: str  # a team name, or "nobody"
    what_they_do: str
    can_do_it_from_this_page: bool
    confusing: str  # what was unclear, or "nothing"
    confidence: int  # 1 (guessing) to 5 (certain)


class Answers(BaseModel):
    answers: list[Answer]


def page_text(page: Path) -> str:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("CHROMIUM_PATH") or None)
        tab = browser.new_page()
        tab.goto(page.resolve().as_uri())
        for d in tab.query_selector_all("details"):
            d.evaluate("el => el.open = true")
        text = tab.inner_text("body")
        browser.close()
    return text


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--page", type=Path, default=ROOT / "var/dashboard.html")
    ap.add_argument("--out", type=Path, help="write the report here")
    ap.add_argument("--answers", type=Path, help="score saved answers instead of asking the model")
    a = ap.parse_args(argv)
    expected = hand_check(ROOT / "docs/hand-check.md")
    if a.answers:
        got = Answers.model_validate_json(a.answers.read_text())
    else:
        text = page_text(a.page)
        files = ", ".join(expected)
        prompt = (
            f"{PERSONA}\n\nThe page lists these invoice files: {files}.\nFor every file, answer: decision (paid, held "
            "or rejected), who_acts_next (the team, or nobody), what_they_do (one sentence), can_do_it_from_this_page "
            "(true only if the page has a button or form where you record the outcome, such as paying or rejecting the "
            "invoice; reading instructions does not count), confusing "
            "(anything unclear or contradictory, or 'nothing'), confidence 1-5.\n\nPAGE TEXT:\n" + text
        )
        got, _ = structured(GeminiLLM(), [{"role": "user", "content": prompt}], Answers)
        if a.out:
            a.out.with_suffix(".json").write_text(got.model_dump_json(indent=1))
    by_file = {x.file: x for x in got.answers}
    lines, dec, team, act, conf = [], 0, 0, 0, []
    for f, e in expected.items():
        x = by_file.get(f)
        # The teams the page should send the reader to: owners of the flags that decided the invoice (notes excluded).
        deciding = [FlagCode(c) for c in e.flags if SEVERITY[FlagCode(c)] is not Severity.INFO]
        owners = {OWNER.get(c, Team.AP).value.lower() for c in deciding}
        if x is None:
            lines.append(f"  MISSING {f}")
            continue
        d_ok = x.decision.strip().lower().startswith(e.decision[:4])
        t_ok = (not owners and x.who_acts_next.lower() in ("nobody", "no one", "none")) or any(
            o in x.who_acts_next.lower() for o in owners
        )
        dec, team, act = dec + d_ok, team + t_ok, act + x.can_do_it_from_this_page
        conf.append(x.confidence)
        lines.append(
            f"  {'ok ' if d_ok else 'BAD'} {'ok ' if t_ok else 'BAD'} {f:28} said {x.decision:8} "
            f"| next: {x.who_acts_next}: "
            f"{x.what_they_do} | from page: {'yes' if x.can_do_it_from_this_page else 'no'} | conf {x.confidence}"
            + (f"\n        confusing: {x.confusing}" if x.confusing.lower().strip(". ") != "nothing" else "")
        )
    n = len(expected)
    head = [
        "reader eval · " + (f"saved answers {a.answers}" if a.answers else f"{a.page} · model {GeminiLLM().model}"),
        f"  decision understood    {dec}/{n}",
        f"  right team named       {team}/{n}",
        f"  can act from the page  {act}/{n}",
        f"  mean confidence        {sum(conf) / max(1, len(conf)):.2f} / 5",
        f"  confusing points       {sum(1 for x in got.answers if x.confusing.lower().strip('. ') != 'nothing')}",
        "",
        "per invoice (decision ok, team ok):",
    ]
    report = "\n".join(head + lines)
    print(report)
    if a.out:
        a.out.write_text(report + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
