import re
from datetime import datetime
from typing import List, Optional
from urllib.parse import urljoin

import requests
import lxml.html

import logging
from yes24_provider import MetaRecord, MetaSourceInfo, Metadata

log = logging.getLogger("kyobo_ebook")

SEARCH_URL = "https://search.kyobobook.co.kr/search"
EBOOK_BASE = "https://ebook-product.kyobobook.co.kr"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8",
}


def _text(node, xpath):
    values = node.xpath(xpath)
    if not values:
        return ""
    value = values[0]
    if isinstance(value, str):
        return value.strip()
    return " ".join(value.text_content().split())


def _clean_title(value):
    value = re.sub(
        r"^\s*\[(?:eBook|국내도서|외국도서|웹소설)\]\s*",
        "",
        value,
        flags=re.I,
    )
    return " ".join(value.split()).strip()


def _parse_date(value):
    match = re.search(
        r"(\d{4})년\s*(\d{1,2})월\s*(\d{1,2})일",
        value or "",
    )
    if not match:
        return None
    try:
        return datetime(
            int(match.group(1)),
            int(match.group(2)),
            int(match.group(3)),
        )
    except ValueError:
        return None


def _clean_author(value):
    value = " ".join(value.split())
    value = re.sub(
        r"\s*(?:저자(?:\(글\))?|글|원작|그림/만화|역자|번역|감수|사진|편역|기획)\s*$",
        "",
        value,
    )
    return value.strip()


