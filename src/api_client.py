import json
import os
import time
from typing import Dict, List, Optional

import requests
from dotenv import load_dotenv

from .utils import CACHE_VERSION, normalize_doi

load_dotenv()


class PaperAPIError(Exception):
    """Base class for Semantic Scholar fetch failures."""


class PaperNotFoundError(PaperAPIError):
    """The requested paper does not exist (S2 400/404)."""


class UpstreamError(PaperAPIError):
    """Transient or unexpected upstream failure (rate limit, 5xx, network)."""


class PaperAPIClient:
    def __init__(self):
        # Configure API clients
        self.semantic_scholar_base_url = "https://api.semanticscholar.org/graph/v1"
        self.api_key = os.getenv("SEMANTIC_SCHOLAR_API_KEY")

    def _retry_delay(self, response: requests.Response, attempt: int) -> float:
        retry_after = response.headers.get("Retry-After")
        if retry_after:
            try:
                return min(max(float(retry_after), 0.0), 5.0)
            except ValueError:
                pass
        return min(2 ** attempt, 5)

    def fetch_paper_by_doi(self, doi: str) -> Dict:
        """
        Fetch paper details using DOI/arXiv/S2 id from Semantic Scholar Graph API.

        Raises PaperNotFoundError when the paper does not exist and UpstreamError
        for rate limits, server errors, timeouts, and malformed responses.
        """
        normalized = normalize_doi(doi)
        if not normalized:
            raise PaperNotFoundError("Invalid paper identifier")

        fields = (
            "title,authors,year,abstract,"
            "citations.title,citations.paperId,citations.externalIds,citations.year,"
            "references.title,references.paperId,references.externalIds,references.year"
        )
        ss_url = f"{self.semantic_scholar_base_url}/paper/{normalized}?fields={fields}"

        headers = {}
        if self.api_key:
            headers["x-api-key"] = self.api_key

        last_error: Optional[UpstreamError] = None
        for attempt in range(2):
            try:
                response = requests.get(ss_url, headers=headers, timeout=10)
            except requests.RequestException as e:
                last_error = UpstreamError(f"Request failed: {e}")
                if attempt == 0:
                    time.sleep(1)
                    continue
                raise last_error from e

            status = response.status_code
            if status == 200:
                try:
                    paper_data = response.json()
                except ValueError as e:
                    raise UpstreamError(f"Invalid JSON response: {e}") from e

                authors = [author.get("name", "Unknown") for author in paper_data.get("authors", [])]
                # 'citations' in S2 Graph API are papers that cite THIS paper;
                # 'references' are papers THIS paper cites.
                citations = self._format_paper_list(paper_data.get("citations", []))
                references = self._format_paper_list(paper_data.get("references", []))

                return {
                    "doi": normalized,
                    "title": paper_data.get("title", "Unknown"),
                    "authors": authors,
                    "year": paper_data.get("year"),
                    "abstract": paper_data.get("abstract", ""),
                    "related_papers": citations[:10],
                    "cited_papers": references[:10],
                    "cache_version": CACHE_VERSION,
                }

            if status in (400, 404):
                raise PaperNotFoundError(f"Paper not found: {normalized} (status {status})")

            if status == 429 or status >= 500:
                last_error = UpstreamError(
                    f"Semantic Scholar error for {normalized}: status {status}"
                )
                if attempt == 0:
                    time.sleep(self._retry_delay(response, attempt))
                    continue
                raise last_error

            raise UpstreamError(f"Semantic Scholar returned status {status} for {normalized}")

        raise last_error or UpstreamError(f"Failed to fetch paper: {normalized}")

    def _format_paper_list(self, papers: List[Dict]) -> List[Dict]:
        """Helper to format paper data from S2 Graph API list"""
        if not papers:
            return []

        formatted = []
        for p in papers:
            if not p:
                continue
            external = p.get("externalIds") or {}
            if not isinstance(external, dict):
                external = {}
            formatted.append({
                "title": p.get("title") or "Unknown",
                "doi": external.get("DOI"),
                "arxiv": external.get("ArXiv"),
                "paperId": p.get("paperId"),
                "year": p.get("year"),
            })
        return formatted

    def save_to_json(self, data: Dict, filename: str = "paper_data.json"):
        """
        Save paper data to a JSON file

        Args:
            data (Dict): Paper metadata to save
            filename (str, optional): Output filename. Defaults to "paper_data.json".
        """
        os.makedirs("outputs", exist_ok=True)
        with open(f"outputs/{filename}", "w", encoding="utf-8") as f:
            json.dump(data, f, indent=4)
