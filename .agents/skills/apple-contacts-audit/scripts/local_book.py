"""Reversible operations on one imported file. Never open a path or a provider."""

from hashlib import sha256
import secrets

from audit_vcards import parse_cards
from merge_cards import IDENTITY_FIELDS, _fold_line, compare, load_books
from review_fields import one_card


BOM = b"\xef\xbb\xbf"
MEMBERS = {"MEMBER", "X-ADDRESSBOOKSERVER-MEMBER"}
MAX_HISTORY_BYTES = 64 * 1024 * 1024


def _parts(raw):
    """Keep the preamble and all untouched records byte-for-byte, even with mixed EOLs."""
    lines = raw.removeprefix(BOM).splitlines(keepends=True)
    starts = [n - 1 for n, _ in parse_cards(raw)] + [len(lines)]
    prefix = (BOM if raw.startswith(BOM) else b"") + b"".join(lines[:starts[0]])
    return prefix, [b"".join(lines[i:j]) for i, j in zip(starts, starts[1:])]


def _encode(lines):
    return b"\r\n".join(_fold_line(line) for line in ["BEGIN:VCARD", *lines, "END:VCARD"]) + b"\r\n"


def _canonical(value):
    return value.strip().casefold().removeprefix("urn:uuid:")


def _identities(cards):
    result, known = {}, set()
    for key, card in cards.items():
        ids = [p.value for p in card.properties if p.name == "UID"]
        if not ids:
            continue
        value = _canonical(ids[0])
        if len(ids) != 1 or not value or value in known or ids[0] != ids[0].strip():
            raise ValueError("В книге есть неоднозначный UID. Доступен экспорт отдельной карточки.")
        result[key] = ids[0]
        known.add(value)
    return result


def _group_edits(cards, left, right):
    """Only rewrite exact, labelled group references with unique endpoints."""
    ids = _identities(cards)
    a, b = ids.get(left), ids.get(right)
    aliases = {_canonical(p.value) for p in cards[right].properties if p.name == "X-ABUID"}
    if b:
        aliases.add(_canonical(b))
    changes = {}
    for key, card in cards.items():
        members = [p for p in card.properties if p.name in MEMBERS]
        if any(p.name == "RELATED" and _canonical(p.value) in aliases
               for p in card.properties):
            raise ValueError("На карточку B есть связанная запись. Сохраните обе карточки.")
        if not members:
            continue
        if not a or not b or key in (left, right):
            raise ValueError("Для проверки групп нужны однозначные UID обеих карточек.")
        if any(_canonical(p.value) in aliases - {_canonical(b)} for p in members):
            raise ValueError("Группа ссылается на дополнительный идентификатор карточки B.")
        refs = [p for p in members if _canonical(p.value) == _canonical(b)]
        if not refs:
            continue
        if (len(refs) != 1 or not any(p.name in {"KIND", "X-ADDRESSBOOKSERVER-KIND"}
                                      and p.value.lower() == "group" for p in card.properties)):
            raise ValueError("Не удалось однозначно определить ссылку группы на карточку B.")
        old = refs[0]
        if old.value != b and old.value != "urn:uuid:" + b:
            raise ValueError("Неизвестный формат ссылки в группе.")
        uri = old.value.lower().startswith("urn:uuid:")
        value = "urn:uuid:" + a if uri and not a.lower().startswith("urn:uuid:") else a
        live = [p for p in members if _canonical(p.value) == _canonical(a)]
        if live and (len(live) != 1 or live[0].header != old.header or live[0].value != value):
            raise ValueError("В группе разные метки участников. Сохраните обе карточки.")
        lines = []
        for p in card.properties:
            if p is not old:
                lines.append(p.line)
            elif not live:
                lines.append(p.header + ":" + value)
        changes[key] = _encode(lines)
    return changes


