"""Shared search, normalization, ranking and HTTP helpers for the Korean bridge."""
from __future__ import annotations

import concurrent.futures
import hashlib
import html
import logging
import re
import struct
import threading
import time
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Callable, Iterable, Optional, Sequence

import requests

log = logging.getLogger("korean-bridge.common")

USER_AGENT = "BookOrbitKoreanBridge/2.0 (+https://github.com/jhsjus-dev/bookorbit)"
DEFAULT_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8,fr;q=0.6",
}


class ProviderError(RuntimeError):
    """A source failed; this is deliberately distinct from an empty result."""

    def __init__(self, message: str, *, status_code: int = 502, retry_after: Optional[int] = None):
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after


@dataclass
class SearchOptions:
    limit: int = 10
    deadline: float = 0.0  # monotonic timestamp; 0 means provider default
    title: str = ""
    author: str = ""

    def remaining(self, cap: float) -> float:
        if not self.deadline:
            return cap
        return max(0.2, min(cap, self.deadline - time.monotonic()))

    def expired(self) -> bool:
        return bool(self.deadline and time.monotonic() >= self.deadline)


_thread_local = threading.local()


def session(headers: Optional[dict] = None) -> requests.Session:
    """One reusable session per worker thread (requests sessions are not shared across threads)."""
    current = getattr(_thread_local, "session", None)
    if current is None:
        current = requests.Session()
        current.headers.update(DEFAULT_HEADERS)
        adapter = requests.adapters.HTTPAdapter(pool_connections=8, pool_maxsize=16, max_retries=0)
        current.mount("https://", adapter)
        current.mount("http://", adapter)
        _thread_local.session = current
    if headers:
        # Per-request headers are passed by callers; never mutate the shared session here.
        pass
    return current


def get(url: str, *, provider: str, timeout: float, headers: Optional[dict] = None, **kwargs):
    try:
        response = session().get(url, headers=headers, timeout=max(0.2, timeout), **kwargs)
    except requests.Timeout as exc:
        raise ProviderError(f"{provider} timed out", status_code=504) from exc
    except requests.RequestException as exc:
        raise ProviderError(f"{provider} request failed: {exc.__class__.__name__}") from exc
    if response.status_code == 429:
        retry = response.headers.get("Retry-After", "")
        raise ProviderError(
            f"{provider} rate limited",
            status_code=429,
            retry_after=int(retry) if retry.isdigit() else 60,
        )
    if response.status_code >= 400:
        raise ProviderError(f"{provider} returned HTTP {response.status_code}")
    return response


# ---------------------------------------------------------------- ISBN

def normalize_isbn(value) -> str:
    return re.sub(r"[^0-9Xx]", "", str(value or "")).upper()


def valid_isbn10(value: str) -> bool:
    value = normalize_isbn(value)
    if len(value) != 10 or not value[:9].isdigit() or not (value[9].isdigit() or value[9] == "X"):
        return False
    total = sum((10 - i) * int(ch) for i, ch in enumerate(value[:9]))
    total += 10 if value[9] == "X" else int(value[9])
    return total % 11 == 0


def valid_isbn13(value: str) -> bool:
    value = normalize_isbn(value)
    if len(value) != 13 or not value.isdigit() or not value.startswith(("978", "979")):
        return False
    total = sum(int(ch) * (1 if i % 2 == 0 else 3) for i, ch in enumerate(value))
    return total % 10 == 0


def isbn10_to_13(value: str) -> Optional[str]:
    value = normalize_isbn(value)
    if not valid_isbn10(value):
        return None
    core = "978" + value[:9]
    check = (10 - sum(int(ch) * (1 if i % 2 == 0 else 3) for i, ch in enumerate(core)) % 10) % 10
    return core + str(check)


