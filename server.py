import os
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from pathlib import Path
from time import monotonic
from typing import List, Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from src.api_client import PaperAPIClient, PaperNotFoundError, UpstreamError
from src.database import PaperDatabase
from src.paper_service import PaperService
from src.utils import normalize_doi

db = PaperDatabase(os.getenv("PAPER_DB_PATH", "paper_explorer.db"))
api_client = PaperAPIClient()
service = PaperService(db, api_client)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    try:
        yield
    finally:
        await service.aclose()


app = FastAPI(title="Research Paper Explorer", lifespan=lifespan)

FRONTEND_DIST = Path(__file__).resolve().parent / "frontend" / "dist"

MAX_DEPTH = 2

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
    # True when some cached data is being revalidated in the background.
    stale: bool = False
    # True when a follow-up fetch is needed to complete deeper levels.
    partial: bool = False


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
    try:
        return await service.get_paper(doi, refresh=refresh)
    except PaperNotFoundError:
        raise HTTPException(status_code=404, detail=f"Paper not found: {doi}")
    except UpstreamError as exc:
        raise HTTPException(status_code=502, detail=f"Upstream API error: {exc}")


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
    try:
        result = await service.get_graph(root, depth=depth, refresh=refresh)
    except PaperNotFoundError:
        raise HTTPException(status_code=404, detail=f"Paper not found: {root}")
    except UpstreamError as exc:
        raise HTTPException(status_code=502, detail=f"Upstream API error: {exc}")
    return GraphResponse(**result)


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
