import json
import sqlite3
import threading
import traceback
from contextlib import closing
from datetime import datetime
from typing import Dict, List, Optional

from .utils import normalize_doi, paper_identifier


class PaperDatabase:
    def __init__(self, db_path: str = 'paper_explorer.db'):
        """
        Initialize SQLite database for paper exploration

        Args:
            db_path (str): Path to the SQLite database file
        """
        self.db_path = db_path
        self._write_lock = threading.RLock()
        self._create_tables()

    def _connect(self) -> sqlite3.Connection:
        """Open a connection with row factory and busy timeout."""
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn

    def _create_tables(self):
        """
        Create tables and normalize legacy cached rows.
        """
        with closing(self._connect()) as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            with conn:
                cursor = conn.cursor()

                # Papers table
                cursor.execute('''
                CREATE TABLE IF NOT EXISTS papers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    doi TEXT UNIQUE,
                    title TEXT,
                    authors TEXT,
                    year INTEGER,
                    abstract TEXT,
                    field TEXT,
                    retrieved_at TEXT,
                    raw_data TEXT
                )
                ''')

                # Separate references table
                cursor.execute('''
                CREATE TABLE IF NOT EXISTS paper_references (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_doi TEXT,
                    target_doi TEXT,
                    reference_type TEXT,
                    UNIQUE(source_doi, target_doi)
                )
                ''')

                # Drop rows polluted by failed fetches (empty/default DOI, see upsert guard)
                cursor.execute("DELETE FROM papers WHERE doi IS NULL OR trim(doi) = ''")
                self._normalize_existing_data(cursor)

    def _normalize_existing_data(self, cursor: sqlite3.Cursor):
        """Repair legacy rows: canonical identifiers in papers and paper_references."""
        # Rebuild references table only if any identifier needs normalizing.
        refs = cursor.execute(
            "SELECT source_doi, target_doi, reference_type FROM paper_references"
        ).fetchall()
        needs_rebuild = any(
            not (r["source_doi"] or "")
            or not (r["target_doi"] or "")
            or normalize_doi(r["source_doi"]) != r["source_doi"]
            or normalize_doi(r["target_doi"]) != r["target_doi"]
            for r in refs
        )
        if needs_rebuild:
            cursor.execute("DELETE FROM paper_references")
            for r in refs:
                source = normalize_doi(r["source_doi"] or "")
                target = normalize_doi(r["target_doi"] or "")
                if source and target:
                    cursor.execute('''
                    INSERT OR IGNORE INTO paper_references
                    (source_doi, target_doi, reference_type)
                    VALUES (?, ?, ?)
                    ''', (source, target, r["reference_type"]))

        # Normalize paper DOIs; keep the newest row when duplicates collapse.
        # Keyed on the existing doi value (not an id column): older DBs defined
        # papers without an id column / with doi as PRIMARY KEY.
        rows = cursor.execute(
            "SELECT doi, raw_data FROM papers ORDER BY retrieved_at DESC"
        ).fetchall()
        keepers = {}
        duplicate_dois = []
        for row in rows:
            old_doi = row["doi"] or ""
            canonical = normalize_doi(old_doi)
            if not canonical or canonical in keepers:
                duplicate_dois.append(old_doi)
                continue
            try:
                raw = json.loads(row["raw_data"]) if row["raw_data"] else {}
            except (TypeError, ValueError):
                raw = {}
            if not isinstance(raw, dict):
                raw = {}
            keepers[canonical] = (old_doi, raw)

        for old_doi in duplicate_dois:
            cursor.execute("DELETE FROM papers WHERE doi = ?", (old_doi,))

        for canonical, (old_doi, raw) in keepers.items():
            if old_doi != canonical or raw.get("doi") != canonical:
                raw["doi"] = canonical
                cursor.execute(
                    "UPDATE papers SET doi = ?, raw_data = ? WHERE doi = ?",
                    (canonical, json.dumps(raw), old_doi),
                )

    def upsert_paper(self, paper_data: Dict):
        """
        Insert or update paper data in the database

        Args:
            paper_data (Dict): Paper metadata
        """
        # Never persist a failed/empty fetch (api_client raises on failure)
        if not paper_data:
            return
        doi = normalize_doi(paper_data.get('doi', ''))
        if not doi:
            return

        stored_data = dict(paper_data)
        stored_data['doi'] = doi

        try:
            with self._write_lock, closing(self._connect()) as conn:
                with conn:
                    cursor = conn.cursor()

                    title = stored_data.get('title', 'Unknown Title')
                    authors = json.dumps(stored_data.get('authors', []))
                    year = stored_data.get('year', 0)
                    abstract = stored_data.get('abstract', '')
                    field = stored_data.get('field', 'Unknown')
                    retrieved_at = datetime.now().isoformat()
                    raw_data = json.dumps(stored_data)

                    # Upsert paper data
                    cursor.execute('''
                    INSERT OR REPLACE INTO papers
                    (doi, title, authors, year, abstract, field, retrieved_at, raw_data)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ''', (doi, title, authors, year, abstract, field, retrieved_at, raw_data))

                    # Clear existing references for this paper
                    cursor.execute('DELETE FROM paper_references WHERE source_doi = ?', (doi,))

                    # Insert references
                    self._insert_references(doi, stored_data.get('related_papers', []), 'citing', cursor)
                    self._insert_references(doi, stored_data.get('cited_papers', []), 'cited', cursor)
        except sqlite3.Error as e:
            print(f"Database error: {e}")
            print(traceback.format_exc())

    def _insert_references(self, source_doi: str, papers: List[Dict], ref_type: str, cursor):
        """
        Insert references for a given paper

        Args:
            source_doi (str): Canonical DOI/identifier of the source paper
            papers (List[Dict]): List of related papers
            ref_type (str): Type of reference (citing or cited)
            cursor (sqlite3.Cursor): Database cursor
        """
        for paper in papers:
            # DOI-less papers are still reachable via arXiv id or Semantic Scholar id
            target_doi = paper_identifier(paper)
            if target_doi:
                cursor.execute('''
                INSERT OR IGNORE INTO paper_references
                (source_doi, target_doi, reference_type)
                VALUES (?, ?, ?)
                ''', (source_doi, target_doi, ref_type))

    def get_paper_by_doi(self, doi: str) -> Optional[Dict]:
        """
        Retrieve a paper by its DOI

        Args:
            doi (str): Digital Object Identifier

        Returns:
            Optional[Dict]: Paper metadata or None
        """
        key = normalize_doi(doi) or doi
        try:
            with closing(self._connect()) as conn:
                cursor = conn.cursor()
                cursor.execute('SELECT * FROM papers WHERE doi = ?', (key,))
                paper = cursor.fetchone()

                if paper:
                    raw_data = json.loads(paper['raw_data']) if paper['raw_data'] else {}
                    if not isinstance(raw_data, dict):
                        raw_data = {}
                    # Neighbour lists live in raw_data (or the references table);
                    # surface them at top level -- callers read them there.
                    cited = raw_data.get('cited_papers')
                    related = raw_data.get('related_papers')
                    if cited is None or related is None:
                        cited = cited or []
                        related = related or []
                        for ref_type, bucket in (('cited', cited), ('citing', related)):
                            existing = {paper_identifier(x) for x in bucket}
                            cursor.execute('''
                                SELECT r.target_doi, p.title, p.year
                                FROM paper_references r
                                LEFT JOIN papers p ON p.doi = r.target_doi
                                WHERE r.source_doi = ? AND r.reference_type = ?
                            ''', (key, ref_type))
                            for row in cursor.fetchall():
                                if row['target_doi'] not in existing:
                                    bucket.append({'doi': row['target_doi'],
                                                   'title': row['title'] or 'Unknown',
                                                   'year': row['year']})
                                    existing.add(row['target_doi'])
                    return {
                        'doi': paper['doi'],
                        'title': paper['title'],
                        'authors': json.loads(paper['authors']) if paper['authors'] else [],
                        'year': paper['year'],
                        'abstract': paper['abstract'],
                        'field': paper['field'],
                        'retrieved_at': paper['retrieved_at'],
                        'cited_papers': cited,
                        'related_papers': related,
                        'cache_version': raw_data.get('cache_version', 1),
                        'raw_data': raw_data
                    }
                return None
        except (sqlite3.Error, KeyError, ValueError) as e:
            print(f"Database error: {e}")
            return None

    def search_papers(self, query: str, limit: int = 10) -> List[Dict]:
        """
        Search papers by title or keywords

        Args:
            query (str): Search query
            limit (int): Maximum number of results

        Returns:
            List[Dict]: Matching papers
        """
        try:
            with closing(self._connect()) as conn:
                cursor = conn.cursor()
                cursor.execute('''
                SELECT doi, title, authors, year, field
                FROM papers
                WHERE title LIKE ? OR field LIKE ?
                LIMIT ?
                ''', (f'%{query}%', f'%{query}%', limit))

                results = []
                for row in cursor.fetchall():
                    results.append({
                        'doi': row['doi'],
                        'title': row['title'],
                        'authors': json.loads(row['authors']) if row['authors'] else [],
                        'year': row['year'],
                        'field': row['field']
                    })

                return results
        except (sqlite3.Error, KeyError, ValueError) as e:
            print(f"Database search error: {e}")
            return []
