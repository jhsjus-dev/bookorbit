import requests
import lxml.html
from urllib.parse import urljoin, urlparse, parse_qs
from yes24_provider import MetaRecord, MetaSourceInfo, Metadata, log


class NaverSeries(Metadata):
    __name__ = "Naver Series"
    __id__ = "NaverSeries"

    SEARCH_URL = "https://series.naver.com/search/search.series"
    BASE_URL = "https://series.naver.com"
    TIMEOUT = 20

    def search(self, query: str, generic_cover: str = "", locale: str = "ko"):
        results = []
        if not self.active or not query:
            return results

        session = requests.Session()
        session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/130.0.0.0 Safari/537.36"
            )
        })

        try:
            response = session.get(
                self.SEARCH_URL,
                params={"q": query},
                timeout=self.TIMEOUT,
            )
            response.raise_for_status()
            doc = lxml.html.fromstring(response.text)

            seen = set()
            for anchor in doc.xpath('//a[contains(@href, "/novel/detail.series")]'):
                href = anchor.get("href", "")
                product_no = parse_qs(urlparse(href).query).get("productNo", [""])[0]
                if not product_no or product_no in seen:
                    continue
                seen.add(product_no)

                title = " ".join(anchor.text_content().split())
                if not title:
                    title = anchor.xpath('string(.//img/@alt)').strip()

                # Search result blocks contain title, author and portrait cover.
                block = anchor
                for _ in range(5):
                    if block is None or block.getparent() is None:
                        break
                    block = block.getparent()
                    if block.xpath('.//span[contains(@class, "author")]'):
                        break

                authors = []
                if block is not None:
                    authors = [
                        " ".join(x.text_content().split())
                        for x in block.xpath('.//span[contains(@class, "author")]')
                        if x.text_content().strip()
                    ]

                cover = ""
                if block is not None:
                    images = block.xpath('.//img[@src or @data-original]')
                    if images:
                        cover = images[0].get("src") or images[0].get("data-original") or ""

                search_cover = cover
                detail_url = urljoin(self.BASE_URL, href)
                detail = session.get(detail_url, timeout=self.TIMEOUT)
                detail.raise_for_status()
                detail_doc = lxml.html.fromstring(detail.text)

                def meta(prop):
                    values = detail_doc.xpath(
                        f'//meta[@property="{prop}"]/@content'
                    )
                    return values[0].strip() if values else ""

                detail_title = meta("og:title") or title
                detail_covers = detail_doc.xpath(
                    '//a[contains(@class,"pic_area")]/img/@src'
                )
                cover = (
                    detail_covers[0]
                    if detail_covers
                    else meta("og:image") or search_cover
                )

                if not authors:
                    authors = [
                        " ".join(x.text_content().split())
                        for x in detail_doc.xpath(
                            '//ul[contains(@class,"end_info")]'
                            '//a[contains(@href,"fs=novel")]'
                        )
                        if x.text_content().strip()
                    ][:1]

                publisher = ""
                publisher_nodes = detail_doc.xpath(
                    '//ul[contains(@class,"end_info")]'
                    '//li[span[normalize-space()="출판사"]]/a'
                )
                if publisher_nodes:
                    publisher = " ".join(publisher_nodes[0].text_content().split())

                genre_nodes = detail_doc.xpath(
                    '//ul[contains(@class,"end_info")]'
                    '//li[span/a]'
                )
                tags = []
                for node in genre_nodes:
                    text = " ".join(node.text_content().split())
                    if text and text not in ("글", "출판사"):
                        tags.append(text)

                description_nodes = detail_doc.xpath(
                    '//div[contains(@class,"_synopsis")]'
                )
                description = ""
                if description_nodes:
                    description = " ".join(
                        description_nodes[-1].text_content().split()
                    )
                    if "더보기" in description:
                        description = description.split("더보기", 1)[0].strip()

                results.append(MetaRecord(
                    id=None,
                    title=detail_title,
                    authors=authors,
                    source=MetaSourceInfo(
                        id=self.__id__,
                        description=self.__name__,
                        link=self.BASE_URL + "/",
                    ),
                    url=detail_url,
                    cover=cover,
                    description=description,
                    publisher=publisher or None,
                    tags=tags,
                    identifiers={"NaverSeries": product_no},
                    languages=["한국어"],
                ))

            return results

        except requests.RequestException as e:
            log.warning(f"Naver Series request failed: {e}")
        except Exception as e:
            log.error_or_exception(f"Naver Series search failed: {e}")

        return results
