#!/usr/bin/env python3
"""Run the local two-card vCard review interface."""

import argparse
import base64
import binascii
from hashlib import sha256
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import secrets
import threading

from review_queue import queues, pair_reason, preserving_choices, profile_ids
from local_book import LocalBook
from trial_book import TrialBook, demo_facts, demo_photo
from merge_cards import compare, inventory, load_books, merge_vcard
from icloud_contacts import CloudConnectionSetup, ICloudContacts, ICloudSetupError
import public_sources
from review_fields import (
    apply_facts, check_imported_target, diff, field_signature, one_card, reviewed_update, uid,
)


MAX_VCARD_BYTES = 32 * 1024 * 1024
MAX_REQUEST_BYTES = 4 * ((MAX_VCARD_BYTES + 2) // 3) + 4096
SCOPE = re.compile(r"[a-z][a-z0-9-]{0,39}", re.ASCII)
COOKIE_NAME = "contacts_review_session"
HTML = Path(__file__).resolve().parents[1] / "assets" / "merge_review.html"
DEMO_WRITES = {"/api/demo/apply", "/api/demo/undo"}
DEMO_PLAN = "/api/demo/plan"
BOOK_PLAN = "/api/book/plan"
BOOK_WRITES = {"/api/book/apply", "/api/book/undo"}
BOOK_EXPORT = "/api/book/export"
ROUTES = {BOOK_PLAN, BOOK_EXPORT, *BOOK_WRITES, *DEMO_WRITES, DEMO_PLAN, "/api/preview", "/api/sources", "/api/resume", "/api/compare", "/api/export", "/api/draft",
          "/api/public/search", "/api/public/person", "/api/public/photo", "/api/cloud/status", "/api/cloud/prepare",
          "/api/cloud/apply", "/api/cloud/undo", "/api/cloud/books", "/api/cloud/connect",
          "/api/cloud/disconnect", "/api/cloud/load"}


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def parse_sources(payload):
    sources = payload.get("sources")
    if not isinstance(sources, list) or not 1 <= len(sources) <= 2:
        raise ValueError("Choose one or two vCard exports.")
    result = []
    seen = set()
    total = 0
    for source in sources:
        if not isinstance(source, dict):
            raise ValueError("Invalid source.")
        scope, encoded, expected = (source.get(key) for key in
                                    ("scope", "vcard_base64", "expected_count"))
        if not isinstance(scope, str) or not SCOPE.fullmatch(scope) or scope in seen:
            raise ValueError("Use distinct lowercase source labels (e.g. icloud, work).")
        if expected is not None and (type(expected) is not int or not 0 <= expected <= 10 ** 12 - 1):
            raise ValueError("The expected count must be a non-negative whole number.")
        if not isinstance(encoded, str):
            raise ValueError("A vCard export is required.")
        try:
            data = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error):
            raise ValueError("The file payload is invalid.") from None
        total += len(data)
        if total > MAX_VCARD_BYTES:
            raise ApiError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Exports must total at most 32 MiB.")
        seen.add(scope)
        result.append((scope, data, expected))
    return result


