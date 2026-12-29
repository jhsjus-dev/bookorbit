"""RIDI public-web metadata provider.

Only public search/detail HTML is used. No login, API key or undocumented JSON
endpoint is required. Search pages expose stable book ids and titles in their
tracking attributes; detail pages expose Open Graph data plus visible
publication information.
"""
import html
import json
import time
import logging
import re
from datetime import datetime
from typing import List, Optional
from urllib.parse import urljoin

import gzip
import urllib.error
import urllib.parse
import urllib.request

import lxml.html

from common import ProviderError, SearchOptions, clean_authors, clean_text, extract_isbns, normalize_query_title, parallel_map, split_subtitle
from yes24_provider import MetaRecord, MetaSourceInfo, Metadata

log = logging.getLogger("ridi")
BASE_URL = "https://ridibooks.com"
HEADERS = {
    "User-Agent": "BookOrbitKoreanBridge/2.0",
    "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8",
}


def parse_search_candidates(page: str):
    """Return [(index, book_id, title)] from a public RIDI search page."""
    text = html.unescape(page or "")
    found = {}
    pattern = re.compile(
        r'"item_id"\s*:\s*"(\d+)".{0,500}?"item_index"\s*:\s*(\d+).{0,300}?"item_name"\s*:\s*"((?:\\.|[^"\\])*)"',
        re.S,
    )
    for book_id, index, raw_title in pattern.findall(text):
        title = clean_text(raw_title)
        if "\\u" in title:
            try:
                title = clean_text(title.encode("utf-8").decode("unicode_escape"))
            except Exception:
                pass
        if title and book_id not in found:
            found[book_id] = (int(index), book_id, title)
    if found:
        return sorted(found.values())
    # Visible-link fallback if tracking attributes change.
    try:
        doc = lxml.html.fromstring(page)
    except Exception:
        return []
    result = []
    for anchor in doc.xpath('//a[contains(@href,"/books/")]'):
        match = re.search(r"/books/(\d+)", anchor.get("href", ""))
        title = clean_text(anchor.text_content()) or clean_text(anchor.xpath('string(.//img/@alt)'))
        if match and title and match.group(1) not in found:
            found[match.group(1)] = (len(result), match.group(1), title)
            result.append(found[match.group(1)])
    return result


def _book_data(doc):
    def walk(value):
        if isinstance(value, dict):
            kind = value.get("@type", [])
            if isinstance(kind, str):
                kind = [kind]
            if "Book" in kind and value.get("name"):
                yield value
            for child in value.values():
                yield from walk(child)
        elif isinstance(value, list):
            for child in value:
                yield from walk(child)
    for script in doc.xpath('//script[@type="application/ld+json"]'):
        try:
            data = json.loads(script.text or "")
        except (TypeError, ValueError):
            continue
        for book in walk(data):
            return book
    return {}


def _meta(doc, prop):
    values = doc.xpath(f'//meta[@property="{prop}"]/@content')
    return clean_text(values[0]) if values else ""


def _fetch(url, *, params=None, timeout=7):
    """RIDI rejects the requests/urllib3 TLS fingerprint with 403 from some
    networks while accepting the standard-library client; use urllib here."""
    if params:
        url += "?" + urllib.parse.urlencode(params)
    request = urllib.request.Request(url, headers={**HEADERS, "Accept": "text/html", "Connection": "close"})
    try:
        deadline = time.monotonic() + max(0.2, timeout)
        with urllib.request.urlopen(request, timeout=max(0.2, timeout)) as response:
            chunks = []
            while True:
                if time.monotonic() > deadline:
                    raise ProviderError("RIDI timed out", status_code=504)
                chunk = response.read(65536)
                if not chunk:
                    break
                chunks.append(chunk)
            data = b"".join(chunks)
            if response.headers.get("Content-Encoding") == "gzip":
                data = gzip.decompress(data)
            return data.decode(response.headers.get_content_charset() or "utf-8", "replace")
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            raise ProviderError("RIDI rate limited", status_code=429, retry_after=60) from exc
        raise ProviderError(f"RIDI returned HTTP {exc.code}") from exc
    except Exception as exc:
        raise ProviderError(f"RIDI request failed: {exc.__class__.__name__}") from exc


