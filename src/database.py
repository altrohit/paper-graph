import sqlite3
import json
import traceback
from typing import Dict, List, Optional
from datetime import datetime

class PaperDatabase:
    def __init__(self, db_path: str = 'paper_explorer.db'):
        """
        Initialize SQLite database for paper exploration
        
        Args:
            db_path (str): Path to the SQLite database file
        """
        self.db_path = db_path
        self._create_tables()

    def _get_connection(self):
        """Helper to get a connection with Row factory"""
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _create_tables(self):
        """
        Create necessary tables in the database
        """
        with self._get_connection() as conn:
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
            cursor.execute("DELETE FROM papers WHERE doi IS NULL OR doi = ''")

            conn.commit()

    def upsert_paper(self, paper_data: Dict):
        """
        Insert or update paper data in the database
        
        Args:
            paper_data (Dict): Paper metadata
        """
        # Never persist a failed/empty fetch (api_client returns None on error)
        if not paper_data or not paper_data.get('doi'):
            return
        try:
            with self._get_connection() as conn:
                cursor = conn.cursor()

                # Prepare data
                doi = paper_data.get('doi', '')
                title = paper_data.get('title', 'Unknown Title')
                authors = json.dumps(paper_data.get('authors', []))
                year = paper_data.get('year', 0)
                abstract = paper_data.get('abstract', '')
                field = paper_data.get('field', 'Unknown')
                retrieved_at = datetime.now().isoformat()
                raw_data = json.dumps(paper_data)
                
                # Upsert paper data
                cursor.execute('''
                INSERT OR REPLACE INTO papers 
                (doi, title, authors, year, abstract, field, retrieved_at, raw_data)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ''', (doi, title, authors, year, abstract, field, retrieved_at, raw_data))
                
                # Clear existing references for this paper
                cursor.execute('DELETE FROM paper_references WHERE source_doi = ?', (doi,))
                
                # Insert references
                self._insert_references(doi, paper_data.get('related_papers', []), 'citing', cursor)
                self._insert_references(doi, paper_data.get('cited_papers', []), 'cited', cursor)
                
                conn.commit()
        except sqlite3.Error as e:
            print(f"Database error: {e}")
            print(traceback.format_exc())

    def _insert_references(self, source_doi: str, papers: List[Dict], ref_type: str, cursor):
        """
        Insert references for a given paper
        
        Args:
            source_doi (str): DOI of the source paper
            papers (List[Dict]): List of related papers
            ref_type (str): Type of reference (citing or cited)
            cursor (sqlite3.Cursor): Database cursor
        """
        for paper in papers:
            # DOI-less papers are still reachable via their Semantic Scholar id
            target_doi = paper.get('doi') or (f"S2:{paper['paperId']}" if paper.get('paperId') else None)
            if target_doi:
                try:
                    cursor.execute('''
                    INSERT OR IGNORE INTO paper_references 
                    (source_doi, target_doi, reference_type)
                    VALUES (?, ?, ?)
                    ''', (source_doi, target_doi, ref_type))
                except sqlite3.IntegrityError:
                    # Skip if reference already exists
                    pass

    def get_paper_by_doi(self, doi: str) -> Optional[Dict]:
        """
        Retrieve a paper by its DOI
        
        Args:
            doi (str): Digital Object Identifier
        
        Returns:
            Optional[Dict]: Paper metadata or None
        """
        try:
            with self._get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute('SELECT * FROM papers WHERE doi = ?', (doi,))
                paper = cursor.fetchone()
                
                if paper:
                    raw_data = json.loads(paper['raw_data']) if paper['raw_data'] else {}
                    # Neighbour lists live in raw_data (or the references table);
                    # surface them at top level -- callers (server/Dash) read them there.
                    cited = raw_data.get('cited_papers')
                    related = raw_data.get('related_papers')
                    if cited is None or related is None:
                        cited = cited or []
                        related = related or []
                        for ref_type, bucket in (('cited', cited), ('citing', related)):
                            cursor.execute('''
                                SELECT r.target_doi, p.title, p.year
                                FROM paper_references r
                                LEFT JOIN papers p ON p.doi = r.target_doi
                                WHERE r.source_doi = ? AND r.reference_type = ?
                            ''', (doi, ref_type))
                            for row in cursor.fetchall():
                                if row['target_doi'] not in [x.get('doi') for x in bucket]:
                                    bucket.append({'doi': row['target_doi'],
                                                   'title': row['title'] or 'Unknown',
                                                   'year': row['year']})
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
                        'raw_data': raw_data
                    }
                return None
        except (sqlite3.Error, KeyError) as e:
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
            with self._get_connection() as conn:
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
        except (sqlite3.Error, KeyError) as e:
            print(f"Database search error: {e}")
            return []
