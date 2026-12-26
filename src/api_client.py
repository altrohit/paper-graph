from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set

import httpx
from dotenv import load_dotenv

from .utils import CACHE_VERSION, normalize_doi

load_dotenv()

logger = logging.getLogger(__name__)

# Nested references/citations on the batch endpoint return S2's first page of
# neighbours (no nested limit parameter is supported); we truncate locally to
# GRAPH_NEIGHBOR_LIMIT before storing them. Keeping metadata + both neighbour
# lists in one batch request is far gentler on S2 rate limits than per-paper
# edge calls.
BATCH_PAPER_FIELDS = (
    "title,year,authors,abstract,"
    "references.title,references.year,references.externalIds,references.paperId,"
    "citations.title,citations.year,citations.externalIds,citations.paperId"
)
BATCH_SIZE = 100


class PaperAPIError(Exception):
    """Base class for Semantic Scholar fetch failures."""


class PaperNotFoundError(PaperAPIError):
    """The requested paper does not exist (S2 400/404)."""


class UpstreamError(PaperAPIError):
    """Transient or unexpected upstream failure (rate limit, 5xx, network)."""


@dataclass
class BatchFetchResult:
    """Outcome of one batched upstream ingestion."""

    papers: Dict[str, Dict] = field(default_factory=dict)
    not_found: Set[str] = field(default_factory=set)
    errors: Dict[str, Exception] = field(default_factory=dict)


class CircuitBreaker:
    """Tiny in-process circuit breaker for Semantic Scholar calls."""

    def __init__(self, failure_threshold: int = 5, reset_timeout: float = 30.0):
        self.failure_threshold = max(1, failure_threshold)
        self.reset_timeout = max(0.0, reset_timeout)
        self.failures = 0
        self._opened_at = 0.0
        self.state = "closed"

    def allow_request(self) -> bool:
        if self.state == "open":
            if time.monotonic() - self._opened_at >= self.reset_timeout:
                self.state = "half_open"
                return True
            return False
        return True

    def record_success(self) -> None:
        self.failures = 0
        self.state = "closed"

    def record_failure(self) -> None:
        self.failures += 1
        if self.state == "half_open" or self.failures >= self.failure_threshold:
            self.state = "open"
            self._opened_at = time.monotonic()


