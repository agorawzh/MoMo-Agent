"""Contracts for MoMo-owned initialization and environment isolation."""
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("momo_agent", ROOT / "Apps/MacApp/Runtime/momo_agent.py")
runtime = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtime)

sa_spec = importlib.util.spec_from_file_location("superagent_runtime", ROOT / "Apps/MacApp/Runtime/superagent_runtime.py")
sa_runtime = importlib.util.module_from_spec(sa_spec)
sa_spec.loader.exec_module(sa_runtime)


class BundledRuntimeTests(unittest.TestCase):
    def test_offline_bundle_uses_its_interpreter_and_preserves_existing_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "Moved App/AgentRuntime"
            executable = root / "python/bin/python3.14"
            executable.parent.mkdir(parents=True)
            executable.write_text("synthetic")
            executable.chmod(0o755)
            fingerprint = runtime.fingerprint()
            manifest = {"schema_version": 1, "architecture": runtime.platform.machine(), "dependencies": fingerprint}
            (root / "runtime-manifest.json").write_text(json.dumps(manifest))
            data = Path(tmp) / "data"
            runtime.initialize(data, 19000)
            (data / "runtime/engine.json").write_text('{"engine":"superagent","proactive_mode":"auto"}\n')
            before = {str(p.relative_to(data)): p.read_bytes() for p in data.rglob("*") if p.is_file()}
            with patch.object(runtime, "REPOSITORY", root), patch.object(runtime, "fingerprint", return_value=fingerprint), \
                    patch.object(runtime, "prepare_python_packages") as install, patch.object(runtime.subprocess, "run") as child:
                runtime._prepare_base_python(data)
                self.assertEqual(runtime.prepared_python(data), executable)
                install.assert_not_called()
                child.assert_not_called()
            self.assertEqual(before, {str(p.relative_to(data)): p.read_bytes() for p in data.rglob("*") if p.is_file()})
            for field, invalid in [("architecture", "wrong"), ("dependencies", {}), ("schema_version", 99)]:
                bad = dict(manifest, **{field: invalid})
                (root / "runtime-manifest.json").write_text(json.dumps(bad))
                with patch.object(runtime, "REPOSITORY", root), self.assertRaises(ValueError):
                    runtime.prepared_python(data)
            (root / "runtime-manifest.json").write_text(json.dumps(manifest))
            executable.unlink()
            with patch.object(runtime, "REPOSITORY", root), self.assertRaises(ValueError):
                runtime.prepared_python(data)

    def test_offline_bundle_superagent_prepares_without_system_node_or_pnpm(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "Moved App/AgentRuntime"
            root.mkdir(parents=True)
            (root / "runtime-manifest.json").write_text('{"schema_version":1}\n')
            node_bin = root / "node/bin/node"
            node_bin.parent.mkdir(parents=True)
            node_bin.write_text("#!/bin/sh\n")
            node_bin.chmod(0o755)
            dsh_bin = root / "superagent/node_modules/.bin/dsh"
            dsh_bin.parent.mkdir(parents=True)
            dsh_bin.write_text("#!/bin/sh\n")
            dsh_bin.chmod(0o755)
            bundle_src = ROOT / "Vendor/SuperAgent/lib/index.js"
            installed_bundle = root / "superagent/node_modules/dsh-superagent/lib/index.js"
            installed_bundle.parent.mkdir(parents=True)
            installed_bundle.write_bytes(bundle_src.read_bytes())
            preset_src = ROOT / "Vendor/SuperAgent/cordis.patch.yml"
            installed_preset = root / "superagent/node_modules/dsh-superagent/cordis.patch.yml"
            installed_preset.write_bytes(preset_src.read_bytes())
            fp = sa_runtime.superagent_fingerprint()
            marker = {k: v for k, v in fp.items() if k != "source"}
            (root / "superagent/prepared.json").write_text(json.dumps(marker))
            data = Path(tmp) / "data"
            runtime.initialize(data, 19001)
            phases = []
            with patch.object(sa_runtime, "REPOSITORY", root), \
                    patch.object(sa_runtime.shutil, "which", return_value=None), \
                    patch.object(sa_runtime.subprocess, "run") as run_mock:
                sa_runtime.prepare_superagent(data, {"PATH": "/usr/bin:/bin"}, progress=phases.append)
                self.assertEqual(sa_runtime.prepared_dsh_binary(data), dsh_bin)
                env = sa_runtime.node_environment({"PATH": "/usr/bin:/bin"})
                self.assertTrue(env["PATH"].startswith(str(node_bin.parent) + ":"))
                run_mock.assert_not_called()
                installed_preset.write_text("# stale preset\n", encoding="utf-8")
                self.assertIsNone(sa_runtime.bundled_superagent_dir())
            self.assertEqual(phases, ["ready"])
            self.assertFalse((data / "runtime/superagent").exists())

    def test_bundle_copy_sources_ships_native_runtime_without_hermes(self):
        bundle_spec = importlib.util.spec_from_file_location(
            "bundle_mac_runtime", ROOT / "Scripts/bundle-mac-runtime.py"
        )
        bundle_mod = importlib.util.module_from_spec(bundle_spec)
        bundle_spec.loader.exec_module(bundle_mod)

        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp) / "AgentRuntime"
            stage.mkdir()
            bundle_mod.copy_sources(stage)

            runtime_root = stage / "Apps/MacApp/Runtime"
            self.assertTrue((runtime_root / "web_search.py").is_file())
            self.assertTrue((runtime_root / "codex_auth.py").is_file())
            self.assertTrue((runtime_root / "codex_transport.py").is_file())
            self.assertTrue((runtime_root / "anthropic_transport.py").is_file())
            self.assertFalse((stage / "Vendor/HermesAgent").exists())
            self.assertFalse((stage / "Vendor/HermesAgent.UPSTREAM.json").exists())

            # Importing standalone runtime modules WITHOUT Vendor/HermesAgent on sys.path must succeed.
            import subprocess
            import sys
            probe = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    "-c",
                    (
                        "import sys; sys.path.insert(0, sys.argv[1]); "
                        "import web_search, codex_transport, anthropic_transport; "
                        "assert web_search.KEYLESS_VENDORS == ('parallel', 'exa', 'keenable'); "
                        "assert 'tools.web_tools' not in sys.modules"
                    ),
                    str(runtime_root),
                ],
                env={"PATH": "/usr/bin:/bin", "HOME": tmp},
                capture_output=True,
                text=True,
            )
            self.assertEqual(probe.returncode, 0, msg=f"stderr={probe.stderr}\nstdout={probe.stdout}")


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.data = Path(self.directory.name) / "agent"

    def test_reinitialization_preserves_identity_credential_and_configuration(self):
        first = runtime.initialize(self.data, 8765)
        credential = (self.data / "api-key").read_bytes()
        config = self.data / "profile/config.yaml"
        configured = json.loads(config.read_text())
        configured["model"]["default"] = "chosen-by-user"
        config.write_text(json.dumps(configured))
        self.assertEqual(first, runtime.initialize(self.data, 8765))
        self.assertEqual(credential, (self.data / "api-key").read_bytes())
        self.assertEqual(json.loads(config.read_text())["model"]["default"], "chosen-by-user")
        self.assertEqual((self.data / "api-key").stat().st_mode & 0o777, 0o600)
        with self.assertRaises(ValueError):
            runtime.initialize(self.data, 8766)

    def test_nonempty_unowned_directory_is_preserved(self):
        self.data.mkdir()
        original = self.data / "personal.txt"
        original.write_text("keep this")
        with self.assertRaises(ValueError):
            runtime.initialize(self.data, 8765)
        self.assertEqual(original.read_text(), "keep this")
        self.assertFalse((self.data / "connection.json").exists())

    def test_partial_or_nonprivate_credential_is_not_accepted(self):
        runtime.initialize(self.data, 8765)
        token = self.data / "api-key"
        token.chmod(0o644)
        with self.assertRaises(ValueError):
            runtime.read_connection(self.data)
        token.chmod(0o600)
        (self.data / "profile/config.yaml").unlink()
        with self.assertRaises(ValueError):
            runtime.read_connection(self.data)

    def test_environment_does_not_adopt_another_profile_or_provider(self):
        with patch.dict(os.environ, {"MOMO_PROFILE_DIR": "/elsewhere", "HERMES_HOME": "/elsewhere",
                                     "HERMES_RUNTIME_DIR": "/other-tools",
                                     "OPENAI_API_KEY": "unrelated-secret", "PYTHONPATH": "/unrelated"}):
            child = runtime.child_environment(self.data)
        self.assertEqual(child["MOMO_PROFILE_DIR"], str(self.data / "profile"))
        self.assertNotIn("HERMES_HOME", child)
        self.assertNotIn("HERMES_RUNTIME_DIR", child)
        self.assertNotIn("OPENAI_API_KEY", child)
        self.assertNotIn("PYTHONPATH", child)
        self.assertEqual(child["PYTHONPYCACHEPREFIX"], str(self.data / "runtime/bytecode"))

    def test_finder_launch_exports_system_proxy_and_always_bypasses_local_services(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(runtime, 'system_proxy_environment', return_value={
                'HTTP_PROXY': 'http://127.0.0.1:7890', 'HTTPS_PROXY': 'http://127.0.0.1:7890', 'NO_PROXY': '*.local,10.0.0.0/8'}):
            child = runtime.child_environment(self.data)
        self.assertEqual(child['HTTPS_PROXY'], 'http://127.0.0.1:7890')
        self.assertEqual(child['no_proxy'], '*.local,10.0.0.0/8,127.0.0.1,localhost,::1')
        self.assertEqual(child['NO_PROXY'], child['no_proxy'])

    def test_explicit_proxy_and_bypass_policy_win_over_system_settings(self):
        for bypass in ['*', 'internal.example']:
            with patch.dict(os.environ, {'https_proxy': 'http://operator.invalid:8080', 'no_proxy': bypass}, clear=True), \
                    patch.object(runtime, 'system_proxy_environment') as system:
                child = runtime.child_environment(self.data)
            system.assert_not_called()
            self.assertNotIn('HTTPS_PROXY', child)
            self.assertEqual(child['https_proxy'], 'http://operator.invalid:8080')
            self.assertEqual(child['NO_PROXY'], '*' if bypass == '*' else 'internal.example,127.0.0.1,localhost,::1')

    def test_existing_profile_keeps_credentials_model_and_identity(self):
        connection = runtime.initialize(self.data, 8765)
        profile = self.data / "profile"
        profile.rename(self.data / "hermes")
        self.assertEqual(runtime.read_connection(self.data), connection)
        self.assertEqual(runtime.profile_directory(self.data), self.data / "hermes")
        self.assertFalse(profile.exists())

    def prepared_fixture(self):
        runtime.initialize(self.data, 8765)
        (self.data / 'runtime/engine.json').write_text('{"engine":"superagent","proactive_mode":"auto"}\n')
        executable = self.data / 'runtime/venv/bin/python'
        executable.parent.mkdir(parents=True)
        executable.write_bytes(b'existing interpreter')
        record = runtime.fingerprint()
        record['source'] = '/removed/MoMoAgent-deliveries/main-1.36.0/runtime-source/Apps/MacApp/Runtime'
        marker = self.data / 'runtime/prepared.json'
        marker.write_text(json.dumps(record))
        return executable, marker, record

    def test_release_path_change_reuses_environment_and_preserves_user_data(self):
        executable, marker, _ = self.prepared_fixture()
        memory = self.data / 'profile/MEMORY.md'
        memory.write_text('User-owned memory remains unchanged.')
        preserved = {p: p.read_bytes() for p in self.data.rglob('*') if p.is_file() and p != marker}
        self.assertEqual(executable, runtime.prepared_python(self.data))
        phases = []
        with patch.object(runtime, 'prepare_python_packages') as install:
            runtime._prepare_base_python(self.data, progress=phases.append)
            runtime._prepare_base_python(self.data, progress=phases.append)
            install.assert_not_called()
        self.assertEqual(['ready', 'ready'], phases)
        self.assertEqual(runtime.fingerprint(), json.loads(marker.read_text()))
        self.assertEqual(0o600, marker.stat().st_mode & 0o777)
        self.assertEqual(preserved, {p: p.read_bytes() for p in preserved})

    def test_legacy_prepared_marker_with_upstream_commit_reuses_venv_without_reinstall(self):
        executable, marker, record = self.prepared_fixture()
        legacy = dict(record, upstream_commit='legacy-hermes-sha')
        marker.write_text(json.dumps(legacy))
        # Source builds upgrading past Hermes removal keep working immediately with the existing venv.
        self.assertEqual(executable, runtime.prepared_python(self.data))
        phases = []
        with patch.object(runtime, 'prepare_python_packages') as install:
            runtime._prepare_base_python(self.data, progress=phases.append)
            install.assert_not_called()
        self.assertEqual(['ready'], phases)
        self.assertEqual(runtime.fingerprint(), json.loads(marker.read_text()))

    def test_runtime_lock_upgrade_in_place_keeps_failure_retryable(self):
        executable, marker, record = self.prepared_fixture()
        record['runtime_lock_sha256'] = 'older-lock'
        marker.write_text(json.dumps(record))
        with patch.object(runtime, 'prepare_python_packages', side_effect=OSError('offline')):
            with self.assertRaises(OSError):
                runtime._prepare_base_python(self.data)
        self.assertEqual(record, json.loads(marker.read_text()))
        with self.assertRaises(ValueError):
            runtime.prepared_python(self.data)
        phases = []
        with patch.object(runtime, 'prepare_python_packages') as install:
            runtime._prepare_base_python(self.data, progress=phases.append)
            install.assert_called_once_with(self.data, executable=executable)
        self.assertEqual(['connection', 'ready'], phases)
        self.assertEqual(runtime.fingerprint(), json.loads(marker.read_text()))

    def test_missing_python_is_not_accepted_after_a_source_move(self):
        executable, marker, record = self.prepared_fixture()
        executable.unlink()
        with self.assertRaises(ValueError):
            runtime.prepared_python(self.data)
        with self.assertRaises(ValueError):
            runtime._prepare_base_python(self.data)
        self.assertEqual(record, json.loads(marker.read_text()))


if __name__ == "__main__":
    unittest.main()
