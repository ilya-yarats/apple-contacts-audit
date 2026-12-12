"""An isolated, reversible exercise on the bundled fictional book only."""

import base64
from hashlib import sha256
from pathlib import Path
import secrets

from audit_vcards import parse_cards
from merge_cards import _fold_line, load_books, merge_vcard
from review_fields import one_card, uid


SAMPLE = Path(__file__).resolve().parents[1] / "assets" / "synthetic.vcf"
PROFILE = "https://directory.example.test/team/ori-7"
PROFILE_NAME = "Ори Маяк"
AVATAR = (
    "iVBORw0KGgoAAAANSUhEUgAAADAAAAAwCAIAAADYYG7QAAAAoklEQVR4nO3WsQ2AMAwEwMzHXMzCboxARWgQ"
    "RSCxPw5JrJe+fp2+scO6bEMldBcQRBBBBBkVncc+BOhypOkDeqXUs0BQUQObXICEGsxEkDlIpQFM8y9EkKk"
    "JaPYCkpiwWkfXPpWZ9Pj9GAm6M9YtAzRakwIEa1QmEaiSomJNCDLUSEwFkLmmaMqBGmnyJoJgUFNNxkQQQW"
    "1AP2i+TJMsRNCTCIYdRTAUiXKkAAAAAElFTkSuQmCC"
)


def demo_facts(card):
    if card.name != PROFILE_NAME or [p.value for p in card.fields.get("URL", ())] != [PROFILE]:
        return []
    base = {"eligible": True, "source_url": PROFILE, "checked_at": "2026-12-12",
            "detail": "Пример из вымышленного каталога «Маяк» · совпали имя и адрес профиля."}
    return [{**base, "id": "job", "field": "TITLE", "value": "Куратор выставок"},
            {**base, "id": "org", "field": "ORG", "value": "Галерея Маяк"},
            {**base, "id": "portrait", "field": "PHOTO", "value": PROFILE + "/avatar.png",
             "author": "Демо", "license": "CC0", "detail": "Учебная пиктограмма · Демо · CC0"}]


def demo_photo(url):
    if url != PROFILE + "/avatar.png":
        raise ValueError("Unknown sample image.")
    return "image/png", base64.b64decode(AVATAR, validate=True)


def _encoded(lines):
    return b"\r\n".join(_fold_line(line) for line in ["BEGIN:VCARD", *lines, "END:VCARD"]) + b"\r\n"


def _index(raw):
    cards = load_books([("demo", raw, None)]).cards
    result = {uid(card): card for card in cards.values()}
    if len(cards) != len(result):
        raise ValueError("The rehearsal book contains duplicate IDs.")
    return result


def _composition(raw, books, left, right, result):
    """Replace a pair in the disposable copy and redirect group references."""
    a, b = uid(books.cards[left]), uid(books.cards[right])
    old_member, new_member = "urn:uuid:" + b, "urn:uuid:" + a
    old = _index(raw)
    records, moved = [], []
    lines = raw.splitlines(keepends=True)
    starts = [i - 1 for i, _ in parse_cards(raw)] + [len(lines)]
    for (key, card), start, end in zip(old.items(), starts, starts[1:]):
        if key == b:
            continue
        if key == a:
            records.append(_encoded([p.line for p in one_card(result).properties] + ["UID:" + a]))
            continue
        members = [p for p in card.properties if p.name in {"MEMBER", "X-ADDRESSBOOKSERVER-MEMBER"}]
        changed = {id(p) for p in members if p.value == old_member}
        if not changed:
            records.append(b"".join(lines[start:end]))
            continue
        moved.append(card.name)
        group = [p.line for p in card.properties if id(p) not in changed]
        if all(p.value != new_member for p in members):
            group.append(next(p.header for p in members if id(p) in changed) + ":" + new_member)
        records.append(_encoded(group))
    after = b"".join(records)
    fresh = _index(after)
    if (set(fresh) != set(old) - {b} or
            [p.line for p in fresh[a].properties if p.name != "UID"] !=
            [p.line for p in one_card(result).properties]):
        raise ValueError("Failed to verify the proposed book.")
    return after, moved


class TrialBook:
    def __init__(self):
        self.raw = SAMPLE.read_bytes()
        self.pending = self.applied = self.undone = None

    def review_pair(self):
        """The retained card keeps its index in both supported rehearsal pairs."""
        if self.applied:
            return self.applied[3][0], None
        if self.undone:
            return self.undone[3]
        return "demo:1", "demo:2"

    def prepare(self, books, left, right, result, defaults):
        if self.applied or (left, right) not in {("demo:1", "demo:2"), ("demo:3", "demo:4")}:
            raise ValueError("Репетиция доступна для первых двух пар исходной демо-книги.")
        if books.scopes["demo"]["sha256"] != sha256(self.raw).hexdigest():
            raise ValueError("Книга изменилась. Откройте новое сравнение.")
        if result != merge_vcard(books, left, right, defaults):
            raise ValueError("Для репетиции сохраните все уникальные поля кнопкой «Собрать без потерь».")
        after, groups = _composition(self.raw, books, left, right, result)
        token = secrets.token_urlsafe(18)
        self.pending = (token, self.raw, after, (left, right))
        return {"id": token, "before": len(books.cards), "after": len(books.cards) - 1,
                "groups": groups, "before_sha256": sha256(self.raw).hexdigest(),
                "after_sha256": sha256(after).hexdigest()}, _index(after)[uid(books.cards[left])]

    def transition(self, action, token, confirmed):
        if confirmed is not True or action not in {"apply", "undo"}:
            raise ValueError("Подтвердите выбранное действие отдельно.")
        undo = action == "undo"
        previous = self.undone if undo else self.applied
        if previous and previous[0] == token and self.raw == previous[1 if undo else 2]:
            return False
        plan = self.applied if undo else self.pending
        if not plan or plan[0] != token or self.raw != plan[2 if undo else 1]:
            raise ValueError("План устарел. Изменения не внесены.")
        self.raw = plan[1 if undo else 2]
        self.pending = None
        self.applied, self.undone = (None, plan) if undo else (plan, None)
        return True