class PaperAPIClient:
    """Semantic Scholar Graph API client.

    The server uses the async batch/pooled methods; the CLI keeps using the
    synchronous ``fetch_paper_by_doi`` helper so existing commands still work.
    """

    def __init__(self):
        self.semantic_scholar_base_url = "https://api.semanticscholar.org/graph/v1"
        self.api_key = os.getenv("SEMANTIC_SCHOLAR_API_KEY")
        self.timeout = float(os.getenv("UPSTREAM_TIMEOUT_SECONDS", "10"))
        self.max_attempts = max(1, int(os.getenv("UPSTREAM_MAX_ATTEMPTS", "2")))
        self.max_connections = max(1, int(os.getenv("UPSTREAM_MAX_CONNECTIONS", "20")))
        self.concurrency = max(1, int(os.getenv("UPSTREAM_CONCURRENCY", "5")))
        self._semaphore = asyncio.Semaphore(self.concurrency)
        self.breaker = CircuitBreaker(
            failure_threshold=int(os.getenv("UPSTREAM_CIRCUIT_FAILURE_THRESHOLD", "5")),
            reset_timeout=float(os.getenv("UPSTREAM_CIRCUIT_RESET_SECONDS", "30")),
        )
        self._headers = {"x-api-key": self.api_key} if self.api_key else {}
        self._client: Optional[httpx.AsyncClient] = None

    # ------------------------------------------------------------------
    # Shared async client plumbing
    # ------------------------------------------------------------------
    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self.timeout),
                limits=httpx.Limits(
                    max_connections=self.max_connections,
                    max_keepalive_connections=min(10, self.max_connections),
                ),
                headers=self._headers,
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    def _retry_delay(self, response: Optional[httpx.Response], attempt: int) -> float:
        if response is not None:
            retry_after = response.headers.get("Retry-After")
            if retry_after:
                try:
                    return min(max(float(retry_after), 0.0), 5.0)
                except ValueError:
                    pass
        return float(min(2 ** attempt, 5))

    async def _request_json(
        self,
        method: str,
        url: str,
        *,
        params: Optional[Dict] = None,
        json_body: Optional[Dict] = None,
    ) -> object:
        client = self._get_client()
        last_error: Optional[UpstreamError] = None

        for attempt in range(self.max_attempts):
            if not self.breaker.allow_request():
                raise last_error or UpstreamError("Semantic Scholar circuit breaker is open")

            try:
                async with self._semaphore:
                    response = await client.request(method, url, params=params, json=json_body)
            except httpx.HTTPError as exc:
                self.breaker.record_failure()
                last_error = UpstreamError(f"Request failed: {exc}")
                if attempt + 1 < self.max_attempts:
                    await asyncio.sleep(self._retry_delay(None, attempt) + random.uniform(0, 0.25))
                    continue
                raise last_error from exc

            status = response.status_code
            if status == 200:
                self.breaker.record_success()
                try:
                    return response.json()
                except ValueError as exc:
                    self.breaker.record_failure()
                    raise UpstreamError(f"Invalid JSON response: {exc}") from exc

            if status in (400, 404):
                raise PaperNotFoundError(f"Paper not found (status {status})")

            if status == 429 or status >= 500:
                self.breaker.record_failure()
                last_error = UpstreamError(f"Semantic Scholar error: status {status}")
                if attempt + 1 < self.max_attempts:
                    delay = self._retry_delay(response, attempt) + random.uniform(0, 0.25)
                    await asyncio.sleep(delay)
                    continue
                raise last_error

            self.breaker.record_failure()
            raise UpstreamError(f"Semantic Scholar returned status {status}")

        raise last_error or UpstreamError("Failed to fetch from Semantic Scholar")

    # ------------------------------------------------------------------
    # Neighbor helpers
    # ------------------------------------------------------------------
    def _format_paper(self, paper: Dict) -> Dict:
        external = paper.get("externalIds") or {}
        if not isinstance(external, dict):
            external = {}
        return {
            "title": paper.get("title") or "Unknown",
            "doi": external.get("DOI"),
            "arxiv": external.get("ArXiv"),
            "paperId": paper.get("paperId"),
            "year": paper.get("year"),
        }

    def _format_paper_list(self, papers: List[Dict]) -> List[Dict]:
        """Helper to format paper data from S2 Graph API list."""
        if not papers:
            return []
        return [self._format_paper(p) for p in papers if isinstance(p, dict)]

    # ------------------------------------------------------------------
    # Async batched ingestion (used by server service)
    # ------------------------------------------------------------------
    async def fetch_papers(
        self, identifiers: List[str], *, neighbor_limit: int = 10
    ) -> BatchFetchResult:
        """Fetch metadata + bounded neighbour lists for a batch of papers.

        One POST /paper/batch call per chunk returns paper metadata plus its
        references/citations; neighbour lists are truncated to
        ``neighbor_limit`` before they reach the cache. Upstream failures are
        reported on the result for individual papers where possible; request
        level failures (429/5xx/network/circuit open) raise UpstreamError and
        ``400/404`` lookups raise PaperNotFoundError.
        """
        result = BatchFetchResult()
        clean_ids: List[str] = []
        seen: Set[str] = set()
        for raw in identifiers:
            key = normalize_doi(raw) or raw
            if key and key not in seen:
                seen.add(key)
                clean_ids.append(key)
        if not clean_ids:
            return result

        for start in range(0, len(clean_ids), BATCH_SIZE):
            chunk = clean_ids[start:start + BATCH_SIZE]
            try:
                payload = await self._request_json(
                    "POST",
                    f"{self.semantic_scholar_base_url}/paper/batch",
                    params={"fields": BATCH_PAPER_FIELDS},
                    json_body={"ids": chunk},
                )
            except PaperNotFoundError:
                result.not_found.update(chunk)
                continue
            except UpstreamError as exc:
                for paper_id in chunk:
                    result.errors[paper_id] = exc
                continue

            if not isinstance(payload, list) or len(payload) != len(chunk):
                error = UpstreamError("Unexpected Semantic Scholar batch response")
                for paper_id in chunk:
                    result.errors[paper_id] = error
                continue

            for paper_id, meta in zip(chunk, payload):
                if not isinstance(meta, dict):
                    result.not_found.add(paper_id)
                    continue
                authors = [
                    author.get("name", "Unknown")
                    for author in (meta.get("authors") or [])
                    if isinstance(author, dict)
                ]
                references = self._format_paper_list(
                    meta.get("references") or []
                )[:neighbor_limit]
                citations = self._format_paper_list(
                    meta.get("citations") or []
                )[:neighbor_limit]
                result.papers[paper_id] = {
                    "id": paper_id,
                    "doi": paper_id,
                    "title": meta.get("title") or "Unknown",
                    "authors": authors,
                    "year": meta.get("year"),
                    "abstract": meta.get("abstract") or "",
                    "cited_papers": references,
                    "related_papers": citations,
                    "cache_version": CACHE_VERSION,
                }
        return result

    # ------------------------------------------------------------------
    # Synchronous CLI compatibility
    # ------------------------------------------------------------------
    def fetch_paper_by_doi(self, doi: str) -> Dict:
        """Fetch a paper synchronously for the CLI."""
        normalized = normalize_doi(doi)
        if not normalized:
            raise PaperNotFoundError("Invalid paper identifier")

        fields = (
            "title,authors,year,abstract,"
            "citations.title,citations.paperId,citations.externalIds,citations.year,"
            "references.title,references.paperId,references.externalIds,references.year"
        )
        url = f"{self.semantic_scholar_base_url}/paper/{normalized}?fields={fields}"

        last_error: Optional[UpstreamError] = None
        with httpx.Client(timeout=self.timeout, headers=self._headers) as client:
            for attempt in range(self.max_attempts):
                try:
                    response = client.get(url)
                except httpx.HTTPError as exc:
                    last_error = UpstreamError(f"Request failed: {exc}")
                    if attempt + 1 < self.max_attempts:
                        time.sleep(1)
                        continue
                    raise last_error from exc

                status = response.status_code
                if status == 200:
                    try:
                        paper_data = response.json()
                    except ValueError as exc:
                        raise UpstreamError(f"Invalid JSON response: {exc}") from exc

                    citations = self._format_paper_list(paper_data.get("citations", []))
                    references = self._format_paper_list(paper_data.get("references", []))
                    return {
                        "doi": normalized,
                        "title": paper_data.get("title", "Unknown"),
                        "authors": [
                            author.get("name", "Unknown")
                            for author in paper_data.get("authors", [])
                            if isinstance(author, dict)
                        ],
                        "year": paper_data.get("year"),
                        "abstract": paper_data.get("abstract", ""),
                        "related_papers": citations[:10],
                        "cited_papers": references[:10],
                        "cache_version": CACHE_VERSION,
                    }

                if status in (400, 404):
                    raise PaperNotFoundError(
                        f"Paper not found: {normalized} (status {status})"
                    )

                if status == 429 or status >= 500:
                    last_error = UpstreamError(
                        f"Semantic Scholar error for {normalized}: status {status}"
                    )
                    if attempt + 1 < self.max_attempts:
                        time.sleep(self._retry_delay(response, attempt))
                        continue
                    raise last_error

                raise UpstreamError(
                    f"Semantic Scholar returned status {status} for {normalized}"
                )

        raise last_error or UpstreamError(f"Failed to fetch paper: {normalized}")

    def save_to_json(self, data: Dict, filename: str = "paper_data.json"):
        """Save paper data to a JSON file."""
        os.makedirs("outputs", exist_ok=True)
        with open(f"outputs/{filename}", "w", encoding="utf-8") as f:
            json.dump(data, f, indent=4)
