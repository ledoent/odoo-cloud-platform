# Copyright 2026 Ledo Enterprises
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html)

import os
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from odoo.http.session import SESSION_DELETION_TIMER, STORED_SESSION_BYTES
from odoo.tests import BaseCase

from odoo.addons.session_redis.session import RedisSessionStore

from .common import FakeRedis

try:
    import redis
except ImportError:
    redis = None

# a redis the tests may write to, e.g. "localhost": it is not flushed, the
# keys of each test have their own prefix and are deleted afterwards
REDIS_TEST_HOST = os.getenv("REDIS_TEST_HOST")


class RevocationCases:
    """Logged out and revoked sessions stay out, whatever saves them later.

    A request that loaded a session before it was logged out, or before its
    device was revoked, still holds it, and saves it, or rotates it, on its
    way out. None of that may bring the session back.
    """

    def _redis(self):
        raise NotImplementedError

    def setUp(self):
        super().setUp()
        self.redis = self._redis()
        self.store = RedisSessionStore(redis=self.redis, prefix="test-" + uuid4().hex)
        self.session = self.store.new()
        self.session.update(uid=42, login="fictional-test")
        self.store.save(self.session)

    def _rotate_softly(self, session):
        # a soft rotation of a logged in session updates its session token
        with patch("odoo.http.session.update_session_token"):
            self.store.rotate(session, object(), soft=True)

    def test_late_save_cannot_restore_logged_out_user(self):
        stale = self.store.get(self.session.sid)
        self.store.delete(self.session)
        self.assertFalse(self.store.save(stale))
        self.assertIsNone(self.store.get(stale.sid).uid)

    def test_save_before_logout_is_revoked(self):
        self.store.save(self.store.get(self.session.sid))
        self.store.delete(self.session)
        self.assertIsNone(self.store.get(self.session.sid).uid)

    def test_repeated_late_saves_remain_revoked(self):
        stale = self.store.get(self.session.sid)
        self.store.delete(self.session)
        for __ in range(3):
            self.store.save(stale)
        self.assertIsNone(self.store.get(stale.sid).uid)

    def test_revoked_id_is_never_kept(self):
        self.store.delete(self.session)
        fresh = self.store.get(self.session.sid, keep_sid=True)
        self.assertNotEqual(fresh.sid, self.session.sid)
        self.assertIsNone(fresh.uid)

    def test_unrelated_session_remains_authenticated(self):
        other = self.store.new()
        other.update(uid=43)
        self.store.save(other)
        self.store.delete(self.session)
        self.assertEqual(self.store.get(other.sid).uid, 43)

    def test_marker_expires_and_contains_no_identity(self):
        self.store.delete(self.session)
        for key in (
            self.store.build_key(self.session.sid),
            self.store._revoked_key(self.session.sid[:STORED_SESSION_BYTES]),
        ):
            self.assertGreater(self.redis.ttl(key), 0)
            self.assertNotIn(b"fictional-test", self.redis.get(key))

    def test_device_revocation_blocks_late_saves_and_marks_device_missing(self):
        stale = self.store.get(self.session.sid)
        identifier = self.session.sid[:STORED_SESSION_BYTES]
        self.store.delete_from_identifiers([identifier])
        self.store.save(stale)
        self.assertIsNone(self.store.get(stale.sid).uid)
        self.assertEqual(
            self.store.get_missing_session_identifiers([identifier]), {identifier}
        )
        self.assertNotIn(stale.sid.encode(), self.store.list())

    def test_missing_id_keeps_existing_contract(self):
        sid = self.store.generate_key()
        self.assertEqual(self.store.get(sid, keep_sid=True).sid, sid)
        self.assertNotEqual(self.store.get(sid).sid, sid)

    def test_old_soft_rotation_ids_are_revoked_together(self):
        old_sid = self.session.sid
        self._rotate_softly(self.session)
        self.assertNotEqual(old_sid, self.session.sid)
        self.store.delete(self.session)
        self.assertIsNone(self.store.get(old_sid).uid)
        self.assertIsNone(self.store.get(self.session.sid).uid)

    def test_logout_from_an_old_soft_rotation_revokes_its_successor(self):
        stale = self.store.get(self.session.sid)
        self._rotate_softly(self.session)
        self.store.delete(stale)
        self.assertIsNone(self.store.get(self.session.sid).uid)
        successor = self.redis.get(self.store.build_key(self.session.sid))
        self.assertNotIn(b"fictional-test", successor)

    def test_logout_follows_only_successors_of_the_same_family(self):
        other = self.store.new()
        other.update(uid=43)
        self.store.save(other)
        key = self.store.build_key(self.session.sid)
        for value in (b"[]", b'{"next_sid": 1}', f'{{"next_sid": "{other.sid}"}}'):
            self.redis.set(key, value)
            self.store.delete(self.session)
            self.assertIsNone(self.store.get(self.session.sid).uid)
        self.assertEqual(self.store.get(other.sid).uid, 43)

    def test_late_soft_rotation_cannot_authenticate_after_logout(self):
        stale = self.store.get(self.session.sid)
        self.store.delete(self.session)
        self._rotate_softly(stale)
        self.assertIsNone(stale.uid)
        self.assertIsNone(self.store.get(stale.sid).uid)

    def test_old_session_cleanup_keeps_the_current_session(self):
        # The file store's version deletes the whole family and saves the
        # current session again: here the family would stay revoked, and the
        # user logged out at the first bus check after a soft rotation.
        self._rotate_softly(self.session)
        self.session["create_time"] = time.time() - SESSION_DELETION_TIMER - 1
        self.store.save(self.session)
        current = self.store.get(self.session.sid)
        self.assertIn("gc_previous_sessions", current)
        self.store.delete_old_sessions(current)
        self.assertEqual(list(self.store.refresh([current])), [current.sid])
        self.assertEqual(self.store.get(current.sid).uid, 42)

    def test_refresh_reads_authenticated_sessions_from_redis(self):
        # the store has no session file to compare with the given session
        stale = self.store.get(self.session.sid)
        self.session["context"] = {"lang": "fr_FR"}
        self.store.save(self.session)
        with patch.object(self.store, "get", wraps=self.store.get) as get:
            refreshed = self.store.refresh([stale, stale])
        self.assertEqual(list(refreshed), [stale.sid])
        self.assertEqual(refreshed[stale.sid].uid, 42)
        self.assertEqual(refreshed[stale.sid]["context"], {"lang": "fr_FR"})
        self.assertFalse(refreshed[stale.sid].is_new)
        self.assertEqual(get.call_count, 1)

    def test_refresh_leaves_out_sessions_that_are_gone(self):
        never_saved = self.store.new()
        expired = self.store.new()
        expired.update(uid=43, deletion_time=time.time() - 1)
        self.store.save(expired)
        orphan = self.store.new()
        orphan.update(
            uid=44, next_sid=self.store.generate_key(), deletion_time=time.time() + 60
        )
        self.store.save(orphan)
        invalid = self.store.session_cls({"uid": 45}, "not a sid", new=False)
        refreshed = self.store.refresh(
            [never_saved, expired, orphan, invalid, self.session]
        )
        self.assertEqual(list(refreshed), [self.session.sid])

    def test_refresh_drops_logged_out_and_revoked_sessions(self):
        other = self.store.new()
        other.update(uid=43)
        self.store.save(other)
        stale, other_stale = (self.store.get(s.sid) for s in (self.session, other))
        self.store.delete(self.session)
        self.store.delete_from_identifiers([other.sid[:STORED_SESSION_BYTES]])
        self.assertEqual(self.store.refresh([stale, other_stale]), {})

    def test_refresh_follows_rotation_and_rejects_expired_sessions(self):
        old_sid = self.session.sid
        stale = self.store.get(old_sid)
        self._rotate_softly(self.session)
        self.store.save(self.session)  # the request saves the successor on its way out
        refreshed = self.store.refresh([stale])
        self.assertEqual(refreshed[old_sid].sid, self.session.sid)
        self.assertEqual(refreshed[old_sid].uid, 42)
        expired = self.store.get(self.session.sid)
        expired["deletion_time"] = time.time() - 1
        self.store.save(expired)
        self.assertEqual(self.store.refresh([expired]), {})


