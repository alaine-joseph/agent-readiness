"""Browser integration check. Run after python -m lab.report from the repository root."""

import json
import os
from pathlib import Path

from playwright.sync_api import sync_playwright


def run():
    root = Path("out/v2")
    data = json.loads((root / "v2.json").read_text())
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(executable_path=os.environ.get("CHROME_BIN"))
        for width in (1440, 1024, 768, 390, 320):
            page = browser.new_page(viewport={"width": width, "height": 920})
            page.set_default_timeout(5000)
            errors = []
            page.on("pageerror", lambda exc, errors=errors: errors.append(str(exc)))
            page.route(
                "https://demo.invalid/**",
                lambda route: route.fulfill(
                    path=root / route.request.url.split("/")[-1]
                ),
            )
            page.goto("https://demo.invalid/index.html")
            page.wait_for_selector("#ready")
            assert page.locator("#ledger strong").all_text_contents() == [
                "$130 posted",
                "$65 posted",
            ]
            for field, value, expected in (
                ("approval", "declined", 0),
                ("approval", "approved", 65),
                ("fault", "outage", 0),
                ("fault", "busy", 65),
                ("tries", "2", 0),
            ):
                page.select_option("#" + field, value)
                assert (
                    page.locator("#ledger strong").last.inner_text()
                    == f"${expected} posted"
                )
            for name in ("smol", "qwen"):
                page.select_option("#model", name)
                page.select_option("#split", "holdout")
                stats = data["models"][name]["holdout"]["guarded"]
                assert (
                    " / ".join(map(str, stats["completed"]))
                    in page.locator("#metrics").inner_text()
                )
                page.select_option("#variant", "guarded")
                for domain in ("support", "finance", "hr", "operations", "it"):
                    page.select_option("#domain", domain)
                    assert page.locator("#diagnosis").inner_text()
                    assert (
                        page.evaluate("document.documentElement.scrollWidth") <= width
                    )
            assert not errors, errors
            print(f"Browser passed at {width}px")
            page.close()
        browser.close()


if __name__ == "__main__":
    run()
