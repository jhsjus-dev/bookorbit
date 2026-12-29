import re
from datetime import datetime
from typing import List, Optional
from urllib.parse import urljoin, urlsplit

import requests
import lxml.html

import logging
from yes24_provider import MetaRecord, MetaSourceInfo, Metadata
from common import ProviderError, SearchOptions, clean_authors, clean_text, extract_isbns, get, split_subtitle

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


def urlsplit_path(url):
    return urlsplit(url).path.strip("/")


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
    TIMEOUT = 7

    def search(self, query: str, generic_cover: str = "", locale: str = "ko",
               limit: int = 10, options: Optional[SearchOptions] = None) -> List[MetaRecord]:
        if not self.active or not query.strip():
            return []
        options = options or SearchOptions(limit=limit)
        try:
            response = get(self.SEARCH_URL, provider=self.__name__, params={"keyword": query},
                           headers=HEADERS, timeout=options.remaining(self.TIMEOUT))
            if not response.content:
                raise ProviderError("Kyobo returned an empty search response")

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
                    context = " ".join(author.getparent().text_content().split()) if author.getparent() is not None else name
                    if re.search(r"(역자|번역|감수|그림/만화|사진|편역|기획)", context) and not re.search(r"(저자|원작)", context):
                        continue
                    name = re.sub(r"\s*(저자\(글\)|저자|글|원작)\s*$", "", name).strip()
                    if name and name not in authors:
                        authors.append(name)

                author_info = _text(
                    item, './/div[contains(@class, "prod_author_info")]'
                )
                # The grouped author links lose per-person roles; author_info keeps
                # them, e.g. "베르나르 베르베르 저자(글) · 이세욱 번역".
                role_authors = []
                for segment in re.split(r"\s*[·|]\s*", author_info or ""):
                    match = re.match(r"^(.+?)\s+(?:저자(?:\(글\))?|글|작가)(?:\s|$)", segment.strip())
                    if match:
                        role_authors.extend(part.strip() for part in match.group(1).split(",") if part.strip())
                if role_authors:
                    authors = role_authors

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
                rating_count = None
                rating_match = re.search(
                    r"(?<!\d)(10(?:\.0)?|[0-9]\.\d)\s*\(\s*([0-9,]+)\s*\)",
                    item_text,
                )
                if rating_match:
                    try:
                        rating = float(rating_match.group(1))
                        if rating > 5:
                            rating /= 2
                        rating_count = int(rating_match.group(2).replace(",", ""))
                    except ValueError:
                        pass
                main_title, subtitle = split_subtitle(title)

                results.append(
                    MetaRecord(
                        id=urlsplit_path(url),
                        title=main_title,
                        subtitle=subtitle,
                        authors=clean_authors(authors),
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
                        rating_count=rating_count,
                        format="book",
                        tags=tags,
                        identifiers=identifiers,
                        languages=["ko"],
                    )
                )

            return results[:limit]
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError("Kyobo search parse failed") from exc

    def lookup(self, provider_id: str, options: Optional[SearchOptions] = None):
        path = str(provider_id).strip().lstrip("/")
        if not path:
            return None
        url = path if path.startswith("http") else urljoin("https://product.kyobobook.co.kr/", path)
        options = options or SearchOptions(limit=1)
        response = get(url, provider=self.__name__, headers=HEADERS, timeout=options.remaining(self.TIMEOUT))
        doc = lxml.html.fromstring(response.content)
        def meta(prop):
            values = doc.xpath(f'//meta[@property="{prop}"]/@content')
            return clean_text(values[0]) if values else ""
        body = clean_text(doc.text_content())
        title = _clean_title(meta("og:title").split("|")[0])
        if not title:
            return None
        main_title, subtitle = split_subtitle(title)
        isbns = extract_isbns(body)
        pages = re.search(r"([0-9,]+)\s*쪽", body)
        rating = re.search(r"(?<!\d)(10(?:\.0)?|[0-9]\.\d)\s*\(([0-9,]+)\)", body)
        date = _parse_date(body)
        return MetaRecord(
            id=urlsplit_path(url), title=main_title, subtitle=subtitle, authors=[],
            source=MetaSourceInfo(id=self.__id__, description=self.__name__, link="https://www.kyobobook.co.kr/"),
            url=url, cover=meta("og:image"), description=meta("og:description"),
            publishedDate=date, rating=(float(rating.group(1)) / (2 if float(rating.group(1)) > 5 else 1)) if rating else None,
            rating_count=int(rating.group(2).replace(",", "")) if rating else None,
            page_count=int(pages.group(1).replace(",", "")) if pages else None,
            identifiers={"isbn": isbns[0]} if isbns else {}, languages=["ko"], format="book")
