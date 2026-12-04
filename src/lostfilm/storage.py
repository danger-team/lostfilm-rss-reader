"""SQLite storage for LostFilm RSS items."""

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from dataclasses import dataclass
from typing import List, Optional

from lostfilm.models import Episode


@dataclass
class Show:
    """A TV show known to the bot (seen in at least one notification)."""

    id: str
    name_ru: str
    name_en: str
    favorite: bool = False
    favorited_at: Optional[str] = None

    @property
    def display_name(self) -> str:
        if self.name_ru and self.name_en:
            return f"{self.name_ru} ({self.name_en})"
        return self.name_ru or self.name_en or self.id


class Storage:
    """Handles SQLite database operations for storing episodes."""

    def __init__(self, db_path: str = "lostfilm.db"):
        """
        Initialize the storage.

        Args:
            db_path: Path to the SQLite database file.
        """
        self.db_path = db_path
        self._init_db()

    def _init_db(self):
        """Create the episodes table if it doesn't exist."""
        # Ensure directory exists
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)

        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS episodes (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    link TEXT NOT NULL,
                    pub_date TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    qualities TEXT DEFAULT '{}'
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS shows (
                    id TEXT PRIMARY KEY,
                    name_ru TEXT NOT NULL DEFAULT '',
                    name_en TEXT NOT NULL DEFAULT '',
                    favorite INTEGER NOT NULL DEFAULT 0,
                    favorited_at TEXT
                )
                """
            )
            try:
                conn.execute("ALTER TABLE episodes ADD COLUMN qualities TEXT DEFAULT '{}'")
            except sqlite3.OperationalError:
                pass  # Column already exists
            conn.commit()

    def store_episode(self, episode: Episode) -> bool:
        """
        Store a single episode in the database.

        Returns:
            True if the episode was newly added, False if it already existed.
        """
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            # Check if exists
            cursor.execute("SELECT 1 FROM episodes WHERE id = ?", (str(episode.id),))
            if cursor.fetchone():
                return False

            cursor.execute(
                """
                INSERT INTO episodes (id, title, link, pub_date, created_at, qualities)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    str(episode.id),
                    episode.title,
                    episode.link,
                    episode.pub_date.isoformat(),
                    datetime.now().isoformat(),
                    json.dumps(episode.qualities),
                ),
            )
            conn.commit()
            return True

    def store_episodes(self, episodes: List[Episode]) -> List[Episode]:
        """
        Store a list of episodes.

        Returns:
            List of newly added episodes.
        """
        new_episodes = []
        for ep in episodes:
            if self.store_episode(ep):
                new_episodes.append(ep)
        return new_episodes

    def get_episodes(self, limit: int = 50) -> List[Episode]:
        """
        Retrieve stored episodes from the database.

        Args:
            limit: Maximum number of episodes to return.

        Returns:
            List of Episode objects sorted by publication date (newest first).
        """
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT id, title, link, pub_date, qualities FROM episodes ORDER BY pub_date DESC LIMIT ?",
                (limit,),
            )
            rows = cursor.fetchall()

            episodes = []
            for row in rows:
                episodes.append(
                    Episode(
                        id=row[0],
                        title=row[1],
                        link=row[2],
                        pub_date=datetime.fromisoformat(row[3]),
                        qualities=json.loads(row[4] or "{}"),
                    )
                )
            return episodes

    def get_episode_by_id(self, item_id: str) -> Optional[Episode]:
        """Find an episode by its ID in the database."""
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT id, title, link, pub_date, qualities FROM episodes WHERE id = ?",
                (str(item_id),),
            )
            row = cursor.fetchone()
            if row:
                return Episode(
                    id=row[0],
                    title=row[1],
                    link=row[2],
                    pub_date=datetime.fromisoformat(row[3]),
                    qualities=json.loads(row[4] or "{}"),
                )
            return None

    # ------------------------------------------------------------------
    # Shows / favourites
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_show(row) -> Show:
        return Show(
            id=row[0],
            name_ru=row[1],
            name_en=row[2],
            favorite=bool(row[3]),
            favorited_at=row[4],
        )

    def register_show(self, show_id: str, name_ru: str, name_en: str) -> None:
        """Insert a show if unknown, or refresh its names. Keeps the favourite flag."""
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO shows (id, name_ru, name_en) VALUES (?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name_ru = excluded.name_ru,
                    name_en = excluded.name_en
                """,
                (show_id, name_ru or "", name_en or ""),
            )
            conn.commit()

    def get_show(self, show_id: str) -> Optional[Show]:
        """Return a show by ID, or None if unknown."""
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT id, name_ru, name_en, favorite, favorited_at FROM shows WHERE id = ?",
                (show_id,),
            ).fetchone()
            return self._row_to_show(row) if row else None

    def set_favorite(self, show_id: str, favorite: bool) -> bool:
        """
        Mark or unmark a show as favourite.

        Returns:
            True if the show exists (and was updated), False if it is unknown.
        """
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.execute(
                "UPDATE shows SET favorite = ?, favorited_at = ? WHERE id = ?",
                (
                    1 if favorite else 0,
                    datetime.now().isoformat() if favorite else None,
                    show_id,
                ),
            )
            conn.commit()
            return cursor.rowcount > 0

    def is_favorite(self, show_id: str) -> bool:
        """Return True if the show is marked as favourite."""
        show = self.get_show(show_id)
        return bool(show and show.favorite)

    def list_favorites(self) -> List[Show]:
        """Return all favourite shows, sorted by name."""
        with sqlite3.connect(self.db_path) as conn:
            rows = conn.execute(
                """
                SELECT id, name_ru, name_en, favorite, favorited_at FROM shows
                WHERE favorite = 1
                ORDER BY COALESCE(NULLIF(name_ru, ''), name_en) COLLATE NOCASE
                """
            ).fetchall()
            return [self._row_to_show(r) for r in rows]
