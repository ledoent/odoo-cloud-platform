# Copyright 2016-2024 Camptocamp SA
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html)

import builtins
import json
import logging
import math
import time
from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from typing import TypeAlias

from odoo.http.session import (
    SESSION_LIFETIME,
    STORED_SESSION_BYTES,
    Session,
    SessionStore,
    _session_identifier_re,
    get_default_session,
)

from . import json_encoding

# this was equal to the duration of the session garbage collector in
# odoo.http.session_gc()
DEFAULT_SESSION_TIMEOUT_ANONYMOUS = 60 * 60 * 3  # 3 hours in seconds
# number of keys walked by redis per SCAN round trip
SCAN_COUNT = 5000
# A logged out or revoked session must not come back because a request that
# was already in flight saves it afterwards. Its keys are overwritten with this
# marker, which holds no user data, and a marker key per identifier refuses
# the whole family of soft rotations sharing that identifier.
_REVOKED = b"revoked-session"
# Save unless the key holds the marker, in one atomic operation on one key,
# which also works with Redis Cluster.
_SAVE_UNLESS_REVOKED = """
if redis.call('GET', KEYS[1]) == ARGV[1] then return 0 end
redis.call('SET', KEYS[1], ARGV[2], 'EX', ARGV[3])
return 1
"""
# Saves, rotations and revocations of one session family are serialized by a
# redis lock. A request waits at most LOCK_BLOCKING_TIMEOUT seconds for it and
# then fails: a revoked session must not come back because redis was slow. A
# holder that died releases it after LOCK_TIMEOUT seconds.
LOCK_TIMEOUT = 30
LOCK_BLOCKING_TIMEOUT = 5

_logger = logging.getLogger(__name__)
_HELD_LOCKS = ContextVar("session_redis_held_locks", default=frozenset())


def _guarded(method):
    """Run the method holding the lock of the session's family."""

    @wraps(method)
    def guarded(self, session, *args, **kwargs):
        with self._session_lock(session.sid[:STORED_SESSION_BYTES]):
            return method(self, session, *args, **kwargs)

    return guarded


# Many parts of the session store API operate not on full session keys, but only
# the first n characters of them (see odoo.http.session.STORED_SESSION_BYTES).
# In particular used by Devices, but Odoo in general seems to promise that this
# partial sid will be safe to store in the database, and can be used to later
# find sessions, even if those sessions are actually longer.
PartialSid: TypeAlias = str


