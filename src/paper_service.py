from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Dict, Iterable, List, Optional, Set, Tuple

from .api_client import (
    BatchFetchResult,
    PaperAPIClient,
    PaperNotFoundError,
    UpstreamError,
)
from .database import PaperDatabase
from .utils import CACHE_VERSION, normalize_doi, paper_identifier

logger = logging.getLogger(__name__)

MAX_NODES = 250
MAX_FETCHES = 50


def _author_string(authors) -> Optional[str]:
    if not authors:
        return None
    if isinstance(authors, str):
        return authors
    parts = [a.get("name", "") if isinstance(a, dict) else str(a) for a in authors]
    return ", ".join(p for p in parts if p) or None


class PaperService:
    """Local-first paper/graph service.

    Graph reads are answered from SQLite. Missing or stale data is fetched in
    the background (coalesced per identifier), except for a cold root/search
    lookup where the caller has nothing to show yet.
    """

    def __init__(
        self,
        db: PaperDatabase,
        api_client: PaperAPIClient,
        *,
        ttl_seconds: Optional[float] = None,
        neighbor_limit: Optional[int] = None,
    ):
        if ttl_seconds is None:
            ttl_seconds = float(os.getenv("CACHE_TTL_SECONDS", "604800"))
        if neighbor_limit is None:
            neighbor_limit = int(os.getenv("GRAPH_NEIGHBOR_LIMIT", "10"))
        self.db = db
        self.api_client = api_client
        self.ttl_seconds = max(0.0, float(ttl_seconds))
        self.neighbor_limit = max(1, int(neighbor_limit))
        self._inflight: Dict[str, asyncio.Task] = {}
        self._tasks: Set[asyncio.Task] = set()

    # ------------------------------------------------------------------
    # Freshness and coalesced ingestion
    # ------------------------------------------------------------------
    @staticmethod
    def _is_fresh(record: Optional[Dict], now: float) -> bool:
        if not record:
            return False
        return (
            record.get("cache_version", 1) >= CACHE_VERSION
            and float(record.get("expires_at") or 0) > now
        )

    async def _ingest_batch(self, identifiers: List[str]) -> BatchFetchResult:
        result = await self.api_client.fetch_papers(
            identifiers, neighbor_limit=self.neighbor_limit
        )
        now = time.time()
        expires_at = now + self.ttl_seconds
        for paper_id, data in result.papers.items():
            self.db.upsert_paper(
                paper_id,
                data,
                fetched_at=now,
                expires_at=expires_at,
            )
        if result.errors:
            sample = next(iter(result.errors.values()))
            logger.warning(
                "Upstream ingestion failed for %d paper(s): %s",
                len(result.errors),
                sample,
            )
        return result

    def _start_ingest(self, identifiers: Iterable[str]) -> Dict[str, asyncio.Task]:
        """Start (or join) at most one ingestion task per identifier."""
        clean: List[str] = []
        seen: Set[str] = set()
        for raw in identifiers:
            key = normalize_doi(raw) or raw
            if key and key not in seen:
                seen.add(key)
                clean.append(key)

        id_to_task: Dict[str, asyncio.Task] = {}
        new_ids: List[str] = []
        for key in clean:
            task = self._inflight.get(key)
            if task is not None and not task.done():
                id_to_task[key] = task
            else:
                new_ids.append(key)

        if new_ids:
            task = asyncio.create_task(self._ingest_batch(new_ids))
            for key in new_ids:
                self._inflight[key] = task
                id_to_task[key] = task
            self._tasks.add(task)

            def _done(done_task: asyncio.Task, batch_ids: List[str] = new_ids) -> None:
                self._tasks.discard(done_task)
                for batch_key in batch_ids:
                    if self._inflight.get(batch_key) is done_task:
                        self._inflight.pop(batch_key, None)
                if not done_task.cancelled():
                    exc = done_task.exception()
                    if exc is not None:
                        logger.warning("Background paper ingestion failed: %s", exc)

            task.add_done_callback(_done)
        return id_to_task

    async def _await_ingest(
        self, identifiers: Iterable[str]
    ) -> Tuple[Dict[str, Dict], Set[str], Dict[str, Exception]]:
        clean: List[str] = []
        seen: Set[str] = set()
        for raw in identifiers:
            key = normalize_doi(raw) or raw
            if key and key not in seen:
                seen.add(key)
                clean.append(key)
        if not clean:
            return {}, set(), {}

        id_to_task = self._start_ingest(clean)
        by_task: Dict[asyncio.Task, List[str]] = {}
        for key in clean:
            by_task.setdefault(id_to_task[key], []).append(key)

        tasks = list(by_task)
        task_results = await asyncio.gather(*tasks, return_exceptions=True)

        not_found: Set[str] = set()
        errors: Dict[str, Exception] = {}
        for task, outcome in zip(tasks, task_results):
            for key in by_task[task]:
                if isinstance(outcome, BaseException):
                    if isinstance(outcome, PaperNotFoundError):
                        not_found.add(key)
                    elif isinstance(outcome, Exception):
                        errors[key] = outcome
                    else:
                        errors[key] = UpstreamError(str(outcome))
                    continue
                result: BatchFetchResult = outcome
                if key in result.not_found:
                    not_found.add(key)
                elif key in result.errors:
                    err = result.errors[key]
                    if isinstance(err, PaperNotFoundError):
                        not_found.add(key)
                    elif isinstance(err, Exception):
                        errors[key] = err
                    else:
                        errors[key] = UpstreamError(str(err))

        stored_ids = [
            key for key in clean if key not in not_found and key not in errors
        ]
        records = self.db.get_papers(stored_ids)
        for key in stored_ids:
            if key not in records and key not in errors:
                errors[key] = UpstreamError(f"Failed to store paper {key}")
        return records, not_found, errors

    # ------------------------------------------------------------------
    # Paper lookup
    # ------------------------------------------------------------------
    async def get_paper(self, identifier: str, refresh: bool = False) -> Dict:
        key = normalize_doi(identifier) or identifier
        if not key:
            raise PaperNotFoundError("Invalid paper identifier")

        now = time.time()
        cached = self.db.get_paper(key)
        if cached is not None and not refresh:
            if self._is_fresh(cached, now):
                return cached
            # Stale-while-revalidate: return local data immediately.
            self._start_ingest([key])
            return cached

        if cached is not None and refresh:
            records, _not_found, _errors = await self._await_ingest([key])
            if key in records:
                return records[key]
            # Upstream failure/removal while cached: keep serving stale data.
            return cached

        records, not_found, errors = await self._await_ingest([key])
        if key in records:
            return records[key]
        if key in not_found:
            raise PaperNotFoundError(f"Paper not found: {key}")
        err = errors.get(key)
        if isinstance(err, (PaperNotFoundError, UpstreamError)):
            raise err
        if err is not None:
            raise UpstreamError(f"Failed to fetch {key}: {err}")
        raise UpstreamError(f"Failed to fetch paper: {key}")

    # ------------------------------------------------------------------
    # Graph lookup
    # ------------------------------------------------------------------
    async def get_graph(
        self, identifier: str, depth: int, refresh: bool = False
    ) -> Dict:
        root = normalize_doi(identifier) or identifier
        if not root:
            raise PaperNotFoundError("Invalid paper identifier")

        now = time.time()
        stale = False
        partial = False

        root_record = self.db.get_paper(root)
        if root_record is None:
            records, not_found, errors = await self._await_ingest([root])
            if root in records:
                root_record = records[root]
            else:
                if root in not_found:
                    raise PaperNotFoundError(f"Paper not found: {root}")
                err = errors.get(root)
                if isinstance(err, (PaperNotFoundError, UpstreamError)):
                    raise err
                raise UpstreamError(
                    f"Failed to fetch {root}: {err}" if err else f"Failed to fetch {root}"
                )
            now = time.time()
        elif refresh:
            records, _not_found, _errors = await self._await_ingest([root])
            if root in records:
                root_record = records[root]
            now = time.time()
        elif not self._is_fresh(root_record, now):
            stale = True
            self._start_ingest([root])

        nodes: Dict[str, Dict] = {}
        links: Dict[Tuple[str, str, str], Dict] = {}

        def add_node(
            node_id: str,
            title,
            year,
            authors,
            node_type: str,
        ) -> Dict:
            existing = nodes.get(node_id)
            if existing is None:
                existing = {
                    "id": node_id,
                    "title": title or "Unknown",
                    "year": year,
                    "authors": authors,
                    "type": node_type,
                }
                nodes[node_id] = existing
            else:
                if title and title != "Unknown":
                    existing["title"] = title
                if year is not None:
                    existing["year"] = year
                if authors:
                    existing["authors"] = authors
                if node_type == "main" and node_id == root:
                    existing["type"] = "main"
            return existing

        def add_link(source: str, target: str, link_type: str) -> None:
            if source != target:
                links.setdefault(
                    (source, target, link_type),
                    {"source": source, "target": target, "type": link_type},
                )

        add_node(
            root,
            root_record.get("title"),
            root_record.get("year"),
            _author_string(root_record.get("authors")),
            "main",
        )

        frontier: List[str] = [root]
        attempted: Set[str] = {root}

        for level in range(depth):
            if not frontier:
                break
            records = self.db.get_papers(frontier)
            next_frontier: Dict[str, None] = {}

            for cur_id in frontier:
                record = records.get(cur_id)
                if record is None:
                    # Edges for this node are not cached yet; result is usable
                    # but incomplete until the background fetch lands.
                    partial = True
                    self._start_ingest([cur_id])
                    continue

                if not self._is_fresh(record, now):
                    stale = True
                    self._start_ingest([cur_id])

                add_node(
                    cur_id,
                    record.get("title"),
                    record.get("year"),
                    _author_string(record.get("authors")),
                    "main" if cur_id == root else "neighbor",
                )

                # cited_papers = papers this work cites (references)
                for neighbor in record.get("cited_papers", []) or []:
                    nid = neighbor.get("id") or paper_identifier(neighbor)
                    if not nid or nid == cur_id:
                        continue
                    if nid not in nodes and len(nodes) >= MAX_NODES:
                        continue
                    add_node(
                        nid,
                        neighbor.get("title"),
                        neighbor.get("year"),
                        None,
                        "neighbor",
                    )
                    add_link(cur_id, nid, "cited")
                    if nid not in attempted:
                        next_frontier.setdefault(nid, None)

                # related_papers = papers citing this work (citations)
                for neighbor in record.get("related_papers", []) or []:
                    nid = neighbor.get("id") or paper_identifier(neighbor)
                    if not nid or nid == cur_id:
                        continue
                    if nid not in nodes and len(nodes) >= MAX_NODES:
                        continue
                    add_node(
                        nid,
                        neighbor.get("title"),
                        neighbor.get("year"),
                        None,
                        "neighbor",
                    )
                    add_link(nid, cur_id, "referencing")
                    if nid not in attempted:
                        next_frontier.setdefault(nid, None)

            if level == depth - 1 or not next_frontier:
                break

            targets = list(next_frontier.keys())[:MAX_FETCHES]
            attempted.update(targets)

            if refresh:
                await self._await_ingest(targets)
                now = time.time()
            else:
                target_records = self.db.get_papers(targets)
                missing: List[str] = []
                for target_id in targets:
                    target_record = target_records.get(target_id)
                    if target_record is None:
                        missing.append(target_id)
                    elif not self._is_fresh(target_record, now):
                        stale = True
                        self._start_ingest([target_id])
                if missing:
                    partial = True
                    self._start_ingest(missing)

            frontier = targets

        return {
            "nodes": list(nodes.values()),
            "links": list(links.values()),
            "stale": stale,
            "partial": partial,
        }

    async def aclose(self) -> None:
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._inflight.clear()
        await self.api_client.aclose()
