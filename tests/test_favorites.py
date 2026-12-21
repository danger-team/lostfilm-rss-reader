"""Tests for favourite shows: storage, auto-download, notifier button and bot handlers."""

import asyncio
import json
import os
import tempfile
import unittest
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from lostfilm.bot import (
    FAV_LIST_REMOVE_PREFIX,
    DownloadBot,
    build_favorites_view,
    replace_favorite_button,
)
from lostfilm.models import Episode
from lostfilm.scheduler import Scheduler
from lostfilm.shows import make_show_id, pick_quality, show_from_title
from lostfilm.storage import Storage
from lostfilm.telegram import FAV_ADD_PREFIX, FAV_REMOVE_PREFIX, TelegramNotifier

TITLE = "Я тебя отыщу (I Will Find You). Эпизод четвёртый (S01E04)"
SHOW_ID = make_show_id("Я тебя отыщу", "I Will Find You")


def _episode(title=TITLE, qualities=None, id_="ep1"):
    return Episode(
        id=id_,
        title=title,
        link="https://www.lostfilm.tv/x",
        pub_date=datetime(2026, 1, 1),
        qualities=qualities if qualities is not None else {"720p": "u720", "1080p": "u1080"},
    )


class _TmpDbCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(os.path.join(self._tmp.name, "t.db"))

    def tearDown(self):
        self._tmp.cleanup()


class TestShowHelpers(unittest.TestCase):
    def test_show_from_title(self):
        show_id, ru, en = show_from_title(TITLE)
        self.assertEqual((ru, en), ("Я тебя отыщу", "I Will Find You"))
        self.assertEqual(show_id, SHOW_ID)
        self.assertEqual(len(show_id), 12)

    def test_show_id_stable_across_episodes(self):
        other = show_from_title("Я тебя отыщу (I Will Find You). Эпизод пятый (S01E05)")
        self.assertEqual(other[0], SHOW_ID)

    def test_unparseable_title(self):
        self.assertIsNone(show_from_title("No brackets here"))

    def test_pick_quality(self):
        self.assertEqual(pick_quality({"720p": "a", "1080p": "b"}), ("1080p", "b"))
        self.assertEqual(pick_quality({"720p": "a"}, ("SD", "720p")), ("720p", "a"))
        self.assertEqual(pick_quality({"4K": "x"}), ("4K", "x"))
        self.assertIsNone(pick_quality({}))


class TestFavoritesStorage(_TmpDbCase):
    def test_register_and_toggle(self):
        self.storage.register_show(SHOW_ID, "Я тебя отыщу", "I Will Find You")
        self.assertFalse(self.storage.is_favorite(SHOW_ID))

        self.assertTrue(self.storage.set_favorite(SHOW_ID, True))
        self.assertTrue(self.storage.is_favorite(SHOW_ID))
        self.assertIsNotNone(self.storage.get_show(SHOW_ID).favorited_at)

        self.assertTrue(self.storage.set_favorite(SHOW_ID, False))
        self.assertFalse(self.storage.is_favorite(SHOW_ID))

    def test_register_keeps_favorite_flag(self):
        self.storage.register_show(SHOW_ID, "A", "B")
        self.storage.set_favorite(SHOW_ID, True)
        self.storage.register_show(SHOW_ID, "A2", "B2")
        show = self.storage.get_show(SHOW_ID)
        self.assertTrue(show.favorite)
        self.assertEqual(show.name_ru, "A2")

    def test_set_favorite_unknown_show(self):
        self.assertFalse(self.storage.set_favorite("nope", True))
        self.assertFalse(self.storage.is_favorite("nope"))

    def test_list_favorites(self):
        self.storage.register_show("b", "Бета", "Beta")
        self.storage.register_show("a", "Альфа", "Alpha")
        self.storage.register_show("c", "Гамма", "Gamma")
        self.storage.set_favorite("b", True)
        self.storage.set_favorite("a", True)
        favs = self.storage.list_favorites()
        self.assertEqual([s.id for s in favs], ["a", "b"])
        self.assertEqual(favs[0].display_name, "Альфа (Alpha)")


