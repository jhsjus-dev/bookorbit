import logging
import re
from dataclasses import asdict
from datetime import date, datetime
from urllib.parse import parse_qs, urlsplit

from flask import Flask, jsonify, request

from yes24_provider import Yes24, Yes24Ebook
from kyobo_provider import Kyobo
from kyobo_ebook_provider import KyoboEbook
from aladin_provider import Aladin, AladinEbook
from kolisnet_provider import KolisNet
from naver_series_provider import NaverSeries

logging.basicConfig(level=logging.INFO)
app = Flask(__name__)

PROVIDERS = {
    "yes24": {
        "class": Yes24,
        "name": "YES24",
        "key": "korean-yes24",
        "fields": ["title", "authors", "description", "cover", "publisher",
                   "isbn", "publishedYear", "language", "genres"],
    },
    "yes24-ebook": {
        "class": Yes24Ebook,
        "name": "YES24 eBook",
        "key": "korean-yes24-ebook",
        "fields": ["title", "authors", "description", "cover", "publisher",
                   "isbn", "publishedYear", "language", "genres"],
    },
    "kyobo": {
        "class": Kyobo,
        "name": "교보문고",
        "key": "korean-kyobo",
        "fields": ["title", "authors", "description", "cover", "publisher",
                   "isbn", "publishedYear", "language", "genres"],
    },
    "kyobo-ebook": {
        "class": KyoboEbook,
        "name": "교보문고 eBook",
        "key": "korean-kyobo-ebook",
        "fields": ["title", "authors", "description", "cover", "publisher",
                   "isbn", "publishedYear", "language", "genres"],
    },
    "aladin": {
        "class": Aladin,
        "name": "알라딘",
        "key": "korean-aladin",
        "fields": ["title", "authors", "description", "cover", "publisher",
                   "isbn", "publishedYear", "language", "genres",
                   "seriesName", "seriesIndex"],
    },
    "aladin-ebook": {
        "class": AladinEbook,
        "name": "알라딘 eBook",
        "key": "korean-aladin-ebook",
        "fields": ["title", "authors", "description", "cover", "publisher",
                   "isbn", "publishedYear", "language", "genres",
                   "seriesName", "seriesIndex"],
    },
    "kolisnet": {
        "class": KolisNet,
        "name": "국립중앙도서관 KOLIS-NET",
        "key": "korean-kolisnet",
        "fields": ["title", "authors", "publisher",
                   "publishedYear", "language", "genres"],
    },
    "naver-series": {
        "class": NaverSeries,
        "name": "네이버 시리즈",
        "key": "korean-naver-series",
        "fields": ["title", "authors", "description", "cover",
                   "publisher", "language", "genres"],
    },
}


@app.get("/health")
def health():
    return jsonify({
        "status": "ok",
        "service": "korean-metadata-bridge"
    })


def serialize_record(record):
    data = asdict(record)
    for key, value in data.items():
        if isinstance(value, (datetime, date)):
            data[key] = value.isoformat()
    return data


def run_search(provider_class, query, provider_name):
    if not query:
        return jsonify({"error": "q parameter is required"}), 400
    try:
        records = provider_class().search(query) or []
        return jsonify({
            "query": query,
            "provider": provider_name,
            "count": len(records),
            "results": [serialize_record(record) for record in records]
        })
    except Exception:
        app.logger.exception("%s search failed", provider_name)
        return jsonify({"error": provider_name + " search failed"}), 500


def _text_list(value):
    if not value:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return []
    return [str(item).strip() for item in value if item and str(item).strip()]


def _provider_id(provider_slug, record):
    identifiers = getattr(record, "identifiers", None) or {}
    url = str(getattr(record, "url", "") or "")
    raw_id = None

    if provider_slug.startswith("yes24"):
        raw_id = identifiers.get("Yes24")
    elif provider_slug.startswith("aladin"):
        raw_id = identifiers.get("Aladin")
    elif provider_slug == "naver-series":
        raw_id = identifiers.get("NaverSeries")
    elif provider_slug.startswith("kyobo"):
        raw_id = urlsplit(url).path.strip("/")
    elif provider_slug == "kolisnet":
        values = parse_qs(urlsplit(url).query).get("ufKey", [])
        raw_id = values[0] if values else None

    if not raw_id:
        raw_id = getattr(record, "id", None)
    if not raw_id:
        raw_id = url

    result = str(raw_id).strip() if raw_id is not None else ""
    return result if result and len(result) <= 512 else None


def _isbn(record):
    identifiers = getattr(record, "identifiers", None) or {}
    for key, value in identifiers.items():
        if str(key).lower() in ("isbn", "isbn10", "isbn13") and value:
            return str(value).strip()
    return None


def _published_year(record):
    value = getattr(record, "publishedDate", None)
    if not value:
        return None
    match = re.search(r"(?<!\d)(1\d{3}|20\d{2}|21\d{2}|2200)(?!\d)", str(value))
    return int(match.group(1)) if match else None


