import asyncio
import os
from typing import Dict, List, Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from src.api_client import PaperAPIClient
from src.database import PaperDatabase
from src.utils import normalize_doi

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

db = PaperDatabase()
api_client = PaperAPIClient()

MAX_NODES = 250
CONCURRENCY = 5
_semaphore = asyncio.Semaphore(CONCURRENCY)


class PaperNode(BaseModel):
    id: str
    title: str
    year: Optional[int] = None
    authors: Optional[str] = None
    type: str


class PaperLink(BaseModel):
    source: str
    target: str
    type: str  # "cited" = source cites target; "referencing" = target cites source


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


def _neighbour_id(p: Dict) -> Optional[str]:
    """Identifier for a neighbour stub: DOI/arXiv if present, else S2 id."""
    if p.get("doi"):
        return normalize_doi(p["doi"])
    if p.get("paperId"):
        return f"S2:{p['paperId']}"
    return None


async def _fetch_paper(doi: str) -> Optional[Dict]:
    """DB first, else Semantic Scholar (sync client run in a thread)."""
    data = db.get_paper_by_doi(doi)
    if data:
        return data
    async with _semaphore:
        data = await asyncio.to_thread(api_client.fetch_paper_by_doi, doi)
    if data:
        db.upsert_paper(data)
    return data


@app.get("/search/{search_term:path}")
async def search_paper(search_term: str):
    doi = normalize_doi(search_term)
    if not doi:
        raise HTTPException(status_code=400, detail="Invalid DOI/Identifier")
    paper_data = db.get_paper_by_doi(doi)
    if not paper_data:
        paper_data = await _fetch_paper(doi)
    if not paper_data:
        raise HTTPException(status_code=404, detail=f"Paper not found: {doi}")
    return paper_data


@app.get("/graph", response_model=GraphResponse)
async def get_graph(doi: str, depth: int = Query(1, ge=0, le=3)):
    root = normalize_doi(doi)
    if not root:
        raise HTTPException(status_code=400, detail="Invalid DOI/Identifier")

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

    root_data = await _fetch_paper(root)
    if not root_data:
        raise HTTPException(status_code=404, detail=f"Paper not found: {root}")
    add_node(root, root_data.get("title"), root_data.get("year"),
             root_data.get("authors"), "main")

    # Breadth-first by level. Neighbours at the deepest level become stub
    # nodes (title/year from the parent's list) instead of costing a fetch
    # each, so every link target exists and no level explodes unboundedly.
    frontier = {root: root_data}
    for _level in range(depth):
        # Expand every frontier paper into neighbour stubs + links.
        next_frontier = {}
        for cur_id, data in frontier.items():
            # cited_papers = references: cur cites them
            for p in data.get("cited_papers", []) or []:
                nid = _neighbour_id(p)
                if nid and len(nodes) < MAX_NODES:
                    add_node(nid, p.get("title"), p.get("year"), None, "neighbor")
                    add_link(cur_id, nid, "cited")
                    next_frontier.setdefault(nid, None)
            # related_papers = citations: they cite cur
            for p in data.get("related_papers", []) or []:
                nid = _neighbour_id(p)
                if nid and len(nodes) < MAX_NODES:
                    add_node(nid, p.get("title"), p.get("year"), None, "neighbor")
                    add_link(nid, cur_id, "referencing")
                    next_frontier.setdefault(nid, None)

        if _level == depth - 1 or not next_frontier:
            break

        # Fetch the next level (bounded concurrency) to expand it further.
        fetched = await asyncio.gather(
            *(_fetch_paper(nid) for nid in next_frontier), return_exceptions=True)
        frontier = {}
        for nid, data in zip(next_frontier, fetched):
            if isinstance(data, dict) and data:
                frontier[nid] = data
                node = nodes[nid]
                node.year = data.get("year", node.year)
                node.authors = _author_string(data.get("authors")) or node.authors
                if data.get("title"):
                    node.title = data["title"]
        if not frontier:
            break

    # Drop any link whose endpoint never materialised (paranoia; stubs make this rare)
    links = {k: v for k, v in links.items() if v.source in nodes and v.target in nodes}
    return GraphResponse(nodes=list(nodes.values()), links=list(links.values()))


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8000"))  # pinned: frontend defaults to 8000
    uvicorn.run(app, host=os.getenv("HOST", "127.0.0.1"), port=port)
