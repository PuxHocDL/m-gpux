from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from typer.testing import CliRunner

from m_gpux.core import billing
from m_gpux.plugins.billing.plugin import app


NOW = datetime(2026, 11, 4, 11, tzinfo=timezone.utc)
START = datetime(2026, 11, 1, tzinfo=timezone.utc)
ACCOUNT = {"work": {"token_id": "test-id", "token_secret": "test-secret"}}


class BillingTests(unittest.TestCase):
    def test_month_usage_rejects_a_summary_for_the_previous_cycle(self):
        api = Mock()
        api.summary.return_value = SimpleNamespace(
            start=START - timedelta(days=31),
            metered_cost=28,
            billed_cost=0,
            adjustments={},
            metered_cost_breakdown={},
        )
        api.report.return_value = [{"interval_start": START, "cost": 4}]
        with (
            patch.object(billing, "datetime", wraps=datetime) as clock,
            patch.object(billing, "_client"),
            patch.object(billing, "_workspace", return_value=SimpleNamespace(billing=api)),
        ):
            clock.now.return_value = NOW
            self.assertEqual(billing.month_usage("id", "secret"), 4)
        api.summary.assert_called_once_with(cycle=START)
        api.report.assert_called_once_with(start=START, end=NOW, resolution="h")

    def test_month_usage_accepts_current_cycle_without_needing_report_access(self):
        api = Mock()
        api.summary.return_value = SimpleNamespace(
            start=START,
            metered_cost=4,
            billed_cost=0,
            adjustments={},
            metered_cost_breakdown={},
        )
        with (
            patch.object(billing, "datetime", wraps=datetime) as clock,
            patch.object(billing, "_client"),
            patch.object(billing, "_workspace", return_value=SimpleNamespace(billing=api)),
        ):
            clock.now.return_value = NOW
            self.assertEqual(billing.month_usage("id", "secret"), 4)
        api.summary.assert_called_once_with(cycle=START)
        api.report.assert_not_called()

    def test_report_keeps_only_rows_inside_its_time_window(self):
        api = Mock()
        api.report.return_value = [
            {"interval_start": START - timedelta(hours=1), "cost": 28},
            SimpleNamespace(interval_start=START, cost=4),
            {"interval_start": NOW, "cost": 16},
            {"interval_start": None, "cost": 12},
        ]
        with (
            patch.object(billing, "_client"),
            patch.object(billing, "_workspace", return_value=SimpleNamespace(billing=api)),
        ):
            rows = billing.billing_report("id", "secret", START, NOW, resolution="h")
        self.assertEqual([r["cost"] for r in rows], [4])

    def test_usage_defaults_to_current_month_and_can_show_compute_only(self):
        rows = [
            {
                "environment_name": "main",
                "description": "Training",
                "cost": 8,
                "cost_by_resource": {"CPU": 1, "Memory": 1, "H100": 3, "Network Egress": 3},
            },
            {
                "environment_name": "main",
                "description": "Artifacts",
                "cost": 6,
                "cost_by_resource": {"Volume Storage": 6},
            },
        ]
        with (
            patch("m_gpux.plugins.billing.plugin.datetime", wraps=datetime) as clock,
            patch("m_gpux.core.profiles.load_config", return_value=ACCOUNT),
            patch.object(billing, "billing_report", return_value=rows) as report,
        ):
            clock.now.return_value = NOW
            result = CliRunner().invoke(app, ["usage", "--all", "--compute-only"])
        self.assertEqual(result.exit_code, 0, result.output)
        report.assert_called_once_with("test-id", "test-secret", start=START, end=NOW, resolution="h")
        self.assertIn("$5.0000", result.output)
        self.assertNotIn("Artifacts", result.output)

    def test_usage_preserves_explicit_lookback(self):
        with (
            patch("m_gpux.plugins.billing.plugin.datetime", wraps=datetime) as clock,
            patch("m_gpux.core.profiles.load_config", return_value=ACCOUNT),
            patch.object(billing, "billing_report", return_value=[]) as report,
        ):
            clock.now.return_value = NOW
            result = CliRunner().invoke(app, ["usage", "--days", "7", "--all"])
        self.assertEqual(result.exit_code, 0, result.output)
        report.assert_called_once_with("test-id", "test-secret", start=NOW - timedelta(days=7), end=NOW, resolution="d")
