import asyncio
import json
import os
import sqlite3
import tempfile
import time
import unittest

import httpx

from src.api_client import (
    BatchFetchResult,
    PaperAPIClient,
    PaperNotFoundError,
    UpstreamError,
)
from src.database import PaperDatabase
from src.paper_service import PaperService


class FakeAPIClient:
    def __init__(self, *, delay: float = 0.0, neighbor_limit: int = 10):
        self.delay = delay
        self.neighbor_limit = neighbor_limit
        self.calls = []
        self.closed = False

    async def fetch_papers(self, identifiers, *, neighbor_limit: int = 10):
        self.calls.append(list(identifiers))
        if self.delay:
            await asyncio.sleep(self.delay)
        result = BatchFetchResult()
        for paper_id in identifiers:
            if "missing" in paper_id:
                result.not_found.add(paper_id)
                continue
            if "fail" in paper_id:
                result.errors[paper_id] = UpstreamError("upstream down")
                continue
            cited = [
                {"doi": f"{paper_id}/c{i}", "title": f"cited {i}", "year": 2001}
                for i in range(neighbor_limit)
            ]
            citing = [
                {"doi": f"{paper_id}/r{i}", "title": f"citing {i}", "year": 2002}
                for i in range(neighbor_limit)
            ]
            result.papers[paper_id] = {
                "id": paper_id,
                "doi": paper_id,
                "title": f"Paper {paper_id}",
                "authors": ["A", "B"],
                "year": 2020,
                "abstract": "abstract",
                "cited_papers": cited,
                "related_papers": citing,
                "cache_version": 3,
            }
        return result

    async def aclose(self):
        self.closed = True


