"""Tests for stable identity, migration, and duplicate-host matching."""

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from _load import load  # noqa: E402

load("api")
load("const")
identity = load("identity")


class TestStableIdentity(unittest.TestCase):
    def test_stored_device_id_wins_over_address_unique_id(self):
        data = {"host": "192.0.2.20", "port": 8080, "device_id": "stable-id"}
        self.assertEqual(
            identity.stable_device_id(data, "192.0.2.10:80", "entry-id"),
            "stable-id",
        )

    def test_migration_preserves_old_unique_id_as_device_id(self):
        migrated = identity.migrated_entry_data(
            {"host": "EYEDRO.Local.", "port": 80, "name": "Grid"},
            "eyedro.local:80",
            "entry-id",
        )
        self.assertEqual(migrated["device_id"], "eyedro.local:80")
        self.assertEqual(migrated["host"], "eyedro.local")
        self.assertEqual(migrated["port"], 80)

    def test_reconfigure_identity_does_not_depend_on_new_address(self):
        before = {"host": "192.0.2.10", "port": 80, "device_id": "stable-id"}
        after = {**before, "host": "192.0.2.99", "port": 8080}
        self.assertEqual(
            identity.stable_device_id(before, "old-unique", "entry-id"),
            identity.stable_device_id(after, "old-unique", "entry-id"),
        )


class TestDuplicateHosts(unittest.TestCase):
    def test_same_host_any_port_is_duplicate(self):
        # Port is deliberately not part of this comparison.
        self.assertTrue(identity.hosts_are_same("EYEDRO.local.", "eyedro.local"))
        self.assertTrue(identity.hosts_are_same("192.0.2.10", "192.0.2.10"))

    def test_hostname_and_ip_are_duplicate_when_resolved_same(self):
        self.assertTrue(
            identity.hosts_are_same(
                "eyedro.local",
                "192.0.2.10",
                candidate_addresses=["192.0.2.10"],
            )
        )
        self.assertTrue(
            identity.hosts_are_same(
                "192.0.2.10",
                "eyedro.local",
                existing_addresses=["192.0.2.10"],
            )
        )

    def test_different_hosts_are_not_guessed_duplicate(self):
        self.assertFalse(identity.hosts_are_same("eyedro.local", "192.0.2.10"))
        self.assertFalse(
            identity.hosts_are_same(
                "eyedro.local",
                "192.0.2.10",
                candidate_addresses=["192.0.2.11"],
            )
        )
        self.assertFalse(identity.hosts_are_same("grid.local", "solar.local"))


if __name__ == "__main__":
    unittest.main()
