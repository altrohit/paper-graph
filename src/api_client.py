import re
import requests
import json
import os
import time
from typing import Dict, List
from dotenv import load_dotenv
from .utils import normalize_doi

load_dotenv()

class PaperAPIClient:
    def __init__(self):
        # Configure API clients
        self.semantic_scholar_base_url = "https://api.semanticscholar.org/graph/v1"
        self.api_key = os.getenv("SEMANTIC_SCHOLAR_API_KEY")

    def fetch_paper_by_doi(self, doi: str):
        """
        Fetch paper details using DOI from Semantic Scholar Graph API.
        Returns None on any failure (callers must not persist that).
        """
        try:
            doi = normalize_doi(doi)
            if not doi:
                return None

            fields = "title,authors,year,abstract,citations.title,citations.paperId,citations.externalIds,citations.year,references.title,references.paperId,references.externalIds,references.year"
            ss_url = f"{self.semantic_scholar_base_url}/paper/{doi}?fields={fields}"

            headers = {}
            if self.api_key:
                headers["x-api-key"] = self.api_key

            response = requests.get(ss_url, headers=headers, timeout=10)
            if response.status_code == 429:  # rate limited: back off once, then give up
                retry_after = min(float(response.headers.get("Retry-After", 1) or 1), 5)
                time.sleep(retry_after)
                response = requests.get(ss_url, headers=headers, timeout=10)
            
            if response.status_code == 200:
                paper_data = response.json()
                
                # Format authors
                authors = [author.get("name", "Unknown") for author in paper_data.get("authors", [])]
                
                # Format citations and references
                # Note: 'citations' in S2 Graph API are papers that cite THIS paper
                # 'references' are papers THIS paper cites.
                citations = self._format_paper_list(paper_data.get("citations", []))
                references = self._format_paper_list(paper_data.get("references", []))
                
                return {
                    "doi": doi,
                    "title": paper_data.get("title", "Unknown"),
                    "authors": authors,
                    "year": paper_data.get("year"),
                    "abstract": paper_data.get("abstract", ""),
                    "related_papers": citations[:10], # Keep previous limit
                    "cited_papers": references[:10]   # Keep previous limit
                }
            else:
                print(f"Error fetching paper {doi}: status {response.status_code}")
                return None

        except Exception as e:
            print(f"Error fetching paper: {e}")
            return None

    def _format_paper_list(self, papers: List[Dict]) -> List[Dict]:
        """Helper to format paper data from S2 Graph API list"""
        if not papers:
            return []
            
        formatted = []
        for p in papers:
            if not p:
                continue
            # S2 Graph API nested DOI in externalIds
            doi = p.get("externalIds", {}).get("DOI") if p.get("externalIds") else None
            formatted.append({
                "title": p.get("title", "Unknown"),
                "doi": doi,
                "paperId": p.get("paperId"),
                "year": p.get("year")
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
        with open(f"outputs/{filename}", "w") as f:
            json.dump(data, f, indent=4)
