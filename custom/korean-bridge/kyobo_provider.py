import re
from datetime import datetime
from typing import List, Optional
from urllib.parse import urljoin

import requests
import lxml.html

import logging
from yes24_provider import MetaRecord, MetaSourceInfo, Metadata

log = logging.getLogger("kyobo")

BASE_URL = "https://search.kyobobook.co.kr"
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
    return value.text_content().strip()


def _clean_title(title):
    title = re.sub(r"^\[(국내도서|외국도서|eBook)\]\s*", "", title)
    return re.sub(r"\s+", " ", title).strip()


def _parse_date(value):
    match = re.search(r"(\d{4})년\s*(\d{1,2})월\s*(\d{1,2})일", value)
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


class Kyobo(Metadata):
    __name__ = "Kyobo"
    __id__ = "Kyobo"

    SEARCH_URL = f"{BASE_URL}/search"
    TIMEOUT = 25

    def search(
        self, query: str, generic_cover: str = "", locale: str = "ko"
    ) -> Optional[List[MetaRecord]]:
        if not self.active or not query.strip():
            return []

        try:
            response = requests.get(
                self.SEARCH_URL,
                params={"keyword": query},
                headers=HEADERS,
                timeout=self.TIMEOUT,
            )
            response.raise_for_status()

            if not response.content:
                log.warning("Kyobo returned an empty search response")
                return []

            doc = lxml.html.fromstring(response.content.decode("utf-8"))
            items = doc.xpath(
                './/li[contains(concat(" ", normalize-space(@class), " "), '
                '" prod_item ")]'
            )

            results = []
            seen = set()

            for item in items:
                links = item.xpath(
                    './/a[contains(@href, "/detail/")]/@href'
                )
                if not links:
                    continue

                url = urljoin("https://product.kyobobook.co.kr", links[0])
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
                    './/div[contains(@class, "prod_author_group")]'
                    '//a[contains(concat(" ", normalize-space(@class), " "), '
                    '" author ")]'
                ):
                    name = " ".join(author.text_content().split())
                    name = re.sub(
                        r"\s*(저자\(글\)|저자|글|원작|그림/만화|역자|번역|감수|사진|편역|기획)\s*$",
                        "",
                        name,
                    ).strip()
                    if name and name not in authors:
                        authors.append(name)

                author_info = _text(
                    item, './/div[contains(@class, "prod_author_info")]'
                )

                publisher = ""
                publisher_nodes = item.xpath(
                    './/div[contains(concat(" ", normalize-space(@class), " "), '
                    '" prod_publish ")]//a'
                )
                if publisher_nodes:
                    publisher = " ".join(
                        publisher_nodes[0].text_content().split()
                    )

                date_text = _text(
                    item, './/span[contains(@class, "date")]'
                )
                published_date = _parse_date(date_text or author_info)

                image_nodes = item.xpath(".//img[@data-kbbfn-bid]")
                isbn = ""
                cover = ""

                if image_nodes:
                    img = image_nodes[0]
                    isbn = (img.get("data-kbbfn-bid") or "").strip()
                    if isbn:
                        cover = (
                            "https://contents.kyobobook.co.kr/"
                            f"sih/fit-in/200x0/pdt/{isbn}.jpg"
                        )

                identifiers = {}
                if isbn:
                    identifiers["isbn"] = isbn

                description = _text(
                    item, './/div[contains(@class, "prod_desc_info")]'
                )

                tags = []
                for tag_node in item.xpath(
                    './/*[contains(@class, "prod_tag")]'
                ):
                    tag_text = tag_node.text_content().strip()
                    tags.extend(re.findall(r"#([^\s#]+)", tag_text))
                tags = list(dict.fromkeys(tags))

                rating = None
                item_text = item.text_content()
                rating_match = re.search(
                    r"(?<!\d)(10(?:\.0)?|[0-9]\.\d)\s*\(\s*\d+\s*\)",
                    item_text,
                )
                if rating_match:
                    try:
                        rating = float(rating_match.group(1))
                    except ValueError:
                        pass

                results.append(
                    MetaRecord(
                        id=None,
                        title=title,
                        authors=authors,
                        source=MetaSourceInfo(
                            id=self.__id__,
                            description=self.__name__,
                            link="https://www.kyobobook.co.kr/",
                        ),
                        url=url,
                        cover=cover or generic_cover,
                        description=description,
                        publisher=publisher,
                        publishedDate=published_date,
                        rating=rating,
                        tags=tags,
                        identifiers=identifiers,
                        languages=["ko"],
                    )
                )

            log.info("Kyobo returned %d results for %s", len(results), query)
            return results

        except Exception as exc:
            log.error("Kyobo metadata search failed: %r", exc)
            return []