class TestSessionRevocation(RevocationCases, BaseCase):
    """The revocation cases, on a fake redis."""

    # Odoo only collects the test methods a class defines itself
    allow_inherited_tests_method = True

    def _redis(self):
        return FakeRedis()


@unittest.skipUnless(
    redis and REDIS_TEST_HOST, "REDIS_TEST_HOST is not set: no redis to write to"
)
class TestSessionRevocationRedis(RevocationCases, BaseCase):
    """The revocation cases, and the races, on a real redis."""

    allow_inherited_tests_method = True

    def _redis(self):
        client = redis.Redis(host=REDIS_TEST_HOST)
        self.addCleanup(client.close)
        return client

    def tearDown(self):
        keys = list(self.redis.scan_iter(match=self.store.prefix + "*"))
        if keys:
            self.redis.delete(*keys)
        super().tearDown()

    def test_concurrent_rotation_and_logout_cannot_restore_authentication(self):
        for __ in range(10):
            current = self.store.new()
            current.update(uid=42)
            self.store.save(current)
            stale = self.store.get(current.sid)
            barrier = Barrier(2)

            def rotate(barrier=barrier, stale=stale):
                barrier.wait()
                self.store.rotate(stale, object(), soft=True)

            def logout(barrier=barrier, current=current):
                barrier.wait()
                self.store.delete(current)

            with (
                patch("odoo.http.session.update_session_token"),
                ThreadPoolExecutor(max_workers=2) as executor,
            ):
                futures = [executor.submit(rotate), executor.submit(logout)]
                for future in futures:
                    future.result()
            self.assertIsNone(self.store.get(current.sid).uid)
            self.assertIsNone(self.store.get(stale.sid).uid)
