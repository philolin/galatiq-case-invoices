"""Record the README demo: run ./run.sh on a fresh clone, walk the page it serves in Chromium, pay one held invoice,
and write docs/demo/demo.mp4 and docs/demo/demo.gif.

  python scripts/demo_video.py            needs ffmpeg with libx264, and Playwright's Chromium

Each shot is a screenshot held for a few seconds under a caption, so the video is the same on every run.
Commit first: it records the committed code, not the working tree.
"""

from __future__ import annotations

import html
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from playwright.sync_api import Page, sync_playwright

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "demo"
PORT = 8799
SIZE = {"width": 1440, "height": 900}

CAPTION = """(t => {
  let c = document.getElementById('demo-caption');
  if (!c) {
    c = document.createElement('div'); c.id = 'demo-caption';
    c.style.cssText = 'position:fixed;left:50%;bottom:28px;transform:translateX(-50%);z-index:99;max-width:1100px;' +
      'background:rgba(20,20,18,.92);color:#fff;font:600 22px/1.35 system-ui,sans-serif;padding:14px 26px;' +
      'border-radius:12px;box-shadow:0 6px 24px rgba(0,0,0,.25);text-align:center';
    document.body.appendChild(c);
  }
  c.textContent = t;
})"""

TERMINAL = """<!doctype html><html><body style="margin:0;background:#1b1b1f;color:#e8e6e1;
font:13px/1.32 ui-monospace,'DejaVu Sans Mono',Menlo,monospace"><div style="padding:28px 36px;white-space:pre">
<span style="color:#8bd5a0">acme@ap</span>:<span style="color:#8ab4f8">~/galatiq-case-invoices</span>$ ./run.sh
{out}</div></body></html>"""


