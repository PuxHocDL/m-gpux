import unittest
from unittest import mock

from typer.testing import CliRunner

from m_gpux.plugins.account import plugin

CONFIG = {
    "work": {"token_id": "ak-workid", "token_secret": "as-workSECRETvalue1234", "active": True},
    "home": {"token_id": "ak-homeid", "token_secret": "as-homeSECRETvalue5678"},
}


def run(*args):
    with mock.patch.object(plugin, "load_config", return_value=CONFIG):
        return CliRunner().invoke(plugin.app, ["show", *args])


class AccountShowTests(unittest.TestCase):
    def test_secret_is_masked_by_default(self):
        result = run("work")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("ak-workid", result.output)
        self.assertIn("1234", result.output)
        self.assertNotIn("SECRET", result.output)
        self.assertNotIn("ak-homeid", result.output)

    def test_reveal_prints_a_pasteable_command(self):
        result = run("work", "--reveal")
        command = next(line for line in result.output.splitlines() if "modal token set" in line)
        self.assertEqual(
            plugin._parse_modal_token_command(command),
            ("ak-workid", "as-workSECRETvalue1234", "work"),
        )

    def test_without_a_name_shows_every_profile(self):
        result = run()
        self.assertIn("ak-workid", result.output)
        self.assertIn("ak-homeid", result.output)
        self.assertNotIn("SECRET", result.output)

    def test_unknown_profile_fails(self):
        result = run("nope")
        self.assertEqual(result.exit_code, 1)
        self.assertIn("not found", result.output)


if __name__ == "__main__":
    unittest.main()
