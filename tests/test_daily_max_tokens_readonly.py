"""Regression tests ensuring memory_summary.daily_max_tokens is not falsely marked read-only."""
from __future__ import annotations

import unittest

from .package_bootstrap import bootstrap_package

bootstrap_package()

from astrbot_plugin_memory_companion.page_api import PluginPageApi


class DailyMaxTokensReadonlyTests(unittest.TestCase):
    def test_token_quota_keys_are_editable_in_panel(self) -> None:
        for module, key in (
            ("memory_summary", "daily_max_tokens"),
            ("memory_summary", "max_tokens"),
            ("retrieval", "prompt_max_tokens"),
            ("memory_summary", "budget_tokens"),
        ):
            with self.subTest(key=f"{module}.{key}"):
                self.assertFalse(PluginPageApi._is_protected_config_key(module, key))

    def test_real_secret_and_credential_tokens_stay_protected(self) -> None:
        for module, key in (
            ("external_api", "tokens"),
            ("external_api", "access_max_tokens"),
            ("external_api", "max_tokens_secret"),
            ("external_api", "access_token"),
            ("external_api", "access_tokens"),
            ("external_api", "auth_tokens"),
            ("external_api", "secret_tokens"),
            ("retrieval", "api_token"),
            ("retrieval", "api_tokens"),
            ("retrieval", "refresh_token"),
            ("retrieval", "api_key"),
            ("retrieval", "client_secret"),
            ("retrieval", "password"),
            ("visibility", "allow_group_public_in_private"),
        ):
            with self.subTest(key=f"{module}.{key}"):
                self.assertTrue(PluginPageApi._is_protected_config_key(module, key))


if __name__ == "__main__":
    unittest.main()