class DatabaseMigrationTests(unittest.TestCase):
    def test_legacy_schema_migrates_once_to_normalized_graph_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "legacy.db")
            conn = sqlite3.connect(path)
            conn.executescript(
                """
                CREATE TABLE papers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    doi TEXT UNIQUE,
                    title TEXT,
                    authors TEXT,
                    year INTEGER,
                    abstract TEXT,
                    field TEXT,
                    retrieved_at TEXT,
                    raw_data TEXT
                );
                CREATE TABLE paper_references (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_doi TEXT,
                    target_doi TEXT,
                    reference_type TEXT,
                    UNIQUE(source_doi, target_doi)
                );
                """
            )
            raw = {
                "doi": "DOI:10.1234/root",
                "title": "Root",
                "authors": ["A"],
                "year": 2020,
                "abstract": "abs",
                "cache_version": 2,
                "cited_papers": [
                    {"doi": "10.1234/cited", "title": "Cited", "year": 2019}
                ],
                "related_papers": [
                    {"arxiv": "2101.00001", "title": "Citing", "year": 2021}
                ],
            }
            conn.execute(
                """
                INSERT INTO papers
                (doi, title, authors, year, abstract, field, retrieved_at, raw_data)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "10.1234/root",
                    "Root",
                    json.dumps(["A"]),
                    2020,
                    "abs",
                    "Unknown",
                    "2024-01-01T00:00:00",
                    json.dumps(raw),
                ),
            )
            conn.execute(
                """
                INSERT INTO paper_references (source_doi, target_doi, reference_type)
                VALUES (?, ?, ?)
                """,
                ("10.1234/root", "10.1234/cited", "cited"),
            )
            conn.commit()
            conn.close()

            db = PaperDatabase(path)
            try:
                conn = sqlite3.connect(path)
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                tables = {
                    row[0]
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                conn.close()
                self.assertEqual(version, 3)
                self.assertIn("papers", tables)
                self.assertIn("paper_edges", tables)
                self.assertNotIn("paper_references", tables)

                record = db.get_paper("10.1234/root")
                self.assertIsNotNone(record)
                self.assertEqual(record["id"], "DOI:10.1234/root")
                self.assertEqual(len(record["cited_papers"]), 1)
                self.assertEqual(len(record["related_papers"]), 1)
                self.assertEqual(record["cited_papers"][0]["id"], "DOI:10.1234/cited")
                # Legacy caches are immediately stale (served, then refreshed).
                self.assertEqual(record["fetched_at"], record["expires_at"])
            finally:
                db.close()

            # Re-opening a migrated DB must not re-run migration/scan.
            db2 = PaperDatabase(path)
            try:
                self.assertIsNotNone(db2.get_paper("10.1234/root"))
            finally:
                db2.close()


class PaperServiceTests(unittest.IsolatedAsyncioTestCase):
    def make_service(self, fake=None, *, ttl=3600, neighbor_limit=3, delay=0.0):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = PaperDatabase(os.path.join(tmp.name, "test.db"))
        self.addCleanup(db.close)
        fake = fake or FakeAPIClient(delay=delay, neighbor_limit=neighbor_limit)
        service = PaperService(
            db, fake, ttl_seconds=ttl, neighbor_limit=neighbor_limit
        )
        self.addAsyncCleanup(service.aclose)
        return service, db, fake

    async def test_cold_graph_then_warm_cache(self):
        service, _db, fake = self.make_service()
        graph = await service.get_graph("10.1234/root", depth=1)
        self.assertFalse(graph["partial"])
        self.assertFalse(graph["stale"])
        self.assertEqual(len(graph["nodes"]), 7)  # root + 3 cited + 3 citing
        self.assertEqual(len(graph["links"]), 6)
        self.assertEqual(len(fake.calls), 1)

        before = len(fake.calls)
        warm = await service.get_graph("10.1234/root", depth=1)
        self.assertEqual(len(warm["nodes"]), 7)
        self.assertEqual(len(fake.calls), before)
        self.assertFalse(warm["stale"])

    async def test_depth_two_is_partial_then_fills_in_background(self):
        service, _db, fake = self.make_service()
        first = await service.get_graph("10.1234/root", depth=2)
        self.assertTrue(first["partial"])
        self.assertEqual(len(first["nodes"]), 7)

        await asyncio.sleep(0.05)
        second = await service.get_graph("10.1234/root", depth=2)
        self.assertFalse(second["partial"])
        self.assertGreater(len(second["nodes"]), len(first["nodes"]))
        # The six missing frontier papers were ingested as one batch request.
        self.assertEqual(len(fake.calls[-1]), 6)

    async def test_concurrent_same_paper_is_single_flight(self):
        service, _db, fake = self.make_service(delay=0.05)
        results = await asyncio.gather(
            *(service.get_paper("10.2/same") for _ in range(5))
        )
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(fake.calls[0], ["10.2/same"])
        self.assertTrue(all(r["title"] == "Paper 10.2/same" for r in results))

    async def test_stale_read_returns_immediately_and_refreshes(self):
        service, db, fake = self.make_service(delay=0.08, ttl=0)
        first = await service.get_paper("10.3/stale")
        self.assertEqual(len(fake.calls), 1)
        # Expire explicitly to avoid TTL race.
        now = time.time()
        db.upsert_paper(
            "10.3/stale",
            {
                "title": "old",
                "authors": [],
                "year": 2000,
                "abstract": "",
                "cited_papers": [],
                "related_papers": [],
            },
            fetched_at=now - 10,
            expires_at=now - 1,
        )
        started = time.monotonic()
        stale = await service.get_paper("10.3/stale")
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 0.05)  # did not wait for upstream
        self.assertEqual(stale["title"], "old")
        self.assertEqual(len(fake.calls), 1)  # refresh still in flight

        await asyncio.sleep(0.15)
        self.assertEqual(len(fake.calls), 2)
        fresh = await service.get_paper("10.3/stale")
        self.assertEqual(fresh["title"], "Paper 10.3/stale")

    async def test_refresh_failure_falls_back_to_cached_record(self):
        service, db, fake = self.make_service(ttl=3600)
        await service.get_paper("10.4/cached")

        async def failing_fetch(identifiers, *, neighbor_limit=10):
            fake.calls.append(list(identifiers))
            raise UpstreamError("down")

        fake.fetch_papers = failing_fetch
        record = await service.get_paper("10.4/cached", refresh=True)
        self.assertEqual(record["title"], "Paper 10.4/cached")

    async def test_not_found_and_upstream_errors(self):
        service, _db, _fake = self.make_service()
        with self.assertRaises(PaperNotFoundError):
            await service.get_paper("10.5/missing")
        with self.assertRaises(UpstreamError):
            await service.get_paper("10.5/fail")
        with self.assertRaises(PaperNotFoundError):
            await service.get_graph("10.5/missing", depth=1)


class APIClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_batch_metadata_and_bounded_neighbor_fetch(self):
        requests = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.url.path.endswith("/paper/batch"):
                body = json.loads(request.content)
                return httpx.Response(
                    200,
                    json=[
                        {
                            "title": "Root",
                            "year": 2020,
                            "authors": [{"name": "A"}],
                            "abstract": "abs",
                            "references": [
                                {
                                    "title": f"Ref {i}",
                                    "year": 2019,
                                    "externalIds": {"DOI": f"10.1234/ref{i}"},
                                    "paperId": f"r{i}",
                                }
                                for i in range(3)
                            ],
                            "citations": [
                                {
                                    "title": f"Cite {i}",
                                    "year": 2021,
                                    "externalIds": {"DOI": f"10.1234/cite{i}"},
                                    "paperId": f"c{i}",
                                }
                                for i in range(3)
                            ],
                        }
                        for _ in body["ids"]
                    ],
                )
            return httpx.Response(404)

        client = PaperAPIClient()
        client.max_attempts = 1
        client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            result = await client.fetch_papers(
                ["DOI:10.1234/root"], neighbor_limit=2
            )
        finally:
            await client.aclose()

        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].method, "POST")
        fields = requests[0].url.params["fields"]
        self.assertIn("references.title", fields)
        self.assertIn("citations.externalIds", fields)
        paper = result.papers["DOI:10.1234/root"]
        self.assertEqual(paper["title"], "Root")
        self.assertEqual(len(paper["cited_papers"]), 2)
        self.assertEqual(len(paper["related_papers"]), 2)
        self.assertEqual(paper["cited_papers"][0]["doi"], "10.1234/ref0")
        self.assertEqual(paper["related_papers"][0]["doi"], "10.1234/cite0")

    async def test_circuit_breaker_opens_and_skips_upstream(self):
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(500, json={"error": "boom"})

        client = PaperAPIClient()
        client.max_attempts = 1
        client.breaker = type(client.breaker)(failure_threshold=2, reset_timeout=60)
        client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            for _ in range(2):
                result = await client.fetch_papers(["DOI:10.1/fail"])
                self.assertIsInstance(
                    result.errors["DOI:10.1/fail"], UpstreamError
                )
            self.assertEqual(len(calls), 2)
            self.assertEqual(client.breaker.state, "open")
            result = await client.fetch_papers(["DOI:10.1/fail"])
            self.assertIsInstance(result.errors["DOI:10.1/fail"], UpstreamError)
            self.assertEqual(len(calls), 2)  # circuit open: no upstream call
        finally:
            await client.aclose()


if __name__ == "__main__":
    unittest.main()
