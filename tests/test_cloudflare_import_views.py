"""Safety and meaningful-output checks for offline import view verification."""

import json
import os
import sys
import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from cloudflare import verify_import_views as views

STAMP = "2026-11-13T23:30:00Z"


class ImportViewTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.baseline, self.restored = self.root / "sources", self.root / "restored"
        for directory in (self.baseline, self.restored):
            directory.mkdir()
            (directory / "source.json").write_text('{"keep":true}\n', encoding="utf-8")
        self.output = self.root / "cloudflare" / ".local" / "views"
        patcher = patch.object(views, "ROOT", self.root)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def render(_data_dir, site_dir, _now):
        for name in views.REQUIRED_VIEWS:
            path = site_dir / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("equivalent generated view\n", encoding="utf-8")
        return {"success": True, "sources_unchanged": True, "network_attempts": 0, "issue_count": 0}

    def test_output_guards_reject_external_or_source_overlapping_paths_before_rendering(self):
        for output in (self.root / "outside", self.root / "cloudflare" / ".local", self.baseline / "views"):
            with patch.object(views, "_run_render") as render, self.assertRaises(ValueError):
                views.verify_views(self.baseline, self.restored, output, STAMP)
            render.assert_not_called()
        with patch.object(views, "_run_render") as render, self.assertRaises(ValueError):
            views.verify_views(self.baseline, self.baseline, self.output, STAMP)
        render.assert_not_called()
        with self.assertRaisesRegex(ValueError, "timezone-aware"):
            views.verify_views(self.baseline, self.restored, self.output, "2026-11-13T12:00:00")

    def test_fresh_runs_preserve_existing_outputs_and_compare_all_generated_files(self):
        self.output.mkdir(parents=True)
        sentinel = self.output / "reviewed.txt"
        sentinel.write_text("preserve", encoding="utf-8")
        with patch.object(views, "_run_render", side_effect=self.render):
            first = views.verify_views(self.baseline, self.restored, self.output, STAMP)
            second = views.verify_views(self.baseline, self.restored, self.output, STAMP)
        self.assertTrue(first["success"])
        self.assertEqual(first["baseline_files"], len(views.REQUIRED_VIEWS))
        self.assertEqual(first["changed_files"], [])
        self.assertNotEqual(first["output_root"], second["output_root"])
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "preserve")

    def test_a_changed_feature_bundle_fails_even_when_all_views_exist(self):
        def changed(data_dir, site_dir, now):
            result = self.render(data_dir, site_dir, now)
            if site_dir.name == "restored":
                (site_dir / "assets/js/generated-data.js").write_text("lost withdrawal record", encoding="utf-8")
            return result

        with patch.object(views, "_run_render", side_effect=changed):
            report = views.verify_views(self.baseline, self.restored, self.output, STAMP)
        self.assertFalse(report["success"])
        self.assertEqual(report["changed_files"], ["assets/js/generated-data.js"])

    def test_empty_or_partial_render_is_not_treated_as_matching_views(self):
        def partial(_data_dir, site_dir, _now):
            site_dir.mkdir()
            return {"success": True, "sources_unchanged": True, "network_attempts": 0}

        with patch.object(views, "_run_render", side_effect=partial), self.assertRaisesRegex(ValueError, "omitted"):
            views.verify_views(self.baseline, self.restored, self.output, STAMP)
        with patch.object(views, "_run_render", return_value={"success": False, "returncode": 1}):
            report = views.verify_views(self.baseline, self.restored, self.output, STAMP)
        self.assertFalse(report["success"])
        self.assertNotIn("file_hashes", report)

    def test_subprocess_receives_source_and_output_isolation_before_import(self):
        run_root = self.output / "run"
        run_root.mkdir(parents=True)
        site = run_root / "baseline"

        def run(command, **options):
            self.assertEqual(command[:4], [sys.executable, "-B", "-m", "cloudflare.verify_import_views"])
            self.assertEqual(options["env"]["WTARG_DATA_DIR"], str(self.baseline))
            self.assertEqual(options["env"]["WTARG_SITE_ROOT"], str(site))
            self.assertEqual(options["env"]["PYTHONDONTWRITEBYTECODE"], "1")
            self.assertTrue(options["env"]["WTARG_RUN_STATUS_PATH"].startswith(str(run_root)))
            (run_root / "baseline.render.json").write_text(json.dumps({"success": True}), encoding="utf-8")
            return SimpleNamespace(returncode=0)

        with patch.object(views.subprocess, "run", side_effect=run):
            result = views._run_render(self.baseline, site, STAMP)
        self.assertTrue(result["success"])

    def test_child_uses_the_fixed_clock_and_rejects_even_a_swallowed_network_attempt(self):
        import requests

        import time_utils

        site = self.output / "child"
        site.parent.mkdir(parents=True)

        def render(_data_dir, site_dir):
            self.assertEqual(time_utils.madrid_today(), date(2026, 11, 14))
            self.assertEqual(time_utils.new_york_today(), date(2026, 11, 13))
            with self.assertRaisesRegex(RuntimeError, "Network requests are forbidden"):
                requests.get("https://unreachable.invalid")
            site_dir.mkdir()

        with (
            patch.dict(os.environ, {"WTARG_DATA_DIR": str(self.baseline), "WTARG_SITE_ROOT": str(site)}),
            patch.dict(sys.modules, {"site_renderer": SimpleNamespace(render_site_from_data=render)}),
            self.assertRaisesRegex(RuntimeError, "attempted a network request"),
        ):
            views._render_child(self.baseline, site, STAMP)
        self.assertEqual((self.baseline / "source.json").read_text(encoding="utf-8"), '{"keep":true}\n')
        self.assertFalse((site.parent / "child.render.json").exists())


if __name__ == "__main__":
    unittest.main()