class RedisSessionStore(SessionStore):
    """SessionStore that saves session to redis"""

    def __init__(
        self,
        path=None,
        session_cls=Session,
        *,
        redis,
        prefix="",
        expiration=None,
        anon_expiration=None,
    ):
        super().__init__(path=path, session_cls=session_cls)
        self.redis = redis
        if expiration is None:
            self.expiration = SESSION_LIFETIME
        else:
            self.expiration = expiration
        if anon_expiration is None:
            self.anon_expiration = DEFAULT_SESSION_TIMEOUT_ANONYMOUS
        else:
            self.anon_expiration = anon_expiration
        self.prefix = "session:"
        if prefix:
            self.prefix = f"{self.prefix}:{prefix}:"

    def build_key(self, sid):
        return f"{self.prefix}{sid}"

    def _lock_key(self, identifier):
        return f"{self.prefix}lock:{identifier}"

    def _revoked_key(self, identifier):
        return f"{self.prefix}revoked:{identifier}"

    @contextmanager
    def _session_lock(self, identifier):
        key = self._lock_key(identifier)
        held = _HELD_LOCKS.get()
        if key in held:
            # a rotation saves and deletes the sessions of its own family
            yield
            return
        with self.redis.lock(
            key, timeout=LOCK_TIMEOUT, blocking_timeout=LOCK_BLOCKING_TIMEOUT
        ):
            token = _HELD_LOCKS.set(held | {key})
            try:
                yield
            finally:
                _HELD_LOCKS.reset(token)

    def _is_revoked(self, sid):
        return bool(self.redis.exists(self._revoked_key(sid[:STORED_SESSION_BYTES])))

    def _revocation_lifetime(self):
        """Keep the markers at least as long as any session they refuse."""
        return max(SESSION_LIFETIME, self.expiration, self.anon_expiration)

    def get_session_expiration(self, session):
        """Return the number of seconds the session must be kept in redis."""
        if "deletion_time" in session:
            # The session was replaced by a soft rotation (see
            # odoo.http.session.SessionStore.rotate): deletion_time is the
            # timestamp after which it is no longer valid, so keep it only for
            # the time left. Redis needs a TTL of at least 1 second.
            return max(math.ceil(session["deletion_time"] - time.time()), 1)
        # Allow to set a custom expiration for a session, in seconds, such as
        # a very short one for monitoring requests. Any other value falls back
        # to the expiration of the store.
        expiration = session.get("expiration")
        if expiration and isinstance(expiration, int):
            return expiration
        return self.expiration if session.uid else self.anon_expiration

    @_guarded
    def save(self, session):
        key = self.build_key(session.sid)
        if self._is_revoked(session.sid):
            _logger.debug(f"session with key '{key}' was revoked, it is not saved")
            return 0
        expiration = self.get_session_expiration(session)
        if _logger.isEnabledFor(logging.DEBUG):
            if session.uid:
                user_msg = f"user '{session.login}' (id: {session.uid})"
            else:
                user_msg = "anonymous user"
            _logger.debug(
                f"saving session with key '{key}' and "
                f"expiration of {expiration} seconds for {user_msg}"
            )

        data = json.dumps(dict(session), cls=json_encoding.SessionEncoder).encode(
            "utf-8"
        )
        return self.redis.eval(_SAVE_UNLESS_REVOKED, 1, key, _REVOKED, data, expiration)

    @_guarded
    def delete(self, session):
        """Revoke the session and the other sessions of its family.

        Odoo deletes a session to log it out, or when it rotates it hard, as
        on login. Every session sharing its identifier is refused from now on,
        including the ones a request in flight would save later. The session
        and its successors are overwritten at once; older soft rotations hold
        no more than SESSION_DELETION_TIMER seconds and expire by themselves.
        """
        identifier = session.sid[:STORED_SESSION_BYTES]
        key = self.build_key(session.sid)
        _logger.debug(f"deleting session with key {key}")
        keys = [key]
        seen = {session.sid}
        saved = self.redis.get(key)
        while saved and saved != _REVOKED:
            try:
                next_sid = json.loads(saved).get("next_sid")
            except (AttributeError, ValueError):
                # not a session this store saved: there is nothing to follow,
                # and the logout must not fail
                break
            # a soft rotation keeps the identifier of the session it replaces
            if (
                not isinstance(next_sid, str)
                or next_sid[:STORED_SESSION_BYTES] != identifier
                or next_sid in seen
            ):
                break
            seen.add(next_sid)
            keys.append(self.build_key(next_sid))
            saved = self.redis.get(keys[-1])
        self._revoke({identifier}, keys)

    def _revoke(self, identifiers, keys):
        """Refuse these session families, and overwrite these session keys."""
        lifetime = self._revocation_lifetime()
        for identifier in identifiers:
            with self._session_lock(identifier):
                self.redis.set(self._revoked_key(identifier), _REVOKED, ex=lifetime)
        # The markers above already refuse these sessions; this drops their
        # data. Only the keys that exist, which a concurrent save can no
        # longer overwrite.
        for key in keys:
            self.redis.set(key, _REVOKED, ex=lifetime, xx=True)

    @_guarded
    def rotate(self, session, env, *, soft=False):
        if self._is_revoked(session.sid):
            # Logged out by another request since this one loaded it: start
            # again from an anonymous session under a new id.
            db = session.db
            session.clear()
            session.update(get_default_session(), db=db)
            soft = False
        return super().rotate(session, env, soft=soft)

    def get(self, sid, *, keep_sid=False):
        if not self.is_valid_session_id(sid):
            _logger.debug(
                f"session with invalid sid '{sid}' has been asked, returning a new one"
            )
            return self.new()

        key = self.build_key(sid)
        revoked = self._is_revoked(sid)
        saved = None if revoked else self.redis.get(key)
        if revoked or saved == _REVOKED:
            _logger.debug(
                f"session with revoked key '{key}' has been asked, returning a new one"
            )
            return self.new()
        if not saved:
            if keep_sid:
                _logger.debug(
                    f"session with non-existent key '{key}' has been asked, "
                    "returning an empty one"
                )
                return self.session_cls({}, sid, new=False)
            _logger.debug(
                f"session with non-existent key '{key}' has been asked, "
                "returning a new one"
            )
            return self.new()
        try:
            data = json.loads(saved.decode("utf-8"), cls=json_encoding.SessionDecoder)
        except ValueError:
            _logger.debug(
                f"session for key '{key}' has been asked but its json "
                "content could not be read, it has been reset"
            )
            data = {}
        return self.session_cls(data, sid, new=False)

    def list(self):
        _logger.debug("a listing redis keys has been called")
        keys = self.redis.keys(f"{self.prefix}*")
        revoked_prefix = self._revoked_key("").encode()
        revoked = {
            key[len(revoked_prefix) :].decode()
            for key in keys
            if key.startswith(revoked_prefix)
        }
        return [
            key[len(self.prefix) :]
            for key in keys
            if (sid := self._session_id(key))
            and sid[:STORED_SESSION_BYTES] not in revoked
            and self.redis.get(key) not in (None, _REVOKED)
        ]

    def vacuum(self, *args, **kwargs):
        """Do not garbage collect the sessions

        Redis keys are automatically cleaned at the end of their
        expiration.
        """
        return

    def delete_old_sessions(self, session):
        """
        # Deletion of rotated sessions is handled by updating the sessions'
        # expiry based on deletion_time in save(), so this method is redundant
        # when using a redis store.

        # While this method is not part of the generic SessionStore API, it is
        # defined on the file session store, and is used by the Session itself
        # as part of the session rotation (see odoo.http.session.check).

        # It must stay a no-op. The file store deletes every session of the
        # family with delete_from_identifiers and saves the current one again;
        # here delete_from_identifiers revokes the family, the current session
        # included, and a revoked session is never saved again.
        """
        return

    def get_missing_session_identifiers(
        self, identifiers: builtins.list[PartialSid]
    ) -> set[PartialSid]:
        """
        Given a list of partial session ids, return a set of those session ids
        which no longer exist in the keystore.

        While this method is not part of the generic SessionStore API, it is
        defined on the file session store, and is used by Odoo's devices to
        figure out what needs to be revoked
        (see odoo.addons.base.models.res_device.ResDeviceLog.__update_revoked).
        """
        identifiers = set(identifiers)
        keys_by_identifier, revoked = self._scan_identifiers(identifiers)
        present = {
            identifier
            for identifier, keys in keys_by_identifier.items()
            if identifier not in revoked
            and any(self.redis.get(key) not in (None, _REVOKED) for key in keys)
        }
        return identifiers - present

    def delete_from_identifiers(self, identifiers: builtins.list[PartialSid]):
        """
        Given a list of partial session ids, remove any that are in the session store.

        While this method is not part of the generic SessionStore API, it is
        defined on the file session store, and is used by devices when revoking
        device sessions (see odoo.addons.base.models.res_device.ResDevice._revoke).
        """
        # Avoid removing a session if it does not match an identifier. See this same
        # comment in odoo.http.session.SessionStore.delete_from_identifiers.
        valid_identifiers = {
            identifier
            for identifier in identifiers
            if _session_identifier_re.fullmatch(identifier)
        }
        if not valid_identifiers:
            return
        keys_by_identifier, __ = self._scan_identifiers(valid_identifiers)
        self._revoke(
            valid_identifiers,
            [key for keys in keys_by_identifier.values() for key in keys],
        )

    def refresh(self, sessions):
        """Return the current version of each session, keyed by the given sid.

        Odoo's store decides whether to reload a session by opening its file
        (``odoo.http.session.SessionStore.refresh``). A Redis session has no
        file, so the inherited method drops every authenticated session and
        bus's ``check_sessions`` closes each websocket with SESSION_EXPIRED.
        Odoo moved this logic into the store so that other backends can
        provide their own; read each distinct session from Redis instead, so
        logout, revocation and rotation are observed on the next check.
        """
        now = time.time()
        refreshed_by_sid = {}
        seen = set()
        for session in sessions:
            sid = session.sid
            if sid in seen:
                continue
            seen.add(sid)
            current = self.get(sid)
            followed = {sid}
            while (next_sid := current.get("next_sid")) and next_sid not in followed:
                followed.add(next_sid)
                current = self.get(next_sid)
            if current.is_new:
                continue
            self.delete_old_sessions(current)
            if current.get("deletion_time", float("inf")) > now:
                refreshed_by_sid[sid] = current
        return refreshed_by_sid

    def _scan_identifiers(self, identifiers):
        """Walk the keys once, whatever the number of identifiers.

        KEYS (or a SCAN) per identifier walks the whole keyspace each time,
        which blocks a redis shared by many databases. Identifiers are only
        compared, never used to build a search pattern.

        :returns: the session keys of each of the identifiers, and the
            identifiers whose family was revoked
        """
        keys_by_identifier = defaultdict(list)
        revoked = set()
        revoked_prefix = self._revoked_key("").encode()
        for key in self.redis.scan_iter(match=f"{self.prefix}*", count=SCAN_COUNT):
            if key.startswith(revoked_prefix):
                identifier = key[len(revoked_prefix) :].decode()
                if identifier in identifiers:
                    revoked.add(identifier)
            elif sid := self._session_id(key):
                identifier = sid[:STORED_SESSION_BYTES]
                if identifier in identifiers:
                    keys_by_identifier[identifier].append(key)
        return keys_by_identifier, revoked

    def _session_id(self, key):
        """Return the session id of a session key of this store, else None.

        Leaves out the lock and revocation keys, and the keys of the stores
        whose prefix starts with this one.
        """
        sid = key.decode()[len(self.prefix) :]
        return sid if self.is_valid_session_id(sid) else None
