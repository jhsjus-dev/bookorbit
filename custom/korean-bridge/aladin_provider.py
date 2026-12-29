# -*- coding: utf-8 -*-

import json
import re
from datetime import datetime
from typing import List, Optional
from urllib.parse import urljoin, urlparse, parse_qs

import requests
import lxml.html

from yes24_provider import MetaRecord, MetaSourceInfo, Metadata, log
from common import ProviderError, SearchOptions, clean_authors, clean_text, extract_isbns, get, parallel_map, split_subtitle


_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/130.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8",
}

BASE_URL = "https://www.aladin.co.kr"
SEARCH_URL = BASE_URL + "/search/wsearchresult.aspx"
DETAIL_URL = BASE_URL + "/shop/wproduct.aspx"


def _text(node) -> str:
    if node is None:
        return ""
    return " ".join(node.text_content().split())


def _first(node, xpath):
    found = node.xpath(xpath)
    return found[0] if found else None


def _product_id(url: str) -> str:
    try:
        query = parse_qs(urlparse(url).query)
        value = query.get("ItemId", [""])[0]
        return value if value.isdigit() else ""
    except Exception:
        return ""


def _book_objects(value):
    """JSON-LD 안에서 Book 객체를 찾는다."""
    if isinstance(value, dict):
        kind = value.get("@type", [])
        if isinstance(kind, str):
            kind = [kind]
        if "Book" in kind:
            yield value

        for child in value.values():
            yield from _book_objects(child)

    elif isinstance(value, list):
        for child in value:
            yield from _book_objects(child)


def _book_data(doc):
    for script in doc.xpath('//script[@type="application/ld+json"]'):
        raw = script.text or ""
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            continue

        for book in _book_objects(data):
            if book.get("name"):
                return book

    return {}


def _person_names(value) -> List[str]:
    if isinstance(value, dict):
        name = value.get("name")
        return [str(name).strip()] if name else []

    if isinstance(value, list):
        names = []
        for person in value:
            names.extend(_person_names(person))
        return list(dict.fromkeys(names))

    if isinstance(value, str) and value.strip():
        return [value.strip()]

    return []


def _publisher_name(value) -> str:
    if isinstance(value, dict):
        return str(value.get("name") or "").strip()
    if isinstance(value, str):
        return value.strip()
    return ""


def _work_examples(book):
    value = book.get("workExample", [])
    if isinstance(value, dict):
        value = [value]
    return [item for item in value if isinstance(item, dict)]


def _published_date(book, row_text: str = "") -> str:
    for item in [book] + _work_examples(book):
        value = str(item.get("datePublished") or "").strip()
        match = re.search(r"\d{4}-\d{2}-\d{2}", value)
        if match:
            return match.group(0)
        match = re.search(r"(\d{4})-(\d{2})", value)
        if match:
            return match.group(0)
    return ""


def _isbn(doc, book) -> str:
    for item in [book] + _work_examples(book):
        value = str(item.get("isbn") or "").strip()
        digits = re.sub(r"[^0-9Xx]", "", value)
        if len(digits) in (10, 13):
            return digits

    for li in doc.xpath("//li"):
        text = _text(li)
        if re.search(r"\bISBN(?:-13)?\b", text, re.I):
            match = re.search(r"\b(?:97[89])?\d[\d\- ]{8,16}[\dXx]\b", text)
            if match:
                digits = re.sub(r"[^0-9Xx]", "", match.group(0))
                if len(digits) in (10, 13):
                    return digits
    return ""


def _description(doc, book) -> str:
    value = book.get("description")
    if isinstance(value, str) and value.strip():
        return value.strip()

    for selector in [
        '//*[@id="divProductIntro"]',
        '//*[contains(@class,"infoWrap_txtInner")]',
    ]:
        element = _first(doc, selector)
        if element is not None:
            text = _text(element)
            if text:
                return text[:12000]

    return ""


def _cover(doc, book) -> str:
    value = book.get("image")
    if isinstance(value, list):
        value = value[0] if value else ""
    if isinstance(value, str) and value.startswith("https://"):
        return value

    value = _first(
        doc,
        '//meta[@property="og:image"]/@content'
    )
    if value and str(value).startswith("https://"):
        return str(value)

    return ""


def _tags(book) -> List[str]:
    value = book.get("genre", [])
    if isinstance(value, str):
        values = re.split(r"[,;]", value)
    elif isinstance(value, list):
        values = value
    else:
        values = []

    tags = []
    for value in values:
        if isinstance(value, str):
            tag = value.strip()
            if tag and tag not in tags:
                tags.append(tag)
    return tags


def _series_info(book):
    value = (
        book.get("bookSeries")
        or book.get("isPartOf")
        or book.get("series")
    )

    series = ""
    index = None

    if isinstance(value, dict):
        series = str(value.get("name") or "").strip()
        index = value.get("position") or value.get("seriesIndex")
    elif isinstance(value, str):
        series = value.strip()

    if index is None:
        index = book.get("seriesIndex") or book.get("position")

    try:
        if index is not None:
            number = float(index)
            index = int(number) if number.is_integer() else number
    except (TypeError, ValueError):
        index = None

    return series or None, index


def _rating(book) -> Optional[float]:
    value = book.get("aggregateRating")
    if not isinstance(value, dict):
        return None

    try:
        score = float(value.get("ratingValue"))
        # Aladin ratings are commonly on a 10-point scale.
        if score > 5:
            score /= 2
        return max(0.0, min(5.0, score))
    except (TypeError, ValueError):
        return None


