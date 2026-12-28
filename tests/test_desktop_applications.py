"""Exercise XDG search and launcher IDs without consulting the host's menus."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aif.desktop import applications as apps


class ApplicationIndexTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.user = self.home / "user/applications"
        self.system = self.home / "system/applications"
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.home), "XDG_DATA_HOME": str(self.user.parent),
            "XDG_DATA_DIRS": str(self.system.parent), "XDG_CURRENT_DESKTOP": "niri:GNOME",
        }))
        self.enterContext(patch.dict(apps.APP_CACHE, {"time": 0.0, "apps": [], "environment": None}))

    def use_test_dirs(self):
        self.enterContext(patch.object(apps, "_desktop_dirs", return_value=[self.user, self.system]))

    @staticmethod
    def write(root, name, fields):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("[Desktop Entry]\n" + fields + "\n", encoding="utf-8")
        return path

    def test_absolute_unique_xdg_roots_and_empty_defaults(self):
        os.environ["XDG_DATA_DIRS"] = os.pathsep.join(
            ("relative", str(self.system.parent), str(self.user.parent), str(self.system.parent)))
        roots = apps._desktop_dirs()
        self.assertEqual(roots[:2], [self.user, self.system])
        self.assertEqual(roots.count(self.user), 1)
        self.assertEqual(roots.count(self.system), 1)
        self.assertTrue(all(path.is_absolute() for path in roots))
        os.environ.update(XDG_DATA_HOME="", XDG_DATA_DIRS="")
        self.assertEqual(apps._desktop_dirs()[:3], [
            self.home / ".local/share/applications",
            Path("/usr/local/share/applications"), Path("/usr/share/applications")])

    def test_user_override_and_nested_desktop_id(self):
        self.use_test_dirs()
        self.write(self.system, "org-edit.desktop", "Name=Old Editor\nExec=old")
        chosen = self.write(self.user, "org/edit.desktop", "Name=My Editor\nExec=new %U")
        entry, = apps.installed_apps()
        self.assertEqual(entry["id"], "org-edit.desktop")
        self.assertEqual(entry["name"], "My Editor")
        self.assertEqual(entry["path"], str(chosen))
        self.assertEqual(apps.find_installed_app("org-edit.desktop"), entry)

    def test_hidden_and_nodisplay_override_lower_priority_files(self):
        self.use_test_dirs()
        for name in ("one.desktop", "two.desktop"):
            self.write(self.system, name, "Name=Visible\nExec=system")
        self.write(self.user, "one.desktop", "Hidden=true")
        self.write(self.user, "two.desktop", "Name=Private\nExec=mine\nNoDisplay=true")
        self.assertEqual(apps.installed_apps(), [])
        self.assertIsNone(apps.find_installed_app("Visible"))

    def test_desktop_filters_command_presence_and_environment_change(self):
        self.use_test_dirs()
        for name, rules in {
            "a": "OnlyShowIn=KDE;GNOME;",
            "b": "NotShowIn=niri;",
            "c": "TryExec=/nonexistent/clavis-missing-app",
            "d": "Type=Link",
            "e": "OnlyShowIn=niri;\nNotShowIn=GNOME;",
        }.items():
            self.write(self.user, name + ".desktop", f"Name={name}\nExec=start\n{rules}")
        self.assertEqual([a["name"] for a in apps.installed_apps()], ["a", "e"])
        os.environ["XDG_CURRENT_DESKTOP"] = "GNOME"
        self.assertEqual([a["name"] for a in apps.installed_apps()], ["a", "b"])

    def test_entry_fields_search_and_defensive_cache_copy(self):
        self.use_test_dirs()
        self.write(self.system, "app.desktop",
                   "Name=App\nName[zh_CN]=程序\nIcon=app\nExec=start %%F %f\n"
                   "Terminal=true\nStartupWMClass=Clavis\n[Desktop Action Extra]\nExec=ignored")
        entry, = apps.search_installed_apps("START", 1)
        self.assertEqual(entry["name"], "程序")
        self.assertEqual(entry["command"], "start %F")
        self.assertEqual(entry["icon"], "app")
        self.assertTrue(entry["terminal"])
        self.assertEqual(entry["startup_wm_class"], "Clavis")
        entry["name"] = "changed"
        self.assertEqual(apps.find_installed_app("程序")["name"], "程序")
        self.assertEqual(apps.find_installed_app("APP.DESK")["id"], "app.desktop")

    def test_empty_catalog_obeys_cache_timeout(self):
        self.use_test_dirs()
        with patch.object(apps.time, "monotonic", side_effect=[1, 2, 1 + apps.APP_CACHE_TTL]):
            self.assertEqual(apps.installed_apps(), [])
            self.write(self.user, "new.desktop", "Name=New\nExec=new")
            self.assertEqual(apps.installed_apps(), [])
            self.assertEqual(apps.installed_apps()[0]["name"], "New")