class ReviewSession:
    """One book, its selections and its own confirmation state."""

    def __init__(self, mode):
        if mode not in {"demo", "offline", "connected"}:
            raise ValueError("Invalid review mode.")
        self.mode = mode
        self.trial = TrialBook() if mode == "demo" else None
        self.lock = threading.Lock()
        self.local = None
        self.books = None
        self.snapshot_id = None
        self.live_resource = None
        self.cloud = ICloudContacts.from_env() if mode == "connected" else ICloudContacts()
        self.connection_setup = CloudConnectionSetup()
        self.plans = set()
        self.receipts = set()
        self.prepared_selection = None
        self.reset_facts(None)
        if self.trial:
            self.reload_trial()

    def reload_trial(self):
        self.load([("demo", self.trial.raw, 11 if self.trial.applied else 12)])
        left, right = self.trial.review_pair()
        self.pair = (left, right)
        self.selection = {"left_id": left, "right_id": right, "choices": {}, "fact_ids": []}

    def trial_action(self, path, payload):
        action = path.rsplit("/", 1)[-1]
        changed = self.trial.transition(action, payload.get("id"), payload.get("confirmed"))
        if changed:
            self.reload_trial()
        left, right = self.trial.review_pair()
        return {"changed": changed, "snapshot": self.snapshot(), "left_id": left, "right_id": right}

    def reset_facts(self, pair):
        self.plans.clear()
        self.prepared_selection = None
        if self.trial:
            self.trial.pending = None
        if self.local:
            self.local.pending = None
        self.pair = pair
        self.people = {}
        self.person = None
        self.facts = {}
        self.photos = {}
        self.selection = None

    def photo(self, url):
        if self.trial:
            return demo_photo(url)
        if self.mode != "connected":
            raise ValueError("Public lookups are disabled.")
        if url not in self.photos:
            self.photos[url] = public_sources.fetch_photo(url)
        return self.photos[url]

    def switch_account(self, adapter):
        self.cloud = adapter
        self.receipts.clear()
        self.reset_facts(None)
        if self.live_resource:
            self.books = self.snapshot_id = self.live_resource = None
        return self.cloud.status()

    def snapshot(self):
        lists = queues(self.books)
        if self.trial:
            lists["enrich"] = [{"ids": [key], "reason": "demo_profile", "details": ["TITLE", "ORG", "PHOTO"]}
                               for key, card in self.books.cards.items() if demo_facts(card)]
        return {**inventory(self.books), "snapshot_id": self.snapshot_id, "queues": lists,
                "local": self.local.status() if self.local else None,
                "undo_id": self.trial.applied[0] if self.trial and self.trial.applied else None,
                "undo_card": self.trial.review_pair()[0] if self.trial and self.trial.applied else None,
                "live_card_id": "icloud:1" if self.live_resource else None}

    def load(self, sources, resource=None):
        sources = list(sources)
        books = load_books(sources)
        self.local = LocalBook(*sources[0]) if self.mode == "offline" and len(sources) == 1 else None
        self.books = books
        self.file_drafts = {}
        self.snapshot_id = secrets.token_urlsafe(18)
        self.live_resource = resource
        self.reset_facts(None)
        self.receipts.clear()
        return self.snapshot()

    def change_copy(self, path, payload):
        books, pair = self.local.transition(path.endswith("/undo"), payload.get("id"), payload.get("confirmed"))
        self.books = books
        self.file_drafts = {}
        self.snapshot_id = secrets.token_urlsafe(18)
        self.reset_facts(pair)
        left, right = pair
        self.selection = {"left_id": left, "right_id": right, "choices": {}, "fact_ids": []}
        return {"snapshot": self.snapshot(), "left_id": left, "right_id": right}

    def load_cloud_contact(self, payload):
        incoming = payload.get("incoming")
        files = parse_sources({"sources": [incoming]}) if incoming is not None else []
        if files and files[0][0] == "icloud":
            raise ValueError("Use a different scope label for the incoming file.")
        resource, raw, _etag = self.cloud.find_contact(payload.get("name"))
        uid(one_card(raw))
        if len(raw) + sum(len(data) for _, data, _ in files) > MAX_VCARD_BYTES:
            raise ApiError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "The contact and export must total at most 32 MiB.")
        return self.load([("icloud", raw, 1), *files], resource)

    def cloud_plan(self, payload, left, result, touched):
        mode = payload.get("mode")
        request_key = (self.snapshot_id, self.selection, mode, payload.get("resource"))
        if self.prepared_selection and request_key == self.prepared_selection[0]:
            return self.prepared_selection[1]
        self.plans.clear()
        self.prepared_selection = None
        target = None
        if mode == "update":
            resource = payload.get("resource")
            opened_from_book = left.id == "icloud:1" and bool(self.live_resource)
            if opened_from_book:
                if resource and resource != self.live_resource:
                    raise ValueError("The resource differs from the contact loaded from iCloud.")
                resource = self.live_resource
            if not resource:
                resource = self.cloud.resolve_uid(uid(left))
            raw, etag = self.cloud.read(resource)
            target = one_card(raw)
            result = reviewed_update(left, raw, result, touched)
            if not opened_from_book:
                check_imported_target(left, target)
            plan = self.cloud.prepare(result, resource=resource, expected_etag=etag)
        elif mode == "create" and not payload.get("resource"):
            plan = self.cloud.prepare(result)
        else:
            raise ValueError("Choose whether to create a contact or update an exact existing one.")
        self.plans.add(plan["id"])
        card = one_card(result)
        preview = {**plan, "plan_id": plan["id"], "name": card.name, "changes": diff(target, card)}
        self.prepared_selection = (request_key, preview)
        return preview

    def dispatch(self, path, payload):
        with self.lock:
            if path not in ROUTES:
                raise ValueError("Unknown review command.")
            if path == "/api/cloud/status":
                status = {**self.cloud.status(), "review_mode": self.mode}
                if self.mode != "connected":
                    status.update(modes=[], message="iCloud is disabled in local mode.")
                return status
            if self.trial and path in DEMO_WRITES:
                return self.trial_action(path, payload)
            if path.startswith("/api/demo/") and not self.trial:
                raise ValueError("Rehearsals require the bundled demo.")
            if self.trial and path == "/api/sources":
                raise ValueError("The demo uses only its built-in book.")
            if self.mode != "connected" and (path.startswith("/api/cloud/") or
                    path.startswith("/api/public/") and not (self.trial and path == "/api/public/photo")):
                raise ValueError("External actions disabled in local mode.")
            if path == "/api/cloud/disconnect":
                self.connection_setup.cancel()
                return self.switch_account(ICloudContacts())
            if path in {"/api/cloud/books", "/api/cloud/connect"}:
                if self.cloud.status()["configured"]:
                    raise ValueError("Disconnect the current address book first.")
                if path == "/api/cloud/books":
                    books = self.connection_setup.start(payload.get("user"), payload.get("password"))
                    return {"books": books}
                return self.switch_account(self.connection_setup.finish(payload.get("book_id")))
            if path == "/api/resume":
                if self.books is None:
                    return {}
                return {"snapshot": self.snapshot(),
                        "selection": self.selection, "person": self.person, "facts": list(self.facts.values())}
            if path == "/api/sources":
                return self.load(parse_sources(payload))
            if path == "/api/cloud/load":
                return self.load_cloud_contact(payload)
            if self.books is None or payload.get("snapshot_id") != self.snapshot_id:
                raise ApiError(HTTPStatus.CONFLICT, "Load the exports and compare the current cards again.")
            if path.startswith("/api/book/") and not self.local:
                raise ValueError("Для слияния откройте один файл в локальном режиме.")
            if path in BOOK_WRITES:
                return self.change_copy(path, payload)
            if path == BOOK_EXPORT:
                return self.local.raw
            if path == "/api/cloud/apply":
                token = payload.get("plan_id")
                if not isinstance(token, str) or token not in self.plans:
                    raise ValueError("Review the cloud plan in this session first.")
                saved = self.cloud.commit(token)
                self.receipts.add(saved["receipt"])
                return {**saved, "receipt_id": saved["receipt"], "message": "Карточка повторно прочитана в iCloud."}
            if path == "/api/cloud/undo":
                token = payload.get("receipt_id")
                if not isinstance(token, str) or token not in self.receipts:
                    raise ValueError("Choose a receipt from this review.")
                return {**self.cloud.rollback(token), "message": "Откат подтверждён чтением iCloud."}
            left, right = payload.get("left_id"), payload.get("right_id") or None
            if (not isinstance(left, str) or left not in self.books.cards or
                    right is not None and (not isinstance(right, str) or right not in self.books.cards or left == right)):
                raise ValueError("Select an existing contact and optionally a second one.")
            if self.live_resource and left != "icloud:1":
                raise ValueError("Keep the contact loaded from iCloud on the left.")
            if self.local and path != "/api/compare":
                self.local.pending = None
            if self.pair != (left, right):
                if path == "/api/preview":
                    raise ApiError(HTTPStatus.CONFLICT, "Сравнение изменилось. Снова откройте пару.")
                self.reset_facts((left, right))
                if self.mode == "offline":
                    self.selection = self.file_drafts.get(self.pair)
            if path == "/api/compare":
                result = compare(self.books, left, right)
                result["reason"] = pair_reason(self.books, left, right)
                if self.mode == "offline" and self.pair in self.file_drafts:
                    result["saved_choices"] = self.file_drafts[self.pair]["choices"]
                if result["can_export"] and result["reason"] in {"likely", "same_data"}:
                    defaults, conflicts = preserving_choices(
                        result["fields"], different_sources=result["left"]["scope"] != result["right"]["scope"])
                    if conflicts:
                        result["unresolved"] = conflicts
                    else:
                        result["suggested"] = defaults
                if self.trial and not right:
                    facts = demo_facts(self.books.cards[left])
                    self.facts = {item["id"]: item for item in facts}
                    result["demo_facts"] = facts
                for field in result["fields"]:
                    field["different"] = field["left"] != field["right"]
                    if field["id"] == "PHOTO":
                        for side in ("left", "right"):
                            for item in field[side]:
                                item["fingerprint"] = sha256(item["value"].encode()).hexdigest()[:12]
                                if self.trial and item["value"].startswith("iVBORw0KGgo"):
                                    item["preview"] = "data:image/png;base64," + item["value"]
                                item["value"] = "[photo]" if item["value"].strip() else ""
                return result
            if path == "/api/public/search":
                self.reset_facts((left, right))
                people = public_sources.search_people(payload.get("query"))
                self.people = {item["id"]: item for item in people}
                return {"people": people}
            if path == "/api/public/person":
                person_id = payload.get("person_id")
                if not isinstance(person_id, str) or person_id not in self.people:
                    raise ValueError("Select a person from this search first.")
                linked = profile_ids(self.books.cards[left])
                if linked and linked != {person_id}:
                    raise ValueError("The profile conflicts with the link on the selected card.")
                self.plans.clear()
                self.prepared_selection = None
                self.facts, self.photos, self.person, self.selection = {}, {}, None, None
                facts = public_sources.get_evidence(person_id)
                self.person = self.people[person_id]
                self.facts = {item["id"]: item for item in facts}
                return {"facts": facts}
            if path == "/api/public/photo":
                key = payload.get("fact_id")
                fact = self.facts.get(key) if isinstance(key, str) else None
                if not fact or fact["field"] != "PHOTO" or not fact.get("eligible"):
                    raise ValueError("Select a photo from the current person's evidence.")
                mime, content = self.photo(fact["value"])
                return {"mime": mime, "base64": base64.b64encode(content).decode("ascii")}
            choices = payload.get("choices")
            if not isinstance(choices, dict):
                raise ValueError("Choose the field values first.")
            fact_ids = payload.get("fact_ids", [])
            if not isinstance(fact_ids, list) or len(fact_ids) > 4 or any(
                    not isinstance(key, str) or key not in self.facts for key in fact_ids):
                raise ValueError("Select facts from the current person's evidence.")
            if fact_ids and not self.trial and (
                    not self.person or payload.get("verified_person_id") != self.person["id"]):
                raise ValueError("Verify this profile against independent evidence beyond a name first.")
            if self.trial:
                self.trial.pending = None
            base = merge_vcard(self.books, left, right, choices or {"NAME": "left"})
            result = apply_facts(base, [self.facts[key] for key in fact_ids], self.photo)
            selection = {"left_id": left, "right_id": right, "choices": dict(choices), "fact_ids": list(fact_ids)}
            if fact_ids and self.person:
                selection["verified_person_id"] = self.person["id"]
            if path not in {"/api/preview", BOOK_PLAN}:
                self.selection = selection
            if self.prepared_selection and self.prepared_selection[0][1] != selection:
                self.plans.clear()
                self.prepared_selection = None
            if path == "/api/export":
                return result
            source = self.books.cards[left]
            proposed = one_card(result)
            candidates = {field for field, side in choices.items() if side != "left"}
            candidates.update(self.facts[key]["field"] for key in fact_ids)
            touched = {field for field in candidates
                       if field_signature(source, field) != field_signature(proposed, field)}
            if path in {"/api/draft", "/api/preview", DEMO_PLAN, BOOK_PLAN}:
                if path == BOOK_PLAN:
                    plan, proposed = self.local.prepare(
                        self.books, left, right, result, choices, MAX_VCARD_BYTES)
                    plan["reason"] = pair_reason(self.books, left, right)
                if path == DEMO_PLAN:
                    fields = compare(self.books, left, right)["fields"]
                    defaults, conflicts = preserving_choices(fields)
                    if conflicts:
                        raise ValueError("Сначала проверьте конфликтующие поля.")
                    plan, proposed = self.trial.prepare(self.books, left, right, result, defaults)
                retained = [{"header": p.header, "value": p.value if p.name not in {"PHOTO", "KEY", "SOUND", "LOGO"}
                             else "SHA-256 · " + sha256(p.value.encode()).hexdigest()[:12]}
                            for p in proposed.properties]
                if path in {DEMO_PLAN, BOOK_PLAN}:
                    return {**plan, "retained": retained}
                if path == "/api/draft" and self.mode == "offline":
                    self.file_drafts[self.pair] = selection
                return {"name": proposed.name, "retained": retained,
                        "changes": [item for item in diff(source, proposed) if item["field"] in touched],
                        "selection": selection}
            return self.cloud_plan(payload, source, result, touched)


