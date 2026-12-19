"""Self-verification unit tests for structural guardrail helpers in check-architecture-invariants.py.

Ensures static architecture checkers remain falsifiable by testing both synthetic buggy
mutations (must go RED) and compliant code (must stay GREEN).
"""
from __future__ import annotations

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


if __name__ == "__main__":
    unittest.main()
