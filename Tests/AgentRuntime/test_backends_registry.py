"""Unit tests for the HuggingFace-style pluggable backends/ registry and zero-regression dispatch."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "Apps/MacApp/Runtime"))
sys.path.insert(0, str(ROOT / "Apps/MacApp/Context"))

import backends
from backends import (
    AuthProvider,
    AuthStatus,
    AutoBackend,
    BackendCapabilities,
    IllustrationGenerator,
    OneshotRequest,
    OneshotResponse,
    OneshotRunner,
    RuntimeBackend,
    list_backends,
    register_backend,
    resolve_backend_name,
    unregister_backend,
)
import model_setup
import momo_agent


class BackendsRegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name) / "agent"
        momo_agent.initialize(self.data, 8791)

    def _set_model(self, provider: str, model: str = "test-model", **extra) -> None:
        cfg_file = self.data / "profile/config.yaml"
        cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
        cfg["model"] = {"provider": provider, "default": model, **extra}
        cfg_file.write_text(json.dumps(cfg), encoding="utf-8")

    def test_builtin_backends_register_and_satisfy_protocols(self) -> None:
        names = list_backends()
        self.assertIn("superagent", names)
        self.assertIn("agy", names)

        for name in ("superagent", "agy"):
            backend = AutoBackend.from_provider(name)
            self.assertIsInstance(backend, RuntimeBackend)
            self.assertIsInstance(backend.capabilities, BackendCapabilities)
            self.assertTrue(backend.capabilities.supports_life_illustrations)
            runner = backend.oneshot_runner(self.data)
            self.assertIsInstance(runner, OneshotRunner)
            illust = backend.illustration_generator(self.data)
            self.assertIsInstance(illust, IllustrationGenerator)

        for provider_key in ("codex", "claude", "agy"):
            auth = AutoBackend.auth_provider(provider_key)
            self.assertIsInstance(auth, AuthProvider)
            self.assertEqual(auth.provider_id, provider_key)

    def test_config_dispatch_routes_all_providers_without_hardcoded_branches(self) -> None:
        cases = [
            ("openai-codex", "superagent"),
            ("codex", "superagent"),
            ("anthropic", "superagent"),
            ("claude", "superagent"),
            ("custom", "superagent"),
            ("deepseek", "superagent"),
            ("agy", "agy"),
            ("", "superagent"),
        ]
        for provider, expected_backend in cases:
            with self.subTest(provider=provider):
                self._set_model(provider)
                resolved = AutoBackend.from_config(self.data)
                self.assertEqual(resolved.name, expected_backend)

    def test_removing_agy_backend_leaves_other_providers_100_percent_functional(self) -> None:
        from backends.agy.backend import AgyBackend

        unregister_backend("agy")
        try:
            self.assertNotIn("agy", list_backends())
            self.assertEqual(AutoBackend.subscription_providers(), {"codex": "openai-codex", "claude": "anthropic"})
            for provider in ("openai-codex", "anthropic", "custom", "deepseek"):
                self.assertEqual(resolve_backend_name(provider), "superagent")
            self.assertEqual(AutoBackend.auth_provider("codex").config_provider, "openai-codex")
            self.assertEqual(AutoBackend.auth_provider("claude").config_provider, "anthropic")
            with self.assertRaises(KeyError):
                AutoBackend.auth_provider("agy")
        finally:
            register_backend("agy", aliases=("agy",), auth_providers={"agy": "agy"})(AgyBackend)

        self.assertIn("agy", list_backends())
        self.assertEqual(AutoBackend.subscription_providers()["agy"], "agy")

    def test_custom_plugin_backend_can_be_registered_and_resolved(self) -> None:
        class _DummyRunner:
            def complete(self, request: OneshotRequest) -> OneshotResponse:
                return OneshotResponse(text=f"echo:{request.prompt}", model="dummy-1")

        class _DummyAuth:
            provider_id = "dummy"
            config_provider = "dummy-cfg"

            def catalog(self, credentials=None):
                return ["dummy-1"]

            def status(self):
                return AuthStatus(provider="dummy", connected=True, models=("dummy-1",), login_available=True)

            def is_valid_auth_url(self, value: str) -> bool:
                return False

            def login(self, authorize=lambda **kw: None, flow: str = "device") -> None:
                return None

            def resolve_credentials(self, model: str):
                return {"provider": "dummy"}

            def probe(self, model: str, credentials):
                return None

            def quota(self):
                return None

        @register_backend("dummy-test", aliases=("dummy-cfg",), auth_providers={"dummy": "dummy-cfg"})
        class _DummyBackend:
            name = "dummy-test"
            capabilities = BackendCapabilities(name="dummy-test", subscription_providers=("dummy",))

            def auth_provider(self, provider: str):
                return _DummyAuth()

            def oneshot_runner(self, data_dir: Path):
                return _DummyRunner()

            def illustration_generator(self, data_dir: Path):
                return None

            def run_curator_loop(self, *args, **kwargs):
                return '{"related_reading": []}'

            def prepare(self, data_dir, base_env, *, progress=lambda _: None):
                progress("ready")

            def run_gateway(self, data_dir, connection, *, python_executable, base_env):
                return None

        try:
            self._set_model("dummy-cfg", "dummy-1")
            backend = AutoBackend.from_config(self.data)
            self.assertEqual(backend.name, "dummy-test")
            resp = backend.oneshot_runner(self.data).complete(OneshotRequest(prompt="ping"))
            self.assertEqual(resp.text, "echo:ping")
            self.assertEqual(model_setup.catalog("dummy"), ["dummy-1"])
            self.assertTrue(model_setup.account("dummy")["connected"])
            # Backend returning None for illustration_generator falls back safely to CodexIllustrationGenerator.
            from life_illustration_generator import CodexIllustrationGenerator

            fallback_gen = AutoBackend.illustration_generator(self.data)
            self.assertIsInstance(fallback_gen, CodexIllustrationGenerator)
            avail = fallback_gen.availability()
            self.assertFalse(avail["supported"])
            self.assertEqual(avail["service_status"], "unsupported_provider")
        finally:
            unregister_backend("dummy-test")

    def test_momo_agent_prepare_and_gateway_dispatch_through_auto_backend(self) -> None:
        self._set_model("openai-codex", "gpt-5.4")
        with patch.object(momo_agent, "_prepare_base_python") as base_prep, \
                patch("superagent_runtime.prepare_superagent") as sa_prep:
            momo_agent.prepare(self.data)
        base_prep.assert_called_once()
        sa_prep.assert_called_once()

        self._set_model("agy", "gemini-4-neon-high")
        agy_backend = AutoBackend.from_provider("agy")
        with patch.object(momo_agent, "_prepare_base_python") as base_prep, \
                patch.object(agy_backend, "prepare") as agy_prep, \
                patch("superagent_runtime.prepare_superagent") as sa_prep:
            momo_agent.prepare(self.data)
        base_prep.assert_called_once()
        agy_prep.assert_called_once()
        sa_prep.assert_not_called()

        with patch.object(agy_backend, "run_gateway") as agy_gw:
            momo_agent.run_gateway(self.data)
        agy_gw.assert_called_once()

    def test_interest_reading_oneshot_dispatches_via_auto_backend(self) -> None:
        import interest_reading

        self._set_model("agy", "gemini-4-hydrogen-medium")
        fake_runner = Mock()
        fake_runner.complete.return_value = OneshotResponse(text='{"work":[],"life":[]}', model="gemini-4-hydrogen-medium")
        agy_backend = AutoBackend.from_provider("agy")
        with patch.object(agy_backend, "oneshot_runner", return_value=fake_runner):
            out = interest_reading._call_configured_llm_oneshot(self.data, "extract todos")
        self.assertEqual(out, '{"work":[],"life":[]}')
        fake_runner.complete.assert_called_once()

    def test_registry_discovery_flag_remains_false_on_failed_import_and_recovers(self) -> None:
        from backends import registry as reg

        orig_discovered = reg._DISCOVERED
        try:
            reg._DISCOVERED = False
            with patch.object(reg.importlib, "import_module", side_effect=RuntimeError("boom")):
                with self.assertRaises(RuntimeError):
                    reg._ensure_builtin_backends_loaded()
                self.assertFalse(reg._DISCOVERED)
            reg._ensure_builtin_backends_loaded()
            self.assertTrue(reg._DISCOVERED)
            self.assertNotIn("antigravity", reg._ALIAS_TO_BACKEND)
            self.assertNotIn("google-antigravity", reg._ALIAS_TO_BACKEND)
        finally:
            reg._DISCOVERED = orig_discovered


if __name__ == "__main__":
    unittest.main()
