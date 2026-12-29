# -*- coding: utf-8 -*-

import concurrent.futures
import re
import threading
from datetime import datetime
from typing import List, Optional

import requests
import lxml.html
from common import ProviderError, SearchOptions, clean_authors, get, parallel_map, split_subtitle

import logging
from dataclasses import dataclass, field
from typing import Dict, Union

@dataclass
class MetaSourceInfo:
    id: str
    description: str
    link: str

@dataclass
class MetaRecord:
    id: Union[str, int, None]
    title: str
    authors: List[str]
    url: str
    source: MetaSourceInfo
    cover: str = ""
    description: Optional[str] = ""
    series: Optional[str] = None
    series_index: Optional[Union[int, float]] = 0
    identifiers: Dict[str, Union[str, int]] = field(default_factory=dict)
    publisher: Optional[str] = None
    publishedDate: Optional[str] = None
    rating: Optional[float] = 0
    languages: Optional[List[str]] = field(default_factory=list)
    tags: Optional[List[str]] = field(default_factory=list)
    format: Optional[str] = None
    confidence_score: Optional[float] = None
    match_reason: Optional[str] = ""
    subtitle: Optional[str] = None
    page_count: Optional[int] = None
    rating_count: Optional[int] = None
    cover_width: Optional[int] = None
    cover_height: Optional[int] = None
    partial: bool = False

class Metadata:
    def __init__(self):
        self.active = True

class BridgeLogger:
    def __init__(self):
        self.logger = logging.getLogger("yes24")

    def __getattr__(self, name):
        return getattr(self.logger, name)

    def error_or_exception(self, message):
        self.logger.exception(message)

log = BridgeLogger()

_HEADERS = {
    'user-agent': 'Mozilla/5.0 (X11; Linux x86_64; rv:130.0) Gecko/20100101 Firefox/130.0',
    'accept-language': 'ko-KR,ko;q=0.9,en;q=0.8',
}

_thread_local = threading.local()


def _session() -> requests.Session:
    session = getattr(_thread_local, 'session', None)
    if session is None:
        session = requests.Session()
        session.headers.update(_HEADERS)
        _thread_local.session = session
    return session


def _cls(tag: str, name: str) -> str:
    return f'.//{tag}[contains(concat(" ", normalize-space(@class), " "), " {name} ")]'


def _first(node, xpath):
    found = node.xpath(xpath)
    return found[0] if found else None


def _text(node, xpath) -> str:
    element = _first(node, xpath)
    return element.text_content().strip() if element is not None else ''


def _inner_html(element) -> str:
    children = ''.join(
        lxml.html.tostring(child, encoding='unicode') for child in element)
    return ((element.text or '') + children).strip()


_CLOSE_BR = re.compile(r'(&lt;|<)\s*/\s*br\s*/?\s*(&gt;|>)', re.IGNORECASE)


def _fix_close_br(html: str) -> str:
    def to_open_tag(match):
        was_escaped = match.group(1) == '&lt;'
        return '&lt;br&gt;' if was_escaped else '<br>'

    return _CLOSE_BR.sub(to_open_tag, html)


_ROLE = (r'(?:원저|편저|공저|등저|저자|지음|저|글|그림|사진|편역|번역|옮김|역자|역'
         r'|엮음|편|감수|해설|주해|각색|기획|원작|구성)')
_ROLE_IN_TAIL = re.compile(_ROLE)
_ROLE_SUFFIX = re.compile(r'\s+' + _ROLE + r'\s*$')

_AUTHOR_ROLES = frozenset((
    '저', '저자', '지음', '글', '공저', '등저', '원저', '편저', '엮음', '원작', '구성'))


def _is_author(role: str) -> bool:
    return not role or role in _AUTHOR_ROLES


def _clean_author(name: str) -> str:
    return _ROLE_SUFFIX.sub('', name).strip()


def _parse_authors(doc) -> List[str]:
    authors_element = _first(doc, _cls('span', 'gd_auth'))
    if authors_element is None:
        return []

    more_auth_li = _first(authors_element, _cls('span', 'moreAuthLi'))
    if more_auth_li is not None:
        return [_clean_author(a.text_content().strip()) for a in more_auth_li.xpath('.//a')]

    people, unassigned = list(), list()
    for anchor in authors_element.xpath('./a'):
        unassigned.append(_clean_author(anchor.text_content().strip()))
        role = _ROLE_IN_TAIL.search(anchor.tail or '')
        if role is None:
            continue
        people += [(name, role.group(0)) for name in unassigned]
        unassigned = list()

    people += [(name, '') for name in unassigned]

    authors = [name for name, role in people if _is_author(role)]
    return clean_authors(authors or [name for name, _ in people])


def _parse_published_date(doc) -> str:
    pub_date = _text(doc, _cls('span', 'gd_date'))
    if not pub_date:
        return ''
    try:
        return datetime.strptime(pub_date, "%Y년 %m월 %d일").strftime("%Y-%m-%d")
    except ValueError:
        return pub_date


def _parse_description(doc) -> str:
    element = _first(doc, _cls('div', 'infoWrap_txtInner'))
    if element is None:
        return ''
    content = _first(element, './/textarea')
    return _inner_html(content if content is not None else element)


