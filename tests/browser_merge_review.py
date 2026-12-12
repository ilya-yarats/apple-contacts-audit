"""Optional browser gate. Run directly with Playwright Chromium and WebKit installed.

The real service handles uploads, comparisons, selected public facts, drafts and
downloads. Wikimedia lookups and the CardDAV transport use deterministic fixtures.
The gate blocks external browser requests.
"""

from pathlib import Path
import base64
import sys
import tempfile
import threading
from unittest.mock import patch
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / ".agents/skills/apple-contacts-audit"
sys.path.insert(0, str(SKILL / "scripts"))
from review_server import HTML, ReviewServer, public_sources
from test_icloud_contacts import BOOK, FakeBook, ICloudContacts


FACT = {
    "id": "test-employer", "field": "ORG", "value": "Example Institute", "label": "Работодатель",
    "source_url": "https://www.wikidata.org/wiki/Q1#P108", "detail": "Synthetic evidence",
    "checked_at": "2026-11-20", "eligible": True,
}


def check_connection_form(browser, server):
    context = browser.new_context()
    page = context.new_page()
    connected = False
    calls = []
    errors = []
    discovery_errors = [
        ("authentication", "Apple не приняла данные входа"),
        ("provider_format", "неожиданный ответ от iCloud"),
        (None, "Не удалось получить книги."),
    ]
    remaining_errors = [code for code, _ in discovery_errors]
    page.on("pageerror", lambda error: errors.append(str(error)))

    def local_setup(route):
        nonlocal connected
        path = urlsplit(route.request.url).path
        if not route.request.url.startswith(server.origin + "/"):
            raise AssertionError("Unexpected external request")
        if path == "/api/cloud/status":
            route.fulfill(json={"review_mode": "connected", "configured": connected, "book_host": "fixture", "book_path": "/demo/"})
        elif path == "/api/cloud/books":
            assert route.request.post_data_json == {"user": "demo@example.test", "password": "fictional-secret"}
            if remaining_errors:
                code = remaining_errors.pop(0)
                calls.append("failed")
                route.fulfill(status=400, json={"error": "Provider exposed fictional-secret", "code": code})
            else:
                calls.append("books")
                route.fulfill(json={"books": [{"id":"demo-id", "name":"Demo book"}]})
        elif path == "/api/cloud/connect":
            assert route.request.post_data_json == {"book_id": "demo-id"}
            calls.append("connect")
            connected = True
            route.fulfill(json={"configured": True, "book_host":"fixture", "book_path":"/demo/"})
        elif path == "/api/cloud/disconnect":
            connected = False
            calls.append("disconnect")
            route.fulfill(json={"configured": False})
        else:
            route.continue_()

    try:
        context.route("**/*", local_setup)
        page.goto(server.entry_url + "#icloud")
        expect(page.locator("#setup-body")).to_be_visible()
        expect(page.locator("#workspace")).to_be_hidden()
        password = page.locator("#app-password")
        expect(password).to_have_attribute("type", "password")
        expect(password).to_have_attribute("autocomplete", "new-password")
        for _, next_message in discovery_errors:
            page.locator("#apple-user").fill("demo@example.test")
            password.fill("   fictional-secret   ")
            page.locator("#discover-books").click()
            expect(password).to_have_value("")
            note = page.locator("#setup-note")
            expect(note).to_have_attribute("aria-live", "polite")
            expect(note).to_contain_text(next_message)
            expect(note).not_to_contain_text("fictional-secret")
            expect(page.locator("#book-form")).to_be_hidden()
        for attempt in range(2):
            page.locator("#apple-user").fill("demo@example.test")
            password.fill("fictional-secret")
            page.locator("#discover-books").click()
            expect(password).to_have_value("")
            expect(page.locator("#book-form")).to_be_visible()
            if attempt == 0:
                page.locator("#dismiss-setup").click()
                expect(page.locator("#setup-body")).to_be_hidden()
                page.locator("#open-setup").click()
        page.locator("#book-id").select_option("demo-id")
        page.locator("#connect-book").click()
        expect(page.locator("#setup-status")).to_contain_text("fixture/demo/")
        expect(page.locator("#credential-form")).to_be_hidden()
        page.locator("#dismiss-setup").click()
        assert calls == ["failed"] * len(discovery_errors) + ["books", "disconnect", "books", "connect"]
        page.locator("#open-setup").click()
        page.locator("#disconnect-book").click()
        expect(page.locator("#credential-form")).to_be_visible()
        expect(page.locator("#setup-status")).to_contain_text("не подключён")
        assert not errors
        assert page.evaluate("sessionStorage.length === 0 && localStorage.length === 0")
        assert "fictional-secret" not in page.locator("body").inner_text()
    finally:
        context.close()


