import asyncio
import os
from collections import defaultdict, deque
from pathlib import Path
from time import monotonic
from typing import Dict, List, Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from src.api_client import PaperAPIClient, PaperNotFoundError, UpstreamError
from src.database import PaperDatabase
from src.utils import CACHE_VERSION, normalize_doi, paper_identifier

app = FastAPI(title="Research Paper Explorer")

db = PaperDatabase()
api_client = PaperAPIClient()

FRONTEND_DIST = Path(__file__).resolve().parent / "frontend" / "dist"

MAX_NODES = 250
MAX_FETCHES = 50
MAX_DEPTH = 2
CONCURRENCY = 5
_semaphore = asyncio.Semaphore(CONCURRENCY)
_graph_semaphore = asyncio.Semaphore(2)

RATE_LIMIT_WINDOW = 60.0
RATE_LIMIT_MAX = int(os.getenv("API_RATE_LIMIT_PER_MINUTE", "60"))
_rate_buckets = defaultdict(deque)


async def _rate_limit(request: Request):
    """Small in-memory per-IP throttle for upstream-backed endpoints."""
    if RATE_LIMIT_MAX <= 0:
        return
    ip = request.client.host if request.client else "unknown"
    now = monotonic()
    bucket = _rate_buckets[ip]
    while bucket and now - bucket[0] > RATE_LIMIT_WINDOW:
        bucket.popleft()
    if len(bucket) >= RATE_LIMIT_MAX:
        raise HTTPException(status_code=429, detail="Too many requests, please retry later")
    bucket.append(now)


class PaperNode(BaseModel):
    id: str
    title: str
    year: Optional[int] = None
    authors: Optional[str] = None
    type: str


class PaperLink(BaseModel):
    source: str
    target: str
    type: str  # origin list: "cited" (root references) or "referencing" (root citations)

    # Edges always point from citing paper -> cited paper.


class GraphResponse(BaseModel):
    nodes: List[PaperNode]
    links: List[PaperLink]


def _author_string(authors) -> Optional[str]:
    if not authors:
        return None
    if isinstance(authors, str):
        return authors
    parts = [a.get("name", "") if isinstance(a, dict) else str(a) for a in authors]
    return ", ".join(p for p in parts if p) or None


async def _fetch_paper(doi: str, refresh: bool = False) -> Dict:
    """DB first, else Semantic Scholar (sync client run in a thread)."""
    cached = db.get_paper_by_doi(doi)
    fresh = cached is not None and cached.get("cache_version", 1) >= CACHE_VERSION
    if fresh and not refresh:
        return cached

    try:
        async with _semaphore:
            data = await asyncio.to_thread(api_client.fetch_paper_by_doi, doi)
    except (PaperNotFoundError, UpstreamError):
        if cached is not None:
            return cached  # stale cache fallback on upstream failure/refresh miss
        raise

    db.upsert_paper(data)
    return data


async def _fetch_root(doi: str, refresh: bool = False) -> Dict:
    try:
        return await _fetch_paper(doi, refresh=refresh)
    except PaperNotFoundError:
        raise HTTPException(status_code=404, detail=f"Paper not found: {doi}")
    except UpstreamError as e:
        raise HTTPException(status_code=502, detail=f"Upstream API error: {e}")


@app.get("/api/health")
async def health():
    return {"status": "ok"}


@app.get("/api/search/{search_term:path}")
async def search_paper(
    search_term: str,
    refresh: bool = Query(False),
    _=Depends(_rate_limit),
):
    doi = normalize_doi(search_term)
    if not doi:
        raise HTTPException(status_code=400, detail="Invalid DOI/Identifier")
    return await _fetch_root(doi, refresh=refresh)