def _parse_rating(doc) -> Optional[float]:
    element = _first(doc, _cls('span', 'gd_rating'))
    if element is None:
        return None
    rating_text = _text(element, './/em')
    if not rating_text:
        return None
    try:
        score = float(rating_text)
    except ValueError:
        return None
    return max(0.0, min(5.0, score / 2 if score > 5 else score))


def _parse_tags(doc) -> List[str]:
    goods_cate = _first(doc, './/div[@id="infoset_goodsCate"]')
    if goods_cate is None:
        return []
    cate_list = _first(goods_cate, _cls('ul', 'yesAlertLi'))
    if cate_list is None:
        return []
    first_item = _first(cate_list, './li')
    if first_item is None:
        return []
    return [a.text_content().strip() for a in first_item.xpath('.//a')]


def _parse_isbn13(doc) -> str:
    return _text(doc, './/th[normalize-space(text())="ISBN13"]/following-sibling::td[1]')


def _table_value(doc, label):
    return _text(doc, f'.//th[contains(normalize-space(text()), "{label}")]/following-sibling::td[1]')


def _parse_page_count(doc):
    match = re.search(r"([0-9,]+)\s*쪽", _table_value(doc, "쪽수") or doc.text_content())
    return int(match.group(1).replace(",", "")) if match else None


def _parse_rating_count(doc):
    element = _first(doc, _cls('span', 'gd_rating'))
    text = element.text_content() if element is not None else ""
    match = re.search(r"\(([0-9,]+)\)", text)
    return int(match.group(1).replace(",", "")) if match else None


class Yes24(Metadata):
    __name__ = "Yes24"
    __id__ = "Yes24"

    BASE_URL = "https://www.yes24.com/Product"
    DOMAIN = "BOOK"
    PAGE_SIZE = 8

    SEARCH_TIMEOUT = 7
    DETAIL_TIMEOUT = 6
    MAX_WORKERS = 6

    def search(self, query: str, generic_cover: str = "", locale: str = "ko",
               limit: int = 10, options: Optional[SearchOptions] = None) -> List[MetaRecord]:
        if not self.active or not query.strip():
            return []
        options = options or SearchOptions(limit=limit)
        response = get(f"{self.BASE_URL}/Search", provider=self.__name__,
                       timeout=options.remaining(self.SEARCH_TIMEOUT),
                       params={"domain": self.DOMAIN, "query": query, "page": 1,
                               "size": max(8, min(24, limit * 2))})
        doc = lxml.html.fromstring(response.text)
        id_list = list(dict.fromkeys(str(v) for v in doc.xpath('//li[@data-goods-no]/@data-goods-no')))
        # Detail only the candidates we may return; ISBN searches keep a wider net.
        detail_limit = min(len(id_list), max(limit, 8) if query.replace("-", "").isdigit() else limit)
        records, partial = parallel_map(
            id_list[:detail_limit],
            lambda goods_no: self._parse_search_result(goods_no, options),
            max_workers=self.MAX_WORKERS, deadline=options.deadline)
        for record in records:
            record.partial = partial
        return records

    def lookup(self, provider_id: str, options: Optional[SearchOptions] = None):
        goods_no = re.sub(r"\D", "", str(provider_id))
        if not goods_no:
            return None
        return self._parse_search_result(goods_no, options or SearchOptions(limit=1), raise_missing=True)

    def _parse_search_result(self, goods_no: str, options: Optional[SearchOptions] = None,
                             raise_missing: bool = False) -> Optional[MetaRecord]:
        options = options or SearchOptions(limit=1)
        try:
            url = f"{self.BASE_URL}/Goods/{goods_no}"
            response = get(url, provider=self.__name__, timeout=options.remaining(self.DETAIL_TIMEOUT))

            doc = lxml.html.fromstring(_fix_close_br(response.text))

            identifiers = {"Yes24": goods_no}
            isbn13 = _parse_isbn13(doc)
            if isbn13:
                identifiers["isbn"] = isbn13
            isbn10 = _table_value(doc, "ISBN10")
            if isbn10:
                identifiers["isbn10"] = isbn10
            raw_title = _text(doc, _cls('h2', 'gd_name'))
            title, subtitle = split_subtitle(raw_title)
            subtitle = _text(doc, _cls('h3', 'gd_nameE')) or subtitle
            return MetaRecord(
                id=goods_no,
                title=title,
                subtitle=subtitle,
                authors=_parse_authors(doc),
                source=MetaSourceInfo(
                    id=self.__id__,
                    description=self.__name__,
                    link="https://www.yes24.com/"
                ),
                url=url,
                cover=f"https://image.yes24.com/goods/{goods_no}/XL",
                description=_parse_description(doc),
                publisher=_text(doc, _cls('span', 'gd_pub')),
                publishedDate=_parse_published_date(doc),
                rating=_parse_rating(doc),
                rating_count=_parse_rating_count(doc),
                page_count=_parse_page_count(doc),
                format="ebook" if self.DOMAIN == "EBOOK" else "book",
                tags=_parse_tags(doc),
                identifiers=identifiers,
                languages=["한국어"]
            )

        except ProviderError:
            if raise_missing:
                raise
            return None
        except Exception as e:
            log.warning(f"Failed to parse goods {goods_no} from yes24: {e.__class__.__name__}")
            if raise_missing:
                raise ProviderError("YES24 detail parse failed") from e
            return None


class Yes24Ebook(Yes24):
    __name__ = "Yes24-eBook"
    __id__ = "Yes24Ebook"

    DOMAIN = "EBOOK"