def check_live_contact(browser, server):
    source = b"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:fixture-target\r\nFN:Live Example\r\nNOTE:Keep\r\nEND:VCARD\r\n"
    another = b"BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Other\r\nADR:;;Example Street;;;;\r\nEND:VCARD\r\n"
    fake = server.cloud.transport
    fake.edit("live.vcf", source)

    def lookup(name):
        if name != "Live Example":
            raise ValueError("Expected one exact match")
        return "live.vcf", *fake.cards["live.vcf"]

    context = browser.new_context()
    try:
        with patch.object(server.cloud, "find_contact", side_effect=lookup):
            page = context.new_page()
            page.goto(server.entry_url)
            page.locator("#cloud-record").evaluate("(panel) => { panel.open = true; }")
            page.locator("#exact-name").fill("Live Example")
            page.locator("#cloud-record-form button").click()
            expect(page.locator("#left-card")).to_have_value("icloud:1")
            expect(page.locator("#left-card")).to_be_disabled()
            expect(page.locator("#result-name")).to_have_text("Live Example")
            expect(page.locator("#cloud-mode")).to_have_value("update")
            page.reload()
            expect(page.locator("#result-name")).to_have_text("Live Example")
            page.locator("#cloud-record summary").click()
            page.locator("#incoming-file").set_input_files({"name":"right.vcf", "mimeType":"text/vcard", "buffer":another})
            page.locator("#exact-name").fill("Live Example")
            page.locator("#cloud-record-form button").click()
            expect(page.locator("#right-card")).to_have_value("incoming:1")
            page.get_by_role("button", name="Взять справа · Адрес").click()
            page.locator("#cloud-panel summary").click()
            expect(page.locator("#resource-label")).to_be_hidden()
            page.locator("#cloud-prepare").click()
            expect(page.locator("#plan-title")).to_contain_text("Обновить контакт Live Example")
            expect(page.locator("#plan-title")).to_contain_text("live.vcf")
            page.locator("#cloud-confirm").click()
            expect(page.locator("#cloud-status")).to_contain_text("повторно прочитана в iCloud")
            updated = fake.cards["live.vcf"][0]
            for field in (b"FN:Live Example", b"ADR:;;Example Street", b"UID:fixture-target", b"NOTE:Keep"):
                assert field in updated
            page.on("dialog", lambda dialog: dialog.accept())
            page.locator("#cloud-undo").click()
            expect(page.locator("#cloud-status")).to_contain_text("Откат подтверждён")
            assert fake.cards["live.vcf"][0] == source
            page.locator("#cloud-record summary").click()
            page.locator("#exact-name").fill("Ambiguous Name")
            page.locator("#cloud-record-form button").click()
            expect(page.locator("#cloud-record-status")).to_contain_text("one exact match")
            expect(page.locator("#result-name")).to_have_text("Live Example")
    finally:
        context.close()


