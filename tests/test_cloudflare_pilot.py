"""Offline boundaries for the read-only Cloudflare collector feasibility pilot."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, call, patch

import requests

from cloudflare import assess_import, run_collector_pilot

TOKEN = "isolated-test-token-with-at-least-24-characters"


class CollectorPilotTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.data = self.root / "data"
        self.data.mkdir()
        self.source = self.data / "preserve.json"
        self.source.write_text('{"preserve":true}\n', encoding="utf-8")
        self.pilot = self.root / "cloudflare" / ".local" / "pilot"
        self.pilot.mkdir(parents=True)
        self.token_file = self.pilot / ".dev.vars"
        self.token_file.write_text(f"PILOT_TOKEN={TOKEN}\n", encoding="utf-8")
        for target, name, value in (
            (run_collector_pilot, "ROOT", self.root),
            (run_collector_pilot, "PILOT", self.pilot),
            (assess_import, "ROOT", self.root),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def response(chunks, status=200):
        response = MagicMock()
        response.__enter__.return_value = response
        response.status_code = status
        response.iter_content.return_value = iter(chunks)
        return response

    @staticmethod
    def healthy_preview(path, _token):
        if path == "/health":
            return {"ok": True, "database_bindings": False, "token_configured": True, "colo": "MAD"}
        return {"key": path.removeprefix("/probe/"), "transport_valid": True,
                "body_text": '{"sample":true}', "upstream_requests": 1, "colo": "MAD"}

    def test_preview_requests_are_local_bounded_and_do_not_follow_redirects(self):
        response = self.response([b'{"transport_valid":true}'])
        with patch.object(run_collector_pilot.requests, "get", return_value=response) as request:
            result = run_collector_pilot.preview_json("/probe/wta-calendar", TOKEN)
        self.assertTrue(result["transport_valid"])
        request.assert_called_once_with(
            "http://127.0.0.1:8791/probe/wta-calendar", headers={"x-pilot-token": TOKEN},
            timeout=35, stream=True, allow_redirects=False,
        )
        response.__exit__.assert_called_once()
        for status in (302, 403, 500):
            response = self.response([b'{"transport_valid":true}'], status=status)
            with patch.object(run_collector_pilot.requests, "get", return_value=response):
                result = run_collector_pilot.preview_json("/probe/wta-calendar", TOKEN)
            self.assertFalse(result["transport_valid"])
            self.assertEqual(result["preview_status"], status)

    def test_overflow_and_nonobject_diagnostics_are_rejected_and_closed(self):
        for chunks, message in (
            ([b"x" * 12_000_001] * 2, "diagnostic limit"),
            ([b"[]"], "unexpected diagnostic shape"),
        ):
            response = self.response(chunks)
            with (
                patch.object(run_collector_pilot.requests, "get", return_value=response),
                self.assertRaisesRegex(ValueError, message),
            ):
                run_collector_pilot.preview_json("/probe/itf-calendar", TOKEN)
            response.__exit__.assert_called_once()

    def test_missing_or_invalid_temporary_token_prevents_any_request(self):
        self.token_file.unlink()
        with (
            patch.object(run_collector_pilot, "preview_json") as preview,
            self.assertRaises(FileNotFoundError),
        ):
            run_collector_pilot.run("itf")
        preview.assert_not_called()
        for content in ("", "PILOT_TOKEN=short", f"OTHER={TOKEN}", f"PILOT_TOKEN={TOKEN}\nOTHER=x"):
            self.token_file.write_text(content, encoding="utf-8")
            with (
                patch.object(run_collector_pilot, "preview_json") as preview,
                self.assertRaisesRegex(ValueError, "temporary PILOT_TOKEN"),
            ):
                run_collector_pilot.run("itf")
            preview.assert_not_called()

    def test_unready_or_database_bound_preview_never_starts_provider_probes(self):
        for health in (
            {"ok": False},
            {"ok": True, "database_bindings": True, "token_configured": True},
            {"ok": True, "database_bindings": False, "token_configured": False},
        ):
            with (
                patch.object(run_collector_pilot, "preview_json", return_value=health) as preview,
                self.assertRaisesRegex(ValueError, "not ready"),
            ):
                run_collector_pilot.run("wta")
            preview.assert_called_once_with("/health", TOKEN)

    def test_each_fixed_probe_runs_once_and_diagnostics_never_modify_source_data(self):
        before = assess_import.fingerprints(self.data)
        for group in ("wta", "itf"):
            with (
                patch.object(run_collector_pilot, "preview_json", side_effect=self.healthy_preview) as preview,
                patch.object(run_collector_pilot.time, "sleep"),
                patch("builtins.print"),
            ):
                report = run_collector_pilot.run(group)
            self.assertEqual(preview.call_args_list, [call("/health", TOKEN)] + [
                call(f"/probe/{group}-{suffix}", TOKEN) for suffix in run_collector_pilot.GROUPS[group]
            ])
            self.assertTrue(report["sources_unchanged"])
            self.assertEqual(assess_import.fingerprints(self.data), before)
            saved = json.loads((self.pilot / f"remote-{group}.json").read_text(encoding="utf-8"))
            self.assertTrue(saved["sources_unchanged"])
            self.assertTrue(all("body_text" not in probe for probe in saved["probes"]))
            for suffix in run_collector_pilot.GROUPS[group]:
                artifact = self.pilot / "remote" / f"{group}-{suffix}.json"
                self.assertEqual(json.loads(artifact.read_text(encoding="utf-8"))["body_text"], '{"sample":true}')

    def test_network_failure_is_not_retried_or_allowed_to_overwrite_source_data(self):
        before = assess_import.fingerprints(self.data)
        failed_path = "/probe/wta-calendar"

        def preview(path, token):
            if path == failed_path:
                raise requests.Timeout("Do not expose this detail in saved diagnostics")
            return self.healthy_preview(path, token)

        with (
            patch.object(run_collector_pilot, "preview_json", side_effect=preview) as request,
            patch("builtins.print"),
        ):
            report = run_collector_pilot.run("wta")
        self.assertEqual(request.call_args_list.count(call(failed_path, TOKEN)), 1)
        self.assertEqual(report["probes"][0]["error"], "Timeout")
        self.assertFalse(report["probes"][0]["transport_valid"])
        self.assertEqual(assess_import.fingerprints(self.data), before)

    def test_source_change_stops_further_probes_and_marks_the_saved_report_unaccepted(self):
        def changing_preview(path, token):
            if path.startswith("/probe/"):
                self.source.write_text('{"external_change":true}\n', encoding="utf-8")
            return self.healthy_preview(path, token)

        with (
            patch.object(run_collector_pilot, "preview_json", side_effect=changing_preview) as preview,
            patch("builtins.print"),
            self.assertRaisesRegex(ValueError, "Source data changed"),
        ):
            run_collector_pilot.run("wta")
        self.assertEqual(preview.call_count, 2)
        report = json.loads((self.pilot / "remote-wta.json").read_text(encoding="utf-8"))
        self.assertFalse(report["sources_unchanged"])
        self.assertEqual(len(report["probes"]), 1)


if __name__ == "__main__":
    unittest.main()
