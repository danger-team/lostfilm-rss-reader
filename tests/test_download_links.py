"""Tests for the database-backed download button ID -> torrent map."""

import asyncio
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

from lostfilm.bot import DownloadBot
from lostfilm.models import Episode
from lostfilm.storage import DownloadLinks, Storage
from lostfilm.telegram import TelegramNotifier


class TestDownloadLinks(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "t.db")
        self.links = DownloadLinks(Storage(self.db))

    def tearDown(self):
        self._tmp.cleanup()

    def _age(self, link_id, days):
        ts = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE download_links SET created_at = ? WHERE id = ?", (ts, link_id))

    def test_roundtrip(self):
        self.links["a1"] = {"url": "https://x/1.torrent", "title": "Ep 1", "quality": "1080p"}
        self.assertEqual(
            self.links["a1"],
            {"url": "https://x/1.torrent", "title": "Ep 1", "quality": "1080p"},
        )
        self.assertIn("a1", self.links)
        self.assertEqual(list(self.links), ["a1"])
        self.assertIsNone(self.links.get("missing"))

    def test_survives_restart(self):
        self.links["a1"] = {"url": "https://x/1.torrent", "title": "Ep 1"}
        reopened = DownloadLinks(Storage(self.db))
        self.assertEqual(reopened["a1"]["url"], "https://x/1.torrent")

    def test_reading_does_not_remove(self):
        self.links["a1"] = {"url": "u"}
        self.links.get("a1")
        self.assertIn("a1", self.links)

    def test_expired_link_hidden(self):
        self.links["old"] = {"url": "u"}
        self._age("old", 31)
        self.assertIsNone(self.links.get("old"))
        self.assertEqual(len(self.links), 0)

    def test_link_within_month_still_valid(self):
        self.links["recent"] = {"url": "u"}
        self._age("recent", 29)
        self.assertIsNotNone(self.links.get("recent"))

    def test_expired_links_purged_on_insert(self):
        self.links["old"] = {"url": "u"}
        self._age("old", 31)
        self.links["new"] = {"url": "u2"}
        with sqlite3.connect(self.db) as conn:
            ids = [r[0] for r in conn.execute("SELECT id FROM download_links")]
        self.assertEqual(ids, ["new"])

    def test_notifier_and_bot_share_db(self):
        """Buttons created by the notifier resolve in a freshly started bot."""
        notifier = TelegramNotifier("t", "1", pending_downloads=self.links)
        ep = Episode(
            id="e", title="Show (S01E01)", link="l",
            pub_date=datetime(2026, 1, 1), qualities={"1080p": "https://x/ep.torrent"},
        )
        markup = notifier._build_inline_keyboard(ep)
        link_id = markup["inline_keyboard"][0][0]["callback_data"].split(":", 1)[1]

        deluge = MagicMock()
        deluge.add_torrent_url.return_value = True
        bot = DownloadBot("1:x", deluge, DownloadLinks(Storage(self.db)), allowed_chat_id="1")
        upd = MagicMock()
        upd.effective_chat.id = 1
        upd.callback_query.data = f"dl:{link_id}"
        upd.callback_query.answer = AsyncMock()
        upd.callback_query.message.reply_text = AsyncMock()

        asyncio.run(bot._handle_callback(upd, None))
        deluge.add_torrent_url.assert_called_once_with("https://x/ep.torrent", {}, "Show (S01E01)")


if __name__ == "__main__":
    unittest.main()