class Reel:
    def __init__(self, page: Page, frames: Path):
        self.page, self.frames, self.shots = page, frames, []

    def shot(self, caption: str, seconds: float) -> None:
        self.page.evaluate(CAPTION, caption)
        self.page.wait_for_timeout(400)
        path = self.frames / f"{len(self.shots):03}.png"
        self.page.screenshot(path=path)
        self.shots.append((path, seconds))

    def write(self, mp4: Path, gif: Path) -> None:
        listing = self.frames / "list.txt"
        lines = [f"file '{p}'\nduration {s}" for p, s in self.shots] + [f"file '{self.shots[-1][0]}'"]
        listing.write_text("\n".join(lines) + "\n")
        concat = ["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(listing)]
        subprocess.run(
            [
                *concat,
                "-vf",
                "fps=25,format=yuv420p",
                "-c:v",
                "libx264",
                "-crf",
                "24",
                "-movflags",
                "+faststart",
                str(mp4),
            ],
            check=True,
        )
        subprocess.run(
            [
                *concat,
                "-vf",
                "fps=5,scale=960:-1:flags=lanczos,split[a][b];[a]palettegen=max_colors=128[p];"
                "[b][p]paletteuse=dither=bayer:bayer_scale=4",
                str(gif),
            ],
            check=True,
        )


def open_card(page: Page, file: str) -> None:
    page.evaluate("f => { location.hash = document.querySelector(`.inv[data-file='${f}']`).id }", file)
    page.wait_for_timeout(1200)  # the PDF viewer draws after the frame loads


def main() -> None:
    if not shutil.which("ffmpeg"):
        sys.exit("ffmpeg not found")
    OUT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        clone, frames = Path(tmp) / "clone", Path(tmp) / "frames"
        frames.mkdir()
        subprocess.run(["git", "clone", "--quiet", str(ROOT), str(clone)], check=True)
        # BROWSER=true: the page run.sh opens goes to the recording browser, not a window on this machine
        env = {**os.environ, "COLUMNS": "140", "PORT": str(PORT), "BROWSER": "true"}
        env.pop("NO_OPEN", None)
        env.pop("GEMINI_API_KEY", None)
        env.pop("XAI_API_KEY", None)
        server = subprocess.Popen(["./run.sh"], cwd=clone, env=env, stdout=subprocess.PIPE, text=True)
        try:
            assert server.stdout is not None
            lines = []
            while not lines or "Ctrl-C" not in lines[-1]:
                line = server.stdout.readline()
                if not line:
                    sys.exit("./run.sh ended before it served the results page:\n" + "".join(lines))
                lines.append(line)
            out = "".join(lines).replace("Setting up (first run only)…\n", "")
            url = f"http://127.0.0.1:{PORT}/"
            with sync_playwright() as p:
                # full Chromium, not the headless shell: it has the built-in PDF viewer
                browser = p.chromium.launch(channel="chromium", executable_path=os.environ.get("CHROMIUM_PATH") or None)
                page = browser.new_page(viewport=SIZE)
                reel = Reel(page, frames)

                page.set_content(TERMINAL.format(out=""))
                reel.shot("One command checks every invoice in the folder", 2.5)
                page.set_content(TERMINAL.format(out=html.escape(out)))
                reel.shot("Each invoice is read, validated, approved by amount, and paid, held or rejected", 6.5)

                page.goto(url)
                reel.shot("The results page: 4 paid, 10 held for a person, 6 rejected", 4)
                page.get_by_test_id("queue").scroll_into_view_if_needed()
                page.evaluate("window.scrollBy(0, -130)")
                reel.shot("Every invoice in one table: where it stopped, and which team acts next", 4.5)
                page.get_by_test_id("tile-held").click()
                page.evaluate("window.scrollBy(0, -130)")
                reel.shot("Filter to the invoices that need a person", 3.5)

                page.locator("tr[data-file='invoice_1012.pdf'] td.why").click()
                page.wait_for_timeout(1200)
                reel.shot("Open one: the decision sits beside the original invoice", 5.5)
                for file, caption in (
                    ("invoice_1013.json", "Next, or the arrow keys, moves through the list one invoice at a time"),
                    ("invoice_1014.xml", "Billed in euros: held for Treasury to convert and confirm"),
                    ("invoice_1016.json", "WidgetC is not in the inventory database: held for Purchasing"),
                ):
                    page.get_by_test_id("reader-next").click()
                    page.wait_for_timeout(600)
                    assert page.evaluate("location.hash") == f"#card-{file}", page.evaluate("location.hash")
                    reel.shot(caption, 4)

                page.keyboard.press("Escape")
                page.get_by_test_id("f-outcome").select_option("rejected")
                open_card(page, "invoice_1003.txt")
                reel.shot("Rejected: unknown vendor, a product we do not buy, and pressure to wire money", 4.5)
                page.get_by_test_id("reader-next").click()
                page.wait_for_timeout(600)
                reel.shot("Rejected: SuperGizmo and MegaSprocket are unknown items", 4)

                page.goto(url)
                open_card(page, "invoice_1010.txt")
                form = page.locator(".inv[data-file='invoice_1010.txt']").get_by_test_id("resolve-form")
                form.get_by_test_id("by").fill("Dana Ortiz")
                form.get_by_test_id("note").fill("Rush order confirmed with Purchasing, PO 4471.")
                form.scroll_into_view_if_needed()
                reel.shot("On the same page, a reviewer approves or rejects it, with a name and a reason", 5.5)
                form.get_by_test_id("approve").click()
                page.wait_for_load_state()
                reel.shot("Before paying, it shows why it was held, the amount and the payee", 4.5)
                page.get_by_test_id("confirm-pay").click()
                page.wait_for_load_state()
                page.wait_for_timeout(600)
                reel.shot("Paid once, and the name and reason are kept in the audit trail", 5)
                browser.close()
        finally:
            server.terminate()
            server.wait()
        reel.write(OUT / "demo.mp4", OUT / "demo.gif")
    for f in ("demo.mp4", "demo.gif"):
        print(f"{OUT / f}  {(OUT / f).stat().st_size / 1e6:.1f} MB")


if __name__ == "__main__":
    main()
