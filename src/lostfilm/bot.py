"""Telegram bot polling loop: download callbacks and favourite-show management."""

import asyncio
import html
import logging
import re
import threading
from collections.abc import MutableMapping
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Union

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import NetworkError, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    filters,
)

from lostfilm.telegram import (
    FAV_ADD_PREFIX,
    FAV_REMOVE_PREFIX,
    MUTE_ADD_PREFIX,
    MUTE_REMOVE_PREFIX,
    favorite_button,
    mute_button,
)

if TYPE_CHECKING:
    from lostfilm.deluge import DelugeClient
    from lostfilm.storage import Show, Storage

logger = logging.getLogger(__name__)

# Callback data for the "remove" buttons of the /favourites list.
FAV_LIST_REMOVE_PREFIX = "favdel:"
# Callback data for the "unmute" buttons of the /muted list.
MUTE_LIST_REMOVE_PREFIX = "mutedel:"


def build_favorites_view(shows: List["Show"]) -> tuple[str, Optional[InlineKeyboardMarkup]]:
    """Render the /favourites message text and its removal keyboard."""
    if not shows:
        return (
            "You have no favourite shows yet.\n\n"
            "Tap <b>☆ Add show to favourites</b> under a new-episode "
            "notification to add one. New episodes of favourite shows are "
            "added to the download queue automatically.",
            None,
        )

    lines = [f"⭐ <b>Favourite shows ({len(shows)})</b>", ""]
    rows = []
    for i, show in enumerate(shows, start=1):
        lines.append(f"{i}. {html.escape(show.display_name)}")
        label = show.name_ru or show.name_en or show.id
        if len(label) > 40:
            label = label[:39] + "…"
        rows.append(
            [InlineKeyboardButton(f"❌ {label}", callback_data=f"{FAV_LIST_REMOVE_PREFIX}{show.id}")]
        )
    lines += ["", "Tap a button to remove a show from favourites."]
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def build_muted_view(shows: List["Show"]) -> tuple[str, Optional[InlineKeyboardMarkup]]:
    """Render the /muted message text and its unmute keyboard."""
    if not shows:
        return (
            "No shows are muted.\n\n"
            "Tap <b>🔕 Skip notifications for this show</b> under a "
            "new-episode notification to stop getting notified about a show.",
            None,
        )

    lines = [f"🔕 <b>Muted shows ({len(shows)})</b>", ""]
    rows = []
    for i, show in enumerate(shows, start=1):
        lines.append(f"{i}. {html.escape(show.display_name)}")
        label = show.name_ru or show.name_en or show.id
        if len(label) > 40:
            label = label[:39] + "…"
        rows.append(
            [InlineKeyboardButton(f"🔔 {label}", callback_data=f"{MUTE_LIST_REMOVE_PREFIX}{show.id}")]
        )
    lines += ["", "Tap a button to unmute a show."]
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def replace_mute_button(
    markup: Optional[InlineKeyboardMarkup], show_id: str, is_muted: bool
) -> InlineKeyboardMarkup:
    """Return *markup* with the mute toggle for *show_id* updated."""
    new_button = InlineKeyboardButton(**mute_button(show_id, is_muted))
    rows: List[List[InlineKeyboardButton]] = []
    replaced = False
    for row in (markup.inline_keyboard if markup else ()):
        new_row = []
        for button in row:
            data = button.callback_data if isinstance(button.callback_data, str) else ""
            if data.startswith((MUTE_ADD_PREFIX, MUTE_REMOVE_PREFIX)):
                new_row.append(new_button)
                replaced = True
            else:
                new_row.append(button)
        rows.append(new_row)
    if not replaced:
        rows.append([new_button])
    return InlineKeyboardMarkup(rows)


def replace_favorite_button(
    markup: Optional[InlineKeyboardMarkup], show_id: str, is_favorite: bool
) -> InlineKeyboardMarkup:
    """Return *markup* with the favourite toggle for *show_id* updated."""
    new_button = InlineKeyboardButton(**favorite_button(show_id, is_favorite))
    rows: List[List[InlineKeyboardButton]] = []
    replaced = False
    for row in (markup.inline_keyboard if markup else ()):
        new_row = []
        for button in row:
            data = button.callback_data if isinstance(button.callback_data, str) else ""
            if data.startswith((FAV_ADD_PREFIX, FAV_REMOVE_PREFIX)):
                new_row.append(new_button)
                replaced = True
            else:
                new_row.append(button)
        rows.append(new_row)
    if not replaced:
        rows.append([new_button])
    return InlineKeyboardMarkup(rows)