class TestSchedulerAutoDownload(_TmpDbCase):
    def _scheduler(self, downloader=None, notifier=None):
        client = MagicMock()
        client.fetch_favorites_feed.return_value = [_episode()]
        return Scheduler(
            client,
            self.storage,
            notifier=notifier,
            downloader=downloader,
            lf_cookies={"uid": "1", "usess": "s"},
        )

    def test_favorite_episode_is_queued(self):
        self.storage.register_show(SHOW_ID, "Я тебя отыщу", "I Will Find You")
        self.storage.set_favorite(SHOW_ID, True)
        downloader = MagicMock()
        downloader.add_torrent_url.return_value = True
        notifier = MagicMock()

        self._scheduler(downloader, notifier).check_once()

        downloader.add_torrent_url.assert_called_once_with(
            "u1080", {"uid": "1", "usess": "s"}, _episode().title
        )
        note = notifier.send_episode_notification.call_args.kwargs["status_note"]
        self.assertIn("1080p", note)
        self.assertIn("✅", note)

    def test_failed_download_reported(self):
        self.storage.register_show(SHOW_ID, "x", "I Will Find You")
        self.storage.set_favorite(SHOW_ID, True)
        downloader = MagicMock()
        downloader.add_torrent_url.return_value = False
        notifier = MagicMock()

        self._scheduler(downloader, notifier).check_once()

        self.assertIn("❌", notifier.send_episode_notification.call_args.kwargs["status_note"])

    def test_existing_torrent_reported(self):
        from lostfilm.deluge import AddResult

        self.storage.register_show(SHOW_ID, "x", "I Will Find You")
        self.storage.set_favorite(SHOW_ID, True)
        downloader = MagicMock()
        downloader.add_torrent_url.return_value = AddResult(AddResult.EXISTS, "abc")
        notifier = MagicMock()

        self._scheduler(downloader, notifier).check_once()

        self.assertIn("already in Deluge", notifier.send_episode_notification.call_args.kwargs["status_note"])

    def test_non_favorite_not_queued(self):
        downloader = MagicMock()
        notifier = MagicMock()
        self._scheduler(downloader, notifier).check_once()

        downloader.add_torrent_url.assert_not_called()
        self.assertIsNone(notifier.send_episode_notification.call_args.kwargs["status_note"])
        # Show got registered so it can be favourited later
        self.assertIsNotNone(self.storage.get_show(SHOW_ID))

    def test_already_seen_episode_not_requeued(self):
        self.storage.register_show(SHOW_ID, "x", "I Will Find You")
        self.storage.set_favorite(SHOW_ID, True)
        downloader = MagicMock()
        downloader.add_torrent_url.return_value = True
        sched = self._scheduler(downloader)
        sched.check_once()
        sched.check_once()
        downloader.add_torrent_url.assert_called_once()

    def test_no_downloader_still_notifies(self):
        self.storage.register_show(SHOW_ID, "x", "I Will Find You")
        self.storage.set_favorite(SHOW_ID, True)
        notifier = MagicMock()
        self._scheduler(None, notifier).check_once()
        notifier.send_episode_notification.assert_called_once()


