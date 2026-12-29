import logging
import re
from datetime import datetime
from typing import List, Optional
from urllib.parse import parse_qs, urljoin, urlparse

import lxml.html

from common import ProviderError, SearchOptions, clean_authors, clean_text, get, parallel_map, split_subtitle
from yes24_provider import MetaRecord, MetaSourceInfo, Metadata

log = logging.getLogger("naver_series")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/130.0 Safari/537.36",
    "Accept-Language": "ko-KR,ko;q=0.9",
}


class NaverSeries(Metadata):
    __name__ = "Naver Series"
    __id__ = "NaverSeries"
    SEARCH_URL = "https://series.naver.com/search/search.series"
    BASE_URL = "https://series.naver.com"
    TIMEOUT = 7

    def search(self, query: str, generic_cover: str = "", locale: str = "ko",
               limit: int = 10, options: Optional[SearchOptions] = None) -> List[MetaRecord]:
        if not self.active or not query.strip():
            return []
        options = options or SearchOptions(limit=limit)
        response = get(self.SEARCH_URL, provider=self.__name__, headers=HEADERS,
                       params={"q": query}, timeout=options.remaining(self.TIMEOUT))
        try:
            doc = lxml.html.fromstring(response.text)
        except Exception as exc:
            raise ProviderError("Naver Series search parse failed") from exc
        candidates, seen = [], set()
        for anchor in doc.xpath('//a[contains(@href, "/novel/detail.series")]'):
            href = anchor.get("href", "")
            product_no = parse_qs(urlparse(href).query).get("productNo", [""])[0]
            if not product_no or product_no in seen:
                continue
            seen.add(product_no)
            title = " ".join(anchor.text_content().split()) or anchor.xpath('string(.//img/@alt)').strip()
            block = anchor
            for _ in range(5):
                if block is None or block.getparent() is None:
                    break
                block = block.getparent()
                if block.xpath('.//span[contains(@class, "author")]'):
                    break
            authors, cover = [], ""
            if block is not None:
                authors = [" ".join(x.text_content().split()) for x in block.xpath('.//span[contains(@class, "author")]')]
                images = block.xpath('.//img[@src or @data-original]')
                if images:
                    cover = images[0].get("src") or images[0].get("data-original") or ""
            if title:
                candidates.append((product_no, urljoin(self.BASE_URL, href), title, clean_authors(authors), cover))
        records, partial = parallel_map(
            candidates[:limit],
            lambda c: self._detail(c, options),
            max_workers=5, deadline=options.deadline)
        for record in records:
            record.partial = record.partial or partial
        return records

    def lookup(self, provider_id: str, options: Optional[SearchOptions] = None):
        product_no = parse_qs(urlparse(str(provider_id)).query).get("productNo", [re.sub(r"\D", "", str(provider_id))])[0]
        if not product_no:
            return None
        url = f"{self.BASE_URL}/novel/detail.series?productNo={product_no}"
        return self._detail((product_no, url, "", [], ""), options or SearchOptions(limit=1), raise_missing=True)

    def _detail(self, candidate, options, raise_missing=False):
        product_no, detail_url, title, authors, cover = candidate
        publisher, tags, description = "", [], ""
        rating, rating_count, published = None, None, None
        partial = False
        try:
            response = get(detail_url, provider=self.__name__, headers=HEADERS,
                           timeout=options.remaining(self.TIMEOUT))
            doc = lxml.html.fromstring(response.text)

            def meta(prop):
                values = doc.xpath(f'//meta[@property="{prop}"]/@content')
                return clean_text(values[0]) if values else ""

            title = meta("og:title") or title
            covers = doc.xpath('//a[contains(@class,"pic_area")]/img/@src')
            cover = covers[0] if covers else meta("og:image") or cover
            if not authors:
                authors = clean_authors([
                    " ".join(x.text_content().split())
                    for x in doc.xpath('//ul[contains(@class,"end_info")]//a[contains(@href,"fs=novel")]')
                ][:1])
            publisher_nodes = doc.xpath('//ul[contains(@class,"end_info")]//li[span[normalize-space()="출판사"]]/a')
            if publisher_nodes:
                publisher = " ".join(publisher_nodes[0].text_content().split())
            for node in doc.xpath('//ul[contains(@class,"end_info")]//li[span/a]'):
                text = " ".join(node.text_content().split())
                if text and text not in ("글", "출판사") and text not in tags:
                    tags.append(text)
            description_nodes = doc.xpath('//div[contains(@class,"_synopsis")]')
            if description_nodes:
                description = clean_text(description_nodes[-1].text_content())
                description = description.split("더보기", 1)[0].strip()
            body = clean_text(doc.text_content())
            rating_match = re.search(r"(?:평점|별점)\s*([0-9](?:\.\d)?)\s*(?:\((\d[\d,]*)\))?", body)
            if rating_match:
                rating = float(rating_match.group(1))
                rating_count = int(rating_match.group(2).replace(",", "")) if rating_match.group(2) else None
            date_match = re.search(r"(20\d{2})[.\-/](\d{1,2})[.\-/](\d{1,2})", body)
            if date_match:
                try:
                    published = datetime(int(date_match.group(1)), int(date_match.group(2)), int(date_match.group(3)))
                except ValueError:
                    pass
        except ProviderError:
            if raise_missing or not title:
                raise
            partial = True
        except Exception as exc:
            if raise_missing or not title:
                raise ProviderError("Naver Series detail parse failed") from exc
            partial = True
        if not title:
            return None
        main_title, subtitle = split_subtitle(title)
        return MetaRecord(
            id=product_no, title=main_title, subtitle=subtitle, authors=clean_authors(authors),
            source=MetaSourceInfo(id=self.__id__, description=self.__name__, link=self.BASE_URL + "/"),
            url=detail_url, cover=cover, description=description, publisher=publisher or None,
            publishedDate=published, rating=rating, rating_count=rating_count, tags=tags,
            identifiers={"NaverSeries": product_no}, languages=["ko"], format="ebook", partial=partial)