class Ridi(Metadata):
    __name__ = "RIDI"
    __id__ = "Ridi"
    TIMEOUT = 7

    def search(self, query: str, generic_cover: str = "", locale: str = "ko",
               limit: int = 10, options: Optional[SearchOptions] = None) -> List[MetaRecord]:
        if not self.active or not query.strip():
            return []
        options = options or SearchOptions(limit=limit)
        page = _fetch(BASE_URL + "/search", params={"q": query}, timeout=options.remaining(self.TIMEOUT))
        candidates = parse_search_candidates(page)
        # Search-page order can put same-author side works first. Pre-rank by
        # candidate title and inspect a wider pool before the server ranks
        # full records; otherwise the correct book may never be detailed.
        wanted = re.sub(r"[^0-9a-z가-힣]+", "", normalize_query_title(getattr(options, "title", "") or query).casefold())
        def candidate_score(candidate):
            title = re.sub(r"[^0-9a-z가-힣]+", "", normalize_query_title(candidate[2]).casefold())
            if wanted and title == wanted:
                return 3
            if wanted and (wanted in title or title in wanted):
                return 2
            return 1 if wanted and wanted[:2] in title else 0
        candidates = sorted(candidates, key=lambda c: (-candidate_score(c), c[0]))
        pool = candidates[:min(max(limit * 3, limit), 12)]
        records, partial = parallel_map(
            pool,
            lambda c: self._detail(c[1], c[2], generic_cover, options),
            max_workers=3, deadline=options.deadline)
        for record in records:
            record.partial = record.partial or partial
        return records

    def lookup(self, provider_id: str, options: Optional[SearchOptions] = None):
        book_id = re.sub(r"\D", "", str(provider_id))
        if not book_id:
            return None
        return self._detail(book_id, "", "", options or SearchOptions(limit=1), raise_missing=True)

    def _detail(self, book_id, fallback_title, generic_cover, options, raise_missing=False):
        url = f"{BASE_URL}/books/{book_id}"
        title, authors, publisher, tags = fallback_title, [], "", []
        description, cover, isbn = "", generic_cover, ""
        rating, rating_count, published, page_count = None, None, None, None
        series, series_index, partial = None, None, False
        try:
            page = _fetch(url, timeout=options.remaining(self.TIMEOUT))
            doc = lxml.html.fromstring(page)
            og_title = _meta(doc, "og:title")
            # Set/landing pages use a generic description and no ISBN; do not
            # present them as a book record when search gave us a real title.
            if og_title and not og_title.endswith(" - 리디"):
                title = og_title
            description = _meta(doc, "og:description")
            description = re.sub(r"^.*?작품소개:\s*", "", description)
            if "웹툰, 웹소설, 전자책 모두 여기에" in description:
                description = ""
            cover = _meta(doc, "og:image") or cover
            if "ridibooks." in cover and "/cover/" not in cover:
                cover = generic_cover
            isbn = _meta(doc, "books:isbn")
            body = clean_text(doc.text_content())
            book = _book_data(doc)
            if book:
                title = clean_text(book.get("name")) or title
                author = book.get("author")
                if isinstance(author, dict):
                    authors = clean_authors([author.get("name")])
                elif isinstance(author, list):
                    authors = clean_authors([a.get("name") if isinstance(a, dict) else a for a in author])
                publisher_value = book.get("publisher")
                publisher = clean_text(publisher_value.get("name") if isinstance(publisher_value, dict) else publisher_value)
                cover = clean_text(book.get("image")) or cover
                description = clean_text(book.get("description")) or description
                description = re.sub(r"^.*?작품소개:\s*", "", description)
                genre = book.get("genre")
                if genre:
                    tags.extend([genre] if isinstance(genre, str) else genre)
                aggregate = book.get("aggregateRating") or {}
                try:
                    rating = float(aggregate.get("ratingValue"))
                    rating_count = int(aggregate.get("ratingCount"))
                except (TypeError, ValueError):
                    pass
                date_value = str(book.get("datePublished") or "")
                date_match = re.search(r"(20\d{2})-(\d{1,2})-(\d{1,2})", date_value)
                if date_match:
                    published = datetime(int(date_match.group(1)), int(date_match.group(2)), int(date_match.group(3)))
                examples = book.get("workExample") or []
                if isinstance(examples, dict):
                    examples = [examples]
                for example in examples:
                    if isinstance(example, dict) and example.get("isbn"):
                        isbn = str(example["isbn"])
                        break

            header = body[:4000]
            if title and title in header:
                header = header.split(title, 1)[-1][:2000]
            author_match = None if authors else re.search(r"(?:관심\s*[0-9,]+\s+)?(.+?)\s+저자\b", header)
            if author_match:
                candidate = re.sub(r"^[0-9.]+\s*\(\s*[0-9,]+\s*\)\s*관심\s*[0-9,]+\s*", "", author_match.group(1)).strip()
                authors = clean_authors([candidate])
            publisher_match = None if publisher else re.search(r"저자\s+(.+?)\s+출판\b", header)
            if publisher_match:
                publisher = clean_text(publisher_match.group(1))
                publisher = re.sub(r"^.*?\s+(?:그림|역자|번역|감수)\s+", "", publisher)
            rating_match = None if rating else re.search(r"([0-5]\.\d)\s*\(\s*([0-9,]+)\s*\)\s+관심", body)
            if not rating_match:
                rating_match = re.search(r"리뷰\s+([0-5]\.\d)\s+구매자 별점\s+([0-9,]+)\s*명 평가", body)
            if rating_match:
                rating = float(rating_match.group(1))
                rating_count = int(rating_match.group(2).replace(",", ""))
            date_match = re.search(r"출간 정보\s+(20\d{2})\.(\d{1,2})\.(\d{1,2})\s+(?:전자책\s+)?출간", body)
            if date_match:
                published = datetime(int(date_match.group(1)), int(date_match.group(2)), int(date_match.group(3)))
            if not isbn:
                isbns = extract_isbns(body)
                isbn = isbns[0] if isbns else ""
            pages = re.search(r"([0-9,]+)\s*(?:쪽|페이지)", body)
            page_count = int(pages.group(1).replace(",", "")) if pages else None
            keyword_match = re.search(r"이 작품의 키워드\s+(.*?)\s+다른 키워드로 검색", body)
            if keyword_match:
                tags.extend(re.findall(r"#\s*([^\s#]+)", keyword_match.group(1)))
            tags = list(dict.fromkeys(tag for tag in tags if tag))[:12]
            volume = re.search(r"^(.*?)\s+(\d+(?:\.\d+)?)\s*(?:권|화)?$", title)
            if volume and len(volume.group(1)) >= 2:
                series, series_index = volume.group(1).strip(), float(volume.group(2))
                if float(series_index).is_integer():
                    series_index = int(series_index)
        except ProviderError:
            if raise_missing or not title:
                raise
            partial = True
        except Exception as exc:
            if raise_missing or not title:
                raise ProviderError("RIDI detail parse failed") from exc
            partial = True
        if not title:
            return None
        # RIDI sometimes puts the edition before the work: "개정판 | 개미 1".
        if " | " in title:
            left, right = [part.strip() for part in title.split(" | ", 1)]
            if left in {"개정판", "증보판", "특별판", "합본판", "완전판"} and right:
                title = f"{right} ({left})"
                volume = re.search(r"^(.*?)\s+(\d+(?:\.\d+)?)\s*(?:권|화)?(?:\s*\([^)]*\))?$", title)
                if volume and len(volume.group(1)) >= 2:
                    series, series_index = volume.group(1).strip(), float(volume.group(2))
                    if float(series_index).is_integer():
                        series_index = int(series_index)
        main_title, subtitle = split_subtitle(title)
        return MetaRecord(
            id=book_id, title=main_title, subtitle=subtitle, authors=authors,
            source=MetaSourceInfo(id=self.__id__, description=self.__name__, link=BASE_URL + "/"),
            url=url, cover=cover, description=description, publisher=publisher or None,
            publishedDate=published, rating=rating, rating_count=rating_count,
            page_count=page_count, series=series, series_index=series_index, tags=tags,
            identifiers={"Ridi": book_id, **({"isbn": isbn} if isbn else {})},
            languages=["ko"], format="ebook", partial=partial)
