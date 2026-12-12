"""Exercise the normal entry, isolated example and file replacement without private data."""

import argparse
from pathlib import Path
import sys
import threading

from playwright.sync_api import expect, sync_playwright


def fixture(name, body):
    return {"name": name, "mimeType": "text/vcard", "buffer": (
        "BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Oak Test\r\n" + body + "\r\nEND:VCARD\r\n"
    ).encode()}


def check(browser, server, width, output):
    context = browser.new_context(viewport={"width": width, "height": 820})
    errors = []

    def local(route):
        if not route.request.url.startswith(server.origin + "/"):
            errors.append("unexpected external request")
            return route.abort()
        route.continue_()

    context.route("**/*", local)
    page = context.new_page()
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_default_timeout(5000)
    get = page.locator

    def capture(name):
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        if output:
            page.screenshot(path=output / f"{name}-{width}.png")

    try:
        page.goto(server.entry_url)
        expect(get("#example")).to_be_visible()
        expect(get("#workspace")).to_be_hidden()
        expect(get("#cloud-setup")).to_be_hidden()
        assert server.example is None and server.books is None
        capture("start")
        get("#example").click()
        expect(get("#result-name")).to_have_text("Мира Лист")
        expect(get("#sources-panel")).to_be_hidden()
        capture("app")
        if width <= 1000:
            get("#toggle-queue").click()
        get("#search").fill("рек")
        expect(get(".queue-button:visible")).to_have_count(1)
        get("#search").fill("")
        if width <= 1000:
            get("#toggle-queue").click()
        get("#more").click()
        expect(get('[data-field="X-STUDIO-CODE"]')).to_be_visible()
        get("#show-ledger").click()
        expect(get("#summary")).to_contain_text("Студия")
        get("#trial-apply").click()
        expect(get("#trial-undo")).to_be_visible()
        assert server.books is None
        get("#exit-example").click()
        expect(get("#example")).to_be_visible()
        expect(get("#trial-bar")).to_be_hidden()
        expect(get("#sources-panel")).not_to_contain_text("Мира")
        assert server.books is None
        files = [fixture("a.vcf", "TEL:+12025550100\r\nNOTE:First"),
                 fixture("b.vcf", "TEL:+12025550100\r\nNOTE:Second\r\nADR:;;Test road;;;;")]
        get("#first-file").set_input_files(files[0])
        get("#source-options summary").click()
        get("#first-count").fill("17")
        get("#second-file").set_input_files(files[1])
        expect(get("#first-count")).to_have_value("17")
        get("#second-count").fill("1")
        get("#second-scope").fill("other")
        get("#picked button").first.click()
        expect(get("#first-count")).to_have_value("1")
        expect(get("#first-scope")).to_have_value("other")
        get("#picked button").click()
        get("#drop").evaluate("""(target, files) => {
          const transfer = new DataTransfer();
          for (const file of files) transfer.items.add(new File([file.data], file.name, {type:"text/vcard"}));
          target.dispatchEvent(new DragEvent('drop', {bubbles:true, dataTransfer:transfer}));
        }""", [{"name": file["name"], "data": file["buffer"].decode()} for file in files])
        expect(get("#picked button")).to_have_count(2)
        get("#first-count").fill("1")
        get("#second-count").fill("1")
        capture("import")
        get("#sources-form [type=submit]").click()
        expect(get("#left-card")).to_be_visible()
        capture("pick")
        get("#left-card").select_option("file-1:1")
        get("#right-card").select_option("file-2:1")
        get("#compare-button").click()
        expect(get("#result-name")).to_have_text("Oak Test")
        expect(get("#workspace")).not_to_contain_text("Мира")
        note = get('[data-field="NOTE"] .result')
        get('[data-field="NOTE"] [data-side="both"]').click()
        expect(note).to_contain_text("First")
        expect(note).to_contain_text("Second")
        get('[data-field="ADR"] [data-side="right"]').click()
        get("#save-draft").click()
        expect(get("#flash")).to_contain_text("Выбор сохранён")
        get('[data-field="NOTE"] [data-side="left"]').click()
        expect(get("#export-hint")).to_contain_text("одна заметка")
        get("#show-ledger").click()
        expect(get("#ledger-warning")).to_be_visible()
        expect(get("#trial-apply")).to_be_hidden()
        page.keyboard.press("Escape")
        page.reload()
        expect(note).to_contain_text("Second")
        expect(get('[data-field="ADR"] .result')).to_contain_text("Test road")
        get("#open-files").click()
        expect(get("#example")).to_be_hidden()
        get("#cancel-files").click()
        expect(get("#result-name")).to_have_text("Oak Test")
        with page.expect_download() as saved:
            get("#show-ledger").click()
            get("#download").click()
        raw = Path(saved.value.path()).read_bytes()
        assert all(item in raw for item in (b"First", b"Second", b"Test road"))
        assert b"example.test" not in raw and server.example.trial.applied
        page.goto(server.origin + "/example")
        expect(get("#trial-undo")).to_be_visible()
        get("#exit-example").click()
        expect(get("#result-name")).to_have_text("Oak Test")
        server.load([("new", files[0]["buffer"], 1)])
        get("#show-ledger").click()
        expect(get("#flash")).to_contain_text("другой вкладке")
        expect(get("#picked")).to_be_hidden()
        expect(get("#pick")).to_be_visible()
        assert not errors, errors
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
        args.screenshots.mkdir(exist_ok=True, parents=True)
    with sync_playwright() as pw:
        for engine, width in ((pw.chromium, 1280), (pw.webkit, 390)):
            with ReviewServer(0, HTML.read_text(encoding="utf-8")) as server:
                worker = threading.Thread(target=server.serve_forever, daemon=True)
                worker.start()
                browser = engine.launch()
                try:
                    check(browser, server, width, args.screenshots)
                    print(engine.name, width, "workspace passed, zero external requests", flush=True)
                finally:
                    browser.close()
                    server.shutdown()
                    worker.join()