def _rating_count(book):
    value = book.get("aggregateRating")
    if isinstance(value, dict):
        try:
            return int(value.get("ratingCount") or value.get("reviewCount"))
        except (TypeError, ValueError):
            return None
    return None


def _page_count(doc, book):
    for item in [book] + _work_examples(book):
        try:
            if item.get("numberOfPages"):
                return int(item["numberOfPages"])
        except (TypeError, ValueError):
            pass
    match = re.search(r"([0-9,]+)\s*쪽", doc.text_content())
    return int(match.group(1).replace(",", "")) if match else None


def _subtitle(doc, book, title):
    value = book.get("alternativeHeadline") or book.get("subtitle")
    if value:
        return clean_text(value)
    return split_subtitle(title)[1]


class Aladin(Metadata):
    __name__ = "Aladin"
    __id__ = "Aladin"

    SEARCH_TARGET = "Book"
    SEARCH_TIMEOUT = 7
    DETAIL_TIMEOUT = 6
    MAX_RESULTS = 24

    def search(self, query: str, generic_cover: str = "", locale: str = "ko",
               limit: int = 10, options: Optional[SearchOptions] = None) -> List[MetaRecord]:
        if not self.active or not query.strip():
            return []
        options = options or SearchOptions(limit=limit)
        response = get(SEARCH_URL, provider=self.__name__, timeout=options.remaining(self.SEARCH_TIMEOUT),
                       headers=_HEADERS,
                       params={"SearchTarget": self.SEARCH_TARGET, "SearchWord": query.strip()})
        doc = lxml.html.fromstring(response.content)
        candidates = []
        for block in doc.xpath('//div[contains(concat(" ", normalize-space(@class), " "), " ss_book_list ")]'):
            row_text = _text(block)
            if self.SEARCH_TARGET == "Book":
                # Foreign editions and sets are valid metadata candidates; ranking demotes sets
                # when a single volume was requested instead of hiding them entirely.
                if any(label in row_text for label in ("[음반]", "[DVD]", "[블루레이]")):
                    continue
            else:
                if "오디오북" in row_text:
                    continue
            for anchor in block.xpath('.//a[contains(@href,"ItemId=")]'):
                item_id = _product_id(anchor.get("href", ""))
                if item_id:
                    candidates.append((item_id, row_text))
                    break
        seen, unique = set(), []
        for item_id, row_text in candidates:
            if item_id not in seen:
                seen.add(item_id); unique.append((item_id, row_text))
            if len(unique) >= self.MAX_RESULTS:
                break
        detail_limit = min(len(unique), max(limit, 8) if query.replace("-", "").isdigit() else limit)
        records, partial = parallel_map(
            unique[:detail_limit],
            lambda pair: self._fetch_book(pair[0], pair[1], generic_cover, options),
            max_workers=6, deadline=options.deadline)
        for record in records:
            record.partial = partial
        return records

    def lookup(self, provider_id: str, options: Optional[SearchOptions] = None):
        item_id = re.sub(r"\D", "", str(provider_id))
        if not item_id:
            return None
        return self._fetch_book(item_id, "", "", options or SearchOptions(limit=1), raise_missing=True)

    def _fetch_book(self, item_id: str, row_text: str, generic_cover: str,
                    options: Optional[SearchOptions] = None,
                    raise_missing: bool = False) -> Optional[MetaRecord]:
        options = options or SearchOptions(limit=1)
        url = f"{DETAIL_URL}?ItemId={item_id}"
        try:
            response = get(url, provider=self.__name__, headers=_HEADERS,
                           timeout=options.remaining(self.DETAIL_TIMEOUT))
            doc = lxml.html.fromstring(response.content)

            book = _book_data(doc)

            # Reject music, DVDs, banners, and pages without Book metadata.
            if not book:
                return None

            title = str(book.get("name") or "").strip()
            if not title:
                return None

            authors = clean_authors(_person_names(book.get("author")))
            publisher = _publisher_name(book.get("publisher"))
            isbn = _isbn(doc, book)
            cover = _cover(doc, book) or generic_cover

            identifiers = {"Aladin": item_id}
            if isbn:
                identifiers["isbn"] = isbn

            series, series_index = _series_info(book)

            main_title, _ = split_subtitle(title)
            return MetaRecord(
                id=item_id,
                title=main_title,
                subtitle=_subtitle(doc, book, title),
                authors=authors,
                source=MetaSourceInfo(
                    id=self.__id__,
                    description=self.__name__,
                    link=BASE_URL + "/",
                ),
                url=url,
                cover=cover,
                description=_description(doc, book),
                publisher=publisher,
                publishedDate=_published_date(book, row_text),
                rating=_rating(book),
                rating_count=_rating_count(book),
                page_count=_page_count(doc, book),
                format="ebook" if self.SEARCH_TARGET == "EBook" else "book",
                tags=_tags(book),
                series=series,
                series_index=series_index,
                identifiers=identifiers,
                languages=["한국어"],
            )

        except ProviderError:
            if raise_missing:
                raise
            return None
        except Exception as exc:
            log.warning(f"Aladin item {item_id} parse failed: {exc.__class__.__name__}")
            if raise_missing:
                raise ProviderError("Aladin detail parse failed") from exc
            return None


class AladinEbook(Aladin):
    __name__ = "Aladin-eBook"
    __id__ = "AladinEbook"
    SEARCH_TARGET = "EBook"