class TestMutedShows(_TmpDbCase):
    def test_set_and_list_muted(self):
        self.storage.register_show(SHOW_ID, "Я тебя отыщу", "I Will Find You")
        self.assertFalse(self.storage.is_muted(SHOW_ID))
        self.assertTrue(self.storage.set_muted(SHOW_ID, True))
        self.assertTrue(self.storage.is_muted(SHOW_ID))
        self.assertEqual([s.id for s in self.storage.list_muted()], [SHOW_ID])
        self.storage.set_muted(SHOW_ID, False)
        self.assertEqual(self.storage.list_muted(), [])
        self.assertFalse(self.storage.set_muted("nope", True))

    def test_register_keeps_muted_flag(self):
        self.storage.register_show(SHOW_ID, "a", "b")
        self.storage.set_muted(SHOW_ID, True)
        self.storage.register_show(SHOW_ID, "c", "d")
        self.assertTrue(self.storage.is_muted(SHOW_ID))

    def test_muted_episode_not_notified(self):
        self.storage.register_show(SHOW_ID, "x", "I Will Find You")
        self.storage.set_muted(SHOW_ID, True)
        client = MagicMock()
        client.fetch_favorites_feed.return_value = [_episode()]
        notifier = MagicMock()
        Scheduler(client, self.storage, notifier=notifier).check_once()
        notifier.send_episode_notification.assert_not_called()

    def test_muted_favorite_still_downloaded(self):
        self.storage.register_show(SHOW_ID, "x", "I Will Find You")
        self.storage.set_favorite(SHOW_ID, True)
        self.storage.set_muted(SHOW_ID, True)
        client = MagicMock()
        client.fetch_favorites_feed.return_value = [_episode()]
        downloader = MagicMock()
        downloader.add_torrent_url.return_value = True
        notifier = MagicMock()
        Scheduler(client, self.storage, notifier=notifier, downloader=downloader).check_once()
        downloader.add_torrent_url.assert_called_once()
        notifier.send_episode_notification.assert_not_called()

    def test_keyboard_has_mute_button(self):
        with patch("lostfilm.telegram.requests.get"):
            n = TelegramNotifier(bot_token="fake", chat_id="1", storage=self.storage)
        n._find_show_info = MagicMock(return_value=(None, None))
        data = [b["callback_data"] for r in n._build_inline_keyboard(_episode())["inline_keyboard"] for b in r]
        self.assertIn(f"mute+:{SHOW_ID}", data)

    def test_muted_view(self):
        from lostfilm.bot import build_muted_view
        from lostfilm.storage import Show
        text, markup = build_muted_view([])
        self.assertIsNone(markup)
        text, markup = build_muted_view([Show(id="a1", name_ru="Ру", name_en="En", muted=True)])
        self.assertIn("Ру (En)", text)
        self.assertEqual(markup.inline_keyboard[0][0].callback_data, "mutedel:a1")


class TestNotifierFavoriteButton(_TmpDbCase):
    def _notifier(self):
        with patch("lostfilm.telegram.requests.get"):
            n = TelegramNotifier(bot_token="fake", chat_id="1", storage=self.storage)
        n._find_show_info = MagicMock(return_value=(None, None))
        return n

    def test_keyboard_has_add_button(self):
        kb = self._notifier()._build_inline_keyboard(_episode())
        last = kb["inline_keyboard"][-1][0]
        self.assertEqual(last["callback_data"], f"{FAV_ADD_PREFIX}{SHOW_ID}")
        self.assertIsNotNone(self.storage.get_show(SHOW_ID))

    def test_keyboard_has_remove_button_for_favorite(self):
        self.storage.register_show(SHOW_ID, "x", "I Will Find You")
        self.storage.set_favorite(SHOW_ID, True)
        kb = self._notifier()._build_inline_keyboard(_episode())
        self.assertEqual(kb["inline_keyboard"][-1][0]["callback_data"], f"{FAV_REMOVE_PREFIX}{SHOW_ID}")

    def test_callback_data_within_telegram_limit(self):
        kb = self._notifier()._build_inline_keyboard(_episode())
        for row in kb["inline_keyboard"]:
            for b in row:
                self.assertLessEqual(len(b["callback_data"].encode()), 64)

    @patch("lostfilm.telegram.requests.post")
    def test_status_note_in_message(self, mock_post):
        mock_post.return_value = MagicMock()
        self._notifier().send_episode_notification(_episode(), status_note="⭐ queued <ok>")
        payload = mock_post.call_args.kwargs["data"]
        self.assertIn("⭐ queued &lt;ok&gt;", payload["text"])
        markup = json.loads(payload["reply_markup"])
        self.assertTrue(markup["inline_keyboard"][-1][0]["callback_data"].startswith("fav"))