class ReviewServer(ReviewSession, ThreadingHTTPServer):
    def __init__(self, port, template, *, mode="offline"):
        ReviewSession.__init__(self, mode)
        self.example = None
        ThreadingHTTPServer.__init__(self, ("127.0.0.1", port), ReviewHandler)
        self.authority = f"127.0.0.1:{self.server_port}"
        self.origin = f"http://{self.authority}"
        self.session = secrets.token_urlsafe(32)
        self.entry_path = "/open/" + secrets.token_urlsafe(32)
        self.entry_url = self.origin + self.entry_path
        self.nonce = secrets.token_urlsafe(24)
        self.page = template.replace("__REVIEW_NONCE__", self.nonce).encode("utf-8")
        # Browsers share cookies across ports, including other open reviews.
        self.cookie_name = f"{COOKIE_NAME}_{self.server_port}"

    def example_session(self):
        with self.lock:
            if self.example is None:
                self.example = ReviewSession("demo")
            return self.example

    def server_close(self):
        if hasattr(self, "connection_setup"):
            self.connection_setup.cancel()
        super().server_close()


class ReviewHandler(BaseHTTPRequestHandler):
    server_version = "AppleContactsAudit"
    sys_version = ""

    def setup(self):
        self.request.settimeout(15)
        super().setup()

    def log_message(self, format, *args):
        pass

    def respond(self, status, body, content_type, headers=()):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            f"default-src 'none'; script-src 'nonce-{self.server.nonce}'; "
            "style-src 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; "
            "base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
        )
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def respond_json(self, status, value):
        self.respond(status, json.dumps(value).encode("utf-8"), "application/json; charset=utf-8")

    def accepted_host(self):
        return self.headers.get_all("Host") == [self.server.authority]

    def do_GET(self):
        if not self.accepted_host():
            self.respond_json(HTTPStatus.FORBIDDEN, {"error": "Open the local address printed by the server."})
        elif secrets.compare_digest(self.path.encode(), self.server.entry_path.encode()):
            cookie = f"{self.server.cookie_name}={self.server.session}; HttpOnly; SameSite=Strict; Path=/"
            self.respond(HTTPStatus.SEE_OTHER, b"", "text/plain", [("Set-Cookie", cookie), ("Location", "/")])
        elif self.path != "/" and not (self.path == "/example" and self.server.mode == "offline"):
            self.respond_json(HTTPStatus.NOT_FOUND, {"error": "Page not found."})
        elif not self.has_session():
            self.respond_json(HTTPStatus.FORBIDDEN, {"error": "Open the private link printed by the server."})
        else:
            self.respond(HTTPStatus.OK, self.server.page, "text/html; charset=utf-8")

    def has_session(self):
        cookies = SimpleCookie()
        try:
            cookies.load(self.headers.get("Cookie", ""))
        except CookieError:
            return False
        session = cookies.get(self.server.cookie_name)
        return session is not None and secrets.compare_digest(session.value.encode(), self.server.session.encode())

    def request_json(self):
        if not self.accepted_host() or self.headers.get_all("Origin") != [self.server.origin]:
            raise ApiError(HTTPStatus.FORBIDDEN, "Open the local review page to use this command.")
        if not self.has_session():
            raise ApiError(HTTPStatus.FORBIDDEN, "Reopen the review page.")
        if self.headers.get_content_type() != "application/json":
            raise ApiError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "JSON request required.")
        headers = self.headers.get_all("Content-Length", [])
        if (self.headers.get("Transfer-Encoding") or len(headers) != 1
                or not re.fullmatch(r"[0-9]{1,9}", headers[0])):
            raise ApiError(HTTPStatus.BAD_REQUEST, "Invalid request length.")
        length = int(headers[0])
        if self.path in {"/api/cloud/books", "/api/cloud/connect"} and length > 4096:
            raise ApiError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "The account setup request is too large.")
        if length > MAX_REQUEST_BYTES:
            raise ApiError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Exports must total at most 32 MiB.")
        try:
            payload = json.loads(self.rfile.read(length))
        except (ValueError, RecursionError) as error:
            raise ValueError("Invalid request data.") from error
        if not isinstance(payload, dict):
            raise ValueError("Invalid request data.")
        return payload

    def do_POST(self):
        example = self.server.mode == "offline" and self.path.startswith("/example/api/")
        path = self.path.removeprefix("/example") if example else self.path
        if path not in ROUTES:
            self.respond_json(HTTPStatus.NOT_FOUND, {"error": "Command not found."})
            return
        try:
            payload = self.request_json()
            session = self.server.example_session() if example else self.server
            result = session.dispatch(path, payload)
        except ApiError as error:
            self.respond_json(error.status, {"error": str(error)})
        except ICloudSetupError as error:
            self.respond_json(HTTPStatus.BAD_REQUEST, {"error": str(error), "code": error.code})
        except ValueError as error:
            self.respond_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
        except TimeoutError:
            self.respond_json(HTTPStatus.REQUEST_TIMEOUT, {"error": "The local request timed out."})
        else:
            if isinstance(result, bytes):
                filename = "contacts-reviewed.vcf" if path == BOOK_EXPORT else "merged-contact.vcf"
                self.respond(HTTPStatus.OK, result, "text/vcard; charset=utf-8",
                             [("Content-Disposition", f'attachment; filename="{filename}"')])
            else:
                self.respond_json(HTTPStatus.OK, result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=0, help="Local port, random by default")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--demo", action="store_true", help="Rehearse in memory on the bundled fictional book")
    modes.add_argument("--connected", action="store_true", help="Enable explicit Wikimedia and iCloud actions")
    parser.add_argument("--open", action="store_true", help="Open the private link in your default browser")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    try:
        server = ReviewServer(args.port, HTML.read_text(encoding="utf-8"),
                              mode="demo" if args.demo else "connected" if args.connected else "offline")
    except OSError as error:
        parser.exit(1, f"Unable to start local review: {error.strerror}\n")
    with server:
        if args.open:
            import webbrowser
            webbrowser.open(server.entry_url)
        print(f"Open {server.entry_url} in your browser. Press Ctrl+C to close.", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
