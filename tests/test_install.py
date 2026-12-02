"""Behavior checks for isolated, non-destructive skill installation."""
import importlib.util
import plistlib
from pathlib import Path
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


class InstallationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.source = self.base / "source"
        skill = self.source / "skill"
        (skill / "scripts").mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: time-planner\ndescription: Schedule tasks\n---\n")
        (skill / "scripts/planner").write_text("#!/bin/sh\nexit 0\n")
        (skill / "scripts/time_planner.py").write_text("pass\n")
        app = self.source / ".build/TimePlannerBridge.app/Contents"
        (app / "MacOS").mkdir(parents=True)
        (app / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier":"local.timeplanner.bridge","CFBundleExecutable":"TimePlannerBridge"}))
        (app / "MacOS/TimePlannerBridge").write_bytes(b"fake executable for copy test")
        self.skill_dest = self.base / "skills/time-planner"
        self.app_dest = self.base / "Applications/TimePlannerBridge.app"

    def install(self):
        spec = importlib.util.spec_from_file_location("install_time_planner", ROOT / "scripts/install.py")
        self.assertIsNotNone(spec)
        self.assertTrue(Path(spec.origin).exists(), "installer is not implemented")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.install(self.source, self.skill_dest, self.app_dest)

    def test_installs_both_artifacts_without_touching_sibling(self):
        sibling = self.skill_dest.parent / "unrelated"
        sibling.mkdir(parents=True)
        (sibling / "keep.txt").write_text("keep me")
        result = self.install()
        self.assertTrue((self.skill_dest / "scripts/time_planner.py").is_file())
        self.assertTrue((self.app_dest / "Contents/MacOS/TimePlannerBridge").is_file())
        self.assertEqual((sibling / "keep.txt").read_text(), "keep me")
        self.assertEqual(result["skill"], str(self.skill_dest))

    def test_upgrade_preserves_prior_version_in_backup(self):
        self.install()
        (self.skill_dest / "user-note.txt").write_text("preserve old version")
        result = self.install()
        backups = [Path(p) for p in result["backups"]]
        self.assertEqual(len(backups), 2)
        self.assertTrue(any((p / "user-note.txt").exists() for p in backups))
        self.assertTrue(all(self.skill_dest.parent not in p.parents for p in backups), "Backups must not be rediscovered as duplicate skills")

    def test_invalid_app_does_not_replace_existing_skill(self):
        self.install()
        original = (self.skill_dest / "SKILL.md").read_text()
        (self.source / ".build/TimePlannerBridge.app/Contents/Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier":"unrelated.app"}))
        with self.assertRaises(ValueError):
            self.install()
        self.assertEqual((self.skill_dest / "SKILL.md").read_text(), original)

    def test_rejects_unrelated_destination_names(self):
        self.skill_dest = self.base / "important-files"
        with self.assertRaises(ValueError):
            self.install()

    def test_rejects_symlink_source(self):
        (self.source / "skill/secrets-link").symlink_to(self.base)
        with self.assertRaises(ValueError):
            self.install()

    def test_does_not_displace_unrecognized_existing_skill(self):
        self.skill_dest.mkdir(parents=True)
        (self.skill_dest / "SKILL.md").write_text("Someone else's existing planner")
        with self.assertRaises(ValueError):
            self.install()
        self.assertEqual((self.skill_dest / "SKILL.md").read_text(), "Someone else's existing planner")
        self.assertFalse(self.app_dest.exists())

    def test_does_not_displace_unrecognized_existing_app(self):
        (self.app_dest / "Contents").mkdir(parents=True)
        info = self.app_dest / "Contents/Info.plist"
        info.write_bytes(plistlib.dumps({"CFBundleIdentifier":"some.other.application"}))
        with self.assertRaises(ValueError):
            self.install()
        self.assertEqual(plistlib.loads(info.read_bytes())["CFBundleIdentifier"], "some.other.application")
        self.assertFalse(self.skill_dest.exists())

    def test_interrupted_upgrade_restores_both_old_versions(self):
        self.install()
        (self.skill_dest / "old-version.txt").write_text("old skill")
        (self.app_dest / "old-version.txt").write_text("old app")
        real_rename = Path.rename
        interrupted = False
        def fail_on_app_promotion(path, target):
            nonlocal interrupted
            if not interrupted and Path(target) == self.app_dest and "-install-" in path.name:
                interrupted = True
                raise KeyboardInterrupt("interrupted upgrade")
            return real_rename(path, target)
        with mock.patch.object(Path, "rename", fail_on_app_promotion):
            with self.assertRaises(KeyboardInterrupt):
                self.install()
        self.assertEqual((self.skill_dest / "old-version.txt").read_text(), "old skill")
        self.assertEqual((self.app_dest / "old-version.txt").read_text(), "old app")

    def test_interrupt_after_successful_rename_still_restores_old_versions(self):
        self.install()
        (self.skill_dest / "old-version.txt").write_text("old skill")
        (self.app_dest / "old-version.txt").write_text("old app")
        real_rename = Path.rename
        for boundary in ("backup", "promotion"):
            with self.subTest(boundary=boundary):
                interrupted = False
                def interrupt_after_rename(path, target):
                    nonlocal interrupted
                    result = real_rename(path, target)
                    should_interrupt = (path == self.app_dest if boundary == "backup" else
                                        Path(target) == self.app_dest and "-install-" in path.name)
                    if not interrupted and should_interrupt:
                        interrupted = True
                        raise KeyboardInterrupt("interrupted immediately after rename")
                    return result
                with mock.patch.object(Path, "rename", interrupt_after_rename):
                    with self.assertRaises(KeyboardInterrupt):
                        self.install()
                self.assertTrue((self.skill_dest / "old-version.txt").exists())
                self.assertTrue((self.app_dest / "old-version.txt").exists())


if __name__ == "__main__":
    unittest.main()
