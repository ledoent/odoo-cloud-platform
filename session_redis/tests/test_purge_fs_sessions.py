# Copyright 2026 Ledo Enterprises
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl.html)

import os
import tempfile
from unittest.mock import patch

from odoo.tests import BaseCase

from odoo.addons.session_redis.http import purge_fs_sessions

LOGGER = "odoo.addons.session_redis.http"


class TestPurgeFsSessions(BaseCase):
    """The filesystem sessions left behind are removed once redis takes over."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "sessions")
        self.outside = os.path.join(tmp.name, "outside")
        os.makedirs(os.path.join(self.path, "ab"))
        os.makedirs(self.outside)

    def _touch(self, *parts):
        with open(os.path.join(*parts), "w"):
            pass

    def test_purge_removes_the_session_subdirectories(self):
        """Odoo keeps its sessions in two-character subdirectories.

        Expected:
            - The subdirectories, files and links are removed, quietly.
            - What a link points to is kept.
        """
        self._touch(self.path, "ab", "ab" + "x" * 82)
        self._touch(self.path, "tmp.__tx_sess__")
        self._touch(self.outside, "kept")
        os.symlink(self.outside, os.path.join(self.path, "link"))
        with self.assertNoLogs(LOGGER, "WARNING"):
            purge_fs_sessions(self.path)
        self.assertEqual(os.listdir(self.path), [])
        self.assertEqual(os.listdir(self.outside), ["kept"])

    def test_purge_warns_once_about_what_it_cannot_remove(self):
        self._touch(self.path, "one")
        self._touch(self.path, "two")
        with (
            patch("os.unlink", side_effect=PermissionError),
            self.assertLogs(LOGGER, "WARNING") as logs,
        ):
            purge_fs_sessions(self.path)
        self.assertEqual(len(logs.records), 1)
        self.assertIn("2 of 3 entries", logs.output[0])

    def test_purge_of_a_missing_directory_warns(self):
        with self.assertLogs(LOGGER, "WARNING"):
            purge_fs_sessions(os.path.join(self.outside, "missing"))
