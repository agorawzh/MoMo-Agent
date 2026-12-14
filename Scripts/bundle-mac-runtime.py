#!/usr/bin/env python3
"""Embed a clean, locked Python + Node.js + SuperAgent runtime into a built Mac app before its final signing.

Run with uv run --no-project python Scripts/bundle-mac-runtime.py --help.
Both --python-home and --node-home must be relocatable standalone distributions for the host architecture.
Never reads an installed MoMo data directory or copies a user's virtualenv/node_modules.
"""
from __future__ import annotations
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import platform
import plistlib
import shutil
import stat
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
MAGICS = {bytes.fromhex(x) for x in ('feedface', 'cefaedfe', 'feedfacf', 'cffaedfe', 'cafebabe', 'bebafeca', 'cafebabf', 'bfbafeca')}
EXCLUDED = {
    'tests', 'website', 'apps', 'ui', 'ui-tui', 'docs', 'contributors', '.github',
    '__pycache__', '.venv', 'node_modules',
    # Unused upstream Hermes directories not imported by MoMo's Mac runtime.
    'optional-skills', 'locales', 'skills', 'web', 'scripts', 'plugin-catalog',
    'tui_gateway', 'evals', 'acp_adapter', 'cron', 'docker', 'benchmarks',
    'examples', 'assets',
}
EXCLUDED_HERMES_PLUGINS = {
    'platforms', 'hermes-achievements', 'kanban', 'google_meet',
    'teams_pipeline', 'video_gen', 'dashboard_auth', 'browser',
    'security-guidance', 'disk-cleanup', 'cron_providers',
    'computer_use', 'context_engine', 'memory', 'image_gen',
}
RETIRED_ENTRY_POINTS = {'cli.py', 'run_agent.py', 'gateway/run.py', 'hermes_cli/main.py', 'uv.lock'}


def run(*args, **kwargs):
    return subprocess.run([str(a) for a in args], check=True, **kwargs)


