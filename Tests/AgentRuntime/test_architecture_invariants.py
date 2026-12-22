"""Self-verification unit tests for structural guardrail helpers in check-architecture-invariants.py.

Ensures static architecture checkers remain falsifiable by testing both synthetic buggy
mutations (must go RED) and compliant code (must stay GREEN).
"""
from __future__ import annotations

import ast
import importlib.util
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
INVARIANTS_PATH = ROOT / "Tests/Support/check-architecture-invariants.py"

_SPEC = importlib.util.spec_from_file_location("check_architecture_invariants", INVARIANTS_PATH)
assert _SPEC is not None and _SPEC.loader is not None
INV = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(INV)


class TestArchitectureInvariantHelpers(unittest.TestCase):
    def test_global_ax_hit_must_be_main_actor_isolated(self):
        source = """@MainActor private static func hit() {
    AXUIElementCopyElementAtPosition(system, x, y, &hit)
}
func readForeign() { AXUIElementCopyElementAtPosition(app, x, y, &hit) }
// AXUIElementCopyElementAtPosition(element, x, y, &hit)
"""
        self.assertEqual(INV._unsafe_ax_hit_sites(source), [])
        self.assertEqual(INV._unsafe_ax_hit_sites(source.replace("@MainActor ", "")), [2])
        self.assertEqual(INV._unsafe_ax_hit_sites(source.replace("(app,", "(element,")), [4])

    def test_extract_python_function_survives_reordering_and_nested_helpers(self) -> None:
        source = """
class Store:
    def alpha(self):
        return 1

    def helper_inserted_between(self):
        return 2

    async def beta(self):
        return "ok"

def top_level():
    def inner():
        return 42
    return inner()
"""
        alpha = INV._extract_python_function(source, "alpha", class_name="Store")
        self.assertIsNotNone(alpha)
        self.assertIn("return 1", alpha)
        self.assertNotIn("helper_inserted_between", alpha)

        beta = INV._extract_python_function(source, "beta", class_name="Store")
        self.assertIsNotNone(beta)
        self.assertIn('return "ok"', beta)

        top = INV._extract_python_function(source, "top_level")
        self.assertIsNotNone(top)
        self.assertIn("return inner()", top)
        self.assertIsNone(INV._extract_python_function(source, "missing_fn"))

    def test_has_swift_call_site_rejects_declarations_comments_and_strings(self) -> None:
        decl_only = """
final class EarphoneCaptureRuntime {
    // acquireAudioSessionLease(id: uuid)
    /* nested /* acquireAudioSessionLease(id: uuid) */ comment */
    let hint = "acquireAudioSessionLease(id: uuid)"
    let multi = \"\"\"
    acquireAudioSessionLease(id: uuid)
    \"\"\"
    public func acquireAudioSessionLease(id: UUID) async -> UUID { id }
    nonisolated func releaseAudioSessionLease(id: UUID) {}
}
"""
        self.assertFalse(INV._has_swift_call_site(decl_only, "acquireAudioSessionLease"))
        self.assertFalse(INV._has_swift_call_site(decl_only, "releaseAudioSessionLease"))

        invoked = """
final class Bridge {
    func start() async {
        await runtime?.acquireAudioSessionLease(
            id: leaseID
        )
    }
}
"""
        self.assertTrue(INV._has_swift_call_site(invoked, "acquireAudioSessionLease"))
        self.assertFalse(INV._has_swift_call_site(invoked, "releaseAudioSessionLease"))

    def test_agent_runtime_test_runner_guard_is_falsifiable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".github/workflows").mkdir(parents=True)
            (root / "Tests/Support").mkdir(parents=True)
            (root / "Tests/AgentRuntime").mkdir(parents=True)
            (root / "Tests/AgentRuntime/test_download_progress.py").write_text("", encoding="utf-8")
            (root / "Tests/AgentRuntime/test_superagent_runtime.py").write_text("", encoding="utf-8")

            good_ci = (
                "steps:\n"
                "  - run: python3 -m pip install --quiet aiohttp mcp==2.3.0 psutil\n"
                "  - run: python3 -B Tests/Support/run-agent-runtime-tests.py\n"
                "  - run: pnpm --dir Vendor/SuperAgent test\n"
            )
            good_runner = (
                "from pathlib import Path\n"
                "NON_CI_TEST_FILES = {'Tests/AgentRuntime/test_download_progress.py': 'requires uv'}\n"
                "REQUIRED_TEST_MODULES = ('aiohttp', 'mcp', 'psutil')\n"
                "def discover_core_test_files(root):\n"
                "    return tuple(sorted(p.name for p in (root / 'Tests/AgentRuntime').glob('test_*.py')))\n"
                "CORE_TEST_FILES = discover_core_test_files(Path('.'))\n"
            )
            (root / ".github/workflows/ci.yml").write_text(good_ci, encoding="utf-8")
            (root / "Tests/Support/run-agent-runtime-tests.py").write_text(good_runner, encoding="utf-8")
            # Positive control: compliant auto-discovery runner passes cleanly
            self.assertEqual(INV._find_agent_runtime_test_runner_violations(root), [])

            # Mutation 1: hardcoded manual CORE_TEST_FILES tuple must fail
            (root / "Tests/Support/run-agent-runtime-tests.py").write_text(
                good_runner.replace(
                    "CORE_TEST_FILES = discover_core_test_files(Path('.'))",
                    "CORE_TEST_FILES = ('Tests/AgentRuntime/test_superagent_runtime.py',)",
                ),
                encoding="utf-8",
            )
            v1 = INV._find_agent_runtime_test_runner_violations(root)
            self.assertTrue(any("hardcoded list" in msg for msg in v1), v1)

            # Mutation 2: stale NON_CI_TEST_FILES entry & empty justification must fail
            (root / "Tests/Support/run-agent-runtime-tests.py").write_text(
                good_runner.replace(
                    "{'Tests/AgentRuntime/test_download_progress.py': 'requires uv'}",
                    "{'Tests/AgentRuntime/test_deleted_ghost.py': ''}",
                ),
                encoding="utf-8",
            )
            v2 = INV._find_agent_runtime_test_runner_violations(root)
            self.assertTrue(any("stale NON_CI_TEST_FILES" in msg for msg in v2), v2)
            self.assertTrue(any("non-empty justification" in msg for msg in v2), v2)

            # Mutation 3: excluding a critical suite must fail
            (root / "Tests/Support/run-agent-runtime-tests.py").write_text(
                good_runner.replace(
                    "{'Tests/AgentRuntime/test_download_progress.py': 'requires uv'}",
                    "{'Tests/AgentRuntime/test_superagent_runtime.py': 'too slow'}",
                ),
                encoding="utf-8",
            )
            v3 = INV._find_agent_runtime_test_runner_violations(root)
            self.assertTrue(any("critical suite" in msg for msg in v3), v3)

            # Mutation 4: CI missing a declared REQUIRED_TEST_MODULES dependency must fail
            (root / "Tests/Support/run-agent-runtime-tests.py").write_text(good_runner, encoding="utf-8")
            (root / ".github/workflows/ci.yml").write_text(
                good_ci.replace("mcp==2.3.0 ", ""),
                encoding="utf-8",
            )
            v4 = INV._find_agent_runtime_test_runner_violations(root)
            self.assertTrue(any("missing required AgentRuntime test module 'mcp'" in msg for msg in v4), v4)

    def test_uncached_per_request_sqlite_ddl_sweep_catches_direct_and_delegated_ddl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            macapp = Path(tmp)
            ctx = macapp / "Context"
            rt = macapp / "Runtime"
            ctx.mkdir(parents=True)
            rt.mkdir(parents=True)

            # Buggy 1: direct executescript in per-request opener
            (ctx / "bad_direct.py").write_text(
                "import sqlite3\n"
                "def _open_db(path):\n"
                "    conn = sqlite3.connect(str(path))\n"
                "    conn.executescript('CREATE TABLE IF NOT EXISTS t(id TEXT);')\n"
                "    return conn\n",
                encoding="utf-8",
            )
            # Buggy 2: delegated uncached ensure_*_schema across modules (PR #340 shape)
            (rt / "store.py").write_text(
                "def ensure_feedback_schema(conn):\n"
                "    conn.executescript('CREATE TABLE IF NOT EXISTS f(id TEXT);')\n",
                encoding="utf-8",
            )
            (ctx / "bad_delegated.py").write_text(
                "import sqlite3\n"
                "from store import ensure_feedback_schema\n"
                "def _open_conv(path):\n"
                "    conn = sqlite3.connect(str(path))\n"
                "    ensure_feedback_schema(conn)\n"
                "    return conn\n",
                encoding="utf-8",
            )
            # Good 1: cached in opener
            (ctx / "good_cached.py").write_text(
                "import sqlite3\n"
                "_FOO_SCHEMA_READY_PATHS = set()\n"
                "def _open_cached(path):\n"
                "    conn = sqlite3.connect(str(path))\n"
                "    if str(path) not in _FOO_SCHEMA_READY_PATHS:\n"
                "        conn.executescript('CREATE TABLE IF NOT EXISTS g(id TEXT);')\n"
                "        _FOO_SCHEMA_READY_PATHS.add(str(path))\n"
                "    return conn\n",
                encoding="utf-8",
            )
            # Good 2: long-lived singleton __init__
            (rt / "good_singleton.py").write_text(
                "import sqlite3\n"
                "class SingletonStore:\n"
                "    def __init__(self, path):\n"
                "        self.db = sqlite3.connect(str(path))\n"
                "        self.db.executescript('CREATE TABLE IF NOT EXISTS s(id TEXT);')\n",
                encoding="utf-8",
            )

            violations = INV._find_uncached_per_request_sqlite_ddl_violations(macapp)
            joined = "\n".join(violations)
            self.assertEqual(len(violations), 2, joined)
            self.assertIn("bad_direct.py", joined)
            self.assertIn("bad_delegated.py", joined)

            # Fix the delegated helper itself with a schema-ready cache -> violation clears
            (rt / "store.py").write_text(
                "_FEEDBACK_SCHEMA_READY_KEYS = set()\n"
                "def ensure_feedback_schema(conn, key='default'):\n"
                "    if key in _FEEDBACK_SCHEMA_READY_KEYS:\n"
                "        return\n"
                "    conn.executescript('CREATE TABLE IF NOT EXISTS f(id TEXT);')\n"
                "    _FEEDBACK_SCHEMA_READY_KEYS.add(key)\n",
                encoding="utf-8",
            )
            violations_after = INV._find_uncached_per_request_sqlite_ddl_violations(macapp)
            self.assertEqual(len(violations_after), 1)
            self.assertIn("bad_direct.py", violations_after[0])

    def test_runtime_momo_choices_flat_regex_guard_catches_backtick_and_tilde_regexes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rt = Path(tmp)
            (rt / "bad_regex.py").write_text(
                "import re\n"
                r'_BAD_1 = re.compile(r"```momo-choices\s*([\s\S]*?)```", re.IGNORECASE)' "\n"
                r'_BAD_2 = re.compile(r"(?<![`~])(`{3,}|~{3,})[ \t]*(?:language-)?momo-choices[\s\S]*?\1", re.IGNORECASE)' "\n",
                encoding="utf-8",
            )
            (rt / "good_scanner.py").write_text(
                "import re\n"
                r'_LINE_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")' "\n"
                'def is_choice(lang): return lang == "momo-choices"\n',
                encoding="utf-8",
            )
            violations = INV._find_runtime_momo_choices_flat_regex_violations(rt)
            self.assertEqual(len(violations), 2, violations)
            self.assertTrue(all("bad_regex.py" in v for v in violations))

    def test_phone_notifications_open_restores_final_target_falsifiable(self) -> None:
        buggy = """
        func open(_ target: Target) {
            if target.kind == "final" {
                openConversation()
            } else {
                restoreTarget()
            }
        }
        """
        fixed = """
        func open(_ target: Target) {
            if target.kind == "final" {
                openConversation()
                restoreTarget()
            } else {
                restoreTarget()
            }
        }
        """
        self.assertFalse(INV._phone_notifications_open_restores_final_target(buggy))
        self.assertTrue(INV._phone_notifications_open_restores_final_target(fixed))

    def test_android_cleartext_and_strings_guards_are_falsifiable(self) -> None:
        permissive_xml = '<network-security-config><base-config cleartextTrafficPermitted="true"/></network-security-config>'
        bad_kt = "OkHttpClient.Builder().addInterceptor(guard).build()"
        good_kt = (
            "OkHttpClient.Builder()"
            ".addNetworkInterceptor(guard)"
            ".followRedirects(false)"
            ".followSslRedirects(false).build()"
        )
        self.assertEqual(len(INV._find_android_cleartext_guard_violations(permissive_xml, bad_kt)), 2)
        self.assertEqual(INV._find_android_cleartext_guard_violations(permissive_xml, good_kt), [])

        with tempfile.TemporaryDirectory() as tmp:
            res = Path(tmp) / "res"
            (res / "values").mkdir(parents=True)
            (res / "values-zh-rCN").mkdir(parents=True)
            (res / "values/strings.xml").write_text(
                '<resources><string name="hello">Hi %1$s</string><string name="pad">trailing </string></resources>',
                encoding="utf-8",
            )
            (res / "values-zh-rCN/strings.xml").write_text(
                '<resources><string name="hello">你好 %1$d</string></resources>',
                encoding="utf-8",
            )
            violations = INV._find_android_strings_violations(res)
            joined = "\n".join(violations)
            self.assertIn("unquoted leading/trailing whitespace", joined)
            self.assertIn("missing 1 key(s)", joined)
            self.assertIn("placeholder mismatch", joined)

    def test_unsafe_add_dir_guard_tracks_aliases_and_chained_attrs(self) -> None:
        buggy = """
def build(self):
    dirs = (self.gateway.data,)
    return launch(add_dirs=dirs)
"""
        clean = """
def build(self, workspace):
    return launch(add_dirs=[workspace])
"""
        self.assertTrue(INV._find_unsafe_add_dir_violations(buggy, "backends/agy/x.py"))
        self.assertEqual(INV._find_unsafe_add_dir_violations(clean, "backends/agy/x.py"), [])

    def test_chat_feedback_ast_and_js_invariants_are_falsifiable(self) -> None:
        # 1. Hot-injected Python assignment check rejects comments and requires actual literal membership.
        comment_only = '# hot_injected = {"USER.md", "MEMORY.md", "PROACTIVE_PREFERENCES.md", "LEARNINGS.md"}\nhot_injected = {"USER.md"}\n'
        self.assertEqual(INV._ast_extract_assigned_string_set(comment_only, "hot_injected"), {"USER.md"})
        valid_py = 'hot_injected = {"USER.md", "MEMORY.md", "PROACTIVE_PREFERENCES.md", "LEARNINGS.md"}\n'
        self.assertEqual(
            INV._ast_extract_assigned_string_set(valid_py, "hot_injected"),
            {"USER.md", "MEMORY.md", "PROACTIVE_PREFERENCES.md", "LEARNINGS.md"},
        )

        # 2. JS/TS momoMemoryPromptBlock check handles TS object params and rejects commented-out readMd calls.
        buggy_js = """
        // readMd('LEARNINGS.md', 8000)
        export function momoMemoryPromptBlock(options: { includeBriefing?: boolean } = {}): string {
            const a = readMd('USER.md', 2400);
            // const b = readMd('LEARNINGS.md', 8000);
            if (['USER.MD'].includes(entry.name.toUpperCase())) return '';
        }
        """
        r_bug, e_bug = INV._extract_js_momo_memory_hot_files(buggy_js)
        self.assertEqual(r_bug, {"USER.md"})
        self.assertEqual(e_bug, {"USER.MD"})

        # 3. list_learned_preferences AST check survives reordering/length growth and rejects writes.
        reordered_ok = (
            "def list_learned_preferences(data_dir):\n"
            + ("    _pad = 1\n" * 120)
            + "    conn = _open_conversation_db(data_dir, readonly=True)\n"
            + "    return conn.execute('SELECT * FROM feedback_learned_rules').fetchall()\n"
        )
        self.assertEqual(
            INV._find_list_learned_preferences_read_only_violations(
                reordered_ok,
                "# comment mentioning mark_feedback_distilled is fine\ndef synth(): return 1\n",
                "from chat_feedback_store import list_learned_preferences\n",
            ),
            [],
        )
        buggy_rw = (
            "def list_learned_preferences(data_dir):\n"
            "    conn = _open_conversation_db(data_dir, readonly=False)\n"
            "    sync_user_markdown_deletions(data_dir)\n"
            "    return []\n"
        )
        rw_violations = INV._find_list_learned_preferences_read_only_violations(
            buggy_rw,
            "def synth(): mark_feedback_distilled('/tmp')\n",
            "pass\n",
        )
        self.assertGreaterEqual(len(rw_violations), 4, rw_violations)

        # 4. android-bridge.js IGNORED_EVENTS parser rejects comment-only mentions.
        buggy_bridge = """
        // 'bubbleRegions', 'pressedBubble', 'syncEntryScroll'
        const IGNORED_EVENTS = new Set(['pressedBubble']);
        """
        ev_bug, plat_bug = INV._extract_js_ignored_events(buggy_bridge)
        self.assertEqual(ev_bug, {"pressedBubble"})
        self.assertFalse(plat_bug)

        ok_bridge = """
        document.documentElement.dataset.platform = 'android';
        const IGNORED_EVENTS = new Set(['bubbleRegions', 'pressedBubble', 'syncEntryScroll']);
        """
        ev_ok, plat_ok = INV._extract_js_ignored_events(ok_bridge)
        self.assertEqual(ev_ok, {"bubbleRegions", "pressedBubble", "syncEntryScroll"})
        self.assertTrue(plat_ok)

    def test_playback_dsp_safety_guard_is_falsifiable_across_mutations(self) -> None:
        good_renderer = """
        public enum EnhancedPlaybackAudioRenderer {
            public static func renderEnhancedWAV(
                fromData data: Data,
                cancellationCheck: () throws -> Void = {}
            ) throws -> Data {
                let tmp = URL(fileURLWithPath: "/tmp/a.m4a")
                defer {
                    try? FileManager.default.removeItem(at: tmp)
                }
                return Data()
            }
            public static func renderEnhancedCAF(
                fromFile url: URL,
                to destinationURL: URL,
                cancellationCheck: () throws -> Void = {}
            ) throws {
                defer {
                    try? FileManager.default.removeItem(at: destinationURL)
                }
                _ = try AVAudioFile(forWriting: destinationURL, settings: [:])
            }
        }
        """
        good_reader = """
        final class PlaybackPCMReader {
            func writeClip(to outURL: URL, check: () throws -> Void) throws {
                _ = try AVAudioFile(forWriting: outURL, settings: [:])
            }
        }
        """
        good_desktop = """
        final class DesktopRecordingAudioPlayer {
            private nonisolated static func renderPreparedChunkOffMain(url: URL) async -> PreparedChunkAudio? {
                if case .enhancedTempCAF(let tempURL) = result {
                    try? FileManager.default.removeItem(at: tempURL)
                }
                return nil
            }
        }
        """
        self.assertEqual(
            INV._find_playback_dsp_safety_violations(good_renderer, good_reader, good_desktop),
            [],
        )

        # Mutation 1: writing back to source audio inside renderEnhancedWAV (any variable name) must FAIL.
        bad_write_in_wav = good_renderer.replace(
            "return Data()",
            "_ = try AVAudioFile(forWriting: inputArchiveFile, settings: [:])\nreturn Data()",
        )
        v1 = INV._find_playback_dsp_safety_violations(bad_write_in_wav, good_reader, good_desktop)
        self.assertTrue(any("forbidden outside renderEnhancedCAF" in v for v in v1), v1)

        # Mutation 2: dropping defer cleanup in renderEnhancedCAF must FAIL.
        bad_no_caf_defer = good_renderer.replace(
            "try? FileManager.default.removeItem(at: destinationURL)",
            "break",
        )
        v2 = INV._find_playback_dsp_safety_violations(bad_no_caf_defer, good_reader, good_desktop)
        self.assertTrue(any("renderEnhancedCAF must clean" in v for v in v2), v2)

        # Mutation 3: PlaybackPCMReader writing to sourceURL instead of its output parameter must FAIL.
        bad_reader_target = good_reader.replace("forWriting: outURL", "forWriting: sourceURL")
        v3 = INV._find_playback_dsp_safety_violations(good_renderer, bad_reader_target, good_desktop)
        self.assertTrue(any("must target its output parameter" in v for v in v3), v3)

        # Mutation 4: DesktopAudioPlayer omitting .enhancedTempCAF cancellation cleanup must FAIL.
        bad_desktop = """
        final class DesktopRecordingAudioPlayer {
            private nonisolated static func renderPreparedChunkOffMain(url: URL) async -> PreparedChunkAudio? {
                return nil
            }
        }
        """
        v4 = INV._find_playback_dsp_safety_violations(good_renderer, good_reader, bad_desktop)
        self.assertTrue(any("renderPreparedChunkOffMain must remove" in v for v in v4), v4)

    def test_swift_private_stored_memberwise_init_guard_is_falsifiable(self) -> None:
        # Exact pre-fix PR #354 / #355 shape: nested struct with plain `private var` + no explicit init.
        buggy = """
        final class PlaybackAudioSession {
            private struct EnhancedWAVLRUCache {
                let maxEntries: Int
                let maxTotalBytes: Int
                private var entries: [String] = []
                private var totalBytes: Int = 0
            }
            private var cache = EnhancedWAVLRUCache(maxEntries: 2, maxTotalBytes: 1024)
        }
        """
        v_buggy = INV._find_swift_private_stored_memberwise_init_violations(buggy, "PlaybackAudioSession.swift")
        self.assertEqual(len(v_buggy), 1, v_buggy)
        self.assertIn("EnhancedWAVLRUCache", v_buggy[0])
        self.assertIn("entries", v_buggy[0])

        # Fixed shape: explicit `init(...)` makes construction valid on Swift 6.2 (Xcode 26.6).
        fixed = buggy.replace(
            "private var totalBytes: Int = 0",
            "private var totalBytes: Int = 0\n\n                init(maxEntries: Int, maxTotalBytes: Int) { self.maxEntries = maxEntries; self.maxTotalBytes = maxTotalBytes }",
        )
        self.assertEqual(
            INV._find_swift_private_stored_memberwise_init_violations(fixed, "PlaybackAudioSession.swift"),
            [],
        )

        # Property-wrapped `@State private var`, initialized `private let`, computed `private var`,
        # and zero-arg default `init()` calls must NOT false-positive.
        swiftui_view = """
        struct SampleView: View {
            private let headerOverlap: CGFloat = 12
            let title: String
            @State private var expanded = false
            @Environment(\\.dismiss)
            private var dismiss
            private var computedLabel: String { title }
            var body: some View { Text(computedLabel) }
        }
        struct DefaultScope {
            private var activeID: String?
            private var items: [String] = []
        }
        let v = SampleView(title: "ok")
        let s = DefaultScope()
        """
        self.assertEqual(
            INV._find_swift_private_stored_memberwise_init_violations(swiftui_view, "SampleView.swift"),
            [],
        )

    def test_macos_lazy_text_selection_guard_is_falsifiable(self) -> None:
        buggy = """
        struct TranscriptView: View {
            var body: some View {
                ScrollView {
                    LazyVStack(alignment: .leading) {
                        Text("hello")
                            .textSelection(.enabled)
                    }
                }
            }
        }
        """
        v_buggy = INV._find_unguarded_macos_lazy_text_selection_violations(buggy, "TranscriptView.swift")
        self.assertEqual(len(v_buggy), 1, v_buggy)

        # Guarded with `#if !os(macOS)` passes.
        guarded_not_macos = """
        struct TranscriptView: View {
            var body: some View {
                LazyVStack {
                    Text("hello")
                        #if !os(macOS)
                        .textSelection(.enabled)
                        #endif
                }
            }
        }
        """
        self.assertEqual(
            INV._find_unguarded_macos_lazy_text_selection_violations(guarded_not_macos, "TranscriptView.swift"),
            [],
        )

        # Inside `#if os(macOS)` ... `#else` ... `#endif`: `#else` branch is iOS-only (passes),
        # whereas putting `.textSelection(.enabled)` in the `#if os(macOS)` branch must FAIL.
        else_guarded = """
        struct TranscriptView: View {
            var body: some View {
                LazyVGrid(columns: []) {
                    #if os(macOS)
                    Text("mac")
                    #else
                    Text("ios").textSelection(.enabled)
                    #endif
                }
            }
        }
        """
        self.assertEqual(
            INV._find_unguarded_macos_lazy_text_selection_violations(else_guarded, "TranscriptView.swift"),
            [],
        )

        macos_branch_buggy = else_guarded.replace('Text("mac")', 'Text("mac").textSelection(.enabled)')
        v_mac = INV._find_unguarded_macos_lazy_text_selection_violations(macos_branch_buggy, "TranscriptView.swift")
        self.assertEqual(len(v_mac), 1, v_mac)

        # Non-lazy VStack with `.textSelection(.enabled)` stays allowed.
        non_lazy = """
        struct StaticDetail: View {
            var body: some View {
                VStack {
                    Text("copy me").textSelection(.enabled)
                }
            }
        }
        """
        self.assertEqual(
            INV._find_unguarded_macos_lazy_text_selection_violations(non_lazy, "StaticDetail.swift"),
            [],
        )

    def test_workflow_xcodebuild_pipefail_guard_is_falsifiable(self) -> None:
        buggy_wf = """
        jobs:
          build:
            steps:
              - name: Build Mac app
                run: |
                  xcodebuild \\
                    -scheme MoMoAgentMac \\
                    build | tail -n 30
        """
        v_buggy = INV._find_unprotected_workflow_xcodebuild_pipes(buggy_wf, ".github/workflows/release.yml")
        self.assertEqual(len(v_buggy), 1, v_buggy)

        safe_pipefail = """
        jobs:
          build:
            steps:
              - name: Build Mac app
                run: |
                  set -euo pipefail
                  xcodebuild \\
                    -scheme MoMoAgentMac \\
                    build | tail -n 30
        """
        self.assertEqual(
            INV._find_unprotected_workflow_xcodebuild_pipes(safe_pipefail, ".github/workflows/release.yml"),
            [],
        )

        safe_log_redirect = """
        jobs:
          build:
            steps:
              - name: Build Mac app
                run: |
                  if ! xcodebuild -scheme MoMoAgentMac build > build.log 2>&1; then
                    tail -n 30 build.log
                    exit 1
                  fi
        """
        self.assertEqual(
            INV._find_unprotected_workflow_xcodebuild_pipes(safe_log_redirect, ".github/workflows/release.yml"),
            [],
        )

    def test_relay_host_parity_guard_is_falsifiable(self) -> None:
        base_py = """
class RelayTunnel:
    MAX_REQUEST_BODY_BYTES = 8 * 1024 * 1024
    MAX_ATTACHMENT_REQUEST_BODY_BYTES = 50 * 1024 * 1024
    MAX_REQUEST_CHUNK_BYTES = 64 * 1024
    MAX_PENDING_UPLOADS_PER_ROOM = 8

    async def forward(self, socket, session, room_id, room, request):
        allowed = {'authorization', 'content-type', 'idempotency-key'}
        outgoing = {
            k.lower(): v for k, v in response.headers.items()
            if k.lower() in ('content-type', 'retry-after')
        }
        return allowed, outgoing
"""
        base_swift = """
public actor NativeRelayHost {
    static let maxPendingUploadsPerRoom = 8
    static let maxRequestBodyBytes = 8 * 1024 * 1024
    static let maxAttachmentRequestBodyBytes = 50 * 1024 * 1024
    static let maxRequestChunkBytes = 64 * 1024
    // Comment mentioning "x-fake-header" must be ignored
    static let allowedRequestHeaders: Set<String> = [
        "authorization", "content-type", "idempotency-key",
    ]
    static let allowedResponseHeaders: Set<String> = [
        "content-type", "retry-after",
    ]
}
"""
        self.assertEqual(INV._find_relay_host_parity_violations(base_py, base_swift), [])

        # Mutation 1: Python adds a request header without updating Swift NativeRelayHost (PR #317 shape)
        py_extra_req = base_py.replace(
            "'idempotency-key'",
            "'idempotency-key', 'x-momo-connection-attempt'",
        )
        v_req = INV._find_relay_host_parity_violations(py_extra_req, base_swift)
        self.assertEqual(len(v_req), 1, v_req)
        self.assertIn("x-momo-connection-attempt", v_req[0])

        # Mutation 2: Swift adds a response header without updating Python RelayTunnel
        sw_extra_res = base_swift.replace('"retry-after"', '"retry-after", "x-momo-extra"')
        v_res = INV._find_relay_host_parity_violations(base_py, sw_extra_res)
        self.assertEqual(len(v_res), 1, v_res)
        self.assertIn("x-momo-extra", v_res[0])

        # Mutation 3: Body size limit drifts
        sw_limit_drift = base_swift.replace("8 * 1024 * 1024", "4 * 1024 * 1024")
        v_lim = INV._find_relay_host_parity_violations(base_py, sw_limit_drift)
        self.assertEqual(len(v_lim), 1, v_lim)
        self.assertIn("MAX_REQUEST_BODY_BYTES", v_lim[0])

        # Positive control: 4-way host + iOS + Android client RelayTransport parity
        base_ios_client = """
public struct RelayTransport {
    public static let maxRequestBodyBytes = 8 * 1024 * 1024
    public static let maxAttachmentRequestBodyBytes = 50 * 1024 * 1024
    static func limit(path: String) -> Int {
        path == "/momo/v1/conversation/attachments" ? maxAttachmentRequestBodyBytes : maxRequestBodyBytes
    }
}
"""
        base_android_client = """
object RelayTransport {
    private const val MAX_REQUEST_BODY_BYTES = 8 * 1024 * 1024
    private const val MAX_ATTACHMENT_REQUEST_BODY_BYTES = 50 * 1024 * 1024
    fun limit(path: String) = if (path == "/momo/v1/conversation/attachments") MAX_ATTACHMENT_REQUEST_BODY_BYTES else MAX_REQUEST_BODY_BYTES
}
"""
        self.assertEqual(
            INV._find_relay_host_parity_violations(
                base_py,
                base_swift,
                swift_client_relay=base_ios_client,
                android_client_relay=base_android_client,
            ),
            [],
        )

        # Mutation 4: iOS client attachment ceiling drifts below 50 MiB
        bad_ios_client = base_ios_client.replace("50 * 1024 * 1024", "8 * 1024 * 1024")
        v_ios = INV._find_relay_host_parity_violations(base_py, base_swift, swift_client_relay=bad_ios_client)
        self.assertEqual(len(v_ios), 1, v_ios)
        self.assertIn("RelayTransport.swift", v_ios[0])

        # Mutation 5 (PR #317 shape): Android RelayTransport omits 50 MiB attachment ceiling
        bad_android_client = """
object RelayTransport {
    private const val MAX_REQUEST_BODY_BYTES = 8 * 1024 * 1024
}
"""
        v_and = INV._find_relay_host_parity_violations(base_py, base_swift, android_client_relay=bad_android_client)
        self.assertEqual(len(v_and), 2, v_and)
        self.assertIn("MAX_ATTACHMENT_REQUEST_BODY_BYTES", "\n".join(v_and))
        self.assertIn("/momo/v1/conversation/attachments", "\n".join(v_and))

    def test_life_pulse_engagement_exhaustiveness_guard_is_falsifiable(self) -> None:
        compliant = """
def compute_proactive_engagement_records(data_dir):
    if cond:
        engagement = "replied"
    elif pending:
        engagement = "pending"
    else:
        engagement = "unopened"
    return [{"engagement": engagement}]

def compute_proactive_engagement_feedback(data_dir):
    settled = [r for r in records if r["engagement"] != "pending"]
    replied = [r for r in settled if r["engagement"] == "replied"]
    unopened = [r for r in settled if r["engagement"] == "unopened"]
    return {"replied": len(replied), "unopened": len(unopened)}
"""
        self.assertEqual(INV._find_life_pulse_engagement_exhaustiveness_violations(compliant), [])

        # Mutation: producer emits "thumbs_down" without aggregator handling it (PR #340 regression shape)
        missing_in_aggregator = compliant.replace(
            'engagement = "unopened"',
            'engagement = "thumbs_down" if disliked else "unopened"',
        )
        v = INV._find_life_pulse_engagement_exhaustiveness_violations(missing_in_aggregator)
        self.assertEqual(len(v), 1, v)
        self.assertIn("thumbs_down", v[0])

        # Docstring mention alone must NOT satisfy the check.
        docstring_only = missing_in_aggregator.replace(
            'def compute_proactive_engagement_feedback(data_dir):',
            'def compute_proactive_engagement_feedback(data_dir):\n    """Handles thumbs_down."""',
        )
        v_doc = INV._find_life_pulse_engagement_exhaustiveness_violations(docstring_only)
        self.assertEqual(len(v_doc), 1, v_doc)

    def test_lossy_float_timestamp_cursor_guard_is_falsifiable(self) -> None:
        swift_buggy = """
        func fetchFeedback(afterTs: Double?) {
            if let afterTs {
                query.append(URLQueryItem(name: "after_ts", value: String(format: "%.6f", afterTs)))
            }
        }
        """
        v_sw = INV._find_lossy_float_timestamp_cursor_violations(swift_buggy, "SharedConversation.swift")
        self.assertEqual(len(v_sw), 1, v_sw)

        kotlin_buggy = """
        fun fetchFeedback(afterTs: Double?) {
            builder.appendQueryParameter(
                "after_ts",
                String.format(Locale.US, "%.6f", cursor)
            )
        }
        """
        v_kt = INV._find_lossy_float_timestamp_cursor_violations(kotlin_buggy, "AgentApi.kt")
        self.assertEqual(len(v_kt), 1, v_kt)

        # Safe cases: full precision (%.9f / String(afterTs)), audio seek `at` (%.3f), UI formatting, comments
        safe_code = """
        // String(format: "%.6f", afterTs)
        query.append(URLQueryItem(name: "after_ts", value: String(format: "%.9f", afterTs)))
        query.append(URLQueryItem(name: "since_ts", value: String(sinceTs)))
        query.append(URLQueryItem(name: "at", value: String(format: "%.3f", atTimestamp)))
        let label = String(format: "%.1f MB", sizeMb)
        """
        self.assertEqual(
            INV._find_lossy_float_timestamp_cursor_violations(safe_code, "SafeClient.swift"),
            [],
        )

    def test_workflow_dispatch_payload_ceiling_guard_is_falsifiable(self) -> None:
        ten_keys_jq = """
        jobs:
          sync:
            steps:
              - run: |
                  jq -n '{event_type: "release", client_payload: {k1: $a, k2: $b, k3: $c, k4: $d, k5: $e, k6: $f, k7: $g, k8: $h, k9: $i, k10: {nested1: "a,b", nested2: [1, 2]}}}'
        """
        self.assertEqual(
            INV._find_workflow_dispatch_payload_violations(ten_keys_jq, ".github/workflows/release.yml"),
            [],
        )

        # Mutation 1: 11 top-level keys in jq literal (GitHub REST API rejects >10 with HTTP 422)
        eleven_keys_jq = ten_keys_jq.replace("k10: {nested1:", "k10: $j, k11: {nested1:")
        v_jq = INV._find_workflow_dispatch_payload_violations(eleven_keys_jq, ".github/workflows/release.yml")
        self.assertEqual(len(v_jq), 1, v_jq)
        self.assertIn("11 top-level properties", v_jq[0])

        # Mutation 2: multi-line JSON-quoted client_payload with 11 keys
        eleven_keys_json = """
        jobs:
          sync:
            steps:
              - run: |
                  cat <<'EOF'
                  {
                    "event_type": "release",
                    "client_payload": {
                      "a": 1, "b": 2, "c": 3, "d": 4, "e": 5,
                      "f": 6, "g": 7, "h": 8, "i": 9, "j": 10,
                      "k": 11
                    }
                  }
                  EOF
        """
        v_json = INV._find_workflow_dispatch_payload_violations(eleven_keys_json, ".github/workflows/release.yml")
        self.assertEqual(len(v_json), 1, v_json)
        self.assertIn("11 top-level properties", v_json[0])

    def test_workflow_yaml_and_shell_syntax_guard_is_falsifiable(self) -> None:
        # Real workflows on disk must pass full YAML + `bash -n` validation with PyYAML required.
        workflows_dir = ROOT / ".github" / "workflows"
        wf_files = sorted(p for p in workflows_dir.iterdir() if p.is_file() and p.suffix in {".yml", ".yaml"})
        self.assertTrue(wf_files, "Expected at least one GitHub Actions workflow file")
        for wf_file in wf_files:
            rel_path = wf_file.relative_to(ROOT).as_posix()
            self.assertEqual(
                INV._find_workflow_yaml_and_shell_violations(
                    wf_file.read_text(encoding="utf-8"),
                    rel_path,
                    require_yaml=True,
                ),
                [],
            )

        # Valid workflow with GitHub Actions expressions, inline Python heredoc, and non-bash step passes.
        valid_wf = """
name: Demo
on: workflow_dispatch
jobs:
  demo:
    runs-on: ubuntu-latest
    steps:
      - name: Bash with expr and python heredoc
        run: |
          set -euo pipefail
          if [ "${{ inputs.dry_run }}" = "true" ]; then
            python3 - <<'PY'
          print("ok")
          PY
          fi
      - name: Python shell step (ignored by bash -n)
        shell: python
        run: |
          def helper(x):
              return x + 1
"""
        self.assertEqual(
            INV._find_workflow_yaml_and_shell_violations(valid_wf, ".github/workflows/demo.yml", require_yaml=True),
            [],
        )

        # Mutation 1: invalid YAML fails
        broken_yaml = "name: Bad\njobs:\n  build:\n    steps: [\n"
        v_yaml = INV._find_workflow_yaml_and_shell_violations(broken_yaml, ".github/workflows/bad.yml", require_yaml=True)
        self.assertEqual(len(v_yaml), 1, v_yaml)
        self.assertIn("invalid YAML", v_yaml[0])

        # Mutation 2: broken bash syntax inside a `run:` block fails
        broken_bash = """
name: BadBash
on: workflow_dispatch
jobs:
  demo:
    runs-on: ubuntu-latest
    steps:
      - name: Unclosed if
        run: |
          if [ "$FOO" = "bar" ]; then
            echo "missing fi"
"""
        v_bash = INV._find_workflow_yaml_and_shell_violations(broken_bash, ".github/workflows/bad.yml", require_yaml=True)
        self.assertEqual(len(v_bash), 1, v_bash)
        self.assertIn("bash -n", v_bash[0])

        # Mutation 3: pure-stdlib fallback (no YAML parser, e.g., bare system python pre-push hook)
        # must still skip `shell: python` steps and catch broken bash syntax.
        self.assertEqual(
            INV._find_workflow_yaml_and_shell_violations(valid_wf, ".github/workflows/demo.yml", use_yaml_parser=False),
            [],
        )
        v_bash_fallback = INV._find_workflow_yaml_and_shell_violations(
            broken_bash,
            ".github/workflows/bad.yml",
            use_yaml_parser=False,
        )
        self.assertEqual(len(v_bash_fallback), 1, v_bash_fallback)
        self.assertIn("bash -n", v_bash_fallback[0])

    def test_agy_chat_router_isolation_guard_is_falsifiable(self) -> None:
        gw_src = (ROOT / "Apps/MacApp/Runtime/backends/agy/gateway.py").read_text(encoding="utf-8")
        pol_src = (ROOT / "Apps/MacApp/Runtime/backends/agy/policies.py").read_text(encoding="utf-8")
        mcp_src = (ROOT / "Apps/MacApp/Runtime/backends/agy/mcp_bridge.py").read_text(encoding="utf-8")

        # Real codebase passes cleanly.
        self.assertEqual(INV._find_agy_chat_router_isolation_violations(gw_src, pol_src, mcp_src), [])

        # Mutation 1: launching Chat Router with dangerously_skip_permissions=True fails.
        m1 = gw_src.replace(
            "self._make_client(router_dir, dangerously_skip_permissions=False)",
            "self._make_client(router_dir, dangerously_skip_permissions=True)",
            1,
        )
        v1 = INV._find_agy_chat_router_isolation_violations(m1, pol_src, mcp_src)
        self.assertTrue(any("dangerously_skip_permissions=False" in v for v in v1), v1)

        # Mutation 2: using AllowAllPolicy() inside _dispatch_chat_trigger fails.
        m2 = gw_src.replace("policy=router_policy,", "policy=AllowAllPolicy(),", 1)
        v2 = INV._find_agy_chat_router_isolation_violations(m2, pol_src, mcp_src)
        self.assertTrue(any("AllowAllPolicy" in v for v in v2), v2)

        # Mutation 3: leaking a write or read/network tool into CHAT_ROUTER_MCP_TOOLS fails.
        m3 = pol_src.replace(
            '"momo_manage_worker",\n})',
            '"momo_manage_worker",\n    "momo_write_notebook",\n})',
            1,
        )
        v3 = INV._find_agy_chat_router_isolation_violations(gw_src, m3, mcp_src)
        self.assertTrue(any("strictly disjoint" in v for v in v3), v3)

        m3b = pol_src.replace(
            '"momo_manage_worker",\n})',
            '"momo_manage_worker",\n    "momo_web_search",\n})',
            1,
        )
        v3b = INV._find_agy_chat_router_isolation_violations(gw_src, m3b, mcp_src)
        self.assertTrue(any("strictly disjoint" in v for v in v3b), v3b)

        # Mutation 4: dropping immediate acknowledgement delivery from _mcp_dispatch_chat_worker or _mcp_attach_chat_worker fails.
        m4 = gw_src.replace('"kind": "acknowledgement",', '"kind": "reply",', 1)
        v4 = INV._find_agy_chat_router_isolation_violations(m4, pol_src, mcp_src)
        self.assertTrue(any("_mcp_dispatch_chat_worker" in v and "acknowledgement" in v for v in v4), v4)

        m4b = gw_src.replace('"kind": "acknowledgement",', '"kind": "reply",')
        v4b = INV._find_agy_chat_router_isolation_violations(m4b, pol_src, mcp_src)
        self.assertTrue(any("_mcp_attach_chat_worker" in v and "acknowledgement" in v for v in v4b), v4b)

        # Mutation 5: passing delivery_cwd inside _run_chat_worker breaks worktree scoping and fails.
        m5 = gw_src.replace(
            '"result_outcome": "completed",\n                            "channel": {\n                                "id": str(target["thread_id"]),\n                                "address": {"messageId": str(target["message_id"])},\n                            },\n                        },\n                        direct_run_id=target_run_id,',
            '"result_outcome": "completed",\n                            "channel": {\n                                "id": str(target["thread_id"]),\n                                "address": {"messageId": str(target["message_id"])},\n                            },\n                        },\n                        delivery_cwd=worktree_dir,\n                        direct_run_id=target_run_id,',
            1,
        )
        v5 = INV._find_agy_chat_router_isolation_violations(m5, pol_src, mcp_src)
        self.assertTrue(any("delivery_cwd" in v for v in v5), v5)

        # Mutation 6: removing `if router_only:` conditional scoping in handle_mcp_jsonrpc fails.
        m6 = mcp_src.replace(
            "if router_only:\n        allowed_tools = CHAT_ROUTER_MCP_TOOLS",
            "if False:\n        allowed_tools = CHAT_ROUTER_MCP_TOOLS",
            1,
        )
        v6 = INV._find_agy_chat_router_isolation_violations(gw_src, pol_src, m6)
        self.assertTrue(any("if router_only:" in v for v in v6), v6)

    def test_proactive_preferences_budget_parity_guard_is_falsifiable(self) -> None:
        base_sources = """
LEARNINGS_HOT_MAX_CHARS = 1200
PROACTIVE_PREFERENCES_HOT_MAX_CHARS = 5000
"""
        base_store = """
from chat_feedback_sources import LEARNINGS_HOT_MAX_CHARS, PROACTIVE_PREFERENCES_HOT_MAX_CHARS

def _upsert_rule_in_markdown_detailed(data_dir):
    if target == "LEARNINGS.md":
        _enforce_hot_section_budget(body, max_chars=LEARNINGS_HOT_MAX_CHARS, allow_archive=True)
    else:
        _enforce_hot_section_budget(body, max_chars=PROACTIVE_PREFERENCES_HOT_MAX_CHARS, allow_archive=False)
"""
        base_agy = """
class AgyGateway:
    def _read_memory_snapshot_parts(self):
        from chat_feedback import LEARNINGS_HOT_MAX_CHARS, PROACTIVE_PREFERENCES_HOT_MAX_CHARS
        core_specs = (
            ("USER.md", 4000, False),
            ("PROACTIVE_PREFERENCES.md", PROACTIVE_PREFERENCES_HOT_MAX_CHARS, False),
            ("LEARNINGS.md", LEARNINGS_HOT_MAX_CHARS, True),
        )
        return core_specs
"""
        base_sa_ts = """
const prefsMd = readMd('PROACTIVE_PREFERENCES.md', 5000)
"""
        base_sa_js = """
const prefsMd = readMd("PROACTIVE_PREFERENCES.md", 5e3);
"""
        base_life_pulse = """
from chat_feedback_sources import PROACTIVE_PREFERENCES_HOT_MAX_CHARS

def _read_proactive_preferences(data_dir):
    return text[:PROACTIVE_PREFERENCES_HOT_MAX_CHARS]
"""
        base_memory_review = """
from chat_feedback_sources import LEARNINGS_HOT_MAX_CHARS, PROACTIVE_PREFERENCES_HOT_MAX_CHARS

DREAM_INSTRUCTION = f"`LEARNINGS.md` 活跃段控在 {LEARNINGS_HOT_MAX_CHARS} 字内、`PROACTIVE_PREFERENCES.md` 控在 {PROACTIVE_PREFERENCES_HOT_MAX_CHARS} 字内。"
"""
        base_morning_briefing = """
from chat_feedback_sources import PROACTIVE_PREFERENCES_HOT_MAX_CHARS

def load_brief(prefs_file):
    proactive_prefs = prefs_file.read_text(encoding="utf-8").strip()[:PROACTIVE_PREFERENCES_HOT_MAX_CHARS]
    return proactive_prefs
"""
        self.assertEqual(
            INV._find_proactive_preferences_budget_violations(
                base_sources,
                base_store,
                base_agy,
                sa_sessions_ts=base_sa_ts,
                sa_index_js=base_sa_js,
                life_pulse_py=base_life_pulse,
                memory_review_py=base_memory_review,
                morning_briefing_py=base_morning_briefing,
            ),
            [],
        )

        # Mutation 1: constant drifts back to 1800
        v_const = INV._find_proactive_preferences_budget_violations(
            base_sources.replace("5000", "1800"),
            base_store,
            base_agy,
            sa_sessions_ts=base_sa_ts,
            sa_index_js=base_sa_js,
            life_pulse_py=base_life_pulse,
            memory_review_py=base_memory_review,
            morning_briefing_py=base_morning_briefing,
        )
        self.assertGreaterEqual(len(v_const), 1, v_const)
        self.assertIn("5000", v_const[0])

        # Mutation 2: store hardcodes max_chars=1800 instead of shared constant
        v_store = INV._find_proactive_preferences_budget_violations(
            base_sources,
            base_store.replace("max_chars=PROACTIVE_PREFERENCES_HOT_MAX_CHARS", "max_chars=1800"),
            base_agy,
            sa_sessions_ts=base_sa_ts,
            sa_index_js=base_sa_js,
            life_pulse_py=base_life_pulse,
            memory_review_py=base_memory_review,
            morning_briefing_py=base_morning_briefing,
        )
        self.assertGreaterEqual(len(v_store), 1, v_store)

        # Mutation 3: gateway hardcodes literal 5000 instead of shared constant
        v_agy = INV._find_proactive_preferences_budget_violations(
            base_sources,
            base_store,
            base_agy.replace(
                '("PROACTIVE_PREFERENCES.md", PROACTIVE_PREFERENCES_HOT_MAX_CHARS, False)',
                '("PROACTIVE_PREFERENCES.md", 5000, False)',
            ),
            sa_sessions_ts=base_sa_ts,
            sa_index_js=base_sa_js,
            life_pulse_py=base_life_pulse,
            memory_review_py=base_memory_review,
            morning_briefing_py=base_morning_briefing,
        )
        self.assertEqual(len(v_agy), 1, v_agy)
        self.assertIn("PROACTIVE_PREFERENCES_HOT_MAX_CHARS", v_agy[0])

        # Mutation 4: SuperAgent sessions.ts / lib/index.js drifts back to 1800
        v_sa = INV._find_proactive_preferences_budget_violations(
            base_sources,
            base_store,
            base_agy,
            sa_sessions_ts=base_sa_ts.replace("5000", "1800"),
            sa_index_js=base_sa_js.replace("5e3", "1800"),
            life_pulse_py=base_life_pulse,
            memory_review_py=base_memory_review,
            morning_briefing_py=base_morning_briefing,
        )
        self.assertEqual(len(v_sa), 2, v_sa)

        # Mutation 5: life_pulse.py regresses to hardcoded text[:3000]
        v_lp = INV._find_proactive_preferences_budget_violations(
            base_sources,
            base_store,
            base_agy,
            sa_sessions_ts=base_sa_ts,
            sa_index_js=base_sa_js,
            life_pulse_py=base_life_pulse.replace("PROACTIVE_PREFERENCES_HOT_MAX_CHARS", "3000").replace(
                "from chat_feedback_sources import 3000",
                "from chat_feedback_sources import PROACTIVE_PREFERENCES_HOT_MAX_CHARS",
            ),
            memory_review_py=base_memory_review,
            morning_briefing_py=base_morning_briefing,
        )
        self.assertGreaterEqual(len(v_lp), 1, v_lp)
        self.assertIn("life_pulse.py", v_lp[0])

        # Mutation 6: memory_review.py DREAM_INSTRUCTION drifts back to 1800 字内
        v_mr = INV._find_proactive_preferences_budget_violations(
            base_sources,
            base_store,
            base_agy,
            sa_sessions_ts=base_sa_ts,
            sa_index_js=base_sa_js,
            life_pulse_py=base_life_pulse,
            memory_review_py='DREAM_INSTRUCTION = "`PROACTIVE_PREFERENCES.md` 控在 1800 字内。"\n',
            morning_briefing_py=base_morning_briefing,
        )
        self.assertEqual(len(v_mr), 1, v_mr)
        self.assertIn("memory_review.py", v_mr[0])

        # Mutation 7: morning_briefing.py regresses to hardcoded [:1200]
        v_mb = INV._find_proactive_preferences_budget_violations(
            base_sources,
            base_store,
            base_agy,
            sa_sessions_ts=base_sa_ts,
            sa_index_js=base_sa_js,
            life_pulse_py=base_life_pulse,
            memory_review_py=base_memory_review,
            morning_briefing_py=base_morning_briefing.replace("[:PROACTIVE_PREFERENCES_HOT_MAX_CHARS]", "[:1200]"),
        )
        self.assertEqual(len(v_mb), 1, v_mb)
        self.assertIn("morning_briefing.py", v_mb[0])

    def test_retired_hermes_import_guard_is_falsifiable(self) -> None:
        self.assertEqual(INV._find_retired_hermes_import_violations(ROOT), [])
        with tempfile.TemporaryDirectory() as tmp:
            fake_root = Path(tmp)
            for rel, body in (
                ("Apps/MacApp/Runtime/clean.py", "import codex_auth\nfrom anthropic_transport import CLAUDE_MODELS\n"),
                ("Apps/MacApp/Runtime/.venv/ignored.py", "import hermes_cli\nfrom gateway.run import main\n"),
                ("Apps/MacApp/Runtime/bad_hermes.py", "from hermes_cli.auth import resolve_codex_runtime_credentials\n"),
                ("Services/Worker/bad_gateway.py", "import gateway.status\n"),
                ("Scripts/bad_agent.py", "from agent.anthropic_adapter import build_anthropic_client\n"),
            ):
                p = fake_root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(body, encoding="utf-8")
            violations = INV._find_retired_hermes_import_violations(fake_root)
        self.assertEqual(len(violations), 3, violations)
        joined = "\n".join(violations)
        self.assertIn("bad_hermes.py", joined)
        self.assertIn("bad_gateway.py", joined)
        self.assertIn("bad_agent.py", joined)
        self.assertNotIn("ignored.py", joined)
        self.assertNotIn("clean.py", joined)

    def test_phone_background_delivery_guard_is_falsifiable(self) -> None:
        real_src = (ROOT / "Apps/iPhoneApp/Features/RemoteAgent/PhoneRemoteAgent.swift").read_text(encoding="utf-8")
        self.assertEqual(INV._find_phone_background_delivery_violations(real_src), [])

        base = """
final class PhoneRemoteAgent {
    lazy var contextDelivery = PhoneContextDelivery(
        needsDelivery: { [weak self] in
            guard let self, self.store?.canContactServer != false else { return false }
            return self.hasPendingAudioUpload?() == true
                || self.hasPendingDiagnosticsUpload
        }, deliver: { [weak self] in
            guard let self else { throw CancellationError() }
            await self.flushPendingDiagnosticsUploadIfNeeded(allowBackgroundDelivery: !self.active)
        })

    func flushPendingDiagnosticsUploadIfNeeded(allowBackgroundDelivery: Bool = false) async {
        let allowed = allowBackgroundDelivery
            ? connectionManager.permitsBackgroundDelivery
            : connectionManager.permitsForegroundTransfers
        guard allowed else { return }
    }

    func leavingForeground() {
        let wasOffline = connectionManager.isOffline
        if wasOffline {
            let pending = hasPendingAudioUpload?() == true
                || hasPendingDiagnosticsUpload
            if pending {
                PhoneContextDeliveryScheduler.schedule(pending: true, minimumDelay: 5 * 60)
            }
        }
    }
}
"""
        # Positive control 1: dynamic allowBackgroundDelivery: !self.active + matching wasOffline clause
        self.assertEqual(INV._find_phone_background_delivery_violations(base), [])

        # Positive control 2: leavingForeground delegates directly to contextDelivery.needsDelivery
        delegated = base.replace(
            "let pending = hasPendingAudioUpload?() == true\n                || hasPendingDiagnosticsUpload",
            "let pending = contextDelivery.needsDelivery()",
        )
        self.assertEqual(INV._find_phone_background_delivery_violations(delegated), [])

        # Mutation 1 (PR #407 B1a): helper called from deliver checks connectionManager.state == .ready without background path
        mut_dead_ready = base.replace(
            "await self.flushPendingDiagnosticsUploadIfNeeded(allowBackgroundDelivery: !self.active)",
            "await self.flushPendingDiagnosticsUploadIfNeeded()",
        ).replace(
            "let allowed = allowBackgroundDelivery\n"
            "            ? connectionManager.permitsBackgroundDelivery\n"
            "            : connectionManager.permitsForegroundTransfers\n"
            "        guard allowed else { return }",
            "guard connectionManager.state == .ready else { return }",
        )
        v_ready = INV._find_phone_background_delivery_violations(mut_dead_ready)
        self.assertEqual(len(v_ready), 1, v_ready)
        self.assertIn("flushPendingDiagnosticsUploadIfNeeded", v_ready[0])

        # Mutation 2: helper supports allowBackgroundDelivery = false, but deliver omits the argument
        mut_default_false = base.replace(
            "await self.flushPendingDiagnosticsUploadIfNeeded(allowBackgroundDelivery: !self.active)",
            "await self.flushPendingDiagnosticsUploadIfNeeded()",
        )
        v_default = INV._find_phone_background_delivery_violations(mut_default_false)
        self.assertEqual(len(v_default), 1, v_default)
        self.assertIn("default arguments", v_default[0])

        # Mutation 3 (PR #407 B1b): leavingForeground `if wasOffline` omits `hasPendingDiagnosticsUpload`
        mut_missing_offline = base.replace(
            "let pending = hasPendingAudioUpload?() == true\n                || hasPendingDiagnosticsUpload",
            "let pending = hasPendingAudioUpload?() == true",
        )
        v_offline = INV._find_phone_background_delivery_violations(mut_missing_offline)
        self.assertEqual(len(v_offline), 1, v_offline)
        self.assertIn("hasPendingDiagnosticsUpload", v_offline[0])

        # Mutation 4: direct foreground-only guard inside `deliver` closure
        mut_direct_deliver = base.replace(
            "await self.flushPendingDiagnosticsUploadIfNeeded(allowBackgroundDelivery: !self.active)",
            "guard self.connectionManager.state == .ready else { return }",
        )
        v_direct = INV._find_phone_background_delivery_violations(mut_direct_deliver)
        self.assertEqual(len(v_direct), 1, v_direct)
        self.assertIn("contextDelivery.deliver", v_direct[0])

        # Mutation 5 (PR #407 second-order B1): hardcoded `allowBackgroundDelivery: true` bypasses foreground readiness
        mut_hardcoded_true = base.replace(
            "await self.flushPendingDiagnosticsUploadIfNeeded(allowBackgroundDelivery: !self.active)",
            "await self.flushPendingDiagnosticsUploadIfNeeded(allowBackgroundDelivery: true)",
        )
        v_true = INV._find_phone_background_delivery_violations(mut_hardcoded_true)
        self.assertEqual(len(v_true), 1, v_true)
        self.assertIn("hardcoded `true`", v_true[0])

        # Positive control 3: cold-wake guard checking `store?.isObserving != true` gates both Tailscale breakDERP and Relay reset
        cold_guarded = base.replace(
            "guard let self else { throw CancellationError() }",
            "guard let self else { throw CancellationError() }\n"
            "            let isColdBackgroundWake = !self.active && self.store?.isObserving != true && !self.replyContinuation.isActive\n"
            "            if self.connection?.network == \"tailscale\" {\n"
            "                await self.tailnet.ensureForegroundReady(peer: self.connection?.baseURL.host, breakDERP: isColdBackgroundWake)\n"
            "            } else if isColdBackgroundWake && self.needsRelayForegroundReset {\n"
            "                self.needsRelayForegroundReset = false\n"
            "                await self.relayTransport?.resetConnection()\n"
            "            }",
        )
        self.assertEqual(INV._find_phone_background_delivery_violations(cold_guarded), [])

        # Mutation 6 (PR #421 B3): bare `breakDERP: !self.active` + unguarded `needsRelayForegroundReset` tears down warm leavingForeground
        mut_warm_teardown = base.replace(
            "guard let self else { throw CancellationError() }",
            "guard let self else { throw CancellationError() }\n"
            "            if self.connection?.network == \"tailscale\" {\n"
            "                await self.tailnet.ensureForegroundReady(peer: self.connection?.baseURL.host, breakDERP: !self.active)\n"
            "            } else if self.connection?.network == \"relay\" {\n"
            "                if self.needsRelayForegroundReset {\n"
            "                    self.needsRelayForegroundReset = false\n"
            "                    await self.relayTransport?.resetConnection()\n"
            "                }\n"
            "            }",
        )
        v_warm = INV._find_phone_background_delivery_violations(mut_warm_teardown)
        self.assertEqual(len(v_warm), 2, v_warm)
        self.assertIn("breakDERP: !self.active", "\n".join(v_warm))
        self.assertIn("relayTransport?.resetConnection()", "\n".join(v_warm))

        # Mutation 7: partial cold-wake check omitting `isObserving` still breaks warm audio-only leavingForeground
        mut_partial_cold = cold_guarded.replace(
            "let isColdBackgroundWake = !self.active && self.store?.isObserving != true && !self.replyContinuation.isActive",
            "let isColdBackgroundWake = !self.active && !self.replyContinuation.isActive",
        )
        v_partial = INV._find_phone_background_delivery_violations(mut_partial_cold)
        self.assertEqual(len(v_partial), 2, v_partial)

        # Mutation 8: Tailscale properly checks `isObserving` but Relay branch forgets `isColdBackgroundWake`
        mut_relay_leak = cold_guarded.replace(
            "else if isColdBackgroundWake && self.needsRelayForegroundReset {",
            "else if self.needsRelayForegroundReset {",
        )
        v_relay_leak = INV._find_phone_background_delivery_violations(mut_relay_leak)
        self.assertEqual(len(v_relay_leak), 1, v_relay_leak)
        self.assertIn("relayTransport?.resetConnection()", v_relay_leak[0])

        # Mutation 9: unconditional `breakDERP: true`
        mut_break_true = base.replace(
            "guard let self else { throw CancellationError() }",
            "guard let self else { throw CancellationError() }\n"
            "            await self.tailnet.ensureForegroundReady(peer: self.connection?.baseURL.host, breakDERP: true)",
        )
        v_break_true = INV._find_phone_background_delivery_violations(mut_break_true)
        self.assertEqual(len(v_break_true), 1, v_break_true)
        self.assertIn("breakDERP: true", v_break_true[0])

    def test_transient_transport_error_misuse_guard_is_falsifiable(self) -> None:
        # Positive controls: proper predicate access + comment/string ignored
        clean_swift = """
// Example: never write `error is any TransientTransportError`
let note = "if error is any TransientTransportError"
func check(_ error: Error) -> Bool {
    if let transient = error as? any TransientTransportError {
        return transient.isTransientTransportFailure
    }
    return (error as? any TransientTransportError)?.isTransientTransportFailure == true
}
"""
        self.assertEqual(INV._find_transient_transport_error_misuse_violations(clean_swift, "Clean.swift"), [])

        # Mutation 1 (PR #407 B4): `is any TransientTransportError` ignores `.isTransientTransportFailure`
        bad_is = """
func check(_ error: Error) -> Bool {
    if error is any TransientTransportError { return true }
    return false
}
"""
        v_is = INV._find_transient_transport_error_misuse_violations(bad_is, "Bad.swift")
        self.assertEqual(len(v_is), 1, v_is)
        self.assertIn("Bad.swift:3", v_is[0])

        # Mutation 2: `as? any TransientTransportError != nil`
        bad_nil = """
func check(_ error: Error) -> Bool {
    return (error as? any TransientTransportError) != nil
}
"""
        v_nil = INV._find_transient_transport_error_misuse_violations(bad_nil, "BadNil.swift")
        self.assertEqual(len(v_nil), 1, v_nil)

        # Mutation 3: discarded binding `if let _ = error as? TransientTransportError`
        bad_discard = """
func check(_ error: Error) -> Bool {
    if let _ = error as? TransientTransportError { return true }
    return false
}
"""
        v_discard = INV._find_transient_transport_error_misuse_violations(bad_discard, "BadDiscard.swift")
        self.assertEqual(len(v_discard), 1, v_discard)

    def test_unscoped_access_denied_guard_is_falsifiable(self) -> None:
        # Positive controls: Swift single-line, multi-line, nested `case 503:`, pattern tuple, Kotlin `when`, comments
        clean_swift = """
// access_server.py emits "access_denied" for 401/404/413/503
func format(_ error: AgentClientError) -> String {
    switch error {
    case .http(503, "access_denied", _, _):
        return "disabled"
    case .http(let status, let code, _, _):
        if status == 503 && code == "access_denied" {
            return "disabled"
        }
        if status == 503,
           code == "access_denied" {
            return "disabled"
        }
        switch status {
        case 503:
            if code == "access_denied" { return "disabled" }
        default:
            break
        }
        return "other"
    }
}
"""
        self.assertEqual(INV._find_unscoped_access_denied_violations(clean_swift, "Clean.swift"), [])

        clean_kotlin = """
fun format(status: Int, code: String?): String = when (status) {
    503 -> if (code == "access_denied") "disabled" else "unavailable"
    else -> "other"
}
"""
        self.assertEqual(INV._find_unscoped_access_denied_violations(clean_kotlin, "Clean.kt"), [])

        # Mutation 1 (PR #407 B3): checking code == "access_denied" without status == 503
        bad_swift = """
func format(_ error: AgentClientError) -> String {
    switch error {
    case .http(let status, let code, _, _):
        if code == "access_denied" {
            return "Mac 端已关闭远程访问"
        }
        switch status {
        case 401, 403: return "auth"
        default: return "other"
        }
    }
}
"""
        v_swift = INV._find_unscoped_access_denied_violations(bad_swift, "DiagnosticsModels.swift")
        self.assertEqual(len(v_swift), 1, v_swift)
        self.assertIn("DiagnosticsModels.swift:5", v_swift[0])

        # Mutation 2: sibling `case 503:` earlier in switch must NOT satisfy a later `case .http` branch
        bad_sibling_case = """
func format(_ status: Int, _ code: String?) -> String {
    switch status {
    case 503:
        return "service unavailable"
    default:
        if code == "access_denied" { return "disabled" }
        return "other"
    }
}
"""
        v_sibling = INV._find_unscoped_access_denied_violations(bad_sibling_case, "Sibling.swift")
        self.assertEqual(len(v_sibling), 1, v_sibling)

        # Mutation 3: unscoped Kotlin check (including sibling `503 ->` before `else ->`)
        bad_kotlin = """
fun format(status: Int, code: String?): String = when (status) {
    503 -> "unavailable"
    else -> if (code == "access_denied") "disabled" else "other"
}
"""
        v_kt = INV._find_unscoped_access_denied_violations(bad_kotlin, "Bad.kt")
        self.assertEqual(len(v_kt), 1, v_kt)

    def test_notification_focus_unguarded_guard_is_falsifiable(self) -> None:
        good_js = """
        function focusNotification(target) {
          if (!target || target.requestID === focusedRequest) return;
          openingChat = false;
          if (showMessage(target.messageID, true)) focusedRequest = target.requestID;
        }
        """
        self.assertEqual(INV._find_notification_focus_unguarded_violations(good_js, "chat.js"), [])

        bad_js = """
        function focusNotification(target) {
          if (!target || target.requestID === focusedRequest) return;
          openingChat = false;
          if (showMessage(target.messageID)) focusedRequest = target.requestID;
        }
        """
        violations = INV._find_notification_focus_unguarded_violations(bad_js, "chat.js")
        self.assertEqual(len(violations), 1, violations)
        self.assertIn("showMessage(target.messageID, true)", violations[0])

    def test_android_webview_escaping_and_teardown_guards_are_falsifiable(self) -> None:
        good_markdown_js = "const opts = { ALLOWED_URI_REGEXP: /^(?:https?:|momoagent:\\/\\/(?:source|memory)\\/)/i };"
        with tempfile.TemporaryDirectory() as tmp:
            java_root = Path(tmp) / "app/src/main/java/com/momoagent/android/ui"
            java_root.mkdir(parents=True)
            good_kt = """
fun render(web: WebView, payload: String) {
    web.addJavascriptInterface(Bridge(), "AndroidDoc")
    val quoted = JSONObject.quote(payload)
        .replace("\\u2028", "\\\\u2028")
        .replace("\\u2029", "\\\\u2029")
    web.evaluateJavascript("window.MoMoMarkdownDocument.render(JSON.parse($quoted))", null)
    web.removeJavascriptInterface("AndroidDoc")
    web.stopLoading()
    web.destroy()
}
"""
            (java_root / "GoodWebView.kt").write_text(good_kt, encoding="utf-8")
            helper_kt = """
internal fun jsonArgument(payload: String): String {
    val quoted = JSONObject.quote(payload)
        .replace("\\u2028", "\\\\u2028")
        .replace("\\u2029", "\\\\u2029")
    return "JSON.parse($quoted)"
}

fun renderViaHelper(web: WebView, payload: String) {
    web.evaluateJavascript("window.MoMoChat.render(${jsonArgument(payload)})", null)
}
"""
            (java_root / "HelperWebView.kt").write_text(helper_kt, encoding="utf-8")
            self.assertEqual(
                INV._find_android_webview_violations(Path(tmp) / "app/src/main/java", good_markdown_js),
                [],
            )

            # Mutation 1 (PR #317 AttachmentViewer shape): raw $payload interpolation + missing bridge teardown
            bad_kt = """
fun render(web: WebView, payload: String) {
    web.addJavascriptInterface(Bridge(), "AndroidStory")
    web.evaluateJavascript("window.MoMoMarkdownDocument.render($payload)", null)
    web.destroy()
}
"""
            (java_root / "BadWebView.kt").write_text(bad_kt, encoding="utf-8")
            violations = INV._find_android_webview_violations(Path(tmp) / "app/src/main/java", good_markdown_js)
            joined = "\n".join(violations)
            self.assertIn('removeJavascriptInterface("AndroidStory")', joined)
            self.assertIn("stopLoading()", joined)
            self.assertIn("JSON.parse(JSONObject.quote(...))", joined)

            # Mutation 2: helper omits \u2028/\u2029 escaping -> must still fail
            (java_root / "BadWebView.kt").unlink()
            unsafe_helper_kt = """
internal fun rawQuote(payload: String): String = "JSON.parse(${JSONObject.quote(payload)})"
fun renderViaUnsafe(web: WebView, payload: String) {
    web.evaluateJavascript("window.MoMoChat.render(${rawQuote(payload)})", null)
}
"""
            (java_root / "UnsafeHelperWebView.kt").write_text(unsafe_helper_kt, encoding="utf-8")
            v_helper = INV._find_android_webview_violations(Path(tmp) / "app/src/main/java", good_markdown_js)
            self.assertEqual(len(v_helper), 1, v_helper)
            self.assertIn("UnsafeHelperWebView.kt", v_helper[0])

    def test_apple_xcstrings_guard_is_falsifiable(self) -> None:
        self.assertEqual(INV._find_apple_xcstrings_violations(ROOT), [])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cat = root / "Packages/MoMoAgentKit/Resources/Localizable.xcstrings"
            cat.parent.mkdir(parents=True)

            good = """{
  "sourceLanguage": "zh-Hans",
  "strings": {
    "共 %lld 篇": {
      "localizations": {
        "en": { "stringUnit": { "state": "translated", "value": "%lld notes" } },
        "ja": { "stringUnit": { "state": "translated", "value": "%lld 件" } },
        "ko": { "stringUnit": { "state": "translated", "value": "%lld개" } }
      }
    },
    "items.count": {
      "localizations": {
        "zh-Hans": { "stringUnit": { "state": "translated", "value": "%lld 项" } },
        "en": {
          "variations": {
            "plural": {
              "zero": { "stringUnit": { "state": "translated", "value": "No items" } },
              "one": { "stringUnit": { "state": "translated", "value": "%lld item" } },
              "other": { "stringUnit": { "state": "translated", "value": "%lld items" } }
            }
          }
        }
      }
    }
  }
}"""
            cat.write_text(good, encoding="utf-8")
            self.assertEqual(INV._find_apple_xcstrings_violations(root), [])

            # Mutation 1: missing 'en', empty value, and printf specifier mismatch
            bad = """{
  "sourceLanguage": "zh-Hans",
  "strings": {
    "缺失英文": {
      "localizations": {
        "ja": { "stringUnit": { "state": "translated", "value": "日本語のみ" } }
      }
    },
    "空翻译": {
      "localizations": {
        "en": { "stringUnit": { "state": "translated", "value": "" } }
      }
    },
    "共 %lld 篇": {
      "localizations": {
        "en": { "stringUnit": { "state": "translated", "value": "%@ notes" } }
      }
    }
  }
}"""
            cat.write_text(bad, encoding="utf-8")
            violations = INV._find_apple_xcstrings_violations(root)
            joined = "\n".join(violations)
            self.assertIn("missing 'en' localization", joined)
            self.assertIn("empty stringUnit value", joined)
            self.assertIn("printf placeholder mismatch", joined)

            # Mutation 2: invalid JSON
            cat.write_text("{not-json", encoding="utf-8")
            v_json = INV._find_apple_xcstrings_violations(root)
            self.assertEqual(len(v_json), 1, v_json)
            self.assertIn("invalid JSON", v_json[0])

    def test_attachment_count_limit_parity_guard_is_falsifiable(self) -> None:
        self.assertEqual(INV._find_attachment_count_limit_parity_violations(ROOT), [])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = {
                "Apps/MacApp/Runtime/superagent_gateway.py": (
                    "MAX_MESSAGE_ATTACHMENT_COUNT = 9\n"
                    "class GW:\n"
                    "    def _validate_attachments(self, raw):\n"
                    "        if not 1 <= len(raw) <= MAX_MESSAGE_ATTACHMENT_COUNT:\n"
                    "            raise ValueError('bad')\n"
                ),
                "Packages/MoMoAgentAgentClient/Sources/MoMoAgentClient/AgentAttachment.swift": "public static let maxAttachmentCount = 9\n",
                "Apps/AndroidApp/app/src/main/java/com/momoagent/android/data/AgentModels.kt": "const val MAX_ATTACHMENT_COUNT: Int = 9\n",
                "Apps/ClientUI/ClientControls.swift": "let ok = attachments.count < AgentAttachment.maxAttachmentCount\n",
                "Apps/ClientUI/ComposerSurface.swift": "let ok = attachments.count < AgentAttachment.maxAttachmentCount\n",
                "Apps/AndroidApp/app/src/main/java/com/momoagent/android/remote/ConversationStore.kt": "val ok = list.size < AgentAttachment.MAX_ATTACHMENT_COUNT\n",
                "Apps/AndroidApp/app/src/main/java/com/momoagent/android/ui/ChatScreen.kt": "val ok = list.size < AgentAttachment.MAX_ATTACHMENT_COUNT\n",
            }
            for rel, content in files.items():
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(content, encoding="utf-8")
            self.assertEqual(INV._find_attachment_count_limit_parity_violations(root), [])

            # Mutation 1: Python drifts back to 4 while clients stay at 9
            (root / "Apps/MacApp/Runtime/superagent_gateway.py").write_text(
                files["Apps/MacApp/Runtime/superagent_gateway.py"].replace("= 9", "= 4"),
                encoding="utf-8",
            )
            v_drift = INV._find_attachment_count_limit_parity_violations(root)
            self.assertEqual(len(v_drift), 1, v_drift)
            self.assertIn("drift or regression", v_drift[0])

            # Mutation 2: _validate_attachments ignores MAX_MESSAGE_ATTACHMENT_COUNT
            (root / "Apps/MacApp/Runtime/superagent_gateway.py").write_text(
                "MAX_MESSAGE_ATTACHMENT_COUNT = 9\n"
                "class GW:\n"
                "    def _validate_attachments(self, raw):\n"
                "        if len(raw) > 4:\n"
                "            raise ValueError('bad')\n",
                encoding="utf-8",
            )
            v_val = INV._find_attachment_count_limit_parity_violations(root)
            self.assertEqual(len(v_val), 1, v_val)
            self.assertIn("_validate_attachments", v_val[0])

            # Mutation 3: UI file references shared constant AND leaves a stray hardcoded `4` guard
            (root / "Apps/MacApp/Runtime/superagent_gateway.py").write_text(
                files["Apps/MacApp/Runtime/superagent_gateway.py"], encoding="utf-8"
            )
            (root / "Apps/ClientUI/ComposerSurface.swift").write_text(
                "let ok = attachments.count < AgentAttachment.maxAttachmentCount\nlet bad = attachmentsCount < 4\n",
                encoding="utf-8",
            )
            v_stray = INV._find_attachment_count_limit_parity_violations(root)
            self.assertEqual(len(v_stray), 1, v_stray)
            self.assertIn("stray hardcoded `4`", v_stray[0])

            # Mutation 4: missing required UI file must fail instead of silently passing
            (root / "Apps/ClientUI/ComposerSurface.swift").unlink()
            v_missing = INV._find_attachment_count_limit_parity_violations(root)
            self.assertEqual(len(v_missing), 1, v_missing)
            self.assertIn("missing required", v_missing[0])

    def test_chat_outbox_recovery_guard_is_falsifiable(self) -> None:
        real_store = (ROOT / "Packages/MoMoAgentAgentClient/Sources/MoMoAgentClient/RemoteTaskStore.swift").read_text(encoding="utf-8")
        real_phone = (ROOT / "Apps/iPhoneApp/Features/RemoteAgent/PhoneRemoteAgent.swift").read_text(encoding="utf-8")
        real_tailnet = (ROOT / "Apps/ClientUI/Network/EmbeddedTailnet.swift").read_text(encoding="utf-8")
        real_settings = (ROOT / "Apps/iPhoneApp/Features/Settings/SettingsView.swift").read_text(encoding="utf-8")
        real_desktop = (ROOT / "Apps/MacApp/Desktop/DesktopModelConnection.swift").read_text(encoding="utf-8")
        self.assertEqual(
            INV._find_chat_outbox_recovery_violations(
                real_store, real_phone, real_tailnet, real_settings, real_desktop
            ),
            [],
        )

        # Mutation 1: deleting cancelPendingAttachmentUploads() call inside stopActiveNetworkTasks()
        mut_store = real_store.replace("cancelPendingAttachmentUploads()", "// removed", 1)
        v1 = INV._find_chat_outbox_recovery_violations(
            mut_store, real_phone, real_tailnet, real_settings, real_desktop
        )
        self.assertTrue(any("cancelPendingAttachmentUploads" in m for m in v1), v1)

        # Mutation 2: calling prepareForLongForegroundWake AFTER store.foreground()
        mut_phone = real_phone.replace(
            "if wasLongSuspension, let connection, connection.network == \"tailscale\" {\n"
            "            if tailnet.prepareForLongForegroundWake(peer: connection.baseURL.host) {\n"
            "                store?.noteTransportRecovery()\n"
            "            }\n"
            "        }",
            "// moved after",
            1,
        ).replace(
            "store.foreground()",
            "store.foreground()\n            _ = tailnet.prepareForLongForegroundWake(peer: nil)",
            1,
        )
        v2 = INV._find_chat_outbox_recovery_violations(
            real_store, mut_phone, real_tailnet, real_settings, real_desktop
        )
        self.assertTrue(any("BEFORE store.foreground()" in m for m in v2), v2)

        # Mutation 3: dropping outboxDiagnosticsSummary() from iOS SettingsView
        mut_settings = real_settings.replace("store.outboxDiagnosticsSummary()", "[:]")
        v3 = INV._find_chat_outbox_recovery_violations(
            real_store, real_phone, real_tailnet, mut_settings, real_desktop
        )
        self.assertTrue(any("SettingsView.swift" in m for m in v3), v3)

    def test_phone_header_viewport_guard_is_falsifiable(self) -> None:
        real_src = (ROOT / "Apps/ClientUI/ClientPageSurface.swift").read_text(encoding="utf-8")
        self.assertEqual(INV._find_phone_header_viewport_violations(real_src), [])

        # Positive control: optional measuredInset with nil-only initialInset fallback (valid PR #420 shape)
        optional_good = """
struct PhoneHeaderViewport<Content: View>: View {
    private static var initialInset: CGFloat { 160 }
    @ViewBuilder var content: (CGFloat) -> Content
    @State private var visibleMinY: CGFloat?
    @State private var drawingMinY: CGFloat?

    private var measuredInset: CGFloat? {
        guard let visibleMinY, let drawingMinY else { return nil }
        return max(0, visibleMinY - drawingMinY)
    }

    var body: some View {
        Color.clear
            .onGeometryChange(for: CGFloat.self) { $0.frame(in: .global).minY } action: { value in
                if visibleMinY.map({ abs($0 - value) > 0.5 }) ?? true { visibleMinY = value }
            }
            .overlay {
                content(measuredInset ?? Self.initialInset)
                    .onGeometryChange(for: CGFloat.self) { $0.frame(in: .global).minY } action: { value in
                        if drawingMinY.map({ abs($0 - value) > 0.5 }) ?? true { drawingMinY = value }
                    }
                    .ignoresSafeArea(.container, edges: .top)
            }
    }
}
"""
        self.assertEqual(INV._find_phone_header_viewport_violations(optional_good), [])

        # Mutation 1 (PR #420 B1): silent `<= 0.5` flatMap fallback masks `drawingMinY == visibleMinY` regressions
        mut_flatmap = optional_good.replace(
            "content(measuredInset ?? Self.initialInset)",
            "content(measuredInset.flatMap { $0 > 0.5 ? $0 : nil } ?? Self.initialInset)",
        )
        v_flatmap = INV._find_phone_header_viewport_violations(mut_flatmap)
        self.assertEqual(len(v_flatmap), 1, v_flatmap)
        self.assertIn("silently suppress", v_flatmap[0])

        # Mutation 2: ternary silent zero suppression
        mut_ternary = optional_good.replace(
            "content(measuredInset ?? Self.initialInset)",
            "content((measuredInset ?? 0) > 0.5 ? (measuredInset ?? 0) : Self.initialInset)",
        )
        v_ternary = INV._find_phone_header_viewport_violations(mut_ternary)
        self.assertEqual(len(v_ternary), 1, v_ternary)

        # Mutation 3 (3ff6911): `.ignoresSafeArea` placed before `drawingMinY = value`
        mut_order = optional_good.replace(
            ".onGeometryChange(for: CGFloat.self) { $0.frame(in: .global).minY } action: { value in\n"
            "                        if drawingMinY.map({ abs($0 - value) > 0.5 }) ?? true { drawingMinY = value }\n"
            "                    }\n"
            "                    .ignoresSafeArea(.container, edges: .top)",
            ".ignoresSafeArea(.container, edges: .top)\n"
            "                    .onGeometryChange(for: CGFloat.self) { $0.frame(in: .global).minY } action: { value in\n"
            "                        if drawingMinY.map({ abs($0 - value) > 0.5 }) ?? true { drawingMinY = value }\n"
            "                    }",
        )
        v_order = INV._find_phone_header_viewport_violations(mut_order)
        self.assertEqual(len(v_order), 1, v_order)
        self.assertIn("BEFORE", v_order[0])

        # Mutation 4: GeometryReader regression
        mut_geo = optional_good.replace("Color.clear", "GeometryReader { _ in Color.clear }")
        v_geo = INV._find_phone_header_viewport_violations(mut_geo)
        self.assertEqual(len(v_geo), 1, v_geo)
        self.assertIn("GeometryReader", v_geo[0])

    def test_core_memory_mcp_schema_guard_is_falsifiable(self) -> None:
        real_src = (ROOT / "Apps/MacApp/Runtime/backends/agy/mcp_bridge.py").read_text(encoding="utf-8")
        self.assertEqual(INV._find_core_memory_mcp_schema_violations(real_src), [])

        good_mcp = """
TOOLS = [
    {
        "name": "momo_update_core_memory",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["add", "patch", "remove"]},
                "operations": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "action": {"type": "string", "enum": ["add", "patch", "remove"]},
                        },
                    },
                },
            },
        },
    }
]
"""
        self.assertEqual(INV._find_core_memory_mcp_schema_violations(good_mcp), [])
        bad_nested = good_mcp.replace(
            '"action": {"type": "string", "enum": ["add", "patch", "remove"]},\n                        }',
            '"action": {"type": "string", "enum": ["add", "remove"]},\n                        }',
        )
        v_nested = INV._find_core_memory_mcp_schema_violations(bad_nested)
        self.assertEqual(len(v_nested), 1, v_nested)
        self.assertIn("operations.items.properties.action.enum", v_nested[0])

    def test_architecture_invariant_helpers_are_wired_tested_and_ratcheted(self) -> None:
        """Enforce CODING_STANDARDS.md §6 mechanically: every `_find_*_violations` helper must be
        wired into `main()` and exercised in this test module, and inline raw-substring `check("..." in ...)`
        calls in `main()` must not grow beyond the frozen legacy baseline.
        """
        inv_path = ROOT / "Tests/Support/check-architecture-invariants.py"
        inv_src = inv_path.read_text(encoding="utf-8")
        test_src = Path(__file__).read_text(encoding="utf-8")
        tree = ast.parse(inv_src, filename=str(inv_path))

        helpers = [
            node.name
            for node in tree.body
            if isinstance(node, ast.FunctionDef)
            and node.name.startswith("_find_")
            and node.name.endswith("_violations")
        ]
        self.assertGreaterEqual(len(helpers), 25)

        main_fn = next(
            node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main"
        )
        main_calls = {
            node.func.id
            for node in ast.walk(main_fn)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        }
        unwired = [name for name in helpers if name not in main_calls]
        self.assertEqual(unwired, [], f"Unwired invariant helper(s) in check-architecture-invariants.py: {unwired}")

        test_tree = ast.parse(test_src, filename=str(Path(__file__)))
        tested_attrs = {
            node.attr
            for node in ast.walk(test_tree)
            if isinstance(node, ast.Attribute)
        }
        untested = [name for name in helpers if name not in tested_attrs]
        self.assertEqual(
            untested,
            [],
            f"Invariant helper(s) missing falsifiable mutation tests in test_architecture_invariants.py: {untested}",
        )

        # Ratchet legacy whole-file substring `check("..." in ...)` calls in `main()`:
        # new invariants must be implemented as testable `_find_*_violations(...)` helpers (CODING_STANDARDS.md §6).
        raw_substring_checks = 0
        for node in ast.walk(main_fn):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "check"
                and node.args
            ):
                has_str_in = any(
                    isinstance(cmp_node, ast.Compare)
                    and any(isinstance(op, (ast.In, ast.NotIn)) for op in cmp_node.ops)
                    and isinstance(cmp_node.left, ast.Constant)
                    and isinstance(cmp_node.left.value, str)
                    for cmp_node in ast.walk(node.args[0])
                )
                if has_str_in:
                    raw_substring_checks += 1
        self.assertLessEqual(
            raw_substring_checks,
            192,
            f"main() has {raw_substring_checks} inline raw-substring check() calls (frozen baseline: 192). "
            "Write new architecture invariants as testable `_find_*_violations(...)` helpers with mutation tests "
            "per CODING_STANDARDS.md §6 instead of appending whole-file substring checks.",
        )


if __name__ == "__main__":
    unittest.main()
