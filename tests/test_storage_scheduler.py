import os
import unittest
from datetime import datetime
from unittest.mock import MagicMock
from lostfilm.exceptions import NetworkUnavailableError, ParseError
from lostfilm.models import Episode
from lostfilm.storage import Storage
from lostfilm.scheduler import Scheduler


class TestStorage(unittest.TestCase):
    def setUp(self):
        self.db_path = "test_lostfilm.db"
        self.storage = Storage(self.db_path)

    def tearDown(self):
        if os.path.exists(self.db_path):
            os.remove(self.db_path)

    def test_init_db(self):
        self.assertTrue(os.path.exists(self.db_path))

    def test_store_and_get_episode(self):
        ep = Episode(
            id="123",
            title="Test Title",
            link="http://test.com",
            pub_date=datetime.now(),
            qualities={"SD": "http://dl.test.com"}
        )
        is_new = self.storage.store_episode(ep)
        self.assertTrue(is_new)

        # Store again - should be False
        is_new = self.storage.store_episode(ep)
        self.assertFalse(is_new)

        # Get by id
        stored_ep = self.storage.get_episode_by_id("123")
        self.assertEqual(stored_ep.title, "Test Title")
        self.assertEqual(stored_ep.id, "123")

    def test_get_episodes(self):
        ep1 = Episode(id="1", title="Title 1", link="L1", pub_date=datetime(2023, 1, 1), qualities={})
        ep2 = Episode(id="2", title="Title 2", link="L2", pub_date=datetime(2023, 1, 2), qualities={})
        self.storage.store_episodes([ep1, ep2])

        eps = self.storage.get_episodes()
        self.assertEqual(len(eps), 2)
        self.assertEqual(eps[0].id, "2")  # Newest first


class TestScheduler(unittest.TestCase):
    def test_check_once(self):
        client = MagicMock()
        storage = MagicMock()

        ep = Episode(id="1", title="T1", link="L1", pub_date=datetime.now(), qualities={})
        client.fetch_favorites_feed.return_value = [ep]
        storage.store_episodes.return_value = 1

        scheduler = Scheduler(client, storage, interval_seconds=10)
        scheduler.check_once()

        client.fetch_favorites_feed.assert_called_once()
        storage.store_episodes.assert_called_with([ep])

    def test_check_once_returns_false_when_network_down(self):
        client = MagicMock()
        client.fetch_favorites_feed.side_effect = NetworkUnavailableError("no dns")
        scheduler = Scheduler(client, MagicMock(), interval_seconds=3600)
        self.assertFalse(scheduler.check_once())

    def test_check_once_returns_true_on_other_errors(self):
        client = MagicMock()
        client.fetch_favorites_feed.side_effect = ParseError("bad")
        scheduler = Scheduler(client, MagicMock(), interval_seconds=3600)
        self.assertTrue(scheduler.check_once())

    def test_next_delay_backs_off_and_is_capped(self):
        scheduler = Scheduler(MagicMock(), MagicMock(), interval_seconds=3600)
        self.assertEqual(scheduler._next_delay(True, 0), 3600)
        self.assertEqual(scheduler._next_delay(False, 1), 30)
        self.assertEqual(scheduler._next_delay(False, 2), 60)
        self.assertEqual(scheduler._next_delay(False, 10), 300)

    def test_next_delay_never_exceeds_interval(self):
        scheduler = Scheduler(MagicMock(), MagicMock(), interval_seconds=60)
        self.assertEqual(scheduler._next_delay(False, 10), 60)
