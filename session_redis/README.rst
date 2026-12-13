Sessions in Redis
=================

This addon allows to store the web sessions in Redis.

Configuration
-------------

The storage of sessions in Redis is activated using environment variables.

* ``ODOO_SESSION_REDIS`` has to be ``1`` or ``true``
* ``ODOO_SESSION_REDIS_HOST`` is the redis hostname (default is ``localhost``)
* ``ODOO_SESSION_REDIS_PORT`` is the redis port (default is ``6379``)
* ``ODOO_SESSION_REDIS_PASSWORD`` is the password for the AUTH command
  (optional)
* ``ODOO_SESSION_REDIS_SSL`` is the SSL connection (default is ``true``)
  (optional)
* ``ODOO_SESSION_REDIS_SSL_CERT_REQS`` is the SSL certificate requirements (default is
  ``required``), needed to be disabled when using self-signed certificates
  (optional)
* ``ODOO_SESSION_REDIS_CLUSTER`` the redis in cluster mode (default is ``false``)
  (optional)

* ``ODOO_SESSION_REDIS_URL`` is an alternative way to define the Redis server
  address. It's the preferred way when you're using the ``rediss://`` protocol.
* ``ODOO_SESSION_REDIS_PREFIX`` is the prefix for the session keys (optional)
* ``ODOO_SESSION_REDIS_EXPIRATION`` is the time in seconds before expiration of
  the sessions (default is 7 days)
* ``ODOO_SESSION_REDIS_EXPIRATION_ANONYMOUS`` is the time in seconds before expiration of
  the anonymous sessions (default is 3 hours)


The keys are set to ``session:<session id>``.
When a prefix is defined, the keys are ``session::<prefix>:<session id>``

This addon must be added in the server wide addons with (``--load`` option):

``--load=web,session_redis``

Live updates
------------

Odoo's bus checks the session of every open websocket with
``SessionStore.refresh`` (Odoo 20.0). The store reads these sessions from
Redis. A store method it left to Odoo would look for a session file, find
none, and treat every session as gone: the tests fail when Odoo's session
store gains a method this store does not implement.

Logout and revoked devices
--------------------------

A logout, a login (which replaces the session it started from) and the
revocation of a device refuse the whole family of the session: the sessions
sharing its first 42 characters, which soft rotations keep. A request that
loaded the session earlier cannot bring it back by saving it afterwards.

For that the store keeps two more kinds of keys under its prefix:

* ``revoked:<identifier>`` refuses a family. The keys of its sessions are
  overwritten with the same value. Neither holds any user data, and both
  expire after the longest session lifetime (7 days by default).
* ``lock:<identifier>`` is held for a few milliseconds while a session of the
  family is saved, rotated or revoked. A request waits 5 seconds at most for
  it, then fails rather than risk saving a revoked session.

The Redis server must allow ``EVAL``: a save is a script that never
overwrites a revoked session. A ``maxmemory-policy`` that evicts keys can
evict a ``revoked:`` key before it expires, and with it this guarantee for
that family; give Redis enough memory that it evicts nothing.

Limitations
-----------

* The server has to be restarted in order for the sessions to be stored in
  Redis.
* All the users will have to login again as their previous session will be
  dropped.
* The addon monkey-patch ``odoo.http.Root.session_store`` with a custom
  method when the Redis mode is active, so incompatibilities with other addons
  is possible if they do the same.
