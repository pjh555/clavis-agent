from __future__ import annotations

import json
import stat
import tempfile
import unittest
from pathlib import Path

from config_store import ConfigStore, deep_merge, migrate_config


class ConfigStoreTests(unittest.TestCase):
    def test_load_creates_private_file_and_isolates_mutable_defaults(self):
        defaults = {"provider": "local", "nested": {"enabled": True, "items": ["a"]}}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "agent.json"
            store = ConfigStore(path, defaults)

            first = store.load()
            first["nested"]["items"].append("changed")
            second = store.load()

            self.assertEqual(second["nested"]["items"], ["a"])
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_patch_preserves_unrelated_nested_values(self):
        defaults = {"voice": {"enabled": True, "engine": "auto"}, "model": "one"}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "agent.json"
            store = ConfigStore(path, defaults)

            updated = store.patch({"voice": {"engine": "local"}})

            self.assertEqual(updated["voice"], {"enabled": True, "engine": "local"})
            self.assertEqual(json.loads(path.read_text())["model"], "one")

    def test_merge_does_not_alias_patch_values(self):
        patch = {"nested": {"items": ["one"]}}
        merged = deep_merge({}, patch)
        patch["nested"]["items"].append("two")
        self.assertEqual(merged["nested"]["items"], ["one"])

    def test_deepseek_model_migration_is_idempotent(self):
        migrated, changed = migrate_config(
            {"provider": "DeepSeek", "model": "deepseek-reasoner"}
        )
        again, changed_again = migrate_config(migrated)

        self.assertTrue(changed)
        self.assertEqual(migrated["model"], "deepseek-flash")
        self.assertFalse(changed_again)
        self.assertEqual(again, migrated)


if __name__ == "__main__":
    unittest.main()
