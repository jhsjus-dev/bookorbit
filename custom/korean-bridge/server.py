"""BookOrbit external metadata providers for Korean book sources.

One process serves each source under its own path, for example
``/aladin/provider/info``, ``/aladin/search`` and ``/aladin/book/{id}``.
Search failures are returned as HTTP errors rather than empty match lists so
BookOrbit does not cache a temporary source failure as "book not found".
"""
import logging
import os
import re
import time
from dataclasses import asdict
from datetime import date, datetime
from urllib.parse import parse_qs, urlsplit

from flask import Flask, jsonify, request

from aladin_provider import Aladin, AladinEbook
from common import (
    ProviderError,
    SearchOptions,
    TTLCache,
    clean_authors,
    clean_text,
    cover_dimensions,
    dedupe_records,
    isbn_pair,
    normalize_isbn,
    parallel_map,
    query_variants,
    rank_records,
    relevance_score,
    title_match_score,
    split_subtitle,
)
from kolisnet_provider import KolisNet
from kyobo_ebook_provider import KyoboEbook
from kyobo_provider import Kyobo
from naver_series_provider import NaverSeries
from ridi_provider import Ridi
from yes24_provider import Yes24, Yes24Ebook

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
app = Flask(__name__)
log = logging.getLogger("korean-bridge.server")
VERSION = "2.0.0"
SEARCH_DEADLINE_SECONDS = float(os.environ.get("SEARCH_DEADLINE_SECONDS", "18"))
search_cache = TTLCache(ttl_seconds=int(os.environ.get("SEARCH_CACHE_TTL", "900")), max_entries=512)
lookup_cache = TTLCache(ttl_seconds=int(os.environ.get("LOOKUP_CACHE_TTL", "86400")), max_entries=1024)

BASE_FIELDS = [
    "title", "subtitle", "description", "cover", "authors", "publisher",
    "isbn", "publishedYear", "language", "pageCount", "communityRating",
    "genres",
]
PROVIDERS = {
    "yes24": {"class": Yes24, "name": "YES24", "key": "korean-yes24", "color": "#005bac", "fields": BASE_FIELDS},
    "yes24-ebook": {"class": Yes24Ebook, "name": "YES24 eBook", "key": "korean-yes24-ebook", "color": "#005bac", "fields": BASE_FIELDS},
    "kyobo": {"class": Kyobo, "name": "교보문고", "key": "korean-kyobo", "color": "#474c98", "fields": [f for f in BASE_FIELDS if f != "pageCount"]},
    "kyobo-ebook": {"class": KyoboEbook, "name": "교보문고 eBook", "key": "korean-kyobo-ebook", "color": "#474c98", "fields": BASE_FIELDS},
    "aladin": {"class": Aladin, "name": "알라딘", "key": "korean-aladin", "color": "#eb3b8b", "fields": BASE_FIELDS + ["seriesName", "seriesIndex"]},
    "aladin-ebook": {"class": AladinEbook, "name": "알라딘 eBook", "key": "korean-aladin-ebook", "color": "#eb3b8b", "fields": BASE_FIELDS + ["seriesName", "seriesIndex"]},
    "kolisnet": {"class": KolisNet, "name": "국립중앙도서관 KOLIS-NET", "key": "korean-kolisnet", "color": "#00548c",
                 "fields": ["title", "subtitle", "description", "authors", "publisher", "isbn", "publishedYear", "language", "pageCount", "seriesName", "seriesIndex", "genres"]},
    "naver-series": {"class": NaverSeries, "name": "네이버 시리즈", "key": "korean-naver-series", "color": "#03c75a",
                     "fields": ["title", "subtitle", "description", "cover", "authors", "publisher", "publishedYear", "language", "communityRating", "genres"]},
    "ridi": {"class": Ridi, "name": "리디북스", "key": "korean-ridi", "color": "#1f8ce6",
             "fields": BASE_FIELDS + ["seriesName", "seriesIndex"]},
}


