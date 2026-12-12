"""Run the single-file workflow on a generated book. Block any external requests."""

import argparse
import hashlib
from pathlib import Path
import sys
import threading

from playwright.sync_api import expect, sync_playwright


def check(engine, width, server, sample, output):
    browser = engine.launch()
    context = browser.new_context(viewport={"width": width, "height": 820})
    errors = []

    def route(request):
        url = request.request.url
        if (not url.startswith(server.origin + "/") or "/api/public/" in url or
                "/api/cloud/" in url and not url.endswith("/status")):
            errors.append("unexpected request")
            request.abort()
        else:
            request.continue_()

    context.route("**/*", route)
    page = context.new_page()
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_default_timeout(6000)
    get = page.locator
    original = sample.read_bytes()
    try:
        page.goto(server.entry_url)
        get("#first-file").set_input_files(sample)
        get("#sources-form [type=submit]").click()
        get("#left-card").select_option("file-1:1")
        get("#right-card").select_option("file-1:2")
        get("#compare-button").click()
        get("#show-ledger").click()
        expect(get("#ledger-warning")).to_contain_text("Без полей из B")
        get("#back").click()
        get("#suggest").click()
        get("#show-ledger").click()
        expect(get("#copy-info")).to_contain_text("12 → 11")
        expect(get("#summary")).to_contain_text("Студия")
        expect(get("#copy-apply")).to_be_visible()
        if output:
            page.screenshot(path=output / f"plan-{width}.png")
        page.on("dialog", lambda dialog: dialog.accept())
        get("#copy-apply").click()
        expect(get("#copy-status")).to_contain_text("11")
        expect(get("#copy-download")).to_be_enabled()
        page.reload()
        expect(get("#copy-download")).to_be_visible()
        expect(get("#copy-download")).to_be_enabled()
        with page.expect_download() as download:
            get("#copy-download").click()
        assert download.value.suggested_filename == "contacts-reviewed.vcf"
        current = Path(download.value.path()).read_bytes()
        assert current.count(b"BEGIN:VCARD") == 11
        assert current.count(b"urn:uuid:00000000-0000-4000-8000-000000000001") == 2
        assert current.count(b"00000000-0000-4000-8000-000000000002") == 0
        assert b"X-STUDIO-CODE:" in current and b"X-LOCAL-REF:" in current
        assert b"PHOTO;" in current
        assert current == server.local.raw
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        if output:
            page.screenshot(path=output / f"copy-{width}.png")
        get("#copy-undo").click()
        expect(get("#copy-bar")).to_be_hidden()
        expect(get("#right-card")).to_have_value("file-1:2")
        expect(get("#comparison")).to_be_visible()
        assert server.local.raw == original == sample.read_bytes()
        assert not errors, errors
        print(engine.name, width, "12->11->12; group, reload, export, undo OK", hashlib.sha256(original).hexdigest()[:12])
    finally:
        context.close()
        browser.close()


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
        for engine, width in ((pw.chromium, 1280), (pw.webkit, 390)):
            with ReviewServer(0, HTML.read_text(encoding="utf-8")) as server:
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    check(engine, width, server, args.skill / "assets/synthetic.vcf", args.screenshots)
                finally:
                    server.shutdown()
                    thread.join()