def run_case(browser, server, width):
    context = browser.new_context(viewport={"width": width, "height": 900})
    page = context.new_page()
    errors = []
    network = []
    requests = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("dialog", lambda dialog: dialog.accept())

    def route_request(route):
        url = route.request.url
        if not url.startswith(server.origin + "/"):
            network.append(url)
            route.abort()
            return
        path = urlsplit(url).path
        if route.request.method != "POST":
            route.continue_()
            return
        data = route.request.post_data_json
        requests.append((path, data))
        route.continue_()

    try:
        context.route("**/*", route_request)
        page.goto(server.entry_url)
        sample = (ROOT / "public/examples/contacts.vcf").read_bytes().replace(
            b"FN:Alex Example", b"UID:synthetic-left\nFN:Alex Example")
        expect(page.locator("#pick")).to_be_visible()
        expect(page.locator("#pick")).to_be_enabled()
        page.locator("#first-file").set_input_files({"name": "contacts.vcf", "mimeType": "text/vcard", "buffer": sample})
        first = sample.partition(b"END:VCARD")[0] + b"END:VCARD\n"
        server.cloud.transport.edit("existing.vcf", first)
        page.locator("#sources-form button[type=submit]").click()
        page.locator("#left-card").select_option("file-1:1")
        page.locator("#right-card").select_option("file-1:3")
        page.locator("#compare-button").click()
        address = page.locator('[data-field="ADR"]')
        address.get_by_role("button", name="Взять справа · Адрес").click()
        expect(address.locator(".result")).to_contain_text("100 Example Street")
        expect(page.locator("#result-name")).to_have_text("Alex Example")
        if width > 560:
            positions = [address.locator("." + side).bounding_box()["x"] for side in ("left", "result", "right")]
            assert positions[0] < positions[1] < positions[2], positions
        else:
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        with page.expect_download() as got:
            page.locator("#export-button").click()
        vcard = Path(got.value.path()).read_text()
        assert "FN:Alex Example" in vcard and "100 Example Street" in vcard and "Alexander" not in vcard

        page.locator("#public-panel summary").click()
        page.locator("#lookup-query").fill("Alex Public Example")
        page.locator("#lookup-form button").click()
        page.locator("#identities button").click()
        expect(page.locator("#facts .fact-pick")).to_have_count(0)
        page.locator("#verify-profile").check()
        expect(page.locator("#facts .fact-pick")).to_have_count(2)
        assert not any(path == "/api/public/photo" for path, _ in requests)
        assert page.locator("#facts img").count() == 0
        page.get_by_role("button", name="Посмотреть фото").click()
        portrait = page.locator("#facts img")
        expect(portrait).to_have_attribute("alt", "Портрет из профиля Alex Example")
        portrait.evaluate("(image) => image.decode()")
        assert portrait.get_attribute("src").startswith("data:image/png;base64,")
        page.get_by_role("button", name="Скрыть фото").click()
        expect(portrait).to_have_count(0)
        page.locator('[data-fact-id="test-employer"]').click()
        expect(page.locator('[data-field="ORG"] .result')).to_contain_text(FACT["value"])
        source = page.locator('[data-field="ORG"] .result a')
        expect(source).to_have_attribute("href", FACT["source_url"])
        expect(source).to_have_attribute("rel", "noopener noreferrer")
        assert not any(path == "/api/cloud/apply" for path, _ in requests)
        assert [data["query"] for path, data in requests if path == "/api/public/search"] == ["Alex Public Example"]

        with page.expect_download() as got:
            page.locator("#export-button").click()
        enriched = Path(got.value.path()).read_text()
        assert "ORG:Example Institute" in enriched and "Past employer" not in enriched
        page.locator("#save-draft").click()
        expect(page.locator("#flash")).to_contain_text("Выбор сохранён")
        page.reload()
        expect(page.locator("#result-name")).to_have_text("Alex Example")
        expect(page.locator('[data-field="ADR"] .result')).to_contain_text("100 Example Street")
        expect(page.locator('[data-field="ORG"] .result')).to_contain_text(FACT["value"])
        expect(page.locator("#cloud-plan")).to_be_hidden()
        page.locator("#public-panel summary").click()
        page.locator("#cloud-panel summary").click()
        page.locator("#cloud-prepare").click()
        expect(page.locator("#plan-changes")).to_contain_text("Example Institute")
        assert next(data for path, data in requests if path == "/api/cloud/prepare")["fact_ids"] == ["test-employer"]
        page.locator('[data-fact-id="test-employer"]').click()
        expect(page.locator("#cloud-plan")).to_be_hidden()
        expect(page.locator('[data-field="ORG"]')).to_have_count(0)
        page.locator('[data-fact-id="test-employer"]').click()
        page.locator("#cloud-mode").select_option("update")
        expect(page.locator("#resource-label")).to_be_visible()
        page.locator("#cloud-resource").fill("existing.vcf")
        page.locator("#cloud-prepare").click()
        expect(page.locator("#plan-title")).to_contain_text("existing.vcf")
        expect(page.locator("#plan-changes")).to_contain_text("Example Institute")
        page.locator("#cloud-cancel").click()
        assert not any(path == "/api/cloud/apply" for path, _ in requests)
        assert not server.cloud.transport.writes
        page.locator("#cloud-mode").select_option("create")
        page.locator("#cloud-prepare").click()
        server.cloud.transport.slow = True
        page.locator("#cloud-confirm").click()
        expect(page.locator("#cloud-status")).to_contain_text("Номер операции")
        expect(page.locator("#cloud-plan")).to_be_visible()
        page.locator("#cloud-confirm").click()
        approvals = [data["plan_id"] for path, data in requests if path == "/api/cloud/apply"]
        assert len(approvals) == 2 and approvals[0] == approvals[1]
        expect(page.locator("#cloud-status")).to_contain_text("повторно прочитана в iCloud")
        saved = server.cloud.transport.writes
        assert len(saved) == 1 and saved[0][2]["If-None-Match"] == "*"
        assert b"ORG:Example Institute" in saved[0][3]
        page.locator("#cloud-undo").click()
        expect(page.locator("#cloud-status")).to_contain_text("Откат подтверждён")
        assert len(saved) == 2 and saved[1][0] == "DELETE"
        assert list(server.cloud.transport.cards) == ["existing.vcf"]
        page.locator("#toggle-pair").click()
        page.locator("#right-card").select_option("")
        page.locator("#compare-button").click()
        expect(page.locator("#result-name")).to_have_text("Alex Example")
        expect(page.locator('[data-field="ORG"]')).to_have_count(0)
        assert not network and not errors, (network, errors)
    finally:
        context.close()