def _language(record):
    values = _text_list(getattr(record, "languages", None))
    if not values:
        return None

    value = values[0].strip()
    mapping = {
        "한국어": "ko",
        "korean": "ko",
        "ko": "ko",
        "영어": "en",
        "english": "en",
        "일본어": "ja",
        "japanese": "ja",
        "중국어": "zh",
        "chinese": "zh",
    }
    return mapping.get(value.lower(), mapping.get(value, value))


def _series(record):
    name = getattr(record, "series", None)
    if not name or not str(name).strip():
        return None

    item = {"name": str(name).strip()}
    index = getattr(record, "series_index", None)

    if index not in (None, "", 0, "0"):
        try:
            number = float(index)
            item["sequenceNumber"] = int(number) if number.is_integer() else number
        except (TypeError, ValueError):
            item["sequenceNumber"] = str(index)

    return [item]


def _to_match(provider_slug, record):
    title = str(getattr(record, "title", "") or "").strip()
    provider_id = _provider_id(provider_slug, record)

    if not title or not provider_id:
        return None

    match = {
        "providerId": provider_id,
        "title": title,
        "mediaType": "book",
    }

    authors = _text_list(getattr(record, "authors", None))
    if authors:
        match["authors"] = authors

    description = getattr(record, "description", None)
    if description and str(description).strip():
        match["description"] = str(description).strip()

    publisher = getattr(record, "publisher", None)
    if publisher and str(publisher).strip():
        match["publisher"] = str(publisher).strip()

    cover = getattr(record, "cover", None)
    if cover and str(cover).strip():
        match["cover"] = str(cover).strip()

    isbn = _isbn(record)
    if isbn:
        match["isbn"] = isbn

    year = _published_year(record)
    if year:
        match["publishedYear"] = year

    language = _language(record)
    if language:
        match["languageCode"] = language

    genres = _text_list(getattr(record, "tags", None))
    if genres:
        match["genres"] = genres

    series = _series(record)
    if series:
        match["series"] = series

    url = getattr(record, "url", None)
    if url and str(url).strip():
        match["url"] = str(url).strip()

    return match


@app.get("/<provider_slug>/provider/info")
def external_provider_info(provider_slug):
    provider = PROVIDERS.get(provider_slug)
    if not provider:
        return jsonify({"error": "Unknown provider"}), 404

    return jsonify({
        "name": provider["name"],
        "key": provider["key"],
        "specVersion": "1",
        "authenticationRequired": False,
        "mediaTypes": ["book"],
        "lookup": False,
        "supportedFields": provider["fields"],
        "searchParams": ["isbn", "limit"],
        "idMaxLength": 512,
        "rateLimit": {
            "maxConcurrency": 1,
            "minIntervalMs": 1000
        },
        "coverShape": "portrait"
    })


@app.get("/<provider_slug>/search")
def external_provider_search(provider_slug):
    provider = PROVIDERS.get(provider_slug)
    if not provider:
        return jsonify({"error": "Unknown provider"}), 404

    media_type = request.args.get("mediaType", "book").strip().lower()
    if media_type != "book":
        return jsonify({"matches": []})

    query = request.args.get("query", "").strip()
    author = request.args.get("author", "").strip()
    isbn = request.args.get("isbn", "").strip()

    if not query:
        query = isbn or author
    elif author and author.casefold() not in query.casefold():
        query = query + " " + author

    if not query:
        return jsonify({"error": "query, author or isbn is required"}), 400

    try:
        limit = int(request.args.get("limit", "20"))
    except ValueError:
        limit = 20
    limit = max(1, min(limit, 50))

    try:
        records = provider["class"]().search(query) or []
        matches = []

        for record in records[:limit]:
            item = _to_match(provider_slug, record)
            if item:
                matches.append(item)

        return jsonify({"matches": matches})

    except Exception:
        app.logger.exception("%s external search failed", provider_slug)
        return jsonify({"error": "Provider search failed"}), 500


@app.get("/search/yes24")
def search_yes24():
    return run_search(Yes24, request.args.get("q", "").strip(), "yes24")


@app.get("/search/yes24-ebook")
def search_yes24_ebook():
    return run_search(Yes24Ebook, request.args.get("q", "").strip(), "yes24-ebook")


@app.get("/search/kyobo")
def search_kyobo():
    return run_search(Kyobo, request.args.get("q", "").strip(), "kyobo")


@app.get("/search/kyobo-ebook")
def search_kyobo_ebook():
    return run_search(KyoboEbook, request.args.get("q", "").strip(), "kyobo-ebook")


@app.get("/search/aladin")
def search_aladin():
    return run_search(Aladin, request.args.get("q", "").strip(), "aladin")


@app.get("/search/aladin-ebook")
def search_aladin_ebook():
    return run_search(AladinEbook, request.args.get("q", "").strip(), "aladin-ebook")


@app.get("/search/kolisnet")
def search_kolisnet():
    return run_search(KolisNet, request.args.get("q", "").strip(), "kolisnet")


@app.get("/search/naver-series")
def search_naver_series():
    return run_search(NaverSeries, request.args.get("q", "").strip(), "naver-series")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8090)
