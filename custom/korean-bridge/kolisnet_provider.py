import logging
import re
from datetime import datetime
from typing import List, Optional
from urllib.parse import parse_qs, urljoin, urlsplit

import lxml.html

from common import ProviderError, SearchOptions, clean_authors, clean_text, extract_isbns, get, parallel_map, split_subtitle
from yes24_provider import MetaRecord, MetaSourceInfo, Metadata

log = logging.getLogger("kolisnet")
BASE_URL = "https://www.nl.go.kr"
SEARCH_URL = BASE_URL + "/kolisnet/search/searchResultList.do"
DETAIL_URL = BASE_URL + "/kolisnet/search/searchResultEditonList.do"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36",
    "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8",
}


def _text(node):
    return " ".join(node.text_content().split())


def _field(doc, label):
    for li in doc.xpath("//div[contains(@class,'bookInfo')]//li"):
        labels = li.xpath("./b[contains(@class,'tit')]")
        if labels and " ".join(labels[0].text_content().split()) == label:
            return clean_text(" ".join(li.xpath("./text() | ./button//text()")))
    # Fallback for table-like detail layouts.
    values = doc.xpath(f'//*[normalize-space(text())="{label}"]/following-sibling::*[1]')
    return clean_text(values[0].text_content()) if values else ""


def _published_date(value):
    years = re.findall(r"\b(1[5-9]\d{2}|20\d{2})\b", value or "")
    return datetime(int(years[-1]), 1, 1) if years else None


def _authors(value):
    value = re.sub(r"^\s*[^/]+/\s*", "", value or "")
    parts = re.split(r"[;,；]", value)
    kept = []
    for part in parts:
        if re.search(r"(옮김|역자|번역|그림|감수|해설|편역)", part) and not re.search(r"(지음|저자|원작)", part):
            continue
        kept.append(re.sub(r"\s*(지음|저|글|원작|엮음|편)\b", "", part).strip(" :/"))
    return clean_authors(kept)


def _publisher(value):
    # 발행사항 is commonly "서울 : 출판사, 2024" or "출판사, 2024".
    text = clean_text(value)
    text = re.sub(r"^(?:서울|부산|대구|인천|광주|대전|울산|세종|경기|강원|충청|전라|경상|제주)[^:：]*[:：]\s*", "", text)
    text = re.sub(r"[,;]?\s*(?:19|20)\d{2}.*$", "", text)
    return text.strip(" ,;:/") or None


class KolisNet(Metadata):
    __name__ = "국립중앙도서관 KOLIS-NET"
    __id__ = "KolisNet"
    TIMEOUT = 7

    def search(self, query: str, generic_cover: str = "", locale: str = "ko",
               limit: int = 10, options: Optional[SearchOptions] = None) -> List[MetaRecord]:
        if not self.active or not query.strip():
            return []
        options = options or SearchOptions(limit=limit)
        response = get(SEARCH_URL, provider=self.__name__, headers=HEADERS,
                       timeout=options.remaining(self.TIMEOUT),
                       params={"tab": "ALL", "historyYn": "Y", "pageNum": "1",
                               "pageSize": str(max(limit, 10)), "keywordType1": "total", "keyword1": query})
        try:
            doc = lxml.html.fromstring(response.content)
        except Exception as exc:
            raise ProviderError("KOLIS-NET search parse failed") from exc
        candidates, seen = [], set()
        for item in doc.xpath("//a[contains(@onclick, 'fnEdtionList')]"):
            title = _text(item)
            match = re.search(r"fnEdtionList\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)", item.get("onclick", ""))
            if not title or not match or match.group(1) in seen:
                continue
            seen.add(match.group(1))
            candidates.append((match.group(1), match.group(2), title))
        records, partial = parallel_map(
            candidates[:limit],
            lambda c: self._detail(c[0], c[1], c[2], query, generic_cover, options),
            max_workers=5, deadline=options.deadline)
        for record in records:
            record.partial = partial
        return records

    def lookup(self, provider_id: str, options: Optional[SearchOptions] = None):
        uf_key = parse_qs(urlsplit(str(provider_id)).query).get("ufKey", [str(provider_id)])[0]
        if not uf_key:
            return None
        return self._detail(uf_key, "ALL", "", "", "", options or SearchOptions(limit=1), raise_missing=True)

    def _detail(self, uf_key, tab, fallback_title, query, generic_cover, options, raise_missing=False):
        try:
            response = get(DETAIL_URL, provider=self.__name__, headers=HEADERS,
                           timeout=options.remaining(self.TIMEOUT),
                           params={"tab": tab, "ufKey": uf_key, "keywordType1": "total", "keyword1": query})
            doc = lxml.html.fromstring(response.content)
        except ProviderError:
            if raise_missing or not fallback_title:
                raise
            return self._fallback(uf_key, tab, fallback_title, generic_cover)
        except Exception as exc:
            if raise_missing or not fallback_title:
                raise ProviderError("KOLIS-NET detail parse failed") from exc
            return self._fallback(uf_key, tab, fallback_title, generic_cover)

        title_value = _field(doc, "표제/저자")
        title, authors = fallback_title, []
        if "/" in title_value:
            detail_title, author_value = title_value.split("/", 1)
            title = detail_title.strip() or title
            authors = _authors(author_value)
        elif title_value:
            title = title_value
        if not title:
            return None
        publication = _field(doc, "발행사항")
        physical = _field(doc, "형태사항")
        series_value = _field(doc, "총서사항") or _field(doc, "시리즈")
        classification = _field(doc, "분류기호")
        language = _field(doc, "언어")
        body = clean_text(doc.text_content())
        isbns = extract_isbns(_field(doc, "ISBN") + " " + body)
        pages = re.search(r"([0-9,]+)\s*(?:쪽|p\.?|pages?)", physical + " " + body, re.I)
        series, series_index = None, None
        if series_value:
            series = re.sub(r"\s*;\s*\d+(?:\.\d+)?\s*$", "", series_value).strip()
            index = re.search(r";\s*(\d+(?:\.\d+)?)\s*$", series_value)
            series_index = float(index.group(1)) if index else None
            if series_index is not None and float(series_index).is_integer():
                series_index = int(series_index)
        main_title, subtitle = split_subtitle(title)
        return MetaRecord(
            id=uf_key, title=main_title, subtitle=subtitle, authors=authors,
            source=MetaSourceInfo(id=self.__id__, description=self.__name__, link=BASE_URL + "/kolisnet/"),
            url=response.url, cover=generic_cover, description=_field(doc, "초록") or _field(doc, "목차"),
            publisher=_publisher(publication), publishedDate=_published_date(publication),
            page_count=int(pages.group(1).replace(",", "")) if pages else None,
            series=series, series_index=series_index,
            tags=[classification] if classification else [],
            identifiers={"isbn": isbns[0]} if isbns else {},
            languages=["ko"] if "Korean" in language or "한국" in language else [], format="book")

    def _fallback(self, uf_key, tab, title, generic_cover):
        main_title, subtitle = split_subtitle(title)
        return MetaRecord(
            id=uf_key, title=main_title, subtitle=subtitle, authors=[],
            source=MetaSourceInfo(id=self.__id__, description=self.__name__, link=BASE_URL + "/kolisnet/"),
            url=f"{DETAIL_URL}?tab={tab}&ufKey={uf_key}", cover=generic_cover,
            languages=["ko"], format="book", partial=True)
