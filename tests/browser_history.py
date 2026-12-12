"""Plan edits, identity isolation and independent demo undo. Only fictional data."""

import argparse
from pathlib import Path
import sys
import threading

from playwright.sync_api import expect, sync_playwright


def check(browser, server, width, output):
    context = browser.new_context(viewport={"width": width, "height": 860})
    errors, writes = [], []

    def restrict(route):
        url = route.request.url
        if (not url.startswith(server.origin + "/") or "/api/public/" in url or
                "/api/cloud/" in url and not url.endswith("/status")):
            errors.append("unexpected request")
            route.abort()
        else:
            if "/api/demo/" in url:
                writes.append(url.split("/")[-1])
            route.continue_()

    context.route("**/*", restrict)
    page = context.new_page()
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("dialog", lambda dialog: dialog.accept())
    page.set_default_timeout(4500)
    get = page.locator

    def capture(name):
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert get(".toolbar").evaluate("node => node.scrollWidth <= node.clientWidth")
        if output:
            page.screenshot(path=output / f"{name}-{width}.png")

    def take(field, side):
        get(f'[data-field="{field}"] [data-side="{side}"]').click()

    def step(n, total):
        expect(get("#position")).to_have_text(f"{n}/{total}" if total else "")
        for action, enabled in [("undo-edit", n > 0), ("redo-edit", n < total), ("open-history", total > 0)]:
            control = expect(get("#" + action))
            if enabled:
                control.to_be_enabled()
            else:
                control.to_be_disabled()

    def queue(selector):
        if width <= 1000:
            get("#toggle-queue").click()
        get(selector).click()
        expect(get("#comparison")).to_be_visible()

    def pick(a, b):
        get("#toggle-pair").click()
        get("#left-card").select_option(a)
        get("#right-card").select_option(b)
        get("#compare-button").click()
        expect(get("#comparison")).to_be_visible()

    def position():
        return get("#position").text_content()

    note = get('[data-field="NOTE"] .result')
    phones = get('[data-field="TEL"] .result')
    email = get('[data-field="EMAIL"] .result')
    first = "#evidence-list button >> nth=0"
    second = "#evidence-list button >> nth=1"
    try:
        page.goto(server.entry_url)
        get("#example").click()
        expect(get("#result-name")).to_have_text("Мира Лист")
        original = server.example.trial.raw
        step(0, 0)
        take("TEL", "left")
        take("EMAIL", "left")
        take("NOTE", "right")
        step(3, 3)
        take("NOTE", "right")
        step(3, 3)
        expect(phones).not_to_contain_text("0102")
        expect(email).not_to_contain_text("studio@")
        expect(note).not_to_contain_text("Звонить")
        expect(get("#export-hint")).to_contain_text("одна заметка")
        capture("three-edits")
        arrow = get('[data-field="NOTE"] [data-side="right"]')
        arrow.focus()
        page.keyboard.press("Meta+z")
        expect(arrow).to_be_focused()
        expect(arrow).to_be_in_viewport()
        page.keyboard.press("Meta+Shift+z")
        step(3, 3)
        get("#open-history").click()
        expect(get('[data-change="NOTE"] .before')).to_contain_text("Звонить")
        expect(get('[data-change="NOTE"] .after')).not_to_contain_text("Звонить")
        expect(get('[data-change="NOTE"] .after')).to_contain_text("Встреча")
        page.keyboard.press("Meta+z")
        assert position() == "3/3"
        get("#compare-start").check()
        expect(get("#step-changes .change")).to_have_count(3)
        expect(get('[data-change="TEL"] .before')).to_contain_text("Студия")
        expect(get('[data-change="TEL"] .after')).to_contain_text("Личный")
        capture("history")
        get("#earlier").click()
        expect(get("#history-step")).to_have_value("2")
        get("#later").focus()
        page.keyboard.press("Enter")
        expect(get("#history-step")).to_be_focused()
        expect(get("#history-step")).to_have_value("3")
        get("#history-step").select_option("1")
        get("#earlier").focus()
        page.keyboard.press("Enter")
        expect(get("#history-step")).to_be_focused()
        expect(get("#history-step")).to_have_value("0")
        page.keyboard.press("Escape")
        step(3, 3)
        get("#undo-edit").click()
        step(2, 3)
        expect(note).to_contain_text("Звонить")
        expect(note).to_contain_text("Встреча")
        expect(get("#export-hint")).to_have_text("")
        get("#redo-edit").click()
        step(3, 3)
        page.keyboard.press("Meta+z")
        step(2, 3)
        page.keyboard.press("Meta+Shift+z")
        step(3, 3)
        page.keyboard.press("Control+z")
        step(2, 3)
        page.keyboard.press("Control+y")
        step(3, 3)
        get("#open-history").click()
        get("#history-step").select_option("1")
        get("#go-step").click()
        step(1, 3)
        expect(email).to_contain_text("studio@")
        expect(phones).not_to_contain_text("0102")
        if width <= 1000:
            get("#toggle-queue").click()
        get("#search").fill("Лист")
        page.keyboard.press("Control+z")
        assert position() == "1/3"
        get("#search").fill("")
        if width <= 1000:
            get("#toggle-queue").click()
        queue(second)
        expect(get("#result-name")).to_have_text("Ян Лён")
        step(0, 0)
        queue(first)
        expect(get("#result-name")).to_have_text("Мира Лист")
        step(1, 3)
        expect(phones).not_to_contain_text("0102")
        take("TEL", "left")
        step(1, 3)
        take("ADR", "left")
        step(2, 2)
        expect(get('[data-field="ADR"] .result')).not_to_contain_text("Аллея")
        pick("demo:2", "demo:1")
        step(0, 0)
        take("NOTE", "right")
        step(1, 1)
        pick("demo:1", "demo:2")
        step(2, 2)
        expect(note).to_contain_text("Встреча")
        get("#suggest").click()
        step(3, 3)
        get("#undo-edit").click()
        step(2, 3)
        expect(phones).not_to_contain_text("0102")
        expect(get('[data-field="ADR"] .result')).not_to_contain_text("Аллея")
        get("#open-history").click()
        get("#restore-start").click()
        step(0, 3)
        expect(phones.locator(".field-value")).to_have_count(3)
        expect(phones).to_contain_text("Студия")
        expect(phones).to_contain_text("Личный")
        expect(note).to_contain_text("Звонить")
        expect(note).to_contain_text("Встреча")
        assert not writes and original == server.example.trial.raw
        get("#show-ledger").click()
        expect(get("#trial-apply")).to_be_visible()
        get("#back").click()
        page.keyboard.press("Control+Shift+z")
        step(1, 3)
        expect(get("#trial-apply")).to_be_hidden()
        get("#show-ledger").click()
        expect(get("#download")).to_be_visible()
        expect(get("#trial-apply")).to_be_hidden()
        get("#back").click()
        get("#undo-edit").click()
        step(0, 3)
        with page.expect_download() as saved:
            get("#export-button").click()
        raw = Path(saved.value.path()).read_bytes().replace(b"\r\n ", b"").decode()
        assert raw.count("TEL;") == 3 and "ext=42" in raw
        assert all(value in raw for value in ("Звонить", "Встреча", "X-ABLabel:Личный", "X-ABLabel:Студия"))
        queue("#enrich-list button")
        get('[data-fact-id="job"]').click()
        step(1, 1)
        get("#undo-edit").click()
        expect(get('[data-field="TITLE"]')).to_have_count(0)
        queue(first)
        step(0, 3)
        queue("#enrich-list button")
        step(0, 1)
        get("#redo-edit").click()
        expect(get('[data-field="TITLE"] .result')).to_contain_text("Куратор выставок")
        queue(second)
        expect(get("#result-name")).to_have_text("Ян Лён")
        get("#show-ledger").click()
        get("#trial-apply").click()
        expect(get("#trial-undo")).to_be_visible()
        expect(get("#result-name")).to_have_text("Ян Лён")
        step(0, 0)
        page.reload()
        expect(get("#trial-undo")).to_be_visible()
        expect(get("#result-name")).to_have_text("Ян Лён")
        page.keyboard.press("Meta+z")
        assert writes == ["plan", "plan", "apply"]
        assert original != server.example.trial.raw
        queue(first)
        expect(get("#result-name")).to_have_text("Мира Лист")
        expect(get("#trial-message")).to_contain_text("Ян Лён")
        get("#trial-undo").click()
        expect(get("#trial-undo")).to_be_hidden()
        expect(get("#left-card")).to_have_value("demo:3")
        expect(get("#right-card")).to_have_value("demo:4")
        expect(get("#result-name")).to_have_text("Ян Лён")
        queue(first)
        step(0, 0)
        assert original == server.example.trial.raw and writes[-1] == "undo"
        get("#exit-example").click()

        def load_file(label):
            sample = "".join(
                f"BEGIN:VCARD\r\nVERSION:3.0\r\nFN:{label}\r\nTEL:+1202555010{i}\r\nNOTE:Note {i}\r\nEND:VCARD\r\n"
                for i in range(2)
            )
            expect(get("#pick")).to_be_visible()
            get("#first-file").set_input_files({"name": "fixture.vcf", "mimeType": "text/vcard",
                                                 "buffer": sample.encode()})
            get("#sources-form [type=submit]").click()
            get("#left-card").select_option("file-1:1")
            get("#right-card").select_option("file-1:2")
            get("#compare-button").click()
            expect(get("#result-name")).to_have_text(label)

        load_file("Example One")
        step(0, 0)
        take("TEL", "right")
        step(1, 1)
        get("#save-draft").click()
        expect(get("#flash")).to_contain_text("Выбор сохранён")
        page.reload()
        expect(phones).to_contain_text("0101")
        step(0, 0)
        take("TEL", "left")
        get("#undo-edit").click()
        step(0, 1)
        expect(phones).to_contain_text("0101")
        get("#open-files").click()
        load_file("Example Two")
        step(0, 0)
        expect(phones).to_contain_text("0100")
        expect(phones).not_to_contain_text("0101")
        assert not errors, errors
        assert page.evaluate("!localStorage.length && !sessionStorage.length")
    except Exception:
        print("Local UI errors", errors, get("#flash").text_content(), flush=True)
        if output:
            page.screenshot(path=output / f"failure-{width}.png")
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
        for engine, width in ((pw.chromium, 1280), (pw.webkit, 390)):
            with ReviewServer(0, HTML.read_text(encoding="utf-8")) as server:
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                browser = engine.launch()
                try:
                    check(browser, server, width, args.screenshots)
                    print(engine.name, width, "history, isolation, second-pair undo passed", flush=True)
                finally:
                    browser.close()
                    server.shutdown()
                    thread.join()