class TestBotHelpers(unittest.TestCase):
    def test_empty_favorites_view(self):
        text, markup = build_favorites_view([])
        self.assertIn("no favourite shows", text)
        self.assertIsNone(markup)

    def test_favorites_view(self):
        from lostfilm.storage import Show

        shows = [Show("a", "Альфа", "Alpha", True), Show("b", "", "Beta <x>", True)]
        text, markup = build_favorites_view(shows)
        self.assertIn("1. Альфа (Alpha)", text)
        self.assertIn("Beta &lt;x&gt;", text)
        data = [row[0].callback_data for row in markup.inline_keyboard]
        self.assertEqual(data, [f"{FAV_LIST_REMOVE_PREFIX}a", f"{FAV_LIST_REMOVE_PREFIX}b"])

    def test_replace_favorite_button_keeps_download_buttons(self):
        markup = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("dl", callback_data="dl:123")],
                [InlineKeyboardButton("fav", callback_data=f"{FAV_ADD_PREFIX}abc")],
            ]
        )
        new = replace_favorite_button(markup, "abc", True)
        self.assertEqual(new.inline_keyboard[0][0].callback_data, "dl:123")
        self.assertEqual(new.inline_keyboard[1][0].callback_data, f"{FAV_REMOVE_PREFIX}abc")
        self.assertEqual(len(new.inline_keyboard), 2)


def _update(data=None, chat_id=1):
    update = MagicMock()
    update.effective_chat.id = chat_id
    if data is not None:
        q = MagicMock()
        q.data = data
        q.answer = AsyncMock()
        q.edit_message_reply_markup = AsyncMock()
        q.edit_message_text = AsyncMock()
        q.message.reply_markup = None
        update.callback_query = q
    update.effective_message.reply_text = AsyncMock()
    return update


class TestBotHandlers(_TmpDbCase):
    def setUp(self):
        super().setUp()
        self.storage.register_show(SHOW_ID, "Я тебя отыщу", "I Will Find You")
        self.bot = DownloadBot("1:x", None, {}, storage=self.storage, allowed_chat_id="1")

    def run_async(self, coro):
        return asyncio.run(coro)

    def test_toggle_add_and_remove(self):
        upd = _update(f"{FAV_ADD_PREFIX}{SHOW_ID}")
        self.run_async(self.bot._handle_favorite_toggle(upd, None))
        self.assertTrue(self.storage.is_favorite(SHOW_ID))
        new_markup = upd.callback_query.edit_message_reply_markup.call_args.kwargs["reply_markup"]
        self.assertEqual(new_markup.inline_keyboard[-1][0].callback_data, f"{FAV_REMOVE_PREFIX}{SHOW_ID}")

        upd = _update(f"{FAV_REMOVE_PREFIX}{SHOW_ID}")
        self.run_async(self.bot._handle_favorite_toggle(upd, None))
        self.assertFalse(self.storage.is_favorite(SHOW_ID))

    def test_toggle_unknown_show(self):
        upd = _update(f"{FAV_ADD_PREFIX}deadbeef")
        self.run_async(self.bot._handle_favorite_toggle(upd, None))
        upd.callback_query.answer.assert_awaited_once()
        self.assertIn("Unknown", upd.callback_query.answer.call_args.args[0])

    def test_other_chat_rejected(self):
        upd = _update(f"{FAV_ADD_PREFIX}{SHOW_ID}", chat_id=999)
        self.run_async(self.bot._handle_favorite_toggle(upd, None))
        self.assertFalse(self.storage.is_favorite(SHOW_ID))

        upd = _update(f"{FAV_LIST_REMOVE_PREFIX}{SHOW_ID}", chat_id=999)
        self.storage.set_favorite(SHOW_ID, True)
        self.run_async(self.bot._handle_list_remove(upd, None))
        self.assertTrue(self.storage.is_favorite(SHOW_ID))

    def test_list_command(self):
        self.storage.set_favorite(SHOW_ID, True)
        upd = _update()
        self.run_async(self.bot._handle_list_favorites(upd, None))
        args, kwargs = upd.effective_message.reply_text.call_args
        self.assertIn("I Will Find You", args[0])
        self.assertEqual(
            kwargs["reply_markup"].inline_keyboard[0][0].callback_data,
            f"{FAV_LIST_REMOVE_PREFIX}{SHOW_ID}",
        )

    def test_list_remove_refreshes_view(self):
        self.storage.set_favorite(SHOW_ID, True)
        upd = _update(f"{FAV_LIST_REMOVE_PREFIX}{SHOW_ID}")
        self.run_async(self.bot._handle_list_remove(upd, None))
        self.assertFalse(self.storage.is_favorite(SHOW_ID))
        text = upd.callback_query.edit_message_text.call_args.args[0]
        self.assertIn("no favourite shows", text)

    def test_download_without_deluge(self):
        upd = _update("dl:abc")
        self.run_async(self.bot._handle_callback(upd, None))
        self.assertIn("not configured", upd.callback_query.answer.call_args.args[0])


