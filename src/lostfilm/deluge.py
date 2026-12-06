"""Deluge Web Client integration for adding torrents automatically."""

import hashlib
import logging
import os
import threading
import time
from dataclasses import dataclass
from typing import Any

import requests

logger = logging.getLogger(__name__)


def _bencode_end(data: bytes, i: int) -> int:
    """Return the index just past the bencoded value starting at *i*."""
    c = data[i : i + 1]
    if c == b"i":
        return data.index(b"e", i) + 1
    if c in (b"l", b"d"):
        i += 1
        while data[i : i + 1] != b"e":
            if i >= len(data):
                raise ValueError("unterminated container")
            i = _bencode_end(data, i)
        return i + 1
    if c.isdigit():
        colon = data.index(b":", i)
        return colon + 1 + int(data[i:colon])
    raise ValueError(f"invalid bencode at offset {i}")


def torrent_info_hash(data: bytes) -> str | None:
    """
    Compute the v1 info-hash (hex SHA-1 of the bencoded ``info`` dict) of a
    .torrent file. Returns ``None`` if *data* is not a valid torrent.
    """
    try:
        if data[:1] != b"d":
            return None
        i = 1
        while data[i : i + 1] != b"e":
            key_end = _bencode_end(data, i)
            colon = data.index(b":", i)
            key = data[colon + 1 : key_end]
            value_end = _bencode_end(data, key_end)
            if key == b"info":
                return hashlib.sha1(data[key_end:value_end]).hexdigest()
            i = value_end
    except (ValueError, IndexError):
        pass
    return None


@dataclass
class AddResult:
    """Outcome of adding a torrent to Deluge. Truthy unless it failed."""

    ADDED = "added"
    EXISTS = "exists"
    FAILED = "failed"

    status: str
    info_hash: str | None = None
    error: str | None = None
    state: str | None = None
    progress: float | None = None

    def __bool__(self) -> bool:
        return self.status != self.FAILED