def isbn13_to_10(value: str) -> Optional[str]:
    value = normalize_isbn(value)
    if not valid_isbn13(value) or not value.startswith("978"):
        return None
    core = value[3:12]
    check = (11 - sum((10 - i) * int(ch) for i, ch in enumerate(core)) % 11) % 11
    return core + ("X" if check == 10 else str(check))


def isbn_pair(value) -> tuple[Optional[str], Optional[str]]:
    value = normalize_isbn(value)
    if valid_isbn13(value):
        return isbn13_to_10(value), value
    if valid_isbn10(value):
        return value, isbn10_to_13(value)
    return None, None


def extract_isbns(text: str) -> list[str]:
    found = []
    for match in re.finditer(r"(?<!\d)(?:97[89][-\s]?)?(?:\d[-\s]?){8,12}[\dXx](?!\d)", text or ""):
        value = normalize_isbn(match.group(0))
        if (valid_isbn10(value) or valid_isbn13(value)) and value not in found:
            found.append(value)
    return found


# ---------------------------------------------------------------- text / query planning

_EXTENSION = re.compile(r"\.(epub|pdf|txt|cbz|cbr|mobi|azw3?|docx?|hwp)\s*$", re.I)
_EDITION = re.compile(
    r"[\[(（]\s*(?:개정판|증보판|신판|완전판|특별판|합본|세트|전\s*\d+\s*권|eBook|전자책|국내도서|외국도서|"
    r"양장본|반양장|페이퍼백|paperback|hardcover)[^\])）]*[\])）]",
    re.I,
)
_VOLUME = re.compile(
    r"(?:^|[\s\-_·:：])(\d+(?:\.\d+)?)\s*(?:권|화|부|편|vol\.?|volume|tome|#)?\s*$",
    re.I,
)


def clean_text(value) -> str:
    if value is None:
        return ""
    text = html.unescape(str(value))
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"</p\s*>", "\n\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def split_subtitle(title: str) -> tuple[str, Optional[str]]:
    title = clean_text(title)
    for sep in (" - ", " : ", "：", " | "):
        if sep in title:
            main, sub = title.split(sep, 1)
            if len(main.strip()) >= 2 and len(sub.strip()) >= 2:
                return main.strip(), sub.strip()
    match = re.match(r"^(.*?)\s*[\[(（]([^\])）]{3,80})[\])）]\s*$", title)
    if match and not _EDITION.search(title):
        return match.group(1).strip(), match.group(2).strip()
    return title, None


def title_volume(title: str) -> Optional[float]:
    match = _VOLUME.search(clean_text(title))
    if not match:
        return None
    try:
        return float(match.group(1))
    except ValueError:
        return None


def normalize_query_title(title: str) -> str:
    value = clean_text(title)
    value = _EXTENSION.sub("", value)
    value = _EDITION.sub(" ", value)
    value = re.sub(r"[_]+", " ", value)
    value = re.sub(r"\s+", " ", value).strip(" -–—:：|")
    return value


def query_variants(title: str = "", author: str = "", isbn: str = "") -> list[str]:
    """ISBN first, then exact title+author, title, subtitle-stripped and volume-stripped fallbacks."""
    variants: list[str] = []
    isbn10, isbn13 = isbn_pair(isbn)
    for value in (isbn13, isbn10):
        if value and value not in variants:
            variants.append(value)
    main_title, _subtitle = split_subtitle(normalize_query_title(title))
    full_title = normalize_query_title(title)
    author = clean_text(author)
    candidates = []
    if full_title and author:
        candidates.append(f"{full_title} {author}")
    if full_title:
        candidates.append(full_title)
    if main_title and author and main_title != full_title:
        candidates.append(f"{main_title} {author}")
    if main_title and main_title != full_title:
        candidates.append(main_title)
    without_volume = _VOLUME.sub("", main_title).strip(" -–—:：")
    if without_volume and without_volume != main_title:
        candidates.append(f"{without_volume} {author}".strip())
        candidates.append(without_volume)
    if author and not full_title:
        candidates.append(author)
    for candidate in candidates:
        candidate = re.sub(r"\s+", " ", candidate).strip()
        if candidate and candidate not in variants:
            variants.append(candidate)
    return variants


