"""Look up one user-selected public identity through Wikidata and Wikimedia Commons."""

import datetime as dt
import hashlib
import http.client
import json
import re
import struct
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

WIKIDATA = "https://www.wikidata.org/w/api.php"
COMMONS = "https://commons.wikimedia.org/w/api.php"
QID = re.compile(r"Q[1-9][0-9]{0,15}\Z")
FIELDS = {
    "P39": ("TITLE", "Должность"),
    "P108": ("ORG", "Место работы"),
    "P106": ("ROLE", "Род занятий"),
}
JSON_LIMIT = 8 * 1024 * 1024
PHOTO_LIMIT = 2 * 1024 * 1024


class PublicSourceError(ValueError):
    """A public source was unavailable or could not establish usable evidence."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _read(url, limit, accept):
    request = urllib.request.Request(url, headers={
        "User-Agent": "AppleContactsAudit/0.3 (interactive local contact review)",
        "Accept": accept,
    })
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=8) as response:
            payload = response.read(limit + 1)
            if len(payload) > limit:
                raise PublicSourceError("Ответ источника слишком велик.")
            return response.headers.get_content_type(), payload
    except (OSError, http.client.HTTPException, urllib.error.URLError) as exc:
        raise PublicSourceError("Источник Wikimedia сейчас недоступен. Повторите поиск позже.") from exc


def _api(endpoint, **params):
    query = urllib.parse.urlencode(dict(params, format="json", formatversion=2))
    _, body = _read(endpoint + "?" + query, JSON_LIMIT, "application/json")
    try:
        result = json.loads(body)
    except (ValueError, RecursionError) as exc:
        raise PublicSourceError("Источник вернул нечитаемый ответ.") from exc
    if not isinstance(result, dict) or "error" in result:
        raise PublicSourceError("Не удалось получить ответ от источника.")
    return result


def _plain(value, limit=512):
    if not isinstance(value, str):
        return ""
    return " ".join("".join(ch for ch in value if unicodedata.category(ch) not in
                            {"Cc", "Cf"} or ch in "\n\r\t").split())[:limit]


def _label(entity, section="labels"):
    values = entity.get(section, {})
    for language in ("ru", "en"):
        value = _plain(values.get(language, {}).get("value"))
        if value:
            return value
    return ""


def _entities(ids, props):
    if not ids:
        return {}
    return _api(WIKIDATA, action="wbgetentities", ids="|".join(ids), props=props,
                languages="ru|en").get("entities", {})


def search_people(query):
    """Search the public text explicitly entered by the caller, returning up to eight people."""
    if not isinstance(query, str) or not 2 <= len(query.strip()) <= 120:
        raise PublicSourceError("Введите публичное имя длиной от 2 до 120 знаков.")
    if any(unicodedata.category(ch) in {"Cc", "Cf"} for ch in query):
        raise PublicSourceError("Имя содержит управляющие знаки.")
    if not any(ch.isalpha() for ch in query) or any(
        not (ch.isalpha() or unicodedata.category(ch).startswith("M") or ch in " .,’'·‐‑-")
        for ch in query.strip()
    ):
        raise PublicSourceError("Введите имя и при необходимости публичный контекст словами.")
    pages = _api(WIKIDATA, action="query", generator="search", gsrnamespace=0, gsrlimit=8,
                 gsrsearch=query.strip() + " haswbstatement:P31=Q5").get("query", {}).get("pages", [])
    ids = [page["title"] for page in sorted(pages, key=lambda p: p.get("index", 9))
           if QID.fullmatch(page.get("title", ""))][:8]
    entities = _entities(ids, "labels|descriptions")
    return [{"id": qid, "label": _label(entities[qid]), "description": _label(entities[qid], "descriptions"),
             "url": "https://www.wikidata.org/wiki/" + qid} for qid in ids
            if qid in entities and _label(entities[qid])]


def _value(snak):
    return snak.get("datavalue", {}).get("value") if snak.get("snaktype") == "value" else None


def _entity_id(statement):
    value = _value(statement.get("mainsnak", {}))
    if isinstance(value, dict) and QID.fullmatch(str(value.get("id", ""))):
        return value["id"]
    return None


def _statements(claims, prop):
    return [s for s in claims.get(prop, []) if s.get("rank") in {"normal", "preferred"}
            and s.get("mainsnak", {}).get("snaktype") == "value"]


def _when(statement, deceased, today):
    qualifiers = statement.get("qualifiers", {})
    eligible = not deceased and not any(key in qualifiers for key in ("P582", "P585", "P1534"))
    notes = ["Историческая запись (человек умер)."] if deceased else []
    for key, caption in (("P580", "Начало"), ("P582", "Окончание"), ("P585", "На дату")):
        for snak in qualifiers.get(key, [])[:3]:
            value = _value(snak)
            raw = value.get("time", "") if isinstance(value, dict) else ""
            match = re.fullmatch(r"([+-])(\d+)-(\d\d)-(\d\d)T.*", raw)
            precision = value.get("precision", 0) if isinstance(value, dict) else 0
            if not match or not isinstance(precision, int) or precision < 9:
                notes.append(caption + " — дата не определена.")
                eligible = False
                continue
            sign, year, month, day = match.groups()
            iso = ("−" if sign == "-" else "") + year
            if precision >= 10:
                iso += "-" + month
            if precision >= 11:
                iso += "-" + day
            notes.append(caption + " " + iso + ".")
            if key == "P580" and sign == "+" and (
                int(year), int(month) if precision >= 10 else 1, int(day) if precision >= 11 else 1
            ) > (today.year, today.month, today.day):
                eligible = False
    if not eligible:
        notes.append("Период требует отдельной сверки.")
    else:
        notes.append("Проверьте актуальность по странице источника.")
    return eligible, " ".join(notes)


class _CreditText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def _credit(metadata, key):
    parser = _CreditText()
    parser.feed(str(metadata.get(key, {}).get("value", ""))[:12000])
    return _plain(" ".join(parser.parts), 400)


def _upload_url(url):
    if not isinstance(url, str) or not url.isascii() or len(url) > 2400:
        return False
    try:
        parts = urllib.parse.urlsplit(url)
        path = urllib.parse.unquote(parts.path)
    except ValueError:
        return False
    return (parts.scheme == "https" and parts.netloc in {"upload.wikimedia.org", "thumb.wikimedia.org"}
            and path.startswith("/wikipedia/commons/") and not parts.query and not parts.fragment
            and not any(p in {"", ".", ".."} for p in path.split("/")[1:])
            and "\\" not in path and not any(ord(c) < 32 for c in path)
            and not any(c.isspace() for c in url))


def _dimensions(mime, data):
    if mime == "image/png":
        if (data.startswith(b"\x89PNG\r\n\x1a\n") and data[8:16] == b"\x00\x00\x00\x0dIHDR"
                and len(data) >= 45 and data[-8:-4] == b"IEND"):
            return struct.unpack_from(">II", data, 16)
    elif mime == "image/jpeg" and data.startswith(b"\xff\xd8") and data.endswith(b"\xff\xd9"):
        pos = 2
        while pos < len(data) - 3 and data[pos] == 0xff:
            pos += 1
            marker = data[pos]
            if marker == 0xff:
                continue
            if marker in (0xda, 0xd9):
                break
            length = int.from_bytes(data[pos + 1:pos + 3], "big")
            if length < 2 or pos + 1 + length > len(data):
                break
            if marker in (0xc0, 0xc1, 0xc2) and length >= 8:
                height, width = struct.unpack_from(">HH", data, pos + 4)
                return width, height
            pos += 1 + length
    return 0, 0


def fetch_photo(value):
    """Retrieve a bounded, selected Commons JPEG or PNG without following redirects."""
    if not _upload_url(value):
        raise PublicSourceError("Недопустимый адрес фотографии Wikimedia Commons.")
    mime, data = _read(value, PHOTO_LIMIT, "image/jpeg, image/png")
    width, height = _dimensions(mime, data)
    if 0 < width <= 4096 and 0 < height <= 4096 and width * height <= 4_194_304:
        return mime, data
    raise PublicSourceError("Источник должен вернуть изображение JPEG или PNG до 4 мегапикселей.")


def _photo(filename, statement_url):
    if (not isinstance(filename, str) or len(filename) > 240 or "|" in filename
            or _plain(filename) != filename):
        return None
    result = _api(COMMONS, action="query", titles="File:" + filename, prop="imageinfo",
                  iiprop="url|extmetadata|mime", iiurlwidth=330, iiextmetadatafilter="Artist|LicenseShortName|LicenseUrl")
    pages = result.get("query", {}).get("pages", [])
    if len(pages) != 1 or not pages[0].get("imageinfo"):
        return None
    info = pages[0]["imageinfo"][0]
    # The API can append analytics query parameters to both media hosts.
    url = (info.get("thumburl") or info.get("url") or "").partition("?")[0]
    if info.get("thumbmime", info.get("mime")) not in {"image/jpeg", "image/png"} or not _upload_url(url):
        return None
    metadata = info.get("extmetadata", {})
    author, license_name = _credit(metadata, "Artist"), _credit(metadata, "LicenseShortName")
    if not (license_name and author):
        return None
    page_url = "https://commons.wikimedia.org/wiki/File:" + urllib.parse.quote(filename.replace(" ", "_"), safe="")
    license_url = _credit(metadata, "LicenseUrl")
    if not license_url.startswith("https://creativecommons.org/"):
        license_url = ""
    return dict(field="PHOTO", label="Фотография", value=url, source_url=page_url,
                statement_url=statement_url, author=author, license=license_name, license_url=license_url,
                detail=f"{filename} · Автор: {author} · Лицензия: {license_name}.",
                eligible=True)


def get_evidence(person_id):
    """Return individual attributed facts for a confirmed human identity on Wikidata."""
    if not isinstance(person_id, str) or not QID.fullmatch(person_id):
        raise PublicSourceError("Некорректный идентификатор человека.")
    entity = _entities([person_id], "info|claims").get(person_id, {})
    claims = entity.get("claims", {})
    if not any(_entity_id(s) == "Q5" for s in _statements(claims, "P31")):
        raise PublicSourceError("Выберите подтверждённую карточку человека.")
    today = dt.datetime.now(dt.timezone.utc).date()
    deceased = any(s.get("rank") in {"normal", "preferred"} and s.get("mainsnak", {}).get("snaktype")
                   in {"value", "somevalue"} for s in claims.get("P570", []))
    page = "https://www.wikidata.org/wiki/" + person_id
    if isinstance(entity.get("lastrevid"), int):
        page = "https://www.wikidata.org/wiki/Special:PermanentLink/" + str(entity["lastrevid"])
    pending = []
    for prop, (field, caption) in FIELDS.items():
        choices = []
        for item in _statements(claims, prop):
            qid = _entity_id(item)
            if qid:
                eligible, detail = _when(item, deceased, today)
                choices.append((not eligible, item.get("rank") != "preferred", qid, detail))
        for blocked, _, qid, detail in sorted(choices)[:12]:
            pending.append((prop, field, caption, qid, not blocked, detail))

    labels = _entities(sorted({row[3] for row in pending}), "labels")
    rows = []
    for prop, field, caption, qid, eligible, detail in pending:
        value = _label(labels.get(qid, {}))
        if value:
            rows.append(dict(field=field, label=caption, value=value, detail=detail, eligible=eligible,
                             source_url=page + "#" + prop, value_url="https://www.wikidata.org/wiki/" + qid))

    images = sorted(_statements(claims, "P18"), key=lambda s: s["rank"] != "preferred")
    for item in images[:2]:
        try:
            photo = _photo(_value(item["mainsnak"]), page + "#P18")
        except PublicSourceError as exc:
            photo = dict(field="PHOTO", label="Фотография", value="", source_url=page + "#P18",
                         eligible=False, detail=str(exc))
        if photo:
            rows.append(photo)
    # Deduplicate identical statements while preserving evidence periods and order.
    unique = {}
    for row in rows:
        key = json.dumps([person_id, row], ensure_ascii=False, sort_keys=True).encode("utf-8")
        row["id"] = hashlib.sha256(key).hexdigest()[:24]
        row["checked_at"] = today.isoformat()
        unique[row["id"]] = row
    return list(unique.values())