@app.get("/health")
def health():
    return jsonify({"status": "ok", "service": "korean-metadata-bridge", "version": VERSION,
                    "providers": sorted(PROVIDERS)})


def _provider_or_404(slug):
    return PROVIDERS.get(slug)


def _limit(default=10):
    try:
        return max(1, min(int(request.args.get("limit", default)), 50))
    except ValueError:
        return default


def _options(limit):
    return SearchOptions(limit=limit, deadline=time.monotonic() + SEARCH_DEADLINE_SECONDS)


def _text_list(value):
    if not value:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return []
    return list(dict.fromkeys(clean_text(item) for item in value if clean_text(item)))


def _provider_id(slug, record):
    identifiers = getattr(record, "identifiers", None) or {}
    url = str(getattr(record, "url", "") or "")
    raw = getattr(record, "id", None)
    if not raw:
        if slug.startswith("yes24"):
            raw = identifiers.get("Yes24")
        elif slug.startswith("aladin"):
            raw = identifiers.get("Aladin")
        elif slug == "naver-series":
            raw = identifiers.get("NaverSeries")
        elif slug == "ridi":
            raw = identifiers.get("Ridi")
        elif slug == "kolisnet":
            values = parse_qs(urlsplit(url).query).get("ufKey", [])
            raw = values[0] if values else None
        elif slug.startswith("kyobo"):
            raw = urlsplit(url).path.strip("/")
    raw = str(raw or url).strip()
    return raw if raw and len(raw) <= 512 else None


def _record_isbns(record):
    identifiers = getattr(record, "identifiers", None) or {}
    for key in ("isbn13", "isbn", "isbn10", "ISBN", "ISBN13", "ISBN10"):
        if identifiers.get(key):
            pair = isbn_pair(identifiers[key])
            if pair[0] or pair[1]:
                return pair
    for value in identifiers.values():
        pair = isbn_pair(value)
        if pair[0] or pair[1]:
            return pair
    return None, None


def _published(record):
    value = getattr(record, "publishedDate", None)
    if isinstance(value, (datetime, date)):
        return value.year, value.date().isoformat() if isinstance(value, datetime) else value.isoformat()
    text = str(value or "")
    match = re.search(r"(1\d{3}|20\d{2}|21\d{2})[-./년]\s*(\d{1,2})[-./월]\s*(\d{1,2})", text)
    if match:
        year, month, day = map(int, match.groups())
        try:
            return year, date(year, month, day).isoformat()
        except ValueError:
            return year, None
    match = re.search(r"(?<!\d)(1\d{3}|20\d{2}|21\d{2})(?!\d)", text)
    return (int(match.group(1)), None) if match else (None, None)


def _language(record):
    values = _text_list(getattr(record, "languages", None))
    if not values:
        return "ko"
    mapping = {"한국어": "ko", "korean": "ko", "ko": "ko", "영어": "en", "english": "en",
               "일본어": "ja", "japanese": "ja", "중국어": "zh", "chinese": "zh",
               "프랑스어": "fr", "french": "fr"}
    value = values[0]
    return mapping.get(value.casefold(), mapping.get(value, value[:20]))


def _series(record):
    name = clean_text(getattr(record, "series", None))
    if not name:
        return None
    item = {"series": name}
    index = getattr(record, "series_index", None)
    if index not in (None, "", 0, "0"):
        try:
            number = float(index)
            item["sequence"] = str(int(number) if number.is_integer() else number)
        except (TypeError, ValueError):
            item["sequence"] = str(index)
    return [item]


