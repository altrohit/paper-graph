import re

def normalize_doi(doi: str) -> str:
    """
    Extract the DOI or arXiv ID and return an S2-compatible identifier.
    Supports formats like:
    - https://doi.org/10.1145/3313831.3376232
    - https://doi.org/10.48550/arXiv.1706.03762
    - https://arxiv.org/abs/1706.03762
    - 10.1145/3313831.3376232
    - arXiv:1706.03762
    - S2:12345
    """
    if not doi:
        return ""
    
    doi = doi.strip()
    
    # Already normalized?
    if doi.startswith(("DOI:", "ARXIV:", "S2:")):
        return doi

    # Check for arXiv ID specifically first (especially in DOI links)
    arxiv_pattern = r"(arXiv:)?(\d{4}\.\d{4,5}(v\d+)?|[a-z\-]+(\.[A-Z]{2})?/\d{7}(v\d+)?)"
    arxiv_match = re.search(arxiv_pattern, doi, re.IGNORECASE)
    
    # Check for general DOI
    doi_pattern = r"10\.\d{4,9}/[-._;()/:A-Z0-9]+"
    doi_match = re.search(doi_pattern, doi, re.IGNORECASE)
    
    # If it's an arXiv-prefixed DOI or an arXiv link, prefer the arXiv identifier
    if "arxiv" in doi.lower() and arxiv_match:
        # Extract only the ID part (group 2 in the regex)
        return f"ARXIV:{arxiv_match.group(2)}"
    
    if re.fullmatch(r"\d{4}\.\d{4,5}(v\d+)?", doi):  # bare arXiv id, e.g. 1706.03762
        return f"ARXIV:{doi}"

    if doi_match:
        return f"DOI:{doi_match.group(0)}"
        
    # S2ID fallback
    if doi.startswith("S2:"):
        return doi
    
    return doi
