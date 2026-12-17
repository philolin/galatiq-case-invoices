"""Regenerate the README screenshots from a real run.

  python scripts/screenshots.py   writes HTML pages, then shoots them with Node Playwright (scripts/shoot.js)
"""
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import json  # noqa: E402
import subprocess  # noqa: E402
from rich.console import Console  # noqa: E402

import dashboard  # noqa: E402
from invoice_agents import render  # noqa: E402
from invoice_agents.orchestrator import Pipeline, collect  # noqa: E402
from invoice_agents.store import Ledger, Reference  # noqa: E402

OUT = ROOT / "docs" / "img"


def main() -> None:
    jobs = []
    pages = Path(tempfile.mkdtemp())
    with tempfile.TemporaryDirectory() as tmp:
        ledger = Ledger(Path(tmp) / "state.db")
        results = Pipeline(Reference(ROOT / "inventory.db"), ledger).run_batch(collect(ROOT / "data/invoices"))
        by = {r.file: r for r in results}
        for name, files in {"cli_cards": ["invoice_1004_revised.json", "invoice_1013.pdf"], "cli_paid": ["invoice_1010.txt"]}.items():
            con = Console(record=True, width=118, file=open("/dev/null", "w"))
            for f in files:
                con.print(render.card(by[f]))
            (pages / f"{name}.html").write_text(con.export_html(inline_styles=True, code_format=_PRE))
            jobs.append({"html": str(pages / f"{name}.html"), "png": str(OUT / f"{name}.png"), "width": 1100})
        con = Console(record=True, width=150, file=open("/dev/null", "w"))
        con.print(render.summary(results))
        con.print(render.totals_line(results))
        (pages / "cli_summary.html").write_text(con.export_html(inline_styles=True, code_format=_PRE))
        jobs.append({"html": str(pages / "cli_summary.html"), "png": str(OUT / "cli_summary.png"), "width": 1350})
        (pages / "dashboard.html").write_text(dashboard.render(ledger, live=False))
        jobs.append({"html": str(pages / "dashboard.html"), "png": str(OUT / "dashboard.png"), "width": 1320})
        jobs.append({"html": str(pages / "dashboard.html"), "png": str(OUT / "dashboard_detail.png"), "width": 1320, "open": "invoice_1004_revised", "viewport": True})
    subprocess.run(["node", str(ROOT / "scripts/shoot.js"), json.dumps(jobs)], check=True)


_PRE = """<!DOCTYPE html><html><head><meta charset="UTF-8"><style>body{{margin:0;background:#0f1117;color:#e6e6e6}}
pre{{margin:0;padding:18px;font-family:'DejaVu Sans Mono',Menlo,monospace;font-size:13px;line-height:1.35}}</style></head>
<body><pre><code>{code}</code></pre></body></html>"""

if __name__ == "__main__":
    main()