@app.get("/api/graph", response_model=GraphResponse)
async def get_graph(
    doi: str,
    depth: int = Query(1, ge=0, le=MAX_DEPTH),
    refresh: bool = Query(False),
    _=Depends(_rate_limit),
):
    root = normalize_doi(doi)
    if not root:
        raise HTTPException(status_code=400, detail="Invalid DOI/Identifier")

    async with _graph_semaphore:
        nodes: Dict[str, PaperNode] = {}
        links: Dict[tuple, PaperLink] = {}

        def add_node(node_id: str, title, year, authors, node_type: str):
            if node_id not in nodes:
                nodes[node_id] = PaperNode(id=node_id, title=title or "Unknown",
                                           year=year, authors=_author_string(authors),
                                           type=node_type)

        def add_link(source: str, target: str, link_type: str):
            if source != target:
                links.setdefault((source, target, link_type),
                                 PaperLink(source=source, target=target, type=link_type))

        root_data = await _fetch_root(root, refresh=refresh)
        add_node(root, root_data.get("title"), root_data.get("year"),
                 root_data.get("authors"), "main")

        # Breadth-first by level. Neighbours at the deepest level become stub
        # nodes (title/year from the parent's list) instead of costing a fetch
        # each, so every link target exists and no level explodes unboundedly.
        frontier = {root: root_data}
        attempted = {root}
        fetches_used = 0

        for level in range(depth):
            next_frontier: Dict[str, None] = {}

            for cur_id, data in frontier.items():
                for p in data.get("cited_papers", []) or []:
                    nid = paper_identifier(p)
                    if not nid:
                        continue
                    if nid not in nodes and len(nodes) >= MAX_NODES:
                        continue
                    add_node(nid, p.get("title"), p.get("year"), None, "neighbor")
                    add_link(cur_id, nid, "cited")
                    if nid not in attempted:
                        next_frontier.setdefault(nid, None)

                for p in data.get("related_papers", []) or []:
                    nid = paper_identifier(p)
                    if not nid:
                        continue
                    if nid not in nodes and len(nodes) >= MAX_NODES:
                        continue
                    add_node(nid, p.get("title"), p.get("year"), None, "neighbor")
                    add_link(nid, cur_id, "referencing")
                    if nid not in attempted:
                        next_frontier.setdefault(nid, None)

            if level == depth - 1 or not next_frontier:
                break

            budget = MAX_FETCHES - fetches_used
            if budget <= 0:
                break
            targets = list(next_frontier)[:budget]
            fetches_used += len(targets)
            attempted.update(targets)

            results = await asyncio.gather(
                *(_fetch_paper(nid, refresh=refresh) for nid in targets),
                return_exceptions=True,
            )
            frontier = {}
            for nid, result in zip(targets, results):
                if isinstance(result, Exception):
                    if not isinstance(result, (PaperNotFoundError, UpstreamError)):
                        print(f"Unexpected error fetching {nid}: {result!r}")
                    continue
                if not result:
                    continue
                frontier[nid] = result
                node = nodes.get(nid)
                if node is not None:
                    if result.get("year") is not None:
                        node.year = result.get("year")
                    node.authors = _author_string(result.get("authors")) or node.authors
                    if result.get("title"):
                        node.title = result["title"]
            if not frontier:
                break

        # Drop any link whose endpoint never materialised (stubs make this rare)
        links = {k: v for k, v in links.items() if v.source in nodes and v.target in nodes}
        return GraphResponse(nodes=list(nodes.values()), links=list(links.values()))


# Serve the built React app from the same origin. API routes above take
# precedence; the catch-all below only handles non-API requests.
if FRONTEND_DIST.is_dir():
    assets_dir = FRONTEND_DIST / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")
else:
    print(
        "Frontend build not found. Run `npm --prefix frontend run build` "
        "to serve the UI from this process."
    )


def _spa_response(full_path: str):
    if not FRONTEND_DIST.is_dir():
        return HTMLResponse(
            "<h1>Frontend build not found</h1>"
            "<p>Run <code>npm --prefix frontend run build</code> and restart the server.</p>",
            status_code=503,
        )

    if full_path == "api" or full_path.startswith("api/"):
        raise HTTPException(status_code=404)

    target = (FRONTEND_DIST / full_path).resolve()
    try:
        target.relative_to(FRONTEND_DIST.resolve())
    except ValueError:
        raise HTTPException(status_code=404)

    if target.is_file():
        return FileResponse(target)
    return FileResponse(FRONTEND_DIST / "index.html")


@app.get("/", include_in_schema=False)
async def spa_root():
    return _spa_response("")


@app.get("/{full_path:path}", include_in_schema=False)
async def spa_fallback(full_path: str):
    return _spa_response(full_path)


def run_server():
    import uvicorn

    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "8000"))
    print(f"Starting Research Paper Explorer on http://{host}:{port}")
    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    run_server()
