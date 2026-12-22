# Testing & Worktree Guide

Unwritten environment conventions for running Python, Swift, and `Vendor/SuperAgent` tests cleanly from fresh git worktrees.

## Python `Tests/AgentRuntime/` Suite

Run the unified CI test suite (or any targeted unittest subset) via:

```sh
python3 -B Tests/Support/run-agent-runtime-tests.py
python3 -B Tests/Support/run-agent-runtime-tests.py Tests/AgentRuntime/test_superagent_runtime.py -k <pattern>
```

- Auto-selects an interpreter with `aiohttp` installed (active Python on CI/venv, or `~/Library/Application Support/MoMoAgent/Agent/runtime/venv/bin/python3` on macOS; override via `MOMO_TEST_PYTHON`).
- Sets `PYTHONDONTWRITEBYTECODE=1` and `-B` so test runs stay free of `__pycache__` clutter.
- Keep `Tests/Support/run-agent-runtime-tests.py` as the single source of truth for CI test coverage (`.github/workflows/ci.yml` delegates to it).

## Web Chat Renderer & Brand Motion (`node`)

Run the zero-dependency Node.js tests covering `Apps/iPhoneApp/Features/Assistant/Rendering/Web/` (`vendor/marked.js`, `chat-core.js`, `chat-localization.js`, `brand-motion.js`, and the `chat.js` raw-HTML / `momo-choices` parser boundary) via:

```sh
node Tests/Support/chat-renderer-core.test.cjs
node Tests/Support/chat-localization.test.cjs
node Tests/Support/brand-motion.test.cjs
```

- Runs in `<0.3s` with no build step or package install, and executes in `.github/workflows/ci.yml` alongside `Vendor/SuperAgent`.

## `Vendor/SuperAgent` in a Fresh Worktree

1. **Install dependencies offline** (avoids network fetches and finishes in ~1s from the local pnpm store):
   ```sh
   pnpm --dir Vendor/SuperAgent install --frozen-lockfile --offline
   ```
2. **Run full checks and rebuild `lib/`**:
   ```sh
   pnpm --dir Vendor/SuperAgent check
   ```
   - Enforces `tsc --noEmit`, all Vitest specs (including `tests/docs.spec.ts` → `docs/007-architecture.md` module/test tables, `tests/class-docs.spec.ts` → JSDoc on classes, and `tests/locales.spec.ts` → localized `HealthBoard` keys), and `tsdown` bundle output in `Vendor/SuperAgent/lib/`.
   - `Apps/MacApp/Runtime/superagent_runtime.py::superagent_fingerprint()` hashes `Vendor/SuperAgent/lib/index.js`; always commit the rebuilt `lib/*.js` bundle when modifying `src/`.
   - If `tsdown` reorders union keys inside untouched `Vendor/SuperAgent/lib/*.d.ts` files, restore those untouched `.d.ts` files (`git checkout -- Vendor/SuperAgent/lib/<untouched>.d.ts`) to keep diffs clean.
3. **Record local patches**: append a concise entry to `Vendor/SuperAgent.UPSTREAM.json` (`local_patches`) describing the change and validation.
4. **Clean up before finishing**: remove `Vendor/SuperAgent/node_modules` inside temporary worktrees once verification completes.

## Swift Packages & App Builds in a Fresh Worktree

- **`Packages/MoMoAgentAgentClient`** runs standalone without local symlinks, though `Package.swift` resolves `stasel/WebRTC` (`155.0.0`, ~45 MB binary XCFramework). Pass `--cache-path` when running across multiple worktrees to reuse downloaded SwiftPM artifacts:
  ```sh
  swift test --package-path Packages/MoMoAgentAgentClient --cache-path ~/Library/Caches/org.swift.swiftpm
  ```
- **`Packages/MoMoAgentKit`** (`MoMoRecordingTests`, `MoMoLinkTests`, `MoMoArchiveTests`, `MoMoContractsTests`) depends on local gitignored XCFrameworks in `Vendor/SherpaOnnx/Binaries` (`ios.xcframework`, `macos.xcframework`). Symlink them from the primary checkout before running `swift test`:
  ```sh
  ln -s <primary-checkout>/Vendor/SherpaOnnx/Binaries Vendor/SherpaOnnx/Binaries
  swift test --package-path Packages/MoMoAgentKit --filter MoMoRecordingTests
  ```
