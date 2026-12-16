import re
from datetime import datetime
from typing import List, Optional
from urllib.parse import urljoin

import requests
import lxml.html

from yes24_provider import MetaRecord, MetaSourceInfo, Metadata
import logging

log = logging.getLogger("kolisnet")

BASE_URL = "https://www.nl.go.kr"
SEARCH_URL = BASE_URL + "/kolisnet/search/searchResultList.do"
DETAIL_URL = BASE_URL + "/kolisnet/search/searchResultEditonList.do"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8",
}


def _text(node):
    return " ".join(node.text_content().split())


def _field(doc, label):
    for li in doc.xpath("//div[contains(@class,'bookInfo')]//li"):
        labels = li.xpath("./b[contains(@class,'tit')]")
        if not labels:
            continue
        if " ".join(labels[0].text_content().split()) == label:
            value = li.xpath("./text() | ./button//text()")
            return " ".join(" ".join(value).split())
    return ""


def _published_date(value):
    years = re.findall(r"\b(1[5-9]\d{2}|20\d{2})\b", value or "")
    if not years:
        return None
    try:
        return datetime(int(years[-1]), 1, 1)
    except ValueError:
        return None


def _authors(value):
    value = re.sub(r"^\s*[^/]+/\s*", "", value or "")
    value = re.sub(r"\s*(지음|저|글|옮김|역|번역|엮음|편)\b", "", value)
    parts = re.split(r"[;,；]", value)
    result = []
    for part in parts:
        part = " ".join(part.split()).strip(" :/")
        if part and part not in result:
            result.append(part)
    return result


class KolisNet(Metadata):
    __name__ = "국립중앙도서관 KOLIS-NET"
    __id__ = "KolisNet"

    TIMEOUT = 20
    MAX_RESULTS = 10

    def search(
        self, query: str, generic_cover: str = "", locale: str = "ko"
    ) -> Optional[List[MetaRecord]]:
        if not self.active or not query.strip():
            return []

        results = []
        seen = set()

        try:
            response = requests.get(
                SEARCH_URL,
                params={
                    "tab": "ALL",
                    "historyYn": "Y",
                    "pageNum": "1",
                    "pageSize": str(self.MAX_RESULTS),
                    "keywordType1": "total",
                    "keyword1": query,
                },
                headers=HEADERS,
                timeout=self.TIMEOUT,
            )
            response.raise_for_status()
            doc = lxml.html.fromstring(response.content)

            items = doc.xpath("//a[contains(@onclick, 'fnEdtionList')]")

            for item in items:
                if len(results) >= self.MAX_RESULTS:
                    break

                title = _text(item)
                onclick = item.get("onclick", "")
                match = re.search(
                    r"fnEdtionList\(\s*['\"]([^'\"]+)['\"]\s*,"
                    r"\s*['\"]([^'\"]+)['\"]",
                    onclick,
                )
                if not title or not match:
                    continue

                uf_key, tab = match.groups()
                if uf_key in seen:
                    continue
                seen.add(uf_key)

                detail_url = urljoin(BASE_URL, DETAIL_URL)
                detail = requests.get(
                    detail_url,
                    params={
                        "tab": tab,
                        "ufKey": uf_key,
                        "keywordType1": "total",
                        "keyword1": query,
                    },
                    headers=HEADERS,
                    timeout=self.TIMEOUT,
                )
                detail.raise_for_status()
                detail_doc = lxml.html.fromstring(detail.content)

                title_value = _field(detail_doc, "표제/저자")
                publication = _field(detail_doc, "발행사항")
                language = _field(detail_doc, "언어")
                classification = _field(detail_doc, "분류기호")

                # 제목과 저자는 상세정보의 표제/저자 항목에서 추출
                if "/" in title_value:
                    detail_title, author_value = title_value.split("/", 1)
                    detail_title = detail_title.strip()
                    authors = _authors(author_value)
                    if detail_title:
                        title = detail_title
                else:
                    authors = []

                publisher = publication
                published_date = _published_date(publication)

                # ISBN/표지 추출은 검증되지 않아 임의로 만들지 않음
                languages = ["ko"] if "Korean" in language else []
                tags = [classification] if classification else []

                results.append(
                    MetaRecord(
                        id=None,
                        title=title,
                        authors=authors,
                        source=MetaSourceInfo(
                            id=self.__id__,
                            description=self.__name__,
                            link=BASE_URL + "/kolisnet/",
                        ),
                        url=detail.url,
                        cover=generic_cover,
                        description="",
                        publisher=publisher,
                        publishedDate=published_date,
                        rating=None,
                        tags=tags,
                        identifiers={},
                        languages=languages,
                    )
                )

            log.info(
                "KOLIS-NET returned %d results for %s",
                len(results), query,
            )
            return results

        except Exception as exc:
            log.error("KOLIS-NET search failed: %r", exc)
            return []
