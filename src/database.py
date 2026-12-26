from __future__ import annotations

import json
import sqlite3
import threading
import time
from datetime import datetime
from typing import Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

from .utils import CACHE_VERSION, normalize_doi, paper_identifier

SCHEMA_VERSION = 3


def _chunks(items: Sequence, size: int = 400) -> Iterator[Sequence]:
    for start in range(0, len(items), size):
        yield items[start:start + size]


def _parse_legacy_timestamp(value, default: float) -> float:
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        pass
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except (TypeError, ValueError):
        return default


class PaperDatabase:
    """SQLite-backed local graph store.

    A single persistent connection is kept for the process (WAL mode,
    ``synchronous=NORMAL``), and schema upgrades run once via
    ``PRAGMA user_version`` instead of re-normalising every row on each boot.
    """

    def __init__(self, db_path: str = "paper_explorer.db"):
        self.db_path = db_path
        self._write_lock = threading.RLock()
        self._conn = sqlite3.connect(
            self.db_path, timeout=5.0, check_same_thread=False
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout = 5000")
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA synchronous = NORMAL")
        self._migrate()

    def close(self) -> None:
        with self._write_lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass

    # ------------------------------------------------------------------
    # Schema / migration
    # ------------------------------------------------------------------
    def _table_columns(self, table: str) -> set:
        try:
            return {
                row["name"]
                for row in self._conn.execute(f"PRAGMA table_info({table})").fetchall()
            }
        except sqlite3.Error:
            return set()

    def _migrate(self) -> None:
        current = self._conn.execute("PRAGMA user_version").fetchone()[0]
        if current >= SCHEMA_VERSION:
            return
        with self._write_lock:
            with self._conn:
                if current < 3:
                    self._migrate_to_v3()
                self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def _create_v3_tables(self, conn: sqlite3.Connection, papers: str, edges: str) -> None:
        conn.execute(f'''
            CREATE TABLE {papers} (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                year INTEGER,
                authors TEXT,
                abstract TEXT,
                field TEXT,
                fetched_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                cache_version INTEGER NOT NULL DEFAULT {CACHE_VERSION}
            )
        ''')
        conn.execute(f'''
            CREATE TABLE {edges} (
                source_id TEXT NOT NULL,
                target_id TEXT NOT NULL,
                edge_type TEXT NOT NULL CHECK(edge_type IN ('cited', 'referencing')),
                position INTEGER NOT NULL DEFAULT 0,
                target_title TEXT,
                target_year INTEGER,
                PRIMARY KEY (source_id, edge_type, target_id)
            )
        ''')

    def _insert_edges(
        self,
        conn: sqlite3.Connection,
        table: str,
        source_id: str,
        edge_type: str,
        neighbors,
    ) -> None:
        if not isinstance(neighbors, list):
            return
        seen = set()
        position = 0
        for item in neighbors:
            if not isinstance(item, dict):
                continue
            target_id = paper_identifier(item)
            if not target_id or target_id == source_id or target_id in seen:
                continue
            seen.add(target_id)
            conn.execute(
                f'''
                INSERT OR IGNORE INTO {table}
                (source_id, target_id, edge_type, position, target_title, target_year)
                VALUES (?, ?, ?, ?, ?, ?)
                ''',
                (
                    source_id,
                    target_id,
                    edge_type,
                    position,
                    item.get("title") or "Unknown",
                    item.get("year"),
                ),
            )
            position += 1

    def _migrate_to_v3(self) -> None:
        conn = self._conn
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        legacy_paper_columns = self._table_columns("papers") if "papers" in tables else set()
        legacy_papers = "papers" in tables and (
            "doi" in legacy_paper_columns or "raw_data" in legacy_paper_columns
        )
        legacy_refs = "paper_references" in tables

        # Tables already match the v3 shape (only user_version was lost).
        if "papers" in tables and not legacy_papers:
            if "paper_edges" not in tables:
                self._create_v3_tables(conn, "papers_v3", "paper_edges")
                conn.execute("DROP TABLE IF EXISTS papers_v3")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_paper_edges_source "
                         "ON paper_edges(source_id, edge_type, position)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_papers_expires "
                         "ON papers(expires_at)")
            return

        conn.execute("DROP TABLE IF EXISTS papers_v3")
        conn.execute("DROP TABLE IF EXISTS paper_edges_v3")
        self._create_v3_tables(conn, "papers_v3", "paper_edges_v3")

        if legacy_papers:
            self._copy_legacy_rows(conn, legacy_refs=legacy_refs)

            conn.execute("DROP TABLE IF EXISTS paper_references")
            conn.execute("DROP TABLE IF EXISTS paper_edges")
            conn.execute("DROP TABLE IF EXISTS papers")
            conn.execute("ALTER TABLE papers_v3 RENAME TO papers")
            conn.execute("ALTER TABLE paper_edges_v3 RENAME TO paper_edges")
        else:
            # Fresh database (or only an orphaned legacy references table).
            if legacy_refs:
                conn.execute("DROP TABLE IF EXISTS paper_references")
            conn.execute("ALTER TABLE papers_v3 RENAME TO papers")
            conn.execute("ALTER TABLE paper_edges_v3 RENAME TO paper_edges")

        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_paper_edges_source "
            "ON paper_edges(source_id, edge_type, position)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_papers_expires ON papers(expires_at)"
        )

    def _copy_legacy_rows(
        self, conn: sqlite3.Connection, *, legacy_refs: bool
    ) -> None:
        now = time.time()
        rows = conn.execute(
            "SELECT * FROM papers ORDER BY retrieved_at DESC"
        ).fetchall()

        legacy_edges: Dict[Tuple[str, str], List[Dict]] = {}
        if legacy_refs:
            try:
                ref_rows = conn.execute(
                    '''
                    SELECT r.source_doi, r.target_doi, r.reference_type,
                           p.title, p.year
                    FROM paper_references r
                    LEFT JOIN papers p ON p.doi = r.target_doi
                    '''
                ).fetchall()
            except sqlite3.Error:
                ref_rows = []
            kind_map = {"citing": "referencing", "cited": "cited"}
            for ref in ref_rows:
                source = normalize_doi(ref["source_doi"] or "") or (ref["source_doi"] or "")
                target = normalize_doi(ref["target_doi"] or "") or (ref["target_doi"] or "")
                kind = kind_map.get(ref["reference_type"], ref["reference_type"])
                if not source or not target or kind not in ("cited", "referencing"):
                    continue
                legacy_edges.setdefault((source, kind), []).append({
                    "doi": target,
                    "title": ref["title"] or "Unknown",
                    "year": ref["year"],
                })

        seen_sources = set()
        for row in rows:
            keys = set(row.keys())
            raw: Dict = {}
            if "raw_data" in keys and row["raw_data"]:
                try:
                    parsed = json.loads(row["raw_data"])
                    if isinstance(parsed, dict):
                        raw = parsed
                except (TypeError, ValueError):
                    raw = {}

            doi_value = row["doi"] if "doi" in keys else raw.get("doi")
            canonical = normalize_doi(doi_value or "") or ""
            if not canonical or canonical in seen_sources:
                continue
            seen_sources.add(canonical)

            title = (
                (row["title"] if "title" in keys and row["title"] else None)
                or raw.get("title")
                or "Unknown"
            )

            authors_value = row["authors"] if "authors" in keys else raw.get("authors")
            if isinstance(authors_value, str):
                try:
                    authors = json.loads(authors_value)
                except (TypeError, ValueError):
                    authors = [authors_value] if authors_value else []
            elif isinstance(authors_value, list):
                authors = authors_value
            else:
                authors = raw.get("authors") or []
            if not isinstance(authors, list):
                authors = []

            year = row["year"] if "year" in keys else raw.get("year")
            if year in (0, None):
                year = raw.get("year") if raw.get("year") not in (0,) else None
                if year == 0:
                    year = None

            abstract = (
                row["abstract"]
                if "abstract" in keys and row["abstract"] is not None
                else (raw.get("abstract") or "")
            )
            field_value = (
                row["field"] if "field" in keys and row["field"] else None
            ) or raw.get("field") or "Unknown"
            retrieved_at = row["retrieved_at"] if "retrieved_at" in keys else None
            fetched_at = _parse_legacy_timestamp(retrieved_at, now)
            try:
                cache_version = int(raw.get("cache_version", 1) or 1)
            except (TypeError, ValueError):
                cache_version = 1

            conn.execute(
                '''
                INSERT OR IGNORE INTO papers_v3
                (id, title, year, authors, abstract, field, fetched_at,
                 expires_at, cache_version)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''',
                (
                    canonical,
                    title,
                    year,
                    json.dumps(authors),
                    abstract,
                    field_value,
                    fetched_at,
                    fetched_at,  # legacy rows are stale: serve, then refresh
                    cache_version,
                ),
            )

            cited = raw.get("cited_papers")
            related = raw.get("related_papers")
            if cited is None:
                cited = legacy_edges.get((canonical, "cited"), [])
            if related is None:
                related = legacy_edges.get((canonical, "referencing"), [])
            self._insert_edges(conn, "paper_edges_v3", canonical, "cited", cited)
            self._insert_edges(
                conn, "paper_edges_v3", canonical, "referencing", related
            )

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------
    def _neighbor_from_row(self, row: sqlite3.Row) -> Dict:
        target = row["target_id"]
        neighbor: Dict = {
            "id": target,
            "title": row["target_title"] or "Unknown",
            "year": row["target_year"],
        }
        if target.startswith("DOI:"):
            neighbor["doi"] = target[4:]
        elif target.startswith("ARXIV:"):
            neighbor["arxiv"] = target[6:]
        elif target.startswith("S2:"):
            neighbor["paperId"] = target[3:]
        else:
            neighbor["doi"] = target
        return neighbor

    def _row_to_paper(self, row: sqlite3.Row, edges: Dict[str, List[Dict]]) -> Dict:
        try:
            authors = json.loads(row["authors"]) if row["authors"] else []
        except (TypeError, ValueError):
            authors = []
        if not isinstance(authors, list):
            authors = []
        return {
            "id": row["id"],
            "doi": row["id"],
            "title": row["title"],
            "authors": authors,
            "year": row["year"],
            "abstract": row["abstract"] or "",
            "field": row["field"] or "Unknown",
            "fetched_at": row["fetched_at"],
            "expires_at": row["expires_at"],
            "cache_version": row["cache_version"],
            "cited_papers": edges.get("cited", []),
            "related_papers": edges.get("referencing", []),
        }

    def get_edges_for_sources(self, identifiers: Iterable[str]) -> Dict[str, Dict[str, List[Dict]]]:
        keys = []
        seen = set()
        for identifier in identifiers:
            key = normalize_doi(identifier) or identifier
            if key and key not in seen:
                seen.add(key)
                keys.append(key)
        result: Dict[str, Dict[str, List[Dict]]] = {}
        for chunk in _chunks(keys):
            placeholders = ",".join("?" for _ in chunk)
            rows = self._conn.execute(
                f'''
                SELECT source_id, target_id, edge_type, position,
                       target_title, target_year
                FROM paper_edges
                WHERE source_id IN ({placeholders})
                ORDER BY source_id, edge_type, position, target_id
                ''',
                tuple(chunk),
            ).fetchall()
            for row in rows:
                bucket = result.setdefault(
                    row["source_id"], {"cited": [], "referencing": []}
                )
                bucket[row["edge_type"]].append(self._neighbor_from_row(row))
        return result

    def get_papers(self, identifiers: Iterable[str]) -> Dict[str, Dict]:
        keys = []
        seen = set()
        for identifier in identifiers:
            key = normalize_doi(identifier) or identifier
            if key and key not in seen:
                seen.add(key)
                keys.append(key)
        if not keys:
            return {}

        rows_by_id: Dict[str, sqlite3.Row] = {}
        for chunk in _chunks(keys):
            placeholders = ",".join("?" for _ in chunk)
            rows = self._conn.execute(
                f"SELECT * FROM papers WHERE id IN ({placeholders})",
                tuple(chunk),
            ).fetchall()
            for row in rows:
                rows_by_id[row["id"]] = row

        if not rows_by_id:
            return {}
        edges_by_source = self.get_edges_for_sources(list(rows_by_id))
        return {
            paper_id: self._row_to_paper(row, edges_by_source.get(paper_id, {}))
            for paper_id, row in rows_by_id.items()
        }

    def get_paper(self, identifier: str) -> Optional[Dict]:
        key = normalize_doi(identifier) or identifier
        if not key:
            return None
        return self.get_papers([key]).get(key)

    def search_papers(self, query: str, limit: int = 10) -> List[Dict]:
        """Search cached papers by title or field (local only)."""
        try:
            rows = self._conn.execute(
                '''
                SELECT id, title, authors, year, field
                FROM papers
                WHERE title LIKE ? OR field LIKE ?
                LIMIT ?
                ''',
                (f"%{query}%", f"%{query}%", limit),
            ).fetchall()
        except sqlite3.Error:
            return []
        results = []
        for row in rows:
            try:
                authors = json.loads(row["authors"]) if row["authors"] else []
            except (TypeError, ValueError):
                authors = []
            results.append({
                "id": row["id"],
                "doi": row["id"],
                "title": row["title"],
                "authors": authors,
                "year": row["year"],
                "field": row["field"],
            })
        return results

    # ------------------------------------------------------------------
    # Writes
    # ------------------------------------------------------------------
    def upsert_paper(
        self,
        identifier: str,
        paper_data: Dict,
        *,
        fetched_at: float,
        expires_at: float,
        cache_version: Optional[int] = None,
    ) -> None:
        if not paper_data:
            return
        key = normalize_doi(identifier) or identifier
        if not key:
            return

        title = paper_data.get("title") or "Unknown"
        authors = json.dumps(paper_data.get("authors") or [])
        year = paper_data.get("year")
        if year == 0:
            year = None
        abstract = paper_data.get("abstract") or ""
        field_value = paper_data.get("field") or "Unknown"
        version = int(cache_version or paper_data.get("cache_version") or CACHE_VERSION)

        with self._write_lock:
            with self._conn:
                self._conn.execute(
                    '''
                    INSERT INTO papers
                    (id, title, year, authors, abstract, field, fetched_at,
                     expires_at, cache_version)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        title = excluded.title,
                        year = excluded.year,
                        authors = excluded.authors,
                        abstract = excluded.abstract,
                        field = excluded.field,
                        fetched_at = excluded.fetched_at,
                        expires_at = excluded.expires_at,
                        cache_version = excluded.cache_version
                    ''',
                    (
                        key,
                        title,
                        year,
                        authors,
                        abstract,
                        field_value,
                        fetched_at,
                        expires_at,
                        version,
                    ),
                )
                self._conn.execute(
                    "DELETE FROM paper_edges WHERE source_id = ?", (key,)
                )
                self._insert_edges(
                    self._conn,
                    "paper_edges",
                    key,
                    "cited",
                    paper_data.get("cited_papers") or [],
                )
                self._insert_edges(
                    self._conn,
                    "paper_edges",
                    key,
                    "referencing",
                    paper_data.get("related_papers") or [],
                )
