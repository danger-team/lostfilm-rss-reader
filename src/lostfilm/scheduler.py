"""Scheduler for periodic LossFilm RSS feed checks."""

import time
import logging

from typing import TYPE_CHECKING, Dict, Optional, Tuple

from lostfilm.client import LostFilmClient
from lostfilm.exceptions import NetworkUnavailableError
from lostfilm.models import Episode
from lostfilm.shows import DEFAULT_QUALITY_PREFERENCE, pick_quality, show_from_title
from lostfilm.storage import Storage
from lostfilm.telegram import TelegramNotifier

if TYPE_CHECKING:
    from lostfilm.deluge import DelugeClient

# Configure logging
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
# httpx logs full request URLs at INFO level, which include the Telegram bot token.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)


class Scheduler:
    """Periodically checks the RSS feed and stores new items."""

    # Retry delays while the network is down (exponential, capped).
    RETRY_BASE_SECONDS = 30
    RETRY_MAX_SECONDS = 300

    def __init__(
        self,
        client: LostFilmClient,
        storage: Storage,
        interval_seconds: int = 3600,
        notifier: Optional[TelegramNotifier] = None,
        downloader: Optional["DelugeClient"] = None,
        lf_cookies: Optional[Dict[str, str]] = None,
        quality_preference: Tuple[str, ...] = DEFAULT_QUALITY_PREFERENCE,
    ):
        """
        Initialize the scheduler.

        Args:
            client: LostFilmClient instance.
            storage: Storage instance.
            interval_seconds: Check interval in seconds.
            notifier: Optional TelegramNotifier instance.
            downloader: Optional DelugeClient. When set, new episodes of
                        favourite shows are added to the download queue
                        automatically.
            lf_cookies: LostFilm session cookies for torrent downloads.
            quality_preference: Quality order used for auto-downloads.
        """
        self.client = client
        self.storage = storage
        self.interval_seconds = interval_seconds
        self.notifier = notifier
        self.downloader = downloader
        self.lf_cookies = lf_cookies or {}
        self.quality_preference = quality_preference
        self.running = False

    def check_once(self) -> bool:
        """
        Perform a single check of the RSS feed.

        Returns:
            False if the network was unavailable (caller should retry soon),
            True otherwise.
        """
        logger.info("Checking favorites RSS feed...")
        try:
            episodes = self.client.fetch_favorites_feed()
            new_episodes = self.storage.store_episodes(episodes)
            logger.info(
                f"Check complete. Found {len(episodes)} episodes, stored {len(new_episodes)} new ones."
            )

            for episode in new_episodes:
                self._process_new_episode(episode)

        except NetworkUnavailableError as e:
            logger.warning(f"Network unavailable during RSS check: {e}")
            return False
        except Exception as e:
            logger.error(f"Error during RSS check: {e}")
        return True

    def _next_delay(self, check_ok: bool, failures: int) -> float:
        """Seconds to wait before the next check."""
        if check_ok:
            return self.interval_seconds
        backoff = self.RETRY_BASE_SECONDS * (2 ** (failures - 1))
        return min(backoff, self.RETRY_MAX_SECONDS, self.interval_seconds)

    def _auto_download(self, episode: Episode) -> Optional[str]:
        """
        Queue *episode* in Deluge if it belongs to a favourite show.

        Returns:
            A human-readable status line, or None if nothing was attempted.
        """
        show = show_from_title(episode.title)
        if not show:
            return None
        show_id, name_ru, name_en = show
        self.storage.register_show(show_id, name_ru, name_en)

        if not self.storage.is_favorite(show_id):
            return None
        if self.downloader is None:
            logger.info("Favourite show episode %s: Deluge not configured, skipping auto-download.", episode.title)
            return None

        picked = pick_quality(episode.qualities, self.quality_preference)
        if not picked:
            return "⭐ Favourite show — no download link available."
        quality, url = picked

        logger.info("Auto-downloading favourite episode %s (%s)", episode.title, quality)
        result = self.downloader.add_torrent_url(url, self.lf_cookies, episode.title)
        if getattr(result, "status", None) == "exists":
            return f"⭐ Favourite show — {quality} is already in Deluge ℹ️"
        if result:
            return f"⭐ Favourite show — {quality} added to Deluge automatically ✅"
        error = getattr(result, "error", None)
        reason = f": {error}" if error else ""
        return f"⭐ Favourite show — failed to add {quality} to Deluge ❌{reason}"

    def _is_muted(self, episode: Episode) -> bool:
        """True if the episode's show is in the skip-notification list."""
        show = show_from_title(episode.title)
        if not show:
            return False
        try:
            return self.storage.is_muted(show[0])
        except Exception as e:
            logger.warning("Could not check muted state for %s: %s", episode.title, e)
            return False

    def _process_new_episode(self, episode: Episode) -> None:
        """Auto-download (if favourite) and notify about a single new episode."""
        status_note = None
        try:
            status_note = self._auto_download(episode)
        except Exception as e:
            logger.error("Auto-download failed for %s: %s", episode.title, e)

        if self._is_muted(episode):
            logger.info("Skipping notification for muted show episode %s", episode.title)
            return

        if self.notifier:
            try:
                if not self.notifier.send_episode_notification(episode, status_note=status_note):
                    logger.error("Notification was not delivered for %s", episode.title)
            except Exception as e:
                # Don't let one failure abort notifications for the remaining episodes.
                logger.error("Notification failed for %s: %s", episode.title, e)

    def start(self):
        """Start the periodic check loop."""
        self.running = True
        logger.info(f"Starting scheduler with {self.interval_seconds}s interval.")

        failures = 0
        try:
            while self.running:
                ok = self.check_once()
                failures = 0 if ok else failures + 1
                delay = self._next_delay(ok, failures)
                if ok:
                    logger.info(f"Sleeping for {delay:.0f} seconds...")
                else:
                    logger.warning(
                        f"Network down (attempt {failures}); retrying in {delay:.0f} seconds..."
                    )
                time.sleep(delay)
        except KeyboardInterrupt:
            self.stop()

    def stop(self):
        """Stop the periodic check loop."""
        logger.info("Stopping scheduler...")
        self.running = False