def copy_sources(destination: Path) -> None:
    paths = run('git', '-C', ROOT, 'ls-files', '-z', 'Apps/MacApp/Runtime', 'Apps/MacApp/Access',
                'Apps/MacApp/Context', 'Vendor/HermesAgent', 'Vendor/HermesAgent.UPSTREAM.json',
                'Vendor/SuperAgent', 'Vendor/SuperAgent.UPSTREAM.json', capture_output=True).stdout
    for raw in paths.split(b'\0'):
        if not raw:
            continue
        relative = Path(os.fsdecode(raw))
        if relative.parts[:2] == ('Vendor', 'HermesAgent'):
            upstream_path = relative.relative_to('Vendor/HermesAgent')
            if (upstream_path.as_posix() in RETIRED_ENTRY_POINTS
                    or any(p in EXCLUDED for p in upstream_path.parts)
                    or (len(upstream_path.parts) >= 2
                        and upstream_path.parts[0] == 'plugins'
                        and upstream_path.parts[1] in EXCLUDED_HERMES_PLUGINS)):
                continue
        source = ROOT / relative
        if source.name == '.env' or source.is_symlink():
            raise ValueError(f'Unexpected runtime source: {relative}')
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def bundle_node_and_superagent(stage: Path, node_home: Path) -> dict:
    node_src = node_home / 'bin/node'
    if not os.access(node_src, os.X_OK):
        raise ValueError(f'Expected executable Node.js binary at {node_src}')
    node_probe = json.loads(
        run(node_src, '-e', 'console.log(JSON.stringify([process.version, process.arch, process.platform]))',
            capture_output=True, text=True).stdout
    )
    major = int(str(node_probe[0]).lstrip('v').split('.')[0])
    expected_arch = 'arm64' if platform.machine() == 'arm64' else 'x64'
    if major < 22 or node_probe[1] != expected_arch or node_probe[2] != 'darwin':
        raise ValueError(f'Expected standalone macOS {expected_arch} Node.js >=22, got {node_probe}')

    # Verify the input Node binary has no Homebrew/local shared-library dependencies.
    node_libs = [line.strip().split(' (')[0]
                 for line in run('otool', '-L', node_src, capture_output=True, text=True).stdout.splitlines()
                 if line.startswith('\t')]
    for lib in node_libs:
        if lib.startswith('/') and not lib.startswith(('/usr/lib/', '/System/Library/')):
            raise ValueError(f'Node binary must be standalone (found external library {lib})')

    node_bin_dir = stage / 'node/bin'
    node_bin_dir.mkdir(parents=True, exist_ok=True)
    bundled_node = node_bin_dir / 'node'
    shutil.copy2(node_src, bundled_node)
    bundled_node.chmod(0o755)

    pnpm = shutil.which('pnpm')
    if pnpm is None:
        raise ValueError('pnpm is required on the build machine to bundle SuperAgent')

    superagent_mod = load_module('bundle_superagent_runtime', stage / 'Apps/MacApp/Runtime/superagent_runtime.py')
    sa_fingerprint = superagent_mod.superagent_fingerprint()
    dsh_version = sa_fingerprint['dsh_version']

    sa_stage = stage / 'superagent'
    stub_dir = sa_stage / 'stubs/libreoffice-kit'
    stub_dir.mkdir(parents=True, exist_ok=True)
    (stub_dir / 'package.json').write_text(
        json.dumps({'name': '@deepseek-ai/libreoffice-kit', 'version': '0.1.5', 'main': 'index.js'}, indent=2) + '\n',
        encoding='utf-8',
    )
    (stub_dir / 'index.js').write_text('module.exports = {};\n', encoding='utf-8')

    manifest = {
        'name': 'momo-superagent-runner',
        'packageManager': 'pnpm@10.33.0',
        'private': True,
        'type': 'module',
        'dependencies': {
            '@deepseek-ai/dsh': dsh_version,
            '@deepseek-ai/dsh-base': dsh_version,
            '@deepseek-ai/dsh-web-app': dsh_version,
            'dsh-superagent': 'file:../Vendor/SuperAgent',
        },
        'pnpm': {
            'overrides': {
                '@deepseek-ai/libreoffice-kit': 'file:./stubs/libreoffice-kit',
            },
            'onlyBuiltDependencies': [
                'better-sqlite3',
                'esbuild',
                'sharp',
            ],
        },
    }
    (sa_stage / 'package.json').write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
    # Hoist flat into node_modules with no .pnpm virtual store or build-time NODE_PATH leaks.
    (sa_stage / '.npmrc').write_text(
        'node-linker=hoisted\nshamefully-hoist=true\nauto-install-peers=true\nmanage-package-manager-versions=false\n',
        encoding='utf-8',
    )

    install_env = {
        key: os.environ[key]
        for key in ('HOME', 'USER', 'TMPDIR', 'LANG', 'LC_ALL',
                    'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY',
                    'http_proxy', 'https_proxy', 'all_proxy', 'no_proxy',
                    'SSL_CERT_FILE', 'SSL_CERT_DIR', 'NPM_CONFIG_REGISTRY')
        if key in os.environ
    }
    pnpm_dir = str(Path(pnpm).parent)
    install_env['PATH'] = f'{node_bin_dir}:{pnpm_dir}:/usr/bin:/bin:/usr/sbin:/sbin'
    install_env['CI'] = 'true'
    install_env['NODE_USE_ENV_PROXY'] = '1'
    install_env['npm_config_manage_package_manager_versions'] = 'false'
    run(pnpm, 'install', '--prefer-offline', '--no-frozen-lockfile', cwd=sa_stage, env=install_env)

    # Ensure dsh-superagent inside node_modules is a real directory (not an external symlink)
    # so Node ESM resolution always walks up into superagent/node_modules.
    nm_superagent = sa_stage / 'node_modules/dsh-superagent'
    if nm_superagent.is_symlink():
        target_dir = nm_superagent.resolve()
        nm_superagent.unlink()
        shutil.copytree(target_dir, nm_superagent, symlinks=False, ignore=shutil.ignore_patterns('node_modules', '.git'))

    # Replace pnpm's .bin wrappers (which can embed absolute build-time paths) with a clean
    # relocatable dsh launcher pinned directly to the bundled Node.js binary.
    bin_dir = sa_stage / 'node_modules/.bin'
    if bin_dir.exists():
        shutil.rmtree(bin_dir)
    bin_dir.mkdir(parents=True, exist_ok=True)
    dsh_entry = sa_stage / 'node_modules/@deepseek-ai/dsh/lib/bin.js'
    if not dsh_entry.is_file():
        raise FileNotFoundError(f'Missing installed dsh entrypoint: {dsh_entry}')
    dsh_bin = bin_dir / 'dsh'
    dsh_bin.write_text(
        '#!/bin/sh\n'
        'basedir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)\n'
        'exec "$basedir/../../../node/bin/node" "$basedir/../@deepseek-ai/dsh/lib/bin.js" "$@"\n',
        encoding='utf-8',
    )
    dsh_bin.chmod(0o755)

    # Prune build-only artifacts, source maps, and non-host platform prebuilds to keep the DMG compact.
    host_prebuild = 'darwin-arm64' if platform.machine() == 'arm64' else 'darwin-x64'
    node_pty_prebuilds = sa_stage / 'node_modules/node-pty/prebuilds'
    if node_pty_prebuilds.is_dir():
        for entry in node_pty_prebuilds.iterdir():
            if entry.is_dir() and entry.name != host_prebuild:
                shutil.rmtree(entry, ignore_errors=True)
    for path in list((sa_stage / 'node_modules').rglob('*')):
        if path.is_symlink():
            continue
        if path.is_file() and path.name.endswith(('.js.map', '.mjs.map', '.cjs.map', '.d.ts.map', '.css.map')):
            path.unlink()
        elif path.is_dir() and path.name == 'obj.target':
            shutil.rmtree(path, ignore_errors=True)
    (sa_stage / 'pnpm-lock.yaml').unlink(missing_ok=True)
    (sa_stage / 'node_modules/.modules.yaml').unlink(missing_ok=True)

    prepared_record = {k: v for k, v in sa_fingerprint.items() if k != 'source'}
    (sa_stage / 'prepared.json').write_text(json.dumps(prepared_record, indent=2) + '\n', encoding='utf-8')

    return {
        'node_version': str(node_probe[0]),
        'node_binary_sha256': hashlib.sha256(bundled_node.read_bytes()).hexdigest(),
        'superagent': prepared_record,
    }