def _to_match(slug, record, *, include_cover_size=True):
    raw_title = clean_text(getattr(record, "title", ""))
    provider_id = _provider_id(slug, record)
    if not raw_title or not provider_id:
        return None
    title, inferred_subtitle = split_subtitle(raw_title)
    subtitle = clean_text(getattr(record, "subtitle", None)) or inferred_subtitle
    match = {"providerId": provider_id, "title": title, "mediaType": "book"}
    if subtitle and subtitle != title:
        match["subtitle"] = subtitle
    authors = clean_authors(_text_list(getattr(record, "authors", None)))
    if authors:
        match["authors"] = authors
    description = clean_text(getattr(record, "description", None))
    if description:
        match["description"] = description[:50000]
    publisher = clean_text(getattr(record, "publisher", None))
    if publisher:
        match["publisher"] = publisher
    cover = clean_text(getattr(record, "cover", None))
    if cover.startswith(("https://", "http://")):
        match["cover"] = cover
        width = getattr(record, "cover_width", None)
        height = getattr(record, "cover_height", None)
        if include_cover_size and not (width and height):
            width, height = cover_dimensions(cover, timeout=2.5)
        if width and height:
            match["coverWidth"] = int(width)
            match["coverHeight"] = int(height)
    isbn10, isbn13 = _record_isbns(record)
    if isbn13:
        match["isbn13"] = isbn13
    if isbn10:
        match["isbn10"] = isbn10
    year, published_date = _published(record)
    if year:
        match["publishedYear"] = str(year)
    if published_date:
        match["publishedDate"] = published_date
    match["languageCode"] = _language(record)
    page_count = getattr(record, "page_count", None)
    if page_count:
        try:
            match["pages"] = int(page_count)
        except (TypeError, ValueError):
            pass
    rating = getattr(record, "rating", None)
    if rating not in (None, "", 0, "0"):
        try:
            value = float(rating)
            if value > 5:
                value /= 2
            if 0 < value <= 5:
                match["rating"] = round(value, 2)
        except (TypeError, ValueError):
            pass
    rating_count = getattr(record, "rating_count", None)
    if rating_count:
        try:
            match["ratingCount"] = int(rating_count)
        except (TypeError, ValueError):
            pass
    genres = _text_list(getattr(record, "tags", None))
    if genres:
        match["genres"] = genres[:20]
    series = _series(record)
    if series:
        match["series"] = series
    url = clean_text(getattr(record, "url", None))
    if url.startswith(("https://", "http://")):
        match["url"] = url
    return match


def _matches(slug, records, limit, options):
    # Cover dimensions are fetched in parallel and cached; failures only omit size.
    selected = records[:limit]
    matches, _partial = parallel_map(
        selected, lambda record: _to_match(slug, record),
        max_workers=6, deadline=options.deadline)
    return [match for match in matches if match]


def _search_records(slug, provider, title, author, isbn, limit, options):
    options.title, options.author = title, author
    variants = query_variants(title, author, isbn)
    if not variants:
        raise ValueError("query, author or isbn is required")
    cache_key = (slug, title.casefold(), author.casefold(), normalize_isbn(isbn), limit)
    cached = search_cache.get(cache_key)
    if cached is not None:
        return cached
    records, errors, partial = [], [], False
    # ISBN is deliberately first. Fallbacks run only when the previous query
    # found nothing, so the common case stays one source search.
    for variant in variants:
        if options.expired():
            partial = True
            break
        try:
            found = provider["class"]().search(variant, limit=limit, options=options) or []
        except ProviderError as exc:
            errors.append(exc)
            log.warning("%s search failed (%s)", slug, exc)
            continue
        except Exception as exc:
            errors.append(ProviderError(f"{slug} search failed"))
            log.exception("%s unexpected search failure", slug)
            continue
        if found:
            records.extend(found)
            partial = partial or any(getattr(r, "partial", False) for r in found)
            best = max((relevance_score(r, title=title, author=author, isbn=isbn) for r in records), default=0)
            best_title = max((title_match_score(r, title) for r in records), default=0)
            # Author/volume alone must not block a cleaner fallback query:
            # same-author side works can score highly without matching title.
            if isbn or (best >= 260 and best_title >= 180):
                break
    if not records and errors and len(errors) == len(variants):
        raise errors[0]
    records = dedupe_records(records)
    records = rank_records(records, title=title, author=author, isbn=isbn,
                           media_hint="ebook" if "ebook" in slug or slug in ("ridi", "naver-series") else "book")
    result = (records, partial or bool(errors))
    if records and not result[1]:
        search_cache.set(cache_key, result)
    return result