def format_add_status(result: object, title: Optional[str]) -> str:
    """Build the user-facing status line for an add-to-Deluge attempt.

    *result* is an ``AddResult``, a plain bool (legacy clients) or the
    exception raised by the add call.
    """
    name = f": {title}" if title else ""
    status = getattr(result, "status", None)
    if isinstance(result, BaseException):
        return f"❌ Failed to add to Deluge{name}\nReason: {result}"
    if status == "exists":
        details = []
        if getattr(result, "state", None):
            details.append(str(result.state))  # type: ignore[attr-defined]
        progress = getattr(result, "progress", None)
        if isinstance(progress, (int, float)):
            details.append(f"{progress:.0f}%")
        suffix = f" ({', '.join(details)})" if details else ""
        return f"ℹ️ Already in Deluge{name}{suffix}"
    if result:
        return f"✅ Added to Deluge{name}" if title else "✅ Added to Deluge!"
    error = getattr(result, "error", None)
    reason = f"\nReason: {error}" if error else ""
    if title:
        return f"❌ Failed to add to Deluge{name}{reason}"
    return f"❌ Failed to add to Deluge.{reason}"


class DownloadBot:
    """
    Runs a python-telegram-bot ``Application`` in a daemon thread.

    Handles:
      * ``dl:<uuid>`` callbacks — download the torrent and add it to Deluge.
      * ``fav+:<show_id>`` / ``fav-:<show_id>`` callbacks — toggle a show's
        favourite state from a new-episode notification.
      * ``/favourites`` (alias ``/favorites``) — list favourite shows with a
        removal button for each (``favdel:<show_id>`` callbacks).

    When *allowed_chat_id* is set, updates from any other chat are ignored.

    NOTE: ``Application.run_polling()`` installs OS signal handlers and must
    only be called from the main thread.  This class uses the lower-level
    async API (``initialize`` / ``start`` / ``updater.start_polling``) so it
    can safely run inside a daemon thread.
    """

    CALLBACK_PREFIX = "dl:"

    def __init__(
        self,
        bot_token: str,
        deluge_client: Optional["DelugeClient"],
        pending_downloads: MutableMapping[str, Any],
        lf_cookies: Optional[Dict[str, str]] = None,
        storage: Optional["Storage"] = None,
        allowed_chat_id: Optional[Union[int, str]] = None,
    ) -> None:
        self.bot_token = bot_token
        self.deluge = deluge_client
        self.pending = pending_downloads
        self.lf_cookies = lf_cookies or {}
        self.storage = storage
        self.allowed_chat_id: Optional[int] = None
        if allowed_chat_id is not None and str(allowed_chat_id).lstrip("-").isdigit():
            self.allowed_chat_id = int(allowed_chat_id)
        self._thread: Optional[threading.Thread] = None
        self._stop_event: Optional[asyncio.Event] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def _is_allowed(self, update: Update) -> bool:
        if self.allowed_chat_id is None:
            return True
        chat = update.effective_chat
        return chat is not None and chat.id == self.allowed_chat_id

    # ------------------------------------------------------------------
    # Download callback
    # ------------------------------------------------------------------

    async def _handle_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        query = update.callback_query
        if query is None:
            return

        data: str = query.data or ""
        if not data.startswith(self.CALLBACK_PREFIX):
            return
        if not self._is_allowed(update):
            await query.answer("⛔ Not allowed.", show_alert=True)
            return

        if self.deluge is None:
            await query.answer("❌ Deluge is not configured (DELUGE_URL).", show_alert=True)
            return

        uuid = data[len(self.CALLBACK_PREFIX):]

        # Links stay valid until they expire (DownloadLinks TTL); clicking
        # again is harmless since already-added torrents are detected.
        raw_entry = self.pending.get(uuid)
        if not raw_entry:
            logger.warning("Callback for unknown/expired uuid=%s", uuid)
            await query.answer("❌ Download link expired.", show_alert=True)
            return

        # Acknowledge immediately so Telegram removes the loading spinner.
        # A callback query can only be answered once, so the final result is
        # reported as a reply message below.
        await query.answer("⏳ Adding to Deluge…")

        if isinstance(raw_entry, dict):
            torrent_url = raw_entry.get("url", "")
            title = raw_entry.get("title")
        elif isinstance(raw_entry, tuple):
            torrent_url = raw_entry[0]
            title = raw_entry[1] if len(raw_entry) > 1 else None
        else:
            torrent_url = str(raw_entry)
            title = None

        if not title and query.message:
            msg_text = query.message.caption or query.message.text or ""
            lines = [line.strip() for line in msg_text.splitlines() if line.strip()]
            for i, line in enumerate(lines):
                if "new episode available" in line.lower() and i + 1 < len(lines):
                    title = lines[i + 1]
                    break

        logger.info(
            "Received download callback uuid=%s url=%s title=%s",
            uuid,
            torrent_url,
            title,
        )

        # Run the blocking Deluge call off the event loop thread
        result: object
        try:
            result = await asyncio.to_thread(
                self.deluge.add_torrent_url,
                torrent_url,
                self.lf_cookies,
                title,
            )
        except Exception as e:
            logger.error("Error adding torrent %s to Deluge: %s", torrent_url, e, exc_info=True)
            result = e

        status_text = format_add_status(result, title)

        # Reply to the notification message with a status line
        if query.message:
            try:
                await query.message.reply_text(status_text)
            except Exception as e:
                logger.debug("Could not send status reply: %s", e)

    # ------------------------------------------------------------------
    # Favourites
    # ------------------------------------------------------------------

    async def _handle_favorite_toggle(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle ☆/★ toggle buttons attached to episode notifications."""
        query = update.callback_query
        if query is None:
            return
        if not self._is_allowed(update):
            await query.answer("⛔ Not allowed.", show_alert=True)
            return
        if self.storage is None:
            await query.answer("❌ Favourites are not available.", show_alert=True)
            return

        data: str = query.data or ""
        make_favorite = data.startswith(FAV_ADD_PREFIX)
        show_id = data.split(":", 1)[1]

        show = await asyncio.to_thread(self.storage.get_show, show_id)
        if show is None:
            await query.answer("❌ Unknown show.", show_alert=True)
            return

        await asyncio.to_thread(self.storage.set_favorite, show_id, make_favorite)
        logger.info(
            "Show %s (%s) %s favourites", show.display_name, show_id,
            "added to" if make_favorite else "removed from",
        )

        if make_favorite:
            await query.answer(
                f"⭐ {show.display_name} added to favourites. "
                "New episodes will be downloaded automatically.",
                show_alert=True,
            )
        else:
            await query.answer(f"Removed {show.display_name} from favourites.")

        try:
            markup = query.message.reply_markup if query.message else None
            await query.edit_message_reply_markup(
                reply_markup=replace_favorite_button(markup, show_id, make_favorite)
            )
        except Exception as e:
            logger.debug("Could not update favourite button: %s", e)

    async def _handle_list_favorites(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """/favourites — show the list of favourite shows with remove buttons."""
        message = update.effective_message
        if message is None or self.storage is None:
            return
        shows = await asyncio.to_thread(self.storage.list_favorites)
        text, markup = build_favorites_view(shows)
        await message.reply_text(text, parse_mode="HTML", reply_markup=markup)

    async def _handle_list_remove(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Remove a show from favourites via the /favourites list and refresh it."""
        query = update.callback_query
        if query is None:
            return
        if not self._is_allowed(update):
            await query.answer("⛔ Not allowed.", show_alert=True)
            return
        if self.storage is None:
            await query.answer("❌ Favourites are not available.", show_alert=True)
            return

        show_id = (query.data or "")[len(FAV_LIST_REMOVE_PREFIX):]
        show = await asyncio.to_thread(self.storage.get_show, show_id)
        await asyncio.to_thread(self.storage.set_favorite, show_id, False)
        name = show.display_name if show else "Show"
        await query.answer(f"Removed {name} from favourites.")
        logger.info("Show %s removed from favourites via list", show_id)

        shows = await asyncio.to_thread(self.storage.list_favorites)
        text, markup = build_favorites_view(shows)
        try:
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
        except Exception as e:
            logger.debug("Could not refresh favourites list: %s", e)

    # ------------------------------------------------------------------
    # Muted shows (skip-notification list)
    # ------------------------------------------------------------------

    async def _handle_mute_toggle(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle 🔕 toggle buttons attached to episode notifications."""
        query = update.callback_query
        if query is None:
            return
        if not self._is_allowed(update):
            await query.answer("⛔ Not allowed.", show_alert=True)
            return
        if self.storage is None:
            await query.answer("❌ Muting is not available.", show_alert=True)
            return

        data: str = query.data or ""
        make_muted = data.startswith(MUTE_ADD_PREFIX)
        show_id = data.split(":", 1)[1]

        show = await asyncio.to_thread(self.storage.get_show, show_id)
        if show is None:
            await query.answer("❌ Unknown show.", show_alert=True)
            return

        await asyncio.to_thread(self.storage.set_muted, show_id, make_muted)
        logger.info(
            "Show %s (%s) %s muted list", show.display_name, show_id,
            "added to" if make_muted else "removed from",
        )

        if make_muted:
            await query.answer(
                f"🔕 {show.display_name} muted. Use /muted to manage the list.",
                show_alert=True,
            )
        else:
            await query.answer(f"🔔 {show.display_name} unmuted.")

        try:
            markup = query.message.reply_markup if query.message else None
            await query.edit_message_reply_markup(
                reply_markup=replace_mute_button(markup, show_id, make_muted)
            )
        except Exception as e:
            logger.debug("Could not update mute button: %s", e)

    async def _handle_list_muted(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """/muted — show the list of muted shows with unmute buttons."""
        message = update.effective_message
        if message is None or self.storage is None:
            return
        shows = await asyncio.to_thread(self.storage.list_muted)
        text, markup = build_muted_view(shows)
        await message.reply_text(text, parse_mode="HTML", reply_markup=markup)

    async def _handle_muted_remove(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Unmute a show via the /muted list and refresh it."""
        query = update.callback_query
        if query is None:
            return
        if not self._is_allowed(update):
            await query.answer("⛔ Not allowed.", show_alert=True)
            return
        if self.storage is None:
            await query.answer("❌ Muting is not available.", show_alert=True)
            return

        show_id = (query.data or "")[len(MUTE_LIST_REMOVE_PREFIX):]
        show = await asyncio.to_thread(self.storage.get_show, show_id)
        await asyncio.to_thread(self.storage.set_muted, show_id, False)
        name = show.display_name if show else "Show"
        await query.answer(f"🔔 {name} unmuted.")
        logger.info("Show %s unmuted via list", show_id)

        shows = await asyncio.to_thread(self.storage.list_muted)
        text, markup = build_muted_view(shows)
        try:
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
        except Exception as e:
            logger.debug("Could not refresh muted list: %s", e)

    async def _handle_help(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        message = update.effective_message
        if message is None:
            return
        await message.reply_text(
            "🎬 <b>LostFilm bot</b>\n\n"
            "• Tap <b>☆ Add show to favourites</b> under a notification to "
            "mark a show as favourite.\n"
            "• New episodes of favourite shows are added to the Deluge "
            "download queue automatically.\n"
            "• /favourites — list favourite shows and remove them.\n"
            "• Tap <b>🔕 Skip notifications for this show</b> to stop "
            "notifications about a show.\n"
            "• /muted — list muted shows and unmute them.",
            parse_mode="HTML",
        )

    def build_application(self) -> Application:
        """Create the Application and register all handlers."""
        app = Application.builder().token(self.bot_token).build()

        chat_filter = (
            filters.Chat(chat_id=self.allowed_chat_id)
            if self.allowed_chat_id is not None
            else filters.ALL
        )

        app.add_handler(
            CallbackQueryHandler(self._handle_callback, pattern=rf"^{self.CALLBACK_PREFIX}")
        )
        app.add_handler(
            CallbackQueryHandler(
                self._handle_favorite_toggle,
                pattern=f"^(?:{re.escape(FAV_ADD_PREFIX)}|{re.escape(FAV_REMOVE_PREFIX)})",
            )
        )
        app.add_handler(
            CallbackQueryHandler(self._handle_list_remove, pattern=rf"^{FAV_LIST_REMOVE_PREFIX}")
        )
        app.add_handler(
            CallbackQueryHandler(
                self._handle_mute_toggle,
                pattern=f"^(?:{re.escape(MUTE_ADD_PREFIX)}|{re.escape(MUTE_REMOVE_PREFIX)})",
            )
        )
        app.add_handler(
            CallbackQueryHandler(self._handle_muted_remove, pattern=rf"^{MUTE_LIST_REMOVE_PREFIX}")
        )
        app.add_handler(CommandHandler("muted", self._handle_list_muted, filters=chat_filter))
        app.add_handler(
            CommandHandler(["favourites", "favorites"], self._handle_list_favorites, filters=chat_filter)
        )
        app.add_handler(CommandHandler(["start", "help"], self._handle_help, filters=chat_filter))
        app.add_error_handler(self._handle_error)
        return app

    async def _handle_error(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Log unhandled handler exceptions and tell the user something went wrong."""
        err = context.error
        if isinstance(err, NetworkError) and not isinstance(update, Update):
            # Polling hiccups (e.g. DNS failures) — the library retries itself.
            logger.warning("Telegram network error: %s", err)
            return
        logger.error("Unhandled error while processing update: %s", err, exc_info=err)
        message = update.effective_message if isinstance(update, Update) else None
        if message is None:
            return
        try:
            await message.reply_text(f"❌ Internal error: {err}")
        except Exception as e:
            logger.debug("Could not send error notice: %s", e)

    @staticmethod
    def _handle_polling_error(error: TelegramError) -> None:
        """Log a failed ``getUpdates`` call; the library retries by itself.

        Must be a plain function and must not raise, otherwise the polling
        loop is aborted.
        """
        if isinstance(error, NetworkError):
            # Transient (DNS failure, timeout, ...) — a traceback adds nothing.
            logger.error("Telegram polling network error: %s", error)
        else:
            logger.error("Telegram polling error: %s", error, exc_info=error)

    # ------------------------------------------------------------------
    # Async entrypoint — safe to run inside any thread's event loop
    # ------------------------------------------------------------------

    async def _run_async(self) -> None:
        """
        Build the Application, start polling, and block until the daemon
        thread is killed by process exit.

        Uses the lower-level async API so no signal handlers are installed
        (those are restricted to the main thread in CPython).
        """
        if self._stop_event is None:
            self._stop_event = asyncio.Event()

        app = self.build_application()

        try:
            await app.initialize()
            await app.start()
        except Exception:
            await self._safe_shutdown(app)
            raise
        logger.info("Telegram bot polling started.")

        try:
            await app.bot.set_my_commands(
                [
                    BotCommand("favourites", "List favourite shows"),
                    BotCommand("muted", "List muted shows (no notifications)"),
                    BotCommand("help", "How to use the bot"),
                ]
            )
        except Exception as e:
            logger.debug("Could not register bot commands: %s", e)

        assert app.updater is not None  # always set when using default builder
        try:
            await app.updater.start_polling(
                allowed_updates=["callback_query", "message"],
                drop_pending_updates=True,
                error_callback=self._handle_polling_error,
            )
        except Exception:
            await self._safe_shutdown(app)
            raise

        # Block here until process exits (daemon thread); stop_event lets
        # a graceful shutdown path signal us cleanly if ever needed.
        await self._stop_event.wait()

        # Graceful teardown
        await app.updater.stop()
        await app.stop()
        await app.shutdown()

    # ------------------------------------------------------------------
    # Thread lifecycle
    # ------------------------------------------------------------------

    @staticmethod
    async def _safe_shutdown(app: Application) -> None:
        """Best-effort teardown of a partially started Application."""
        for step in (
            lambda: app.updater.stop() if app.updater and app.updater.running else None,
            lambda: app.stop() if app.running else None,
            app.shutdown,
        ):
            try:
                coro = step()
                if coro is not None:
                    await coro
            except Exception as e:
                logger.debug("Error during bot teardown: %s", e)

    RETRY_INITIAL_DELAY = 5.0
    RETRY_MAX_DELAY = 300.0

    async def _run_with_retry(self) -> None:
        """
        Run the bot, restarting with exponential backoff on network errors
        (e.g. Telegram API unreachable at container startup).
        """
        self._stop_event = asyncio.Event()
        delay = self.RETRY_INITIAL_DELAY
        while not self._stop_event.is_set():
            try:
                await self._run_async()
                return
            except NetworkError as e:
                logger.warning(
                    "Telegram bot network error: %s. Retrying in %.0fs...", e, delay
                )
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
            delay = min(delay * 2, self.RETRY_MAX_DELAY)

    def _thread_target(self) -> None:
        """Entry point for the daemon thread — owns its own event loop."""
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._run_with_retry())
        except Exception as e:
            logger.error("Bot polling thread crashed: %s", e, exc_info=True)
        finally:
            self._loop = None
            loop.close()

    def start(self) -> None:
        """Start the bot in a background daemon thread."""
        if self._thread and self._thread.is_alive():
            logger.warning("Bot thread is already running.")
            return

        self._thread = threading.Thread(
            target=self._thread_target,
            name="telegram-bot-polling",
            daemon=True,
        )
        self._thread.start()
        logger.info("Telegram bot polling thread started.")

    def stop(self) -> None:
        """Signal the polling loop to shut down gracefully."""
        if self._stop_event is not None:
            # Schedule set() on the loop that owns the event
            if self._thread and self._thread.is_alive() and self._loop is not None:
                self._loop.call_soon_threadsafe(self._stop_event.set)