class DelugeClient:
    """
    Thin wrapper around the Deluge Web UI JSON-RPC API.

    Connects to Deluge via its WebUI endpoint (DELUGE_URL) using a password
    (DELUGE_PASS). Torrents are submitted as raw bytes, so we first download
    the .torrent file from LostFilm using the user's session cookies.
    """

    def __init__(
        self,
        url: str | None = None,
        password: str | None = None,
        notifier: Any | None = None,
        max_retries: int = 3,
        retry_delay: float = 30.0,
        status_check_interval: float = 10.0,
    ) -> None:
        self.url = (url or os.getenv("DELUGE_URL", "")).rstrip("/")
        self.password = password or os.getenv("DELUGE_PASS", "")
        self.notifier = notifier
        self.max_retries = max_retries
        self.retry_delay = retry_delay
        self.status_check_interval = status_check_interval

        self.upload_queue: list[dict[str, Any]] = []
        self.tracked_torrents: dict[str, dict[str, Any]] = {}
        self._checker_thread: threading.Thread | None = None
        self._stop_checker_event = threading.Event()

        if not self.url:
            raise ValueError("DELUGE_URL is not set.")

    def is_configured(self) -> bool:
        """Return True if both URL and password are provided."""
        return bool(self.url and self.password is not None)

    def check_access(self) -> bool:
        """
        Check if Deluge Web UI is accessible and connected to a daemon.

        Returns:
            ``True`` if Deluge is accessible, ``False`` otherwise.
        """
        try:
            from deluge_web_client import DelugeWebClient  # type: ignore[import-untyped]

            client = DelugeWebClient(url=self.url, password=self.password)
            try:
                res = client.login()
                return bool(res and res.result)
            finally:
                try:
                    client.close_session()
                except Exception as e:
                    logger.debug("Error closing Deluge session: %s", e)
        except Exception as e:
            logger.warning("Deluge access check failed: %s", e)
            return False

    def is_accessible(self) -> bool:
        """Return True if Deluge is accessible (alias for check_access)."""
        return self.check_access()

    def _notify_status(
        self,
        title: str | None,
        status: str,
        details: str | None = None,
        torrent_id: str | None = None,
    ) -> bool:
        """
        Notify Telegram about torrent status update ('added', 'downloaded', 'fail').
        """
        display_title = title or torrent_id or "Unknown torrent"
        logger.info(
            "Torrent status update: '%s' -> %s%s",
            display_title,
            status,
            f" ({details})" if details else "",
        )
        if not self.notifier:
            return False

        if hasattr(self.notifier, "send_torrent_status_update"):
            return bool(
                self.notifier.send_torrent_status_update(
                    title=display_title,
                    status=status,
                    details=details,
                )
            )
        elif hasattr(self.notifier, "send_message"):
            if status == "added":
                msg = f"📥 <b>Torrent added to Deluge:</b>\n{display_title}"
            elif status == "downloaded":
                msg = f"🎉 <b>Torrent downloaded:</b>\n{display_title}"
            elif status == "fail":
                reason = f"\n<i>{details}</i>" if details else ""
                msg = f"❌ <b>Torrent fail:</b>\n{display_title}{reason}"
            else:
                msg = f"ℹ️ <b>Torrent status ({status}):</b>\n{display_title}"
            return bool(self.notifier.send_message(msg))
        return False

    def track_torrent(self, torrent_id: str, title: str | None = None) -> None:
        """Add a torrent to the periodic status tracking list."""
        self.tracked_torrents[torrent_id] = {
            "title": title or torrent_id,
            "status": "added",
            "added_at": time.time(),
        }

    @staticmethod
    def _find_torrent(client: Any, info_hash: str) -> dict[str, Any] | None:
        """Return Deluge's status dict for *info_hash*, or None if it is absent."""
        resp = client.get_torrent_status(
            torrent_id=info_hash, keys=["name", "state", "progress"]
        )
        if resp and isinstance(resp.result, dict) and resp.result:
            return resp.result
        return None

    def _do_upload(
        self,
        torrent_bytes: bytes,
        title: str | None = None,
    ) -> AddResult:
        """
        Add torrent bytes to Deluge, unless Deluge already has that torrent,
        and verify afterwards that Deluge actually holds it.
        """
        import os as _os
        import tempfile

        from deluge_web_client import DelugeWebClient, TorrentOptions  # type: ignore[import-untyped]

        info_hash = torrent_info_hash(torrent_bytes)
        torrent_options = TorrentOptions(label="serials")
        with tempfile.NamedTemporaryFile(suffix=".torrent", delete=False) as tmp:
            tmp.write(torrent_bytes)
            tmp_path = tmp.name

        try:
            client = DelugeWebClient(url=self.url, password=self.password)
            try:
                login_resp = client.login()
                if not login_resp or not login_resp.result:
                    logger.warning("Deluge login failed during upload: %s", login_resp)
                    return AddResult(AddResult.FAILED, info_hash, error="Deluge login failed")

                # 1. Already in Deluge? Then there is nothing to add.
                if info_hash:
                    try:
                        existing = self._find_torrent(client, info_hash)
                    except Exception as e:
                        logger.warning("Could not check Deluge for %s: %s", info_hash, e)
                        existing = None
                    if existing:
                        logger.info(
                            "Torrent '%s' (%s) already exists in Deluge, state=%s",
                            title, info_hash, existing.get("state"),
                        )
                        return AddResult(
                            AddResult.EXISTS,
                            info_hash,
                            state=existing.get("state"),
                            progress=existing.get("progress"),
                        )

                # 2. Upload.
                result = client.upload_torrent(
                    torrent_path=tmp_path,
                    torrent_options=torrent_options,
                )
                if not result or not result.result:
                    logger.warning("Deluge responded but upload result was falsy: %s", result)
                    return AddResult(
                        AddResult.FAILED, info_hash,
                        error=f"Deluge rejected the torrent: {getattr(result, 'message', None) or result}",
                    )
                added_hash = (
                    info_hash if isinstance(result.result, bool) else str(result.result)
                )

                # 3. Verify the torrent is really there.
                if added_hash:
                    try:
                        present = self._find_torrent(client, added_hash)
                    except Exception as e:
                        logger.warning(
                            "Could not verify torrent %s in Deluge: %s", added_hash, e
                        )
                        present = {"state": None}
                    if not present:
                        logger.error(
                            "Torrent '%s' (%s) not found in Deluge after upload",
                            title, added_hash,
                        )
                        return AddResult(
                            AddResult.FAILED, added_hash,
                            error="Torrent not found in Deluge after upload",
                        )
                return AddResult(AddResult.ADDED, added_hash)
            finally:
                try:
                    client.close_session()
                except Exception as e:
                    logger.debug("Error closing Deluge session: %s", e)
        except Exception as e:
            logger.error("Deluge upload exception for '%s': %s", title, e)
            return AddResult(AddResult.FAILED, info_hash, error=str(e))
        finally:
            if _os.path.exists(tmp_path):
                _os.unlink(tmp_path)

    def upload_torrent_bytes(
        self,
        torrent_bytes: bytes,
        title: str | None = None,
        torrent_url: str = "",
    ) -> AddResult:
        """
        Upload torrent bytes to Deluge.

        Checks Deluge access first. If inaccessible (or the upload fails), the
        torrent is queued and retried up to max_retries with sleep between tries.
        """
        queue_item: dict[str, Any] | None = None
        last_error = "Deluge not accessible"

        for attempt in range(1, self.max_retries + 1):
            if attempt > 1:
                if queue_item is None:
                    queue_item = {
                        "torrent_bytes": torrent_bytes,
                        "title": title,
                        "torrent_url": torrent_url,
                        "added_at": time.time(),
                        "attempts": 1,
                    }
                    self.upload_queue.append(queue_item)
                    logger.warning(
                        "Could not add '%s' to Deluge (%s). Queued; retrying "
                        "(max %d tries, interval %ss)...",
                        title or torrent_url, last_error, self.max_retries, self.retry_delay,
                    )
                time.sleep(self.retry_delay)
                queue_item["attempts"] = attempt
                logger.info(
                    "Retrying Deluge access and upload for '%s' (try %d/%d)...",
                    title or torrent_url, attempt, self.max_retries,
                )

            if not self.check_access():
                last_error = "Deluge not accessible"
                continue

            result = self._do_upload(torrent_bytes, title=title)
            if result:
                if queue_item is not None and queue_item in self.upload_queue:
                    self.upload_queue.remove(queue_item)
                if result.status == AddResult.ADDED:
                    logger.info(
                        "Torrent successfully added to Deluge: %s (%s)",
                        title or "", torrent_url,
                    )
                    self._notify_status(title, "added", torrent_id=result.info_hash)
                    if result.info_hash:
                        self.track_torrent(result.info_hash, title=title)
                return result
            last_error = result.error or "Unknown error"

        # Exhausted all attempts
        if queue_item is not None and queue_item in self.upload_queue:
            self.upload_queue.remove(queue_item)
        if last_error == "Deluge not accessible":
            details = f"Deluge not accessible after {self.max_retries} tries"
        else:
            details = f"{last_error} (after {self.max_retries} tries)"
        logger.error("Failed to add '%s' to Deluge: %s", title or torrent_url, details)
        self._notify_status(title, "fail", details=details)
        return AddResult(AddResult.FAILED, error=details)

    def add_torrent_file(
        self,
        torrent_path: str,
        title: str | None = None,
    ) -> AddResult:
        """
        Add a local .torrent file to Deluge with accessibility check and retries.
        """
        try:
            with open(torrent_path, "rb") as f:
                torrent_bytes = f.read()
        except OSError as e:
            logger.error("Failed to read torrent file %s: %s", torrent_path, e)
            self._notify_status(title, "fail", details=f"Cannot read file: {e}")
            return AddResult(AddResult.FAILED, error=f"Cannot read file: {e}")

        display_title = title or os.path.basename(torrent_path)
        return self.upload_torrent_bytes(
            torrent_bytes=torrent_bytes,
            title=display_title,
            torrent_url=torrent_path,
        )

    def add_torrent_url(
        self,
        torrent_url: str,
        lf_cookies: dict | None = None,
        title: str | None = None,
    ) -> AddResult:
        """
        Download a .torrent file from *torrent_url* and add it to Deluge.

        Args:
            torrent_url: The LostFilm download URL for the .torrent file.
            lf_cookies: Optional dict of LostFilm session cookies
                        (``{"uid": ..., "usess": ...}``) used to authenticate
                        the download request.
            title: Optional episode or release title for logging.

        Returns:
            An :class:`AddResult`: ``added``, ``exists`` (already in Deluge,
            nothing uploaded) or ``failed`` with an ``error`` reason.
        """
        # --- 1. Download the .torrent bytes from LostFilm ---
        try:
            headers = {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                )
            }
            resp = requests.get(
                torrent_url,
                cookies=lf_cookies or {},
                headers=headers,
                timeout=30,
            )
            resp.raise_for_status()
            torrent_bytes = resp.content
            logger.debug(
                "Downloaded torrent bytes (%d bytes) from %s",
                len(torrent_bytes),
                torrent_url,
            )
        except requests.RequestException as e:
            logger.error("Failed to download torrent from %s: %s", torrent_url, e)
            self._notify_status(title, "fail", details=f"Download failed: {e}")
            return AddResult(AddResult.FAILED, error=f"Download failed: {e}")

        if torrent_info_hash(torrent_bytes) is None:
            details = "Downloaded file is not a valid torrent (LostFilm session expired?)"
            logger.error("%s: %s", details, torrent_url)
            self._notify_status(title, "fail", details=details)
            return AddResult(AddResult.FAILED, error=details)

        # --- 2. Upload to Deluge with accessibility check and retry queue ---
        return self.upload_torrent_bytes(
            torrent_bytes=torrent_bytes,
            title=title,
            torrent_url=torrent_url,
        )

    def check_torrents_status(self) -> dict[str, str]:
        """
        Check the status of tracked torrents in Deluge.
        Sends Telegram notifications for status updates ('downloaded', 'fail').

        Returns:
            Dict mapping torrent_id to new status ('downloaded', 'fail').
        """
        if not self.tracked_torrents:
            return {}

        results: dict[str, str] = {}
        try:
            from deluge_web_client import DelugeWebClient  # type: ignore[import-untyped]

            client = DelugeWebClient(url=self.url, password=self.password)
            try:
                login_resp = client.login()
                if not login_resp or not login_resp.result:
                    logger.warning("Could not login to Deluge to check torrent status.")
                    return {}

                all_torrents_status: dict[str, Any] | None = None
                try:
                    resp_all = client.get_torrents_status(
                        keys=["state", "progress", "is_finished", "message", "error"]
                    )
                    if resp_all and isinstance(resp_all.result, dict):
                        all_torrents_status = resp_all.result
                except Exception as e:
                    logger.debug(
                        "get_torrents_status failed, falling back to individual query: %s",
                        e,
                    )

                for tid in list(self.tracked_torrents.keys()):
                    info = self.tracked_torrents.get(tid)
                    if not info:
                        continue
                    title = info.get("title")

                    st_data: dict[str, Any] | None = None
                    if all_torrents_status and tid in all_torrents_status:
                        st_data = all_torrents_status[tid]
                    else:
                        try:
                            resp = client.get_torrent_status(
                                torrent_id=tid,
                                keys=[
                                    "state",
                                    "progress",
                                    "is_finished",
                                    "message",
                                    "error",
                                ],
                            )
                            if resp and isinstance(resp.result, dict):
                                st_data = resp.result
                        except Exception as e:
                            logger.debug(
                                "Error querying torrent status for %s: %s", tid, e
                            )

                    if not st_data:
                        continue

                    state = str(st_data.get("state", "")).lower()
                    progress = float(st_data.get("progress", 0.0))
                    is_finished = bool(st_data.get("is_finished", False))

                    if (
                        state == "seeding" or is_finished or progress >= 100.0
                    ) and info.get("status") != "downloaded":
                        info["status"] = "downloaded"
                        self._notify_status(title, "downloaded", torrent_id=tid)
                        results[tid] = "downloaded"
                    elif state == "error" and info.get("status") != "fail":
                        info["status"] = "fail"
                        err_msg = (
                            st_data.get("message")
                            or st_data.get("error")
                            or "Torrent entered Error state"
                        )
                        self._notify_status(
                            title, "fail", details=str(err_msg), torrent_id=tid
                        )
                        results[tid] = "fail"
            finally:
                try:
                    client.close_session()
                except Exception as e:
                    logger.debug("Error closing Deluge session: %s", e)
        except Exception as e:
            logger.warning("Failed to connect to Deluge during status check: %s", e)

        # Cleanup torrents that reached terminal states
        finished_ids = [
            tid
            for tid, info in list(self.tracked_torrents.items())
            if info.get("status") in ("downloaded", "fail")
        ]
        for tid in finished_ids:
            self.tracked_torrents.pop(tid, None)

        return results

    def start_status_checker(self, interval: float | None = None) -> None:
        """Start a background daemon thread that checks torrent status periodically."""
        if self._checker_thread and self._checker_thread.is_alive():
            logger.warning("Torrent status checker thread is already running.")
            return

        interval = interval or self.status_check_interval
        self._stop_checker_event.clear()

        def _worker() -> None:
            logger.info(
                "Deluge status checker thread started (interval=%.1fs).", interval
            )
            while not self._stop_checker_event.is_set():
                try:
                    self.check_torrents_status()
                except Exception as e:
                    logger.error("Error in Deluge status checker worker: %s", e)
                self._stop_checker_event.wait(timeout=interval)
            logger.info("Deluge status checker thread stopped.")

        self._checker_thread = threading.Thread(
            target=_worker,
            name="deluge-status-checker",
            daemon=True,
        )
        self._checker_thread.start()

    def stop_status_checker(self) -> None:
        """Stop the background status checker thread."""
        self._stop_checker_event.set()
        if self._checker_thread and self._checker_thread.is_alive():
            self._checker_thread.join(timeout=2.0)