if __name__ == "__main__":
    person = {"id": "Q1", "label": "Alex Example", "description": "Test profile", "url": "https://www.wikidata.org/wiki/Q1"}
    photo = {**FACT, "id": "portrait", "field": "PHOTO", "value": "https://upload.wikimedia.org/example.png",
             "detail": "Synthetic photo, synthetic credit"}
    png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a9aoAAAAASUVORK5CYII=")
    facts = [FACT, {**FACT, "id": "expired", "value": "Past employer", "eligible": False}, photo]
    with (patch.object(ICloudContacts, "from_env", side_effect=ICloudContacts),
          patch.object(public_sources, "search_people", return_value=[person]),
          patch.object(public_sources, "get_evidence", return_value=facts),
          patch.object(public_sources, "fetch_photo", return_value=("image/png", png)),
          sync_playwright() as playwright):
        for engine, width in ((playwright.chromium, 1350), (playwright.webkit, 390)):
            with (tempfile.TemporaryDirectory() as tmp,
                  ReviewServer(0, HTML.read_text(encoding="utf-8"), mode="connected") as server):
                server.cloud = ICloudContacts(BOOK, "fixture", "fixture", Path(tmp) / "journal", FakeBook())
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                browser = engine.launch()
                try:
                    check_connection_form(browser, server)
                    run_case(browser, server, width)
                    check_live_contact(browser, server)
                    print(engine.name, width, "passed", flush=True)
                finally:
                    browser.close()
                    server.shutdown()
                    thread.join()
