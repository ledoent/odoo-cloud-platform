# Copyright 2026 Camptocamp SA (https://www.camptocamp.com).
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from contextlib import nullcontext
from fnmatch import fnmatchcase

from odoo.addons.session_redis.session import _REVOKED, _SAVE_UNLESS_REVOKED


def _str(key):
    return key.decode() if isinstance(key, bytes) else key


class FakeRedis:
    """In-memory stand-in for the redis client, glob patterns via fnmatch.

    Like the real client, it returns the keys as bytes. It also records the
    TTL given to each key, and how many times the keys were scanned. Its locks
    lock nothing: the tests that need them run on a real redis.
    """

    def __init__(self):
        self.data = {}
        self.ttls = {}
        self.scans = 0

    def set(self, key, value, ex=None, xx=False):
        key = _str(key)
        if xx and key not in self.data:
            return None
        self.data[key] = value
        if ex is not None:
            self.ttls[key] = ex
        return True

    def expire(self, key, seconds):
        key = _str(key)
        self.ttls[key] = seconds
        return key in self.data

    def ttl(self, key):
        key = _str(key)
        if key not in self.data:
            return -2
        return self.ttls.get(key, -1)

    def get(self, key):
        return self.data.get(_str(key))

    def exists(self, *keys):
        return sum(_str(key) in self.data for key in keys)

    def delete(self, *keys):
        return sum(self.data.pop(_str(key), None) is not None for key in keys)

    def keys(self, pattern="*"):
        return [key.encode() for key in self.data if fnmatchcase(key, pattern)]

    def scan_iter(self, match=None, count=None):
        self.scans += 1
        yield from self.keys(match or "*")

    def lock(self, name, timeout=None, blocking_timeout=None):
        return nullcontext()

    def eval(self, script, numkeys, *keys_and_args):
        """Run the only script of the store, the save unless revoked."""
        assert script == _SAVE_UNLESS_REVOKED, "unknown script"
        (key,), (marker, data, expiration) = (
            keys_and_args[:numkeys],
            keys_and_args[numkeys:],
        )
        if self.get(key) == marker:
            return 0
        self.set(key, data, ex=expiration)
        return 1


def live_keys(redis):
    """Return the keys of the sessions that can still be loaded.

    Revoked sessions keep their key for a while, holding a marker instead of
    their data, next to a marker key for their identifier.
    """
    return {key for key, value in redis.data.items() if value != _REVOKED}
