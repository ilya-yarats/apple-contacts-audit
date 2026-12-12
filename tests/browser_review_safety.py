"""Exercise the source boundary with only local, generated vCards and an offline server."""

import argparse
from pathlib import Path
import sys
import threading

from playwright.sync_api import expect, sync_playwright


def fixture(note, extra=""):
    rows = ("BEGIN:VCARD", "VERSION:3.0", "FN:Example Row", "UID:same-id", "TEL:+12025550123",
            "EMAIL:fixture@example.test", "NOTE:" + note, extra, "END:VCARD", "")
    return {"name": note + ".vcf", "mimeType": "text/vcard", "buffer": "\r\n".join(rows).encode()}


def review(engine, width, server, output):
    browser = engine.launch()
    context = browser.new_context(viewport={"width": width, "height": 820})
    errors = []

    def local(route):
        url = route.request.url
        if (not url.startswith(server.origin + "/") or "/api/public/" in url or
                "/api/cloud/" in url and not url.endswith("/status")):
            errors.append("unexpected request")
            route.abort()
        else:
            route.continue_()

    context.route("**/*", local)
    page = context.new_page()
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_default_timeout(4500)
    get = page.locator

    def pair(extra):
        expect(get("#pick")).to_be_visible()
        get("#first-file").set_input_files([fixture("Desk"), fixture("Personal", extra)])
        get("#sources-form [type=submit]").click()
        get("#left-card").select_option("file-1:1")
        get("#right-card").select_option("file-2:1")
        get("#compare-button").click()
        expect(get("#comparison")).to_be_visible()

    def downloaded():
        with page.expect_download() as download:
            get("#export-button").click()
        return Path(download.value.path()).read_bytes()

    try:
        page.goto(server.entry_url)
        pair("TITLE:Planner")
        result = get('[data-field="NOTE"] .result .field-value')
        expect(result).to_have_text("Desk")
        expect(get("#suggest")).to_be_hidden()
        assert b"Personal" not in downloaded()
        if output:
            result.scroll_into_view_if_needed()
            page.screenshot(path=output / f"separate-notes-{width}.png")
        get('[data-field="NOTE"] [data-side="both"]').click()
        expect(result).to_contain_text("Personal")
        # Hold the local request open while a keyboard undo arrives. No
        # previous step may be undone behind the exported snapshot.
        held = []
        page.route(server.origin + "/api/export", lambda route: held.append(route), times=1)
        with page.expect_download() as download:
            get("#export-button").click()
            expect(get("#undo-edit")).to_be_disabled()
            page.keyboard.press("Control+z")
            expect(result).to_contain_text("Personal")
            assert len(held) == 1
            held[0].continue_()
        assert br"Desk\n\nPersonal" in Path(download.value.path()).read_bytes()
        expect(get("#undo-edit")).to_be_enabled()
        get("#undo-edit").click()
        expect(result).to_have_text("Desk")
        assert b"Personal" not in downloaded()
        get("#redo-edit").click()
        expect(result).to_contain_text("Personal")
        get("#open-files").click()
        pair("NOTE;LANGUAGE=en:Annotated")
        expect(get('[data-field="NOTE"] [data-side="both"]')).to_have_count(0)
        expect(get("#export-hint")).to_contain_text("Сохраните оба исходника")
        get("#open-files").click()
        pair("item9.X-ABLabel:Unattached")
        expect(get("#warnings")).to_contain_text("без связанного поля")
        for button in ("export-button", "show-ledger", "save-draft"):
            expect(get("#" + button)).to_be_disabled()
        expect(get("#suggest")).to_be_hidden()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        if output:
            page.screenshot(path=output / f"unattached-{width}.png")
        assert not errors, errors
        print(engine.name, width, "separate sources, explicit notes, pending undo guard, annotated notes, blocked orphan export passed")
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
                    review(engine, width, server, args.screenshots)
                finally:
                    server.shutdown()
                    thread.join()