- **Tailnet lifecycle & transport recovery (`EmbeddedTailnet` / `EmbeddedTailnetTransport`)** runs standalone against an offline `TailscaleKit` SDK double inside a self-cleaning temp directory:
  ```sh
  python3 -B Tests/Support/test-tailnet-recovery.py
  ```
- **Standalone macOS Desktop checks (`Tests/MacDesktop/`)** compile and run inside a self-cleaning temp scratch directory (reusing SwiftPM cache, leaving zero `.build` artifacts):
  ```sh
  python3 -B Tests/Support/run-mac-desktop-checks.py
  python3 -B Tests/Support/run-mac-desktop-checks.py DesktopAudioTimelineChecks
  ```
  (`DesktopTranscriptSelectionChecks.swift` uses `@testable import MoMo_Agent` and requires a full Xcode `MoMoAgentMac` build.)
- **Xcode iOS / macOS / watchOS builds** also require gitignored `Vendor/TailscaleKit/Build` (plus `libtailscale*.a` and `libtailscale_ios.h`, or rebuilding via `Vendor/TailscaleKit/Makefile`) and `Models` when bundling ASR weights. Symlink `Vendor/TailscaleKit/Build` and `Models` from the primary checkout as needed (`Vendor/SherpaOnnx/.gitignore`, `Vendor/TailscaleKit/.gitignore`, and root `.gitignore` ignore both directories and symlinks). If a symlinked `Vendor/TailscaleKit/Build/TailscaleKit.xcframework` is older than `Vendor/TailscaleKit/swift/` (e.g. missing newly added APIs like `TailscaleNode.create`), rebuild it via `make -C Vendor/TailscaleKit` rather than debugging Swift call sites.
- **Compile `[test]`-only Xcode targets (`build-for-testing`)**: `project.yml` binds `MoMoAgentIntegrationTests`, `MoMoAgentUITests`, `MoMoAgentWatchIntegrationTests`, and `MoMoAgentWatchUITests` strictly to `[test]`, so plain `xcodebuild -scheme MoMoAgent build` skips them. Whenever changing app-layer types, stored properties, or memberwise initializers under `Apps/iPhoneApp/` or `Apps/WatchApp/`, run `xcodebuild -scheme MoMoAgent ... build-for-testing` (or grep `Tests/iPhoneIntegrationTests/` and `Tests/WatchIntegrationTests/` for call sites).
- **Keep `-derivedDataPath` and `--scratch-path` out of `/tmp`**: macOS symlinks `/tmp -> /private/tmp`, which breaks SwiftPM `onnxruntime-libs` XCFramework extraction (`Paths differ`). Stage temporary `DerivedData` under `~/Library/Caches/...` and delete it once verification finishes.
- **Local Xcode 27.0 vs CI Release Xcode 26.6 skew**: CI releases build on `macos-26` with Xcode 26.6 (Swift 6.2), where structs with plain `private var` stored properties synthesize a `private` memberwise `init` even when defaulted (unlike Xcode 27.0+). `Tests/Support/check-architecture-invariants.py` catches this statically on pre-push and Linux CI.
- **Clean up before finishing**: remove temporary symlinks and SPM `.build` / `DerivedData` directories inside temporary worktrees once verification completes.

## Android Client (`Apps/AndroidApp/`)

- Runs JVM unit tests and Android Lint via Gradle (JDK 17 + Android SDK required locally; automated on `ubuntu-latest` by `.github/workflows/android-ci.yml` for changes to `Apps/AndroidApp/**` or `Apps/MacApp/Access/relay_crypto.py`):
  ```sh
  Apps/AndroidApp/gradlew -p Apps/AndroidApp :app:testDebugUnitTest :app:lintDebug
  ```
- Static Android invariants (Release cleartext/redirect guard, `strings.xml` multi-locale key/placeholder parity, `onRenderProcessGone` Compose `key(...)` remounting, JS-bridge teardown & `evaluateJavascript` U+2028/U+2029 escaping, `markdown-document.js` `momoagent://` URI allowlist parity, and client `RelayTransport.kt` attachment body-limit parity when present) run with zero SDK dependencies via `python3 -B Tests/Support/check-architecture-invariants.py`.