_NON_AUTHOR_ROLE = re.compile(
    r"(역자|번역|옮김|편역|그림|삽화|일러스트|사진|감수|해설|주해|각색|기획|편집|엮음|편저|"
    r"translator|illustrator|editor|photographer)",
    re.I,
)
_AUTHOR_ROLE = re.compile(r"(저자|지음|글|원작|원저|공저|등저|구성|author|writer)", re.I)


def clean_authors(values: Iterable) -> list[str]:
    result = []
    for raw in values or []:
        value = clean_text(raw)
        if not value:
            continue
        # "홍길동 역", "홍길동 (역자)" and similar contributor labels are not authors.
        if _NON_AUTHOR_ROLE.search(value) and not _AUTHOR_ROLE.search(value):
            continue
        value = re.sub(
            r"\s*(?:저자\(글\)|저자|지음|글|원작|원저|공저|등저|구성)\s*$", "", value
        ).strip(" ,;:/")
        if value and value not in result:
            result.append(value)
    return result


def _norm_compare(value: str) -> str:
    value = unicodedata.normalize("NFKC", clean_text(value)).casefold()
    return re.sub(r"[^0-9a-z가-힣]+", "", value)


def relevance_score(record, *, title: str = "", author: str = "", isbn: str = "", media_hint: str = "") -> float:
    score = 0.0
    wanted10, wanted13 = isbn_pair(isbn)
    record_isbns = set()
    identifiers = getattr(record, "identifiers", None) or {}
    for value in identifiers.values():
        pair = isbn_pair(value)
        record_isbns.update(v for v in pair if v)
    if wanted13 and wanted13 in record_isbns:
        score += 1000
    elif wanted10 and wanted10 in record_isbns:
        score += 950

    record_title = getattr(record, "title", "") or ""
    wanted_title, _ = split_subtitle(normalize_query_title(title))
    record_main, _ = split_subtitle(normalize_query_title(record_title))
    a, b = _norm_compare(wanted_title), _norm_compare(record_main)
    if a and b:
        if a == b:
            score += 300
        elif a in b or b in a:
            score += 180
        score += SequenceMatcher(None, a, b).ratio() * 120

    wanted_volume = title_volume(title)
    record_volume = getattr(record, "series_index", None) or title_volume(record_title)
    if wanted_volume is not None and record_volume not in (None, "", 0):
        try:
            score += 90 if float(record_volume) == wanted_volume else -70
        except (TypeError, ValueError):
            pass

    if author:
        wanted_author = _norm_compare(author)
        authors = [_norm_compare(v) for v in getattr(record, "authors", []) or []]
        if wanted_author and any(wanted_author == v or wanted_author in v or v in wanted_author for v in authors):
            score += 220
        elif authors:
            score -= 160

    published = str(getattr(record, "publishedDate", "") or "")
    if re.search(r"(?:19|20)\d{2}", published):
        score += 5
    fmt = str(getattr(record, "format", "") or "").casefold()
    if media_hint and fmt and media_hint.casefold() in fmt:
        score += 20
    if getattr(record, "cover", ""):
        score += 3
    if getattr(record, "description", ""):
        score += 3
    return score


def title_match_score(record, title: str = "") -> float:
    wanted_title, _ = split_subtitle(normalize_query_title(title))
    record_main, _ = split_subtitle(normalize_query_title(getattr(record, "title", "") or ""))
    a, b = _norm_compare(wanted_title), _norm_compare(record_main)
    if not a or not b:
        return 0.0
    score = SequenceMatcher(None, a, b).ratio() * 120
    if a == b:
        score += 300
    elif a in b or b in a:
        score += 180
    return score


def rank_records(records: Sequence, **context) -> list:
    return sorted(records, key=lambda r: relevance_score(r, **context), reverse=True)


