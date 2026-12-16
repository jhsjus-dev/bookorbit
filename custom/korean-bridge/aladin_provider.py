# -*- coding: utf-8 -*-

import json
import re
from datetime import datetime
from typing import List, Optional
from urllib.parse import urljoin, urlparse, parse_qs

import requests
import lxml.html

from yes24_provider import MetaRecord, MetaSourceInfo, Metadata, log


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


def _rating(book) -> Optional[int]:
    value = book.get("aggregateRating")
    if not isinstance(value, dict):
        return None

    try:
        score = float(value.get("ratingValue"))
        # Aladin ratings are commonly on a 10-point scale.
        if score > 5:
            score /= 2
        return max(0, min(5, int(score)))
    except (TypeError, ValueError):
        return None


class Aladin(Metadata):
    __name__ = "Aladin"
    __id__ = "Aladin"

    SEARCH_TARGET = "Book"
    SEARCH_TIMEOUT = 20
    DETAIL_TIMEOUT = 15
    MAX_RESULTS = 12

    def search(
        self, query: str, generic_cover: str = "", locale: str = "ko"
    ) -> Optional[List[MetaRecord]]:
        results = []

        if not self.active or not query.strip():
            return results

        try:
            response = requests.get(
                SEARCH_URL,
                params={
                    "SearchTarget": self.SEARCH_TARGET,
                    "SearchWord": query.strip(),
                },
                headers=_HEADERS,
                timeout=self.SEARCH_TIMEOUT,
            )
            response.raise_for_status()
            doc = lxml.html.fromstring(response.content)

            # Read individual result blocks, not surrounding script/layout rows.
            candidates = []
            for block in doc.xpath(
                '//div[contains(concat(" ", normalize-space(@class), " "), '
                '" ss_book_list ")]'
            ):
                # Use this result block only; its table row may contain other books.
                row_text = _text(block)

                if self.SEARCH_TARGET == "Book":
                    if "[국내도서]" not in row_text:
                        continue
                    if "[세트]" in row_text:
                        continue
                else:
                    if "오디오북" in row_text:
                        continue
                    if "[전자책]" not in row_text:
                        continue

                # The first product link is the primary item for this result.
                for anchor in block.xpath('.//a[contains(@href,"ItemId=")]'):
                    item_id = _product_id(anchor.get("href", ""))
                    if item_id:
                        candidates.append((item_id, row_text))
                        break

            seen = set()
            unique = []
            for item_id, row_text in candidates:
                if item_id not in seen:
                    seen.add(item_id)
                    unique.append((item_id, row_text))
                if len(unique) >= self.MAX_RESULTS:
                    break

            for item_id, row_text in unique:
                record = self._fetch_book(item_id, row_text, generic_cover)
                if record:
                    results.append(record)

        except requests.RequestException as exc:
            log.warning(f"Aladin search request failed: {exc}")
        except Exception as exc:
            log.error_or_exception(f"Aladin search failed: {exc}")

        return results

    def _fetch_book(
        self, item_id: str, row_text: str, generic_cover: str
    ) -> Optional[MetaRecord]:
        url = f"{DETAIL_URL}?ItemId={item_id}"

        try:
            response = requests.get(
                url, headers=_HEADERS, timeout=self.DETAIL_TIMEOUT
            )
            response.raise_for_status()
            doc = lxml.html.fromstring(response.content)

            book = _book_data(doc)

            # Reject music, DVDs, banners, and pages without Book metadata.
            if not book:
                return None

            title = str(book.get("name") or "").strip()
            if not title:
                return None

            authors = _person_names(book.get("author"))
            publisher = _publisher_name(book.get("publisher"))
            isbn = _isbn(doc, book)
            cover = _cover(doc, book) or generic_cover

            identifiers = {"Aladin": item_id}
            if isbn:
                identifiers["isbn"] = isbn

            series, series_index = _series_info(book)

            return MetaRecord(
                id=None,
                title=title,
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
                tags=_tags(book),
                series=series,
                series_index=series_index,
                identifiers=identifiers,
                languages=["한국어"],
            )

        except requests.RequestException as exc:
            log.warning(f"Aladin item {item_id} request failed: {exc}")
        except Exception as exc:
            log.error_or_exception(f"Aladin item {item_id} parse failed: {exc}")

        return None


class AladinEbook(Aladin):
    __name__ = "Aladin-eBook"
    __id__ = "AladinEbook"
    SEARCH_TARGET = "EBook"