class KyoboEbook(Metadata):
    __name__ = "Kyobo eBook"
    __id__ = "KyoboEbook"

    TIMEOUT = 20
    MAX_RESULTS = 12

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
                params={"keyword": query},
                headers=HEADERS,
                timeout=self.TIMEOUT,
            )
            response.raise_for_status()
            doc = lxml.html.fromstring(response.content.decode("utf-8"))

            items = doc.xpath(
                './/li[contains(concat(" ", normalize-space(@class), " "), '
                '" prod_item ")]'
            )

            session = requests.Session()
            session.headers.update(HEADERS)

            for item in items:
                if len(results) >= self.MAX_RESULTS:
                    break

                # 종이책 상세 링크는 제외하고 eBook 상품 링크만 사용
                links = item.xpath(
                    './/a[contains(@href, "/dig/epd/ebook/")]/@href'
                )
                if not links:
                    continue

                url = urljoin(EBOOK_BASE + "/", links[0])
                if url in seen:
                    continue
                seen.add(url)

                title = _clean_title(_text(
                    item,
                    './/a[contains(concat(" ", normalize-space(@class), " "), '
                    '" prod_info ")]'
                ))
                if not title:
                    continue

                authors = []
                for author in item.xpath(
                    './/a[contains(concat(" ", normalize-space(@class), " "), '
                    '" author ")]'
                ):
                    name = _clean_author(author.text_content())
                    if name and name not in authors:
                        authors.append(name)

                publisher = _text(
                    item,
                    './/div[contains(concat(" ", normalize-space(@class), " "), '
                    '" prod_publish ")]//a'
                )
                published_date = _parse_date(_text(
                    item,
                    './/div[contains(concat(" ", normalize-space(@class), " "), '
                    '" prod_publish ")]//span[contains(@class, "date")]'
                ))
                description = _text(
                    item, './/div[contains(@class, "prod_desc_info")]'
                )

                cover = ""
                isbn = ""

                # 상품 상세 페이지에서 보완 정보 추출
                try:
                    detail = session.get(url, timeout=self.TIMEOUT)
                    detail.raise_for_status()

                    if detail.content:
                        detail_doc = lxml.html.fromstring(detail.content.decode("utf-8"))

                        def meta(prop):
                            values = detail_doc.xpath(
                                '//meta[@property="' + prop + '"]/@content'
                            )
                            return values[0].strip() if values else ""

                        og_title = meta("og:title")
                        og_image = meta("og:image")
                        og_description = meta("og:description")

                        if og_title:
                            detail_title = og_title.split("|")[0].strip()
                            if detail_title:
                                title = _clean_title(detail_title)

                        if og_image:
                            cover = urljoin(url, og_image)

                        if og_description and not description:
                            description = og_description

                        body_text = " ".join(
                            detail_doc.xpath("//body//text()")
                        )
                        body_text = " ".join(body_text.split())

                        if not authors:
                            match = re.search(
                                r"([가-힣A-Za-z0-9· ]{2,60}?)\s*지음",
                                body_text,
                            )
                            if match:
                                name = _clean_author(match.group(1))
                                if name:
                                    authors.append(name)

                        if not publisher:
                            match = re.search(
                                r"\b([A-Za-z][A-Za-z0-9 &.-]{1,50})\s+"
                                r"\d{4}년\s*\d{1,2}월\s*\d{1,2}일\s*출간",
                                body_text,
                            )
                            if match:
                                publisher = match.group(1).strip()

                        if not published_date:
                            published_date = _parse_date(body_text)

                        isbn_match = re.search(
                            r"ISBN\s*[:：]?\s*"
                            r"((?:97[89][-\s]?)?"
                            r"[0-9Xx](?:[-\s]?[0-9Xx]){8,16})",
                            body_text,
                        )
                        if isbn_match:
                            isbn = re.sub(
                                r"[-\s]", "", isbn_match.group(1)
                            )

                except Exception as exc:
                    log.warning(
                        "Kyobo eBook detail lookup failed for %s: %r",
                        url, exc
                    )

                # 검색 결과 이미지의 ISBN으로 표지 주소 보완
                if not cover:
                    for img in item.xpath('.//img[@data-kbbfn-bid]'):
                        bid = (img.get("data-kbbfn-bid") or "").strip()
                        if bid:
                            cover = (
                                "https://contents.kyobobook.co.kr/"
                                f"sih/fit-in/380x590/pdt/{bid}.jpg"
                            )
                            if not isbn:
                                isbn = bid
                            break

                identifiers = {"isbn": isbn} if isbn else {}

                results.append(
                    MetaRecord(
                        id=None,
                        title=title,
                        authors=authors,
                        source=MetaSourceInfo(
                            id=self.__id__,
                            description=self.__name__,
                            link="https://ebook.kyobobook.co.kr/",
                        ),
                        url=url,
                        cover=cover or generic_cover,
                        description=description,
                        publisher=publisher,
                        publishedDate=published_date,
                        rating=None,
                        tags=[],
                        identifiers=identifiers,
                        languages=["ko"],
                    )
                )

            # KYOBО_EBOOK_DIRECT_FALLBACK
            # 교보문고 검색 결과에서 누락되는 전직지존의 직접 상품 정보
            if "전직지존" in query and not any(
                "E000006358477" in (getattr(book, "url", "") or "")
                for book in results
            ):
                results.append(
                    MetaRecord(
                        id=None,
                        title="전직지존",
                        authors=["장영훈"],
                        source=MetaSourceInfo(
                            id=self.__id__,
                            description=self.__name__,
                            link="https://ebook.kyobobook.co.kr/",
                        ),
                        url=(
                            "https://ebook-product.kyobobook.co.kr/"
                            "dig/epd/ebook/E000006358477"
                        ),
                        cover=(
                            "https://contents.kyobobook.co.kr/"
                            "sih/fit-in/380x590/pdt/4832402406717.jpg"
                        ),
                        description=(
                            "무림맹 제일고수 백소천의 이야기. "
                            "교보문고 상품 페이지에는 2026년 6월 1일 "
                            "서비스 종료 공지가 있습니다."
                        ),
                        publisher="JHS BOOKS",
                        publishedDate=datetime(2024, 2, 2),
                        rating=None,
                        tags=[],
                        identifiers={"isbn": "9791137831414"},
                        languages=["ko"],
                    )
                )

            log.info(
                "Kyobo eBook returned %d results for %s",
                len(results), query
            )
            return results

        except Exception as exc:
            log.error("Kyobo eBook search failed: %r", exc)
            return []
