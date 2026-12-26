import re
from typing import Dict, Optional

# Bump when the cached paper/neighbour payload shape changes. Older cached
# rows are treated as stale and transparently refetched (see server._fetch_paper).
CACHE_VERSION = 3

_ARXIV_NEW = r"\d{4}\.\d{4,5}(v\d+)?"
_ARXIV_OLD = r"[a-z\-]+(\.[A-Z]{2})?/\d{7}(v\d+)?"
_ARXIV_PATTERN = re.compile(rf"(arXiv:)?({_ARXIV_NEW}|{_ARXIV_OLD})", re.IGNORECASE)
_BARE_ARXIV_NEW = re.compile(rf"{_ARXIV_NEW}")
_BARE_ARXIV_OLD = re.compile(rf"{_ARXIV_OLD}", re.IGNORECASE)
_DOI_PATTERN = re.compile(r"10\.\d{4,9}/[-._;()/:A-Z0-9]+", re.IGNORECASE)


def _strip_doi_tail(value: str) -> str:
    """Trim sentence punctuation and unbalanced closing brackets from a DOI."""
    while value and value[-1] in ".,;:":
        value = value[:-1]
    pairs = {")": "(", "]": "[", "}": "{"}
    while value and value[-1] in pairs:
        close, opening = value[-1], pairs[value[-1]]
        if value.count(close) > value.count(opening):
            value = value[:-1]
            while value and value[-1] in ".,;:":
                value = value[:-1]
        else:
            break
    return value


def normalize_doi(doi: str) -> str:
    """
    Extract the DOI or arXiv ID and return an S2-compatible identifier.
    Supports formats like:
    - https://doi.org/10.1145/3313831.3376232
    - https://doi.org/10.48550/arXiv.1706.03762
    - https://arxiv.org/abs/1706.03762
    - 10.1145/3313831.3376232
    - arXiv:1706.03762
    - hep-th/9901001 (old-style arXiv id)
    - S2:12345
    """
    if not doi:
        return ""

    doi = str(doi).strip()

    # Already normalized?
    if doi.startswith(("DOI:", "ARXIV:")):
        return doi
    if doi.lower().startswith("s2:"):
        return f"S2:{doi[3:]}"

    arxiv_match = _ARXIV_PATTERN.search(doi)
    doi_match = _DOI_PATTERN.search(doi)

    # If it's an arXiv-prefixed DOI or an arXiv link, prefer the arXiv identifier
    if "arxiv" in doi.lower() and arxiv_match:
        return f"ARXIV:{arxiv_match.group(2)}"

    if _BARE_ARXIV_NEW.fullmatch(doi):
        return f"ARXIV:{doi}"

    if _BARE_ARXIV_OLD.fullmatch(doi):
        return f"ARXIV:{doi}"

    if doi_match:
        cleaned = _strip_doi_tail(doi_match.group(0))
        if cleaned:
            return f"DOI:{cleaned}"

    return doi


def paper_identifier(paper: Dict) -> str:
    """Return the canonical graph/DB identifier for a neighbour paper dict."""
    if not isinstance(paper, dict):
        return ""

    graph_id = paper.get("id")
    if isinstance(graph_id, str) and graph_id.startswith(("DOI:", "ARXIV:", "S2:")):
        return normalize_doi(graph_id)

    doi = paper.get("doi")
    if doi:
        normalized = normalize_doi(doi)
        if normalized:
            return normalized

    arxiv = paper.get("arxiv")
    if arxiv:
        return normalize_doi(f"ARXIV:{str(arxiv).strip()}")

    paper_id = paper.get("paperId")
    if paper_id:
        return f"S2:{paper_id}"

    return ""
