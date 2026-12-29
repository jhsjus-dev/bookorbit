import logging
import re
from datetime import datetime
from typing import List, Optional
from urllib.parse import urljoin, urlsplit

import lxml.html

from common import ProviderError, SearchOptions, clean_authors, clean_text, extract_isbns, get, parallel_map, split_subtitle
from yes24_provider import MetaRecord, MetaSourceInfo, Metadata

log = logging.getLogger("kyobo_ebook")
SEARCH_URL = "https://search.kyobobook.co.kr/search"
EBOOK_BASE = "https://ebook-product.kyobobook.co.kr"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36",
    "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8",
}


def _text(node, xpath):
    values = node.xpath(xpath)
    if not values:
        return ""
    value = values[0]
    return value.strip() if isinstance(value, str) else " ".join(value.text_content().split())


def _clean_title(value):
    value = re.sub(r"^\s*\[(?:eBook|국내도서|외국도서|웹소설)\]\s*", "", value or "", flags=re.I)
    return " ".join(value.split()).strip()


def _parse_date(value):
    match = re.search(r"(\d{4})년\s*(\d{1,2})월\s*(\d{1,2})일", value or "")
    if not match:
        return None
    try:
        return datetime(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None


def _clean_author(value):
    value = " ".join((value or "").split())
    return re.sub(r"\s*(?:저자(?:\(글\))?|글|원작)\s*$", "", value).strip()


class KyoboEbook(Metadata):
    __name__ = "Kyobo eBook"
    __id__ = "KyoboEbook"
    TIMEOUT = 7

    def search(self, query: str, generic_cover: str = "", locale: str = "ko",
               limit: int = 10, options: Optional[SearchOptions] = None) -> List[MetaRecord]:
        if not self.active or not query.strip():
            return []
        options = options or SearchOptions(limit=limit)
        response = get(SEARCH_URL, provider=self.__name__, params={"keyword": query},
                       headers=HEADERS, timeout=options.remaining(self.TIMEOUT))
        try:
            doc = lxml.html.fromstring(response.content.decode("utf-8"))
        except Exception as exc:
            raise ProviderError("Kyobo eBook search parse failed") from exc
        candidates, seen = [], set()
        for item in doc.xpath('.//li[contains(concat(" ", normalize-space(@class), " "), " prod_item ")]'):
            links = item.xpath('.//a[contains(@href, "/dig/epd/ebook/")]/@href')
            if not links:
                continue
            url = urljoin(EBOOK_BASE + "/", links[0])
            if url in seen:
                continue
            seen.add(url)
            title = _clean_title(_text(item, './/a[contains(concat(" ", normalize-space(@class), " "), " prod_info ")]'))
            if not title:
                continue
            authors = []
            for author in item.xpath('.//a[contains(concat(" ", normalize-space(@class), " "), " author ")]'):
                context = " ".join(author.getparent().text_content().split()) if author.getparent() is not None else ""
                if re.search(r"(역자|번역|감수|그림|사진|편역|기획)", context) and not re.search(r"(저자|원작)", context):
                    continue
                name = _clean_author(author.text_content())
                if name and name not in authors:
                    authors.append(name)
            cover = isbn = ""
            for img in item.xpath('.//img[@data-kbbfn-bid]'):
                bid = (img.get("data-kbbfn-bid") or "").strip()
                if bid:
                    isbn = bid
                    cover = f"https://contents.kyobobook.co.kr/sih/fit-in/380x590/pdt/{bid}.jpg"
                    break
            candidates.append({
                "url": url, "title": title, "authors": clean_authors(authors),
                "publisher": _text(item, './/div[contains(concat(" ", normalize-space(@class), " "), " prod_publish ")]//a'),
                "published": _parse_date(_text(item, './/div[contains(concat(" ", normalize-space(@class), " "), " prod_publish ")]//span[contains(@class, "date")]')),
                "description": _text(item, './/div[contains(@class, "prod_desc_info")]'),
                "cover": cover, "isbn": isbn,
            })
        records, partial = parallel_map(
            candidates[:limit],
            lambda candidate: self._detail(candidate, generic_cover, options),
            max_workers=6, deadline=options.deadline)
        for record in records:
            record.partial = partial
        return records

    def lookup(self, provider_id: str, options: Optional[SearchOptions] = None):
        path = str(provider_id).strip().lstrip("/")
        if not path:
            return None
        url = path if path.startswith("http") else urljoin(EBOOK_BASE + "/", path)
        return self._detail({"url": url, "title": "", "authors": []}, "", options or SearchOptions(limit=1), raise_missing=True)

    def _detail(self, candidate, generic_cover, options, raise_missing=False):
        url = candidate["url"]
        title = candidate.get("title", "")
        authors = list(candidate.get("authors") or [])
        publisher = candidate.get("publisher", "")
        published = candidate.get("published")
        description = candidate.get("description", "")
        cover = candidate.get("cover", "")
        isbn = candidate.get("isbn", "")
        tags, rating, rating_count, page_count = [], None, None, None
        try:
            response = get(url, provider=self.__name__, headers=HEADERS, timeout=options.remaining(self.TIMEOUT))
            doc = lxml.html.fromstring(response.content.decode("utf-8"))

            def meta(prop):
                values = doc.xpath(f'//meta[@property="{prop}"]/@content')
                return clean_text(values[0]) if values else ""

            if meta("og:title"):
                title = _clean_title(meta("og:title").split("|")[0]) or title
            cover = urljoin(url, meta("og:image")) if meta("og:image") else cover
            description = description or meta("og:description")
            body = clean_text(doc.text_content())
            if not authors:
                match = re.search(r"([가-힣A-Za-z0-9· ]{2,60}?)\s*지음", body)
                if match:
                    authors = clean_authors([_clean_author(match.group(1))])
            published = published or _parse_date(body)
            isbns = extract_isbns(body)
            isbn = isbn or (isbns[0] if isbns else "")
            pages = re.search(r"([0-9,]+)\s*쪽", body)
            page_count = int(pages.group(1).replace(",", "")) if pages else None
            rating_match = re.search(r"(?<!\d)(10(?:\.0)?|[0-9]\.\d)\s*\(([0-9,]+)\)", body)
            if rating_match:
                rating = float(rating_match.group(1))
                rating = rating / 2 if rating > 5 else rating
                rating_count = int(rating_match.group(2).replace(",", ""))
            for anchor in doc.xpath('//a[contains(@href,"category") or contains(@href,"cate")]'):
                text = clean_text(anchor.text_content())
                if 1 < len(text) <= 30 and text not in tags and text not in ("홈", "eBook", "전자책"):
                    tags.append(text)
            tags = tags[:8]
        except ProviderError:
            if raise_missing or not title:
                raise
            log.warning("Kyobo eBook detail failed; returning search candidate")
        except Exception as exc:
            if raise_missing or not title:
                raise ProviderError("Kyobo eBook detail parse failed") from exc
            log.warning("Kyobo eBook detail parse failed: %s", exc.__class__.__name__)
        if not title:
            return None
        main_title, subtitle = split_subtitle(title)
        return MetaRecord(
            id=urlsplit(url).path.strip("/"), title=main_title, subtitle=subtitle,
            authors=clean_authors(authors),
            source=MetaSourceInfo(id=self.__id__, description=self.__name__, link="https://ebook.kyobobook.co.kr/"),
            url=url, cover=cover or generic_cover, description=description,
            publisher=publisher or None, publishedDate=published, rating=rating,
            rating_count=rating_count, page_count=page_count, tags=tags,
            identifiers={"isbn": isbn} if isbn else {}, languages=["ko"], format="ebook")
