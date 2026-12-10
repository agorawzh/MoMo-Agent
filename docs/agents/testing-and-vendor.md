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

- **`Packages/MoMoAgentAgentClient`** has no binary vendor dependencies and runs standalone in any worktree:
  ```sh
  swift test --package-path Packages/MoMoAgentAgentClient
  ```
- **`Packages/MoMoAgentKit`** (`MoMoRecordingTests`, `MoMoLinkTests`, `MoMoArchiveTests`, `MoMoContractsTests`) depends on local gitignored XCFrameworks in `Vendor/SherpaOnnx/Binaries` (`ios.xcframework`, `macos.xcframework`). Symlink them from the primary checkout before running `swift test`:
  ```sh
  ln -s <primary-checkout>/Vendor/SherpaOnnx/Binaries Vendor/SherpaOnnx/Binaries
  swift test --package-path Packages/MoMoAgentKit --filter MoMoRecordingTests
  ```
- **Xcode iOS / macOS / watchOS builds** also require gitignored `Vendor/TailscaleKit/Build` (plus `libtailscale*.a` and `libtailscale_ios.h`, or rebuilding via `Vendor/TailscaleKit/Makefile`) and `Models` when bundling ASR weights. Symlink `Vendor/TailscaleKit/Build` and `Models` from the primary checkout as needed (`Vendor/SherpaOnnx/.gitignore`, `Vendor/TailscaleKit/.gitignore`, and root `.gitignore` ignore both directories and symlinks).
- **Clean up before finishing**: remove temporary symlinks and SPM `.build` / `DerivedData` directories inside temporary worktrees once verification completes.
