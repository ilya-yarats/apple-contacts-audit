"""Exercise the actual demo, optionally from an unpacked candidate. No external requests."""

import argparse
from pathlib import Path
import sys
import threading

from playwright.sync_api import expect, sync_playwright


def check(browser, server, width, output):
    context = browser.new_context(viewport={"width": width, "height": 980})
    events = []

    def restrict(route):
        url = route.request.url
        if not url.startswith(server.origin + "/") or "/api/public/search" in url or "/api/cloud/" in url and not url.endswith("/status"):
            events.append("unexpected request")
            route.abort()
        else:
            route.continue_()

    context.route("**/*", restrict)
    page = context.new_page()
    page.on("pageerror", lambda error: events.append(str(error)))
    page.on("dialog", lambda dialog: dialog.accept())
    page.set_default_timeout(4500)
    try:
        page.goto(server.entry_url)
        get = page.locator
        expect(get("#queue-title")).to_have_text("Вероятные дубли · 2")
        expect(get("#unnamed-list button")).to_have_count(1)
        expect(get("#enrich-list button")).to_have_count(1)
        expect(get("#open-setup")).to_be_hidden()
        expect(get("#sources-panel")).to_be_hidden()
        expect(get("#lookup-form")).to_be_hidden()
        note = get('[data-field="NOTE"] .result')
        expect(note).to_contain_text("Звонить после")
        expect(note).to_contain_text("Встреча в среду")
        expect(get('[data-field="TEL"] .result .field-value')).to_have_count(3)
        get(".result .miniphoto").evaluate("(image) => image.decode()")
        if width > 560:
            x = [get('[data-field="NOTE"] .' + s).bounding_box()["x"] for s in ("left", "result", "right")]
            assert x[0] < x[1] < x[2]
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        if output:
            page.screenshot(path=output / f"review-{width}.png", full_page=True)
        get('[data-field="NOTE"] [data-side="left"]').click()
        expect(note).not_to_contain_text("Встреча")
        get("#suggest").click()
        expect(note).to_contain_text("Встреча")
        get("#show-ledger").click()
        expect(get("#summary")).to_contain_text("Встреча в среду")
        if output:
            page.screenshot(path=output / f"plan-{width}.png")
        get("#raw summary").click()
        expect(get("#retained")).to_contain_text("X-STUDIO-CODE")
        expect(get("#ledger-info")).to_contain_text("12 → 11")
        expect(get("#retained")).to_contain_text("UID")
        get("#back").click()
        get('[data-field="ADR"] [data-side="left"]').click()
        expect(get("#trial-apply")).to_be_hidden()
        get("#suggest").click()
        get("#show-ledger").click()
        get("#trial-apply").click()
        expect(get("#trial-message")).to_contain_text("11 записей")
        expect(note).to_contain_text("Встреча")
        page.reload()
        get("#trial-undo").click()
        expect(get("#flash")).to_contain_text("восстановлена")
        expect(get("#queue-title")).to_have_text("Вероятные дубли · 2")
        if width <= 1000:
            get("#toggle-queue").click()
        get("#evidence-list button").filter(has_text="общий номер").click()
        expect(get("#match-reason")).to_contain_text("общий номер")
        expect(get("#suggest")).to_be_hidden()
        if width <= 1000:
            get("#toggle-queue").click()
        get("#unnamed-list button").click()
        expect(note).to_contain_text("Код выдачи")
        expect(get("#export-button")).to_be_disabled()
        if width <= 1000:
            get("#toggle-queue").click()
        get("#enrich-list button").click()
        expect(get("#facts")).to_contain_text("directory.example.test")
        expect(get("#facts")).to_contain_text("2026-12-12")
        get("#facts .action").click()
        get("#facts img").evaluate("(image) => image.decode()")
        for field in ("org", "job", "portrait"):
            get(f'[data-fact-id="{field}"]').click()
        expect(get('[data-field="TITLE"] .result')).to_contain_text("Куратор выставок")
        if output:
            page.screenshot(path=output / f"evidence-{width}.png", full_page=True)
        with page.expect_download() as pending:
            get("#export-button").click()
        exported = Path(pending.value.path()).read_bytes().replace(b"\r\n ", b"").decode()
        assert "TITLE:Куратор выставок" in exported and "PHOTO;ENCODING" in exported
        assert exported.count(".X-CONTACTS-SOURCE") == 3 and "NOTE:Знакомство" in exported
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert not events, events
    except Exception:
        print("Browser errors:", events, "UI:", get("#flash").text_content(), flush=True)
        raise
    finally:
        context.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--skill", type=Path,
                        default=Path(__file__).resolve().parents[1] / ".agents/skills/apple-contacts-audit")
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    sys.path.insert(0, str(args.skill / "scripts"))
    from review_server import HTML, ReviewServer
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        for engine, width in ((pw.chromium, 1440), (pw.webkit, 390)):
            with ReviewServer(0, HTML.read_text(encoding="utf-8"), mode="demo") as server:
                worker = threading.Thread(target=server.serve_forever, daemon=True)
                worker.start()
                browser = engine.launch()
                try:
                    check(browser, server, width, args.screenshots)
                    print(engine.name, width, "demo passed, zero external requests", flush=True)
                finally:
                    browser.close()
                    server.shutdown()
                    worker.join()