class TestDownloadCallback(unittest.TestCase):
    def _run(self, entry, deluge):
        pending = {"abc123": entry}
        bot = DownloadBot("1:x", deluge, pending, allowed_chat_id="1")
        upd = _update("dl:abc123")
        upd.callback_query.message.reply_text = AsyncMock()
        asyncio.run(bot._handle_callback(upd, None))
        self.assertIn("abc123", pending)  # links are reusable until they expire
        return upd.callback_query.message.reply_text.call_args.args[0]

    def test_dict_entry_added(self):
        deluge = MagicMock()
        deluge.add_torrent_url.return_value = True
        status = self._run({"url": "https://x/ep.torrent", "title": "Ep 1"}, deluge)
        deluge.add_torrent_url.assert_called_once_with("https://x/ep.torrent", {}, "Ep 1")
        self.assertIn("Added", status)

    def test_deluge_failure_reported(self):
        deluge = MagicMock()
        deluge.add_torrent_url.return_value = False
        status = self._run({"url": "https://x/ep.torrent", "title": "Ep 1"}, deluge)
        self.assertIn("Failed", status)

    def test_deluge_exception_reported(self):
        deluge = MagicMock()
        deluge.add_torrent_url.side_effect = RuntimeError("boom")
        status = self._run({"url": "https://x/ep.torrent"}, deluge)
        self.assertIn("Failed", status)

    def test_already_exists_reported(self):
        from lostfilm.deluge import AddResult

        deluge = MagicMock()
        deluge.add_torrent_url.return_value = AddResult(
            AddResult.EXISTS, "h", state="Seeding", progress=100.0
        )
        status = self._run({"url": "https://x/ep.torrent", "title": "Ep 1"}, deluge)
        self.assertEqual(status, "ℹ️ Already in Deluge: Ep 1 (Seeding, 100%)")

    def test_failure_reason_shown(self):
        from lostfilm.deluge import AddResult

        deluge = MagicMock()
        deluge.add_torrent_url.return_value = AddResult(
            AddResult.FAILED, error="Torrent not found in Deluge after upload"
        )
        status = self._run({"url": "https://x/ep.torrent", "title": "Ep 1"}, deluge)
        self.assertEqual(
            status,
            "❌ Failed to add to Deluge: Ep 1\nReason: Torrent not found in Deluge after upload",
        )

    def test_plain_string_entry(self):
        deluge = MagicMock()
        deluge.add_torrent_url.return_value = True
        self._run("https://x/ep.torrent", deluge)
        self.assertEqual(deluge.add_torrent_url.call_args.args[0], "https://x/ep.torrent")


if __name__ == "__main__":
    unittest.main()