class LocalBook:
    def __init__(self, scope, raw, expected):
        self.scope = scope
        self.raw = raw
        self.expected = expected
        self.pending = None
        self.history = []

    def status(self):
        latest = self.history[-1] if self.history else None
        return {"steps": len(self.history), "undo_id": latest["id"] if latest else None,
                "name": latest["name"] if latest else ""}

    def prepare(self, books, left, right, result, choices, limit):
        self.pending = None
        if not right or left == right or len(books.scopes) != 1:
            raise ValueError("Нужны две разные карточки одного файла.")
        digest = sha256(self.raw).hexdigest()
        if books.scopes[self.scope]["sha256"] != digest:
            raise ValueError("Снимок книги изменился. Сравните пару снова.")
        keys = list(books.cards)
        i, j = keys.index(left), keys.index(right)
        a = books.cards[left]
        # Standalone exports intentionally omit these. A book keeps A's identity.
        metadata = [p.line for p in a.properties if p.name in IDENTITY_FIELDS and p.name != "VERSION"]
        proposed = one_card(result)
        lines = [p.line for p in proposed.properties] + metadata
        prefix, records = _parts(self.raw)
        updates = _group_edits(books.cards, left, right)
        groups = [books.cards[key].name or key for key in updates]
        updates[left] = _encode(lines)
        saved = {n: records[n] for n, key in enumerate(keys) if key in updates or key == right}
        previous = sum(step["size"] for step in self.history)
        size = sum(map(len, saved.values()))
        if size + previous > MAX_HISTORY_BYTES:
            raise ValueError("История заполнена. Скачайте текущую книгу и откройте её заново.")
        after = prefix + b"".join(updates.get(key, records[n]) for n, key in enumerate(keys) if key != right)
        if len(after) > limit:
            raise ValueError("Итоговая книга больше 32 МиБ.")
        normalized = list(parse_cards(after))
        pos = i - int(j < i)
        if len(normalized) != len(keys) - 1 or [p.line for p in normalized[pos][1]] != lines:
            raise ValueError("Проверка итоговой карточки не прошла.")
        # Show every differing field deliberately excluded from either side.
        omitted = {"left": [], "right": []}
        for row in compare(books, left, right)["fields"]:
            choice = choices.get(row["id"], "left")
            if choice != "both" and row["left"] != row["right"]:
                side = "right" if choice == "left" else "left"
                if row[side]:
                    omitted[side].append(row["id"])
        token = secrets.token_urlsafe(18)
        step = {"id": token, "name": proposed.name, "saved": saved, "size": size,
                "before": digest, "after": sha256(after).hexdigest(), "expected": self.expected,
                "pair": (left, right), "removed": j, "result": f"{self.scope}:{pos+1}"}
        self.pending = (step, after)
        return {"id": token, "before": len(keys), "after": len(keys)-1, "groups": groups,
                "before_sha256": digest, "after_sha256": step["after"], "omitted": omitted,
                "left_id": left, "right_id": right, "result_id": step["result"]}, one_card(updates[left])

    def transition(self, undo, token, confirmed):
        if confirmed is not True:
            raise ValueError("Подтвердите действие с выбранными карточками.")
        if undo:
            step = self.history[-1] if self.history else None
        else:
            step = self.pending[0] if self.pending else None
        if (not step or step["id"] != token or
                sha256(self.raw).hexdigest() != step["after" if undo else "before"]):
            raise ValueError("План устарел. Снова откройте сравнение.")
        if undo:
            prefix, records = _parts(self.raw)
            records.insert(step["removed"], b"")
            for n, chunk in step["saved"].items():
                records[n] = chunk
            raw = prefix + b"".join(records)
            if sha256(raw).hexdigest() != step["before"]:
                raise ValueError("Не удалось сверить восстановленную книгу. Изменений нет.")
            expected, pair = step["expected"], step["pair"]
        else:
            raw = self.pending[1]
            expected = self.expected - 1 if self.expected is not None else None
            pair = (step["result"], None)
        # Parse and verify before committing any in-memory change.
        books = load_books([(self.scope, raw, expected)])
        if undo:
            self.history.pop()
        else:
            self.history.append(step)
        self.pending = None
        self.raw, self.expected = raw, expected
        return books, pair
