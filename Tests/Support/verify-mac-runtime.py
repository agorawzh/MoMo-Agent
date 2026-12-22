"""Check the bundled DeepSeek Harness payload, Node.js, and Python services without network or developer tools."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import plistlib
import subprocess
import tempfile

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('app', type=Path)
args = parser.parse_args()
app = args.app.resolve()
root = app / 'Contents/Resources/AgentRuntime'
python = root / 'python/bin/python3.14'
node = root / 'node/bin/node'
dsh = root / 'superagent/node_modules/.bin/dsh'
script = root / 'Apps/MacApp/Runtime/momo_agent.py'
info = plistlib.loads((app / 'Contents/Info.plist').read_bytes())
assert 'MoMoRepositoryRoot' not in info
assert not (root / 'Vendor/HermesAgent').exists()
assert not (root / 'Vendor/HermesAgent.UPSTREAM.json').exists()
assert not (script.parent / 'personal_agent.py').exists()
assert os.access(node, os.X_OK), f'Missing bundled Node binary: {node}'
assert os.access(dsh, os.X_OK), f'Missing bundled dsh binary: {dsh}'
subprocess.run(['codesign', '--verify', '--deep', '--strict', str(app)], check=True)
# Deny network and all known developer sources/interpreters for this process.
blocked = [str(Path(__file__).resolve().parents[2]), '/opt/homebrew', '/usr/local',
           str(Path.home() / '.local/share/uv'),
           str(Path.home() / 'Library/pnpm'),
           str(Path.home() / '.local/share/pnpm'),
           str(Path.home() / 'Library/Application Support/MoMoAgent/Agent/runtime/tools'),
           str(Path.home() / 'Workspace/MoMo-Agent/Apps'),
           str(Path.home() / 'Workspace/MoMo-Agent/Vendor')]
profile = '(version 1)(allow default)(deny network*)' + ''.join(
    '(deny file-read* (subpath ' + json.dumps(p) + '))' for p in blocked if not root.is_relative_to(p))
with tempfile.TemporaryDirectory(prefix='momo-cold-setup-') as temp:
    home = Path(temp)
    data = home / 'Agent'
    environment = {'HOME': str(home), 'PATH': '/usr/bin:/bin', 'UV_OFFLINE': '1', 'TMPDIR': temp,
                   'PYTHONDONTWRITEBYTECODE': '1', 'LC_ALL': 'en_US.UTF-8'}
    prefix = ['/usr/bin/sandbox-exec', '-p', profile, str(python), '-I', '-B']
    def run(*arguments, capture=False):
        return subprocess.run(prefix + list(arguments), env=environment, cwd=temp, check=True,
                              stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                              text=capture, timeout=90)
    run(str(script), 'init', '--data-dir', str(data), '--port', '19870')
    prep_out = run(str(script), 'prepare', '--data-dir', str(data), '--progress', capture=True).stdout
    assert 'MOMO_PREPARE ready' in prep_out, f'Unexpected prepare output: {prep_out!r}'
    run('-c', 'import sys; sys.path.insert(0, ' + repr(str(script.parent)) +
        '); from superagent_runtime import superagent_fingerprint, bundled_node, bundled_superagent_dir, prepared_dsh_binary; '
        'assert superagent_fingerprint()["bundle_sha256"]; '
        'assert bundled_node() is not None; '
        'assert bundled_superagent_dir() is not None; '
        'assert prepared_dsh_binary(__import__("pathlib").Path(sys.argv[1])).is_relative_to(__import__("pathlib").Path(sys.argv[2]))',
        str(data), str(root))
    # Verify bundled dsh CLI and native Node addons execute strictly inside the offline, no-Homebrew sandbox.
    dsh_version = subprocess.run(
        ['/usr/bin/sandbox-exec', '-p', profile, str(dsh), '--version'],
        env=environment, cwd=temp, check=True, stdout=subprocess.PIPE, text=True, timeout=60,
    ).stdout.strip()
    assert dsh_version, 'Bundled dsh --version produced empty output'
    subprocess.run(
        ['/usr/bin/sandbox-exec', '-p', profile, str(node), '-e',
         'const { DatabaseSync } = require("node:sqlite"); const db = new DatabaseSync(":memory:"); db.close(); '
         'require("sharp"); require("node-pty"); '
         'import("dsh-superagent").then(m => { if (!m) process.exit(1); });'],
        env=environment, cwd=str(root / 'superagent'), check=True, stdout=subprocess.DEVNULL, timeout=60,
    )
    before = {str(p.relative_to(data)): hashlib.sha256(p.read_bytes()).hexdigest()
              for p in data.rglob('*') if p.is_file()}
    run('-c', 'import sys; from pathlib import Path; sys.path.insert(0, ' + repr(str(script.parent)) +
        '); from momo_agent import prepared_python; assert prepared_python(Path(sys.argv[1])) == Path(sys.executable)', str(data))
    run(str(root / 'Apps/MacApp/Access/access_server.py'), '--help')
    run('-c', 'import ssl,sqlite3,aiohttp,aiortc,cryptography,openai,anthropic,mcp,requests; assert sqlite3.sqlite_version_info >= (3,51,3)')
    run('-c', 'import sys; sys.path.insert(0, ' + repr(str(script.parent)) +
        '); import web_search; assert web_search.KEYLESS_VENDORS == ("parallel", "exa", "keenable")')
    run('-c', 'import sys; sys.path.insert(0, ' + repr(str(script.parent)) +
        '); from superagent_gateway import run_superagent_gateway')
    after = {str(p.relative_to(data)): hashlib.sha256(p.read_bytes()).hexdigest()
             for p in data.rglob('*') if p.is_file()}
    assert before == after, 'Setup altered existing identity or config'
    # Looking up the model may create a provider config backup. Existing files must stay intact.
    run(str(script.with_name('model_setup.py')), 'status', '--provider', 'codex', '--data-dir', str(data))
    run(str(script.with_name('model_setup.py')), 'status', '--provider', 'claude', '--data-dir', str(data))
    run(str(script.with_name('momo_cli.py')), '--help')
    assert all(hashlib.sha256((data / name).read_bytes()).hexdigest() == digest
               for name, digest in before.items()), 'Model lookup altered existing identity or config'
    assert not (data / 'runtime/venv').exists(), 'Setup rebuilt a user Python environment'
    assert not (data / 'runtime/superagent').exists(), 'Setup rebuilt a user SuperAgent environment'
subprocess.run(['codesign', '--verify', '--deep', '--strict', str(app)], check=True)
print(json.dumps({'version': info['CFBundleShortVersionString'], 'build': info['CFBundleVersion'],
                  'bundled_python_verified_offline': True,
                  'bundled_node_and_superagent_verified_offline': True,
                  'dsh_version': dsh_version,
                  'superagent_payload_verified': True,
                  'identity_preserved_on_repeat': True, 'bundle_signature_preserved': True}))
