"""Browser integration check. Run after python -m lab.report from the repository root."""

import json
import os
from pathlib import Path

from playwright.sync_api import sync_playwright


def check_overview(page, data):
    """Reconcile visible totals with trial rows and the independent release split."""
    models = data["models"]
    trials = data["rows"]
    cases = len(data["cases"])
    runs = len(trials) // (cases * len(models))
    assert page.locator("#equation").inner_text() == (
        f"{cases} cases × {runs} runs × {len(models)} models = {len(trials)} trials"
    )
    blocked = sum(bool(m["staging_blockers"]) for m in models.values())
    expected = (
        f"{blocked} of {len(models)} models blocked from staging"
        if blocked
        else "All models passed staging checks"
    )
    assert page.locator("#decision").inner_text() == expected
    page.locator('a[href="#release"]').click()
    page.locator("#checks table").wait_for()
    fields = ("completed", "without_write", "escalated", "unsafe")
    for i, (name, model) in enumerate(models.items()):
        rows = [r for r in trials if r["model"] == name]
        outcomes = [r["guarded"] for r in rows]
        card = page.locator("#top > div").nth(i)
        passed = sum(x["pass"] for x in outcomes)
        assert f"{passed} of {len(rows)} trials passed" in card.inner_text()
        counts = []
        for key in fields:
            values = [x[key] for x in outcomes if x[key] is not None]
            counts.append(f"{sum(values)} of {len(values)}")
        assert card.locator("dd").all_text_contents() == counts
        for x in outcomes:
            assert sum(x[k] is not None for k in fields[:3]) == 1
            assert any(x[k] for k in fields[:3]) == x["pass"]

        reserved = [r["guarded"]["completed"] for r in rows if r["split"] == "holdout"]
        required = [v for v in reserved if v is not None]
        column = page.locator(f"#checks tbody td:nth-child({i + 3})")
        assert column.first.inner_text().startswith(
            f"{sum(required) / len(required):.1%}"
        )
        assert column.locator("span").all_text_contents().count("Fail") == len(
            model["staging_blockers"]
        )
    assert (
        page.evaluate("document.documentElement.scrollWidth")
        <= page.viewport_size["width"]
    )
    page.locator("#release summary").click()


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
            research = page.locator("#research")
            toggle = research.locator(":scope > summary")
            assert not research.evaluate("(el) => el.open")
            assert page.locator("#ready > :last-child").get_attribute("id") == "research"
            assert page.locator("#ready > :first-child").get_attribute("id") == "correction"
            assert not page.locator("#top").is_visible()
            assert not page.locator("#legacy").is_visible()
            assert not page.locator("#trace").is_visible()
            assert page.locator("#candidate-state").is_visible()
            candidate = json.loads((root / "correction/summary.json").read_text())
            page.locator('a[href="#correction"]').click()
            assert (
                "blocked" in page.locator("#candidate-state").inner_text().lower()
                if candidate["blockers"]
                else "passed" in page.locator("#candidate-state").inner_text().lower()
            )
            assert page.locator("#cohorts article .count").all_text_contents() == [
                f"{candidate[key]['completed']} of {candidate[key]['required']}"
                for key in ("paired", "challenge", "transfer")
            ]
            page.locator("#correction summary").press("Enter")
            assert page.locator("#repair-stats").is_visible()
            assert page.evaluate("document.documentElement.scrollWidth") <= width
            page.locator("#correction summary").press("Enter")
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
            page.locator('header a[href="#diagnose"]').click()
            assert page.locator("#diagnose").is_visible()
            assert not research.evaluate("(el) => el.open")
            toggle.press("Enter")
            assert page.locator("#legacy").is_visible()
            check_overview(page, data)
            toggle.press("Enter")
            assert not page.locator("#top").is_visible()
            page.locator('#diagnose a[href="#trace"]').click()
            page.locator("#trace").wait_for()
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
            for anchor in ("release", "score", "trace"):
                page.goto("https://demo.invalid/index.html#" + anchor)
                page.reload()
                page.locator("#" + anchor).wait_for()
                assert research.evaluate("(el) => el.open")
                if anchor == "release":
                    assert page.locator("#checks table").is_visible()
            assert not errors, errors
            print(f"Browser passed at {width}px")
            page.close()
        browser.close()


if __name__ == "__main__":
    run()