@app.get("/<provider_slug>/provider/info")
def external_provider_info(provider_slug):
    provider = _provider_or_404(provider_slug)
    if not provider:
        return jsonify({"error": "Unknown provider"}), 404
    return jsonify({
        "name": provider["name"],
        "key": provider["key"],
        "version": VERSION,
        "specVersion": "1",
        "color": provider["color"],
        "authenticationRequired": False,
        "mediaTypes": ["book"],
        "lookup": True,
        "supportedFields": provider["fields"],
        "searchParams": ["isbn", "limit"],
        "idMaxLength": 512,
        "rateLimit": {"maxConcurrency": 2, "minIntervalMs": 250},
        "coverShape": "portrait",
    })


@app.get("/<provider_slug>/search")
def external_provider_search(provider_slug):
    provider = _provider_or_404(provider_slug)
    if not provider:
        return jsonify({"error": "Unknown provider"}), 404
    if request.args.get("mediaType", "book").strip().lower() != "book":
        return jsonify({"matches": []})
    title = request.args.get("query", "").strip()
    author = request.args.get("author", "").strip()
    isbn = request.args.get("isbn", "").strip()
    if not (title or author or isbn):
        return jsonify({"error": "query, author or isbn is required"}), 400
    limit, options = _limit(), _options(_limit())
    started = time.monotonic()
    try:
        records, partial = _search_records(provider_slug, provider, title, author, isbn, limit, options)
    except ProviderError as exc:
        response = jsonify({"error": str(exc)})
        if exc.retry_after:
            response.headers["Retry-After"] = str(exc.retry_after)
        return response, exc.status_code
    matches = _matches(provider_slug, records, limit, options)
    app.logger.info("%s search results=%d partial=%s elapsed=%.2fs",
                    provider_slug, len(matches), partial, time.monotonic() - started)
    body = {"matches": matches}
    if partial:
        body["partial"] = True
    return jsonify(body)


@app.get("/<provider_slug>/book/<path:provider_id>")
def external_provider_lookup(provider_slug, provider_id):
    provider = _provider_or_404(provider_slug)
    if not provider:
        return jsonify({"error": "Unknown provider"}), 404
    cache_key = (provider_slug, provider_id)
    cached = lookup_cache.get(cache_key)
    if cached is not None:
        return jsonify(cached)
    options = _options(1)
    try:
        record = provider["class"]().lookup(provider_id, options=options)
    except ProviderError as exc:
        response = jsonify({"error": str(exc)})
        if exc.retry_after:
            response.headers["Retry-After"] = str(exc.retry_after)
        return response, exc.status_code
    except Exception:
        app.logger.exception("%s lookup failed", provider_slug)
        return jsonify({"error": "Provider lookup failed"}), 502
    if not record:
        return jsonify({"error": "Book not found"}), 404
    match = _to_match(provider_slug, record)
    if not match:
        return jsonify({"error": "Book not found"}), 404
    lookup_cache.set(cache_key, match)
    return jsonify(match)


def _serialize_record(record):
    data = asdict(record)
    for key, value in data.items():
        if isinstance(value, (datetime, date)):
            data[key] = value.isoformat()
    return data


def _legacy_search(slug):
    provider = PROVIDERS[slug]
    query = request.args.get("q", "").strip()
    if not query:
        return jsonify({"error": "q parameter is required"}), 400
    limit, options = _limit(), _options(_limit())
    try:
        records, partial = _search_records(slug, provider, query, "", "", limit, options)
    except ProviderError as exc:
        return jsonify({"error": str(exc)}), exc.status_code
    return jsonify({"query": query, "provider": slug, "count": min(len(records), limit),
                    "partial": partial,
                    "results": [_serialize_record(r) for r in records[:limit]]})


for _slug in list(PROVIDERS):
    app.add_url_rule(f"/search/{_slug}", endpoint=f"legacy_{_slug}",
                     view_func=(lambda slug=_slug: _legacy_search(slug)), methods=["GET"])


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8090, threaded=True)
