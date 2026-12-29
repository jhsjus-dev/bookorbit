import os
import struct
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from common import (
    ProviderError,
    clean_authors,
    image_dimensions,
    isbn_pair,
    parallel_map,
    query_variants,
    rank_records,
    valid_isbn10,
    valid_isbn13,
)
from ridi_provider import parse_search_candidates
import server
from yes24_provider import MetaRecord, MetaSourceInfo


def record(title, isbn=None, authors=None, series_index=0):
    return MetaRecord(
        id=title, title=title, authors=authors or [], url="https://example.com/book",
        source=MetaSourceInfo(id="test", description="test", link="https://example.com"),
        identifiers={"isbn": isbn} if isbn else {}, series="개미", series_index=series_index,
        cover="https://example.com/cover.jpg", description="설명", publisher="출판사",
        publishedDate="2020-01-02", rating=9.2, rating_count=123, page_count=321,
        tags=["소설"], languages=["한국어"],
    )


class IsbnTests(unittest.TestCase):
    def test_conversion_and_checksum(self):
        self.assertTrue(valid_isbn13("978-89-123-4567-8") is False)  # checksum guard
        self.assertEqual(isbn_pair("9780306406157"), ("0306406152", "9780306406157"))
        self.assertEqual(isbn_pair("0-306-40615-2"), ("0306406152", "9780306406157"))
        self.assertTrue(valid_isbn10("0306406152"))
        self.assertEqual(isbn_pair("9791168956018")[0], None)  # 979 has no ISBN-10


class QueryAndRankingTests(unittest.TestCase):
    def test_isbn_first_and_fallbacks(self):
        variants = query_variants("개미 1 - 장편소설 (개정판).epub", "베르나르 베르베르", "9780306406157")
        self.assertEqual(variants[0], "9780306406157")
        self.assertIn("개미 1 베르나르 베르베르", variants)
        self.assertTrue(any(v.startswith("개미 베르나르") for v in variants))

    def test_isbn_and_volume_rank_first(self):
        wrong = record("개미 2", "9780306406157", ["베르나르 베르베르"], 2)
        right = record("개미 1", "9780306406157", ["베르나르 베르베르"], 1)
        other = record("개미 1", None, ["다른 작가"], 1)
        ranked = rank_records([wrong, other, right], title="개미 1", author="베르나르 베르베르", isbn="9780306406157")
        self.assertIs(ranked[0], right)

    def test_contributors_are_not_authors(self):
        self.assertEqual(clean_authors(["홍길동 지음", "김번역 역자", "이그림 그림", "박감수 감수"]), ["홍길동"])


class MappingTests(unittest.TestCase):
    def test_bookorbit_fields_and_series_shape(self):
        item = record("개미 1 - 장편소설", "9780306406157", ["베르나르 베르베르"], 1)
        with patch.object(server, "cover_dimensions", return_value=(600, 900)):
            match = server._to_match("aladin", item)
        self.assertEqual(match["subtitle"], "장편소설")
        self.assertEqual(match["isbn10"], "0306406152")
        self.assertEqual(match["isbn13"], "9780306406157")
        self.assertEqual(match["publishedDate"], "2020-01-02")
        self.assertEqual(match["publishedYear"], "2020")
        self.assertEqual(match["pages"], 321)
        self.assertEqual(match["rating"], 4.6)
        self.assertEqual(match["ratingCount"], 123)
        self.assertEqual(match["coverWidth"], 600)
        self.assertEqual(match["series"], [{"series": "개미", "sequence": "1"}])

    def test_provider_info_version_lookup_and_ridi(self):
        client = server.app.test_client()
        info = client.get("/ridi/provider/info").get_json()
        self.assertEqual(info["key"], "korean-ridi")
        self.assertEqual(info["version"], server.VERSION)
        self.assertTrue(info["lookup"])
        self.assertIn("pageCount", info["supportedFields"])


class PartialFailureTests(unittest.TestCase):
    def test_parallel_map_keeps_successes(self):
        def fn(value):
            if value == 2:
                raise ProviderError("detail failed")
            return value * 10
        results, partial = parallel_map([1, 2, 3], fn)
        self.assertEqual(results, [10, 30])
        self.assertTrue(partial)

    def test_search_failure_is_not_empty_result(self):
        class Broken:
            def search(self, *args, **kwargs):
                raise ProviderError("source down")
        provider = {"class": Broken}
        with self.assertRaises(ProviderError):
            server._search_records("broken-test", provider, "개미", "", "", 5, server._options(5))


class RidiFixtureTests(unittest.TestCase):
    def test_search_candidates_from_public_page_shape(self):
        page = """
        <a data-x="{&quot;item_id&quot;:&quot;2093076317&quot;,&quot;item_index&quot;:0,
        &quot;item_name&quot;:&quot;무한자원 개미군단&quot;}">x</a>
        <a data-x="{&quot;item_id&quot;:&quot;111&quot;,&quot;item_index&quot;:1,
        &quot;item_name&quot;:&quot;개미&quot;}">y</a>
        """
        self.assertEqual(parse_search_candidates(page), [(0, "2093076317", "무한자원 개미군단"), (1, "111", "개미")])


class CoverTests(unittest.TestCase):
    def test_png_dimensions(self):
        data = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8 + struct.pack(">II", 600, 900)
        self.assertEqual(image_dimensions(data), (600, 900))


if __name__ == "__main__":
    unittest.main()