def bundle(app: Path, python_home: Path, node_home: Path, identity: str) -> None:
    target = app / 'Contents/Resources/AgentRuntime'
    if target.exists():
        raise FileExistsError(target)
    interpreter = python_home / 'bin/python3.14'
    probe = json.loads(run(interpreter, '-I', '-c', 'import sys,platform,json,sqlite3;print(json.dumps([sys.version_info[:2],platform.machine(),sys.base_prefix,sqlite3.sqlite_version_info]))', capture_output=True, text=True).stdout)
    if probe[:2] != [[3, 14], platform.machine()] or Path(probe[2]).resolve() != python_home.resolve():
        raise ValueError('Expected a standalone Python 3.14 for the build host architecture')
    if tuple(probe[3]) < (3, 51, 3):
        raise ValueError('Standalone Python must include SQLite 3.51.3 or newer')
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='momo-runtime-build-', dir=target.parent) as temp:
        stage = Path(temp) / 'AgentRuntime'
        stage.mkdir()
        copy_sources(stage)
        shutil.copytree(python_home, stage / 'python', symlinks=True, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        uv = shutil.which('uv')
        if uv is None:
            raise ValueError('uv is required on the build machine')
        venv = Path(temp) / 'venv'
        run(uv, 'venv', '--python', interpreter, venv)
        executable = venv / 'bin/python'
        run(uv, 'pip', 'install', '--python', executable, '--no-deps', '--require-hashes', '-r', ROOT / 'Apps/MacApp/Runtime/requirements.lock')
        run(uv, 'pip', 'check', '--python', executable)
        sites = list((venv / 'lib').glob('python*/site-packages'))
        if len(sites) != 1:
            raise ValueError('Expected one dependency site-packages directory')
        site = stage / 'python/lib/python3.14/site-packages'
        shutil.rmtree(site)
        shutil.copytree(sites[0], site, symlinks=True, ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '_virtualenv.*'))
        # Entry point scripts from the build venv contain absolute paths; the app
        # starts Python modules directly and never ships these build-time wrappers.
        for path in (stage / 'python/bin').iterdir():
            if path.name not in {'python', 'python3', 'python3.14'}:
                path.unlink()

        node_info = bundle_node_and_superagent(stage, node_home)

        module = load_module('bundle_runtime', stage / 'Apps/MacApp/Runtime/momo_agent.py')
        dependencies = module.fingerprint()
        dependencies.pop('source')
        manifest = {
            'schema_version': 1,
            'architecture': platform.machine(),
            'dependencies': dependencies,
            'sqlite_version': '.'.join(map(str, probe[3])),
            'python_version': run(interpreter, '--version', capture_output=True, text=True).stdout.strip(),
            'python_binary_sha256': hashlib.sha256(interpreter.read_bytes()).hexdigest(),
            **node_info,
        }
        (stage / 'runtime-manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')

        python_stage = stage / 'python'
        for path in stage.rglob('*'):
            if path.is_symlink():
                if not path.resolve().is_relative_to(stage.resolve()):
                    raise ValueError(f'External symlink in runtime: {path.relative_to(stage)}')
            elif path.is_file():
                with path.open('rb') as f:
                    macho = f.read(4) in MAGICS
                if macho:
                    # Make read-only prebuilt Mach-O files writable before install_name_tool / codesign.
                    mode = path.stat().st_mode
                    if not (mode & stat.S_IWUSR):
                        path.chmod(mode | stat.S_IWUSR)
                    # uv gives standalone libpython an absolute install ID.
                    # Rewrite only references into the supplied Python tree.
                    if path.suffix == '.dylib' and path.is_relative_to(python_stage):
                        run('install_name_tool', '-id', '@rpath/' + path.name, path)
                    libraries = [line for line in run('otool', '-L', path, capture_output=True, text=True).stdout.splitlines() if line.startswith('\t')]
                    for line in libraries:
                        lib = line.strip().split(' (')[0]
                        if lib.startswith(str(python_home) + '/'):
                            local = python_stage / Path(lib).relative_to(python_home)
                            run('install_name_tool', '-change', lib, '@loader_path/' + os.path.relpath(local, path.parent), path)
                    libraries = [line for line in run('otool', '-L', path, capture_output=True, text=True).stdout.splitlines() if line.startswith('\t')]
                    for line in libraries:
                        lib = line.strip().split(' (')[0]
                        if lib.startswith('/') and not lib.startswith(('/usr/lib/', '/System/Library/')):
                            raise ValueError(f'External library {lib} in {path.relative_to(stage)}')
                    run('codesign', '--force', '--sign', identity, path, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        stage.rename(target)
    # Verify relocation with no user site, no developer PATH, and no downloads.
    env = {'PATH': '/usr/bin:/bin', 'HOME': '/var/empty', 'PYTHONDONTWRITEBYTECODE': '1', 'UV_OFFLINE': '1'}
    run(target / 'python/bin/python3.14', '-I', '-B', '-c',
        'import ssl,sqlite3,aiohttp,aiortc,cryptography,openai,anthropic,mcp; print("Bundled Python imports passed")', env=env)
    run(target / 'superagent/node_modules/.bin/dsh', '--version', env=env)
    run(target / 'node/bin/node', '-e',
        'const { DatabaseSync } = require("node:sqlite"); const db = new DatabaseSync(":memory:"); db.close(); '
        'require("sharp"); require("node-pty"); '
        'import("dsh-superagent").then(m => { if (!m) process.exit(1); console.log("Bundled Node + native addons + dsh-superagent passed"); });',
        cwd=target / 'superagent', env=env)
    info = app / 'Contents/Info.plist'
    values = plistlib.loads(info.read_bytes())
    values.pop('MoMoRepositoryRoot', None)
    info.write_bytes(plistlib.dumps(values, fmt=plistlib.FMT_BINARY))
    run('codesign', '--force', '--sign', identity, '--preserve-metadata=entitlements,requirements,flags,identifier', app)
    run('codesign', '--verify', '--deep', '--strict', app)
    print(json.dumps({'app': str(app), 'runtime_bytes': sum(p.stat().st_size for p in target.rglob('*') if p.is_file()), **manifest}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--app', required=True, type=Path)
    parser.add_argument('--python-home', required=True, type=Path)
    parser.add_argument('--node-home', required=True, type=Path, help='Standalone relocatable macOS Node.js >=22 directory (containing bin/node)')
    parser.add_argument('--sign', required=True, help='Apple Development/Developer ID identity; never ad-hoc for delivery')
    args = parser.parse_args()
    if args.sign == '-':
        parser.error('A stable signing identity is required')
    bundle(args.app.resolve(), args.python_home.resolve(), args.node_home.resolve(), args.sign)