def dedupe_records(records: Iterable) -> list:
    seen = set()
    result = []
    for record in records:
        identifiers = getattr(record, "identifiers", None) or {}
        isbn = next((isbn_pair(v)[1] for v in identifiers.values() if isbn_pair(v)[1]), None)
        key = isbn or (
            _norm_compare(getattr(record, "title", "")),
            tuple(_norm_compare(a) for a in getattr(record, "authors", []) or []),
            str(getattr(record, "url", "")),
        )
        if key in seen:
            continue
        seen.add(key)
        result.append(record)
    return result


def parallel_map(items: Sequence, fn: Callable, *, max_workers: int = 6, deadline: float = 0.0):
    """Return (results in input order, partial flag). Failures of individual details are isolated."""
    if not items:
        return [], False
    results = [None] * len(items)
    partial = False
    workers = max(1, min(max_workers, len(items)))
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
    futures = {executor.submit(fn, item): index for index, item in enumerate(items)}
    timeout = max(0.1, deadline - time.monotonic()) if deadline else None
    try:
        for future in concurrent.futures.as_completed(futures, timeout=timeout):
            index = futures[future]
            try:
                results[index] = future.result()
            except Exception as exc:  # detail failure: keep the rest
                partial = True
                log.warning("detail fetch failed: %s", exc.__class__.__name__)
    except concurrent.futures.TimeoutError:
        partial = True
    finally:
        # Do not let a hung source hold the HTTP response past its deadline.
        executor.shutdown(wait=False, cancel_futures=True)
    return [r for r in results if r is not None], partial


# ---------------------------------------------------------------- cache / cover size

class TTLCache:
    def __init__(self, ttl_seconds: int = 900, max_entries: int = 512):
        self.ttl = ttl_seconds
        self.max_entries = max_entries
        self._data = {}
        self._lock = threading.Lock()

    def get(self, key):
        now = time.monotonic()
        with self._lock:
            item = self._data.get(key)
            if not item:
                return None
            expires, value = item
            if expires < now:
                self._data.pop(key, None)
                return None
            return value

    def set(self, key, value):
        with self._lock:
            if len(self._data) >= self.max_entries:
                oldest = min(self._data, key=lambda k: self._data[k][0])
                self._data.pop(oldest, None)
            self._data[key] = (time.monotonic() + self.ttl, value)


cover_cache = TTLCache(ttl_seconds=86400, max_entries=1024)


def image_dimensions(data: bytes) -> tuple[Optional[int], Optional[int]]:
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
        return struct.unpack(">II", data[16:24])
    if data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
        return struct.unpack("<HH", data[6:10])
    if data.startswith(b"\xff\xd8"):
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                height, width = struct.unpack(">HH", data[i + 5 : i + 9])
                return width, height
            if i + 4 > len(data):
                break
            length = struct.unpack(">H", data[i + 2 : i + 4])[0]
            i += 2 + max(length, 2)
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP" and len(data) >= 30:
        chunk = data[12:16]
        if chunk == b"VP8X":
            width = int.from_bytes(data[24:27], "little") + 1
            height = int.from_bytes(data[27:30], "little") + 1
            return width, height
        if chunk == b"VP8L" and len(data) >= 25:
            bits = int.from_bytes(data[21:25], "little")
            return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    return None, None


def cover_dimensions(url: str, timeout: float = 3.0) -> tuple[Optional[int], Optional[int]]:
    if not url or not url.startswith(("https://", "http://")):
        return None, None
    key = hashlib.sha256(url.encode()).hexdigest()
    cached = cover_cache.get(key)
    if cached is not None:
        return cached
    try:
        response = session().get(url, timeout=timeout, stream=True)
        response.raise_for_status()
        data = response.raw.read(262144, decode_content=True)
        result = image_dimensions(data)
    except Exception:
        result = (None, None)
    cover_cache.set(key, result)
    return result
