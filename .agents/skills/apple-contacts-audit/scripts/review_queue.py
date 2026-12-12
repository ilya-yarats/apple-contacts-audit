"""Compact, explainable review queues. A signal never authorizes a write."""

from collections import defaultdict
import re

from audit_vcards import display_text, name_key


def _individual(card):
    return not any(p.name in {"KIND", "X-ADDRESSBOOKSERVER-KIND"} and
                   p.value.strip().lower() != "individual" for p in card.properties)


def _structured(card):
    return {name_key(display_text(p.value, structured=True))
            for p in card.fields.get("NAME", ()) if p.name == "N"} - {""}


def classify(left, right, signals):
    if not left.name.strip() or not right.name.strip():
        return "missing_name"
    if "same_payload" in signals:
        return "same_data"
    names = name_key(left.name) == name_key(right.name)
    a, b = _structured(left), _structured(right)
    if a and b and a != b:
        return "conflict"
    if names and "email" in signals and "international_phone" in signals:
        return "likely"
    if "international_phone" in signals:
        return "shared_phone"
    if "email" in signals:
        return "shared_email"
    return "namesakes"


def profile_ids(card):
    return {p.value.rsplit("/", 1)[-1] for p in card.fields.get("URL", ())
            if re.fullmatch(r"https://www\.wikidata\.org/wiki/Q[1-9][0-9]*", p.value)}


def queues(books):
    people = {key: c for key, c in books.cards.items() if _individual(c)}
    pairs = defaultdict(set)
    groups = []
    for signal in books.evidence:
        ids = [key for key in signal["cards"] if key in people]
        if len(ids) == 2 and len(signal["cards"]) == 2:
            pairs[tuple(ids)].add(signal["kind"])
        elif len(ids) > 2:
            groups.append({"ids": ids, "reason": "group", "signals": [signal["kind"]]})
    matches = []
    for (a, b), signals in pairs.items():
        reason = classify(people[a], people[b], signals)
        matches.append({"ids": [a, b], "reason": reason, "signals": sorted(signals)})
    matches.sort(key=lambda m: {"likely": 0, "same_data": 1}.get(m["reason"], 2))
    unnamed, enrich = [], []
    for key, card in people.items():
        if not card.name.strip():
            unnamed.append({"ids": [key], "reason": "missing_name",
                            "details": [k for k, values in card.fields.items() if values and k != "NAME"]})
        elif len(profile_ids(card)) == 1:
            missing = [k for k in ("TITLE", "ORG", "PHOTO") if not card.fields.get(k)]
            if missing:
                enrich.append({"ids": [key], "reason": "profile", "details": missing})
    return {"matches": matches + groups, "unnamed": unnamed, "enrich": enrich}


def pair_reason(books, left, right):
    if not right:
        return None
    groups = [g for g in books.evidence if left in g["cards"] and right in g["cards"]]
    signals = {g["kind"] for g in groups if len(g["cards"]) == 2}
    if signals:
        return classify(books.cards[left], books.cards[right], signals)
    return "group" if groups else "unrelated"


def preserving_choices(fields, *, different_sources=False):
    """Propose compatible additions only. Leave existing single-value conflicts to the reviewer."""
    choices, unresolved = {}, []
    for row in fields:
        field = row["id"]
        if not row["right"] or row["left"] == row["right"]:
            continue
        if different_sources and field == "NOTE":
            unresolved.append(field)
        elif "both" in row["options"]:
            choices[field] = "both"
        elif not row["left"] and "right" in row["options"] and field not in {"NAME", "PHOTO"}:
            choices[field] = "right"
        else:
            unresolved.append(field)
    return choices or {"NAME": "left"}, unresolved
