#!/usr/bin/env python3
"""Fast static architecture guardrail checks derived from CODING_STANDARDS.md.

Runs in <100ms with zero external dependencies. Intended for local verification and CI.
"""
from __future__ import annotations

import ast
from pathlib import Path
import re
import sys
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[2]
FAILURES: list[str] = []


def read(rel: str) -> str:
    path = ROOT / rel
    if not path.exists():
        FAILURES.append(f"Missing expected file: {rel}")
        return ""
    return path.read_text(encoding="utf-8")


def _extract_brace_block(source: str, open_brace_idx: int) -> tuple[str, int] | None:
    """Return `(block_text, close_brace_idx)` starting at `{`, skipping comments and strings."""
    if open_brace_idx < 0 or open_brace_idx >= len(source) or source[open_brace_idx] != "{":
        return None
    depth = 0
    i = open_brace_idx
    n = len(source)
    while i < n:
        ch = source[i]
        if ch == "/" and i + 1 < n and source[i + 1] == "/":
            nl = source.find("\n", i + 2)
            i = n if nl == -1 else nl + 1
            continue
        if ch == "/" and i + 1 < n and source[i + 1] == "*":
            end = source.find("*/", i + 2)
            i = n if end == -1 else end + 2
            continue
        if ch == '"':
            i += 1
            while i < n:
                if source[i] == "\\":
                    i += 2
                    continue
                if source[i] == '"':
                    i += 1
                    break
                i += 1
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return source[open_brace_idx : i + 1], i
        i += 1
    return None


def _phone_notifications_open_restores_final_target(source: str) -> bool:
    """Verify PhoneNotifications.open(_:) restores route.pending for kind == \"final\" taps too."""
    open_match = re.search(r"\bfunc\s+open\s*\([^)]*\)\s*\{", source)
    if not open_match:
        return False
    extracted = _extract_brace_block(source, open_match.end() - 1)
    if not extracted:
        return False
    open_body, _ = extracted
    final_match = re.search(r'\bif\s+[^\n{]*target\.kind\s*==\s*"final"[^\n{]*\{', open_body)
    if not final_match:
        return "restoreTarget()" in open_body
    final_extracted = _extract_brace_block(open_body, final_match.end() - 1)
    if not final_extracted:
        return False
    final_branch, final_end = final_extracted
    rest = open_body[final_end + 1 :]
    else_match = re.match(r"\s*else\s*\{", rest)
    if not else_match:
        return "restoreTarget()" in open_body
    else_extracted = _extract_brace_block(rest, else_match.end() - 1)
    if not else_extracted:
        return False
    _, else_end = else_extracted
    after_if_else = rest[else_end + 1 :]
    return "restoreTarget()" in final_branch or "restoreTarget()" in after_if_else


def _find_android_cleartext_guard_violations(network_security_xml: str, agent_api_kt: str) -> list[str]:
    """Require network-level cleartext guard + disabled redirects if Release XML allows cleartext."""
    try:
        root = ET.fromstring(network_security_xml)
    except ET.ParseError as exc:
        return [f"network_security_config.xml: invalid XML ({exc})"]
    base_cfg = root.find("base-config")
    cleartext_permitted = (
        base_cfg is not None
        and base_cfg.attrib.get("cleartextTrafficPermitted", "false").lower() == "true"
    )
    if not cleartext_permitted:
        return []
    violations: list[str] = []
    if ".addNetworkInterceptor(" not in agent_api_kt:
        violations.append(
            "AgentApi.kt: Release network_security_config.xml permits cleartext at base-config, "
            "so cleartext guard must be registered via .addNetworkInterceptor(...) (not application-level .addInterceptor)"
        )
    if ".followRedirects(false)" not in agent_api_kt or ".followSslRedirects(false)" not in agent_api_kt:
        violations.append(
            "AgentApi.kt: Release network_security_config.xml permits cleartext at base-config, "
            "so OkHttpClient must disable .followRedirects(false) and .followSslRedirects(false) to prevent HTTPS->HTTP downgrade"
        )
    return violations


_ANDROID_PRINTF_RE = re.compile(r"%(?:(\d+)\$)?[-+#0 ,(]*\d*(?:\.\d+)?[bBhHsScCdoxXeEfgGaAtT]")


def _find_android_strings_violations(res_root: Path) -> list[str]:
    """Validate XML integrity, duplicate keys, locale parity, printf placeholders, and unquoted edge whitespace."""
    base_path = res_root / "values/strings.xml"
    if not base_path.is_file():
        return [f"Missing Android base strings file: {base_path}"]
    violations: list[str] = []

    def _parse(path: Path) -> dict[str, list[str]] | None:
        rel = str(path.relative_to(res_root.parent))
        try:
            tree = ET.parse(path)
        except ET.ParseError as exc:
            violations.append(f"{rel}: invalid XML ({exc})")
            return None
        entries: dict[str, list[str]] = {}
        for elem in tree.getroot().findall("string"):
            name = elem.attrib.get("name", "")
            if not name:
                violations.append(f"{rel}: <string> missing name attribute")
                continue
            if name in entries:
                violations.append(f"{rel}: duplicate string key '{name}'")
            text = "".join(elem.itertext())
            if text and (text[0].isspace() or text[-1].isspace()) and not (
                text.startswith('"') and text.endswith('"')
            ):
                violations.append(f"{rel}: key '{name}' has unquoted leading/trailing whitespace stripped by AAPT2")
            formatted = elem.attrib.get("formatted", "true").lower() != "false"
            specs = sorted(m.group(0) for m in _ANDROID_PRINTF_RE.finditer(text.replace("%%", ""))) if formatted else []
            entries[name] = specs
        return entries

    base_entries = _parse(base_path)
    if base_entries is None:
        return violations
    for locale_path in sorted(res_root.glob("values-*/strings.xml")):
        rel = str(locale_path.relative_to(res_root.parent))
        locale_entries = _parse(locale_path)
        if locale_entries is None:
            continue
        missing = sorted(set(base_entries) - set(locale_entries))
        extra = sorted(set(locale_entries) - set(base_entries))
        if missing:
            violations.append(f"{rel}: missing {len(missing)} key(s) from values/strings.xml (e.g. {missing[:5]})")
        if extra:
            violations.append(f"{rel}: {len(extra)} extra key(s) absent from values/strings.xml (e.g. {extra[:5]})")
        mismatched = [
            key for key in sorted(set(base_entries) & set(locale_entries))
            if base_entries[key] != locale_entries[key]
        ]
        if mismatched:
            violations.append(f"{rel}: printf placeholder mismatch on {len(mismatched)} key(s) (e.g. {mismatched[:5]})")
    return violations


def _find_android_webview_violations(android_java_root: Path, markdown_doc_js: str) -> list[str]:
    """Verify Android WebView onRenderProcessGone remounts via Compose key() and DOMPurify allows emitted momoagent:// links."""
    violations: list[str] = []
    uri_re_match = re.search(r"ALLOWED_URI_REGEXP\s*:\s*/(.+)/([a-z]*)", markdown_doc_js)
    compiled_uri_re: re.Pattern[str] | None = None
    if uri_re_match:
        pattern_src = uri_re_match.group(1).replace(r"\/", "/")
        flags = re.IGNORECASE if "i" in uri_re_match.group(2) else 0
        try:
            compiled_uri_re = re.compile(pattern_src, flags)
        except re.error as exc:
            violations.append(f"markdown-document.js: failed to compile ALLOWED_URI_REGEXP ({exc})")
    else:
        violations.append("markdown-document.js: missing DOMPurify ALLOWED_URI_REGEXP")

    if not android_java_root.is_dir():
        return violations
    for kt_file in sorted(android_java_root.rglob("*.kt")):
        rel = str(kt_file.relative_to(android_java_root.parent.parent))
        text = kt_file.read_text(encoding="utf-8")
        if "override fun onRenderProcessGone(" in text and not re.search(r"\bkey\s*\(", text):
            violations.append(
                f"{rel}: implements onRenderProcessGone without Compose key(...) remounting (crashed WebViews stay blank)"
            )
        if compiled_uri_re is not None:
            for host in sorted(set(re.findall(r"\]\(momoagent://([a-z0-9_-]+)/", text))):
                probe = f"momoagent://{host}/probe"
                if not compiled_uri_re.search(probe):
                    violations.append(
                        f"{rel}: emits markdown link '{probe}' that markdown-document.js ALLOWED_URI_REGEXP strips"
                    )
    return violations


def check(condition: bool, message: str) -> None:
    if not condition:
        FAILURES.append(message)


_SENSITIVE_DATA_VAR_NAMES = frozenset({
    "data",
    "_data",
    "data_dir",
    "_data_dir",
    "agent_data",
    "_agent_data",
    "momo_data",
    "_momo_data",
})
_SENSITIVE_DATA_ATTR_NAMES = frozenset({"data", "data_dir", "_data", "_data_dir"})


def _ast_references_data_root(node: ast.AST, tainted_vars: frozenset[str] = frozenset()) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and (sub.id in _SENSITIVE_DATA_VAR_NAMES or sub.id in tainted_vars):
            return True
        if isinstance(sub, ast.Attribute) and sub.attr in _SENSITIVE_DATA_ATTR_NAMES:
            return True
    return False


def _extract_assigned_names(target: ast.AST) -> list[str]:
    names: list[str] = []
    if isinstance(target, ast.Name):
        names.append(target.id)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            names.extend(_extract_assigned_names(elt))
    elif isinstance(target, ast.Starred):
        names.extend(_extract_assigned_names(target.value))
    return names


def _walk_without_nested_stmts(node: ast.AST):
    yield node
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.stmt):
            continue
        yield from _walk_without_nested_stmts(child)


def _find_unsafe_add_dir_violations(source: str, rel: str) -> list[str]:
    """AST-based check ensuring `backends/agy/` never passes data roots via `add_dirs=` or `--add-dir`.

    Tracks bare sensitive data-dir names (`data`, `data_dir`, `agent_data`, `momo_data`),
    chained attribute accesses (`self.gateway.data`, `gw.data_dir`), intra-function local
    variable aliases (`dirs = (self.data,); ... add_dirs=dirs`), and raw `--add-dir` flags.
    """
    tree = ast.parse(source, filename=rel)
    docstring_ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                docstring_ids.add(id(first.value))

    violations: list[str] = []
    is_acp_client = rel.endswith("/acp_client.py") or rel == "acp_client.py"

    def _is_add_dirs_target(target: ast.AST) -> bool:
        return (
            (isinstance(target, ast.Name) and target.id in ("add_dirs", "_add_dirs"))
            or (isinstance(target, ast.Attribute) and target.attr in ("add_dirs", "_add_dirs"))
        )

    def _inspect_block(stmts: list[ast.stmt], tainted: set[str]) -> None:
        for idx, stmt in enumerate(stmts):
            if isinstance(stmt, ast.ClassDef):
                _inspect_block(stmt.body, set())
                continue
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                # Inherit outer tainted locals so closures aliasing outer data roots are caught too.
                _inspect_block(stmt.body, set(tainted))
                continue

            stmt_nodes = list(_walk_without_nested_stmts(stmt))
            cur_tainted = frozenset(tainted)

            # 1. Check `add_dirs=` keyword args, walrus aliases, and list `.append`/`.extend` tainting.
            for node in stmt_nodes:
                if isinstance(node, ast.NamedExpr) and _ast_references_data_root(node.value, cur_tainted):
                    tainted.add(node.target.id)
                    cur_tainted = frozenset(tainted)
                elif isinstance(node, ast.Call):
                    for kw in node.keywords:
                        if kw.arg == "add_dirs" and _ast_references_data_root(kw.value, cur_tainted):
                            lineno = getattr(kw, "lineno", node.lineno)
                            violations.append(
                                f"{rel}:L{lineno}: add_dirs= must NEVER reference data roots (exposes api-key/auth.json/.env)"
                            )
                    if (
                        isinstance(node.func, ast.Attribute)
                        and node.func.attr in ("append", "extend")
                        and isinstance(node.func.value, ast.Name)
                        and any(_ast_references_data_root(arg, cur_tainted) for arg in node.args)
                    ):
                        tainted.add(node.func.value.id)
                        cur_tainted = frozenset(tainted)

            # 2. Check direct assignments to `add_dirs`/`_add_dirs` AND propagate local aliases.
            if isinstance(stmt, ast.Assign):
                targets = [t for tgt in stmt.targets for t in (tgt.elts if isinstance(tgt, (ast.Tuple, ast.List)) else (tgt,))]
                rhs_tainted = _ast_references_data_root(stmt.value, cur_tainted)
                if rhs_tainted:
                    if any(_is_add_dirs_target(t) for t in targets):
                        violations.append(
                            f"{rel}:L{stmt.lineno}: assignment to add_dirs must NEVER reference data roots"
                        )
                    for tgt in stmt.targets:
                        tainted.update(_extract_assigned_names(tgt))
            elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
                rhs_tainted = _ast_references_data_root(stmt.value, cur_tainted)
                if rhs_tainted:
                    if _is_add_dirs_target(stmt.target):
                        violations.append(
                            f"{rel}:L{stmt.lineno}: assignment to add_dirs must NEVER reference data roots"
                        )
                    tainted.update(_extract_assigned_names(stmt.target))
            elif isinstance(stmt, ast.AugAssign):
                rhs_tainted = _ast_references_data_root(stmt.value, cur_tainted)
                if rhs_tainted:
                    if _is_add_dirs_target(stmt.target):
                        violations.append(
                            f"{rel}:L{stmt.lineno}: assignment to add_dirs must NEVER reference data roots"
                        )
                    tainted.update(_extract_assigned_names(stmt.target))

            # 3. Check every non-docstring `"--add-dir"` literal in the statement (and paired next statement).
            add_dir_nodes = [
                n
                for n in stmt_nodes
                if isinstance(n, ast.Constant)
                and isinstance(n.value, str)
                and "--add-dir" in n.value
                and id(n) not in docstring_ids
            ]
            if add_dir_nodes:
                lineno = getattr(add_dir_nodes[0], "lineno", getattr(stmt, "lineno", 0))
                if not is_acp_client:
                    violations.append(
                        f"{rel}:L{lineno}: raw '--add-dir' literal outside acp_client.py is forbidden; use add_dirs=()"
                    )
                else:
                    next_stmt_nodes = list(_walk_without_nested_stmts(stmts[idx + 1])) if idx + 1 < len(stmts) else []
                    tainted_now = frozenset(tainted)
                    if any(_ast_references_data_root(n, tainted_now) for n in (*stmt_nodes, *next_stmt_nodes)):
                        violations.append(
                            f"{rel}:L{lineno}: '--add-dir' must NEVER pass data roots"
                        )

            # 4. Recurse into nested control-flow statement blocks sharing this scope's local taint set.
            for attr in ("body", "orelse", "finalbody"):
                sub = getattr(stmt, attr, None)
                if isinstance(sub, list) and sub and all(isinstance(x, ast.stmt) for x in sub):
                    _inspect_block(sub, tainted)
            if isinstance(stmt, ast.Try):
                for handler in stmt.handlers:
                    _inspect_block(handler.body, tainted)
            elif hasattr(ast, "Match") and isinstance(stmt, ast.Match):
                for case in stmt.cases:
                    _inspect_block(case.body, tainted)

    _inspect_block(tree.body, set())
    return violations


def _collect_docstring_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                ids.add(id(first.value))
    return ids


def _find_class_ast(tree: ast.Module, class_name: str) -> ast.ClassDef | None:
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            return node
    return None


def _find_func_ast(
    tree: ast.Module,
    func_name: str,
    *,
    class_name: str | None = None,
) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    body = tree.body
    if class_name is not None:
        cls = _find_class_ast(tree, class_name)
        if cls is None:
            return None
        body = cls.body
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == func_name:
            return node
    return None


def _expr_contains_str_literal(expr: ast.AST, target: str) -> bool:
    if isinstance(expr, ast.Constant) and expr.value == target:
        return True
    if isinstance(expr, (ast.Tuple, ast.List, ast.Set)):
        return any(isinstance(elt, ast.Constant) and elt.value == target for elt in expr.elts)
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id in {"frozenset", "set", "tuple"}:
        return any(_expr_contains_str_literal(arg, target) for arg in expr.args)
    return False


def _ast_has_str_compare(node: ast.AST, target: str) -> bool:
    """Return True iff `node` performs an actual AST equality/membership compare against `target`."""
    for sub in ast.walk(node):
        if not isinstance(sub, ast.Compare):
            continue
        if not any(isinstance(op, (ast.Eq, ast.NotEq, ast.In, ast.NotIn)) for op in sub.ops):
            continue
        if _expr_contains_str_literal(sub.left, target) or any(
            _expr_contains_str_literal(comp, target) for comp in sub.comparators
        ):
            return True
    return False


def _ast_has_call(
    node: ast.AST,
    func_name: str,
    *,
    required_keywords: dict[str, object] | None = None,
    required_kw_names: set[str] | None = None,
    attr_only: bool = False,
) -> bool:
    for sub in ast.walk(node):
        if not isinstance(sub, ast.Call):
            continue
        matched = False
        if isinstance(sub.func, ast.Attribute) and sub.func.attr == func_name:
            matched = True
        elif not attr_only and isinstance(sub.func, ast.Name) and sub.func.id == func_name:
            matched = True
        if not matched:
            continue
        kw_map = {kw.arg: kw.value for kw in sub.keywords if kw.arg is not None}
        if required_kw_names and not required_kw_names.issubset(kw_map):
            continue
        if required_keywords:
            ok = True
            for k, expected in required_keywords.items():
                val_node = kw_map.get(k)
                if not (isinstance(val_node, ast.Constant) and val_node.value is expected):
                    ok = False
                    break
            if not ok:
                continue
        return True
    return False


def _ast_contains_non_docstring_str(node: ast.AST, needle: str) -> bool:
    doc_ids = _collect_docstring_ids(node)
    for sub in ast.walk(node):
        if (
            isinstance(sub, ast.Constant)
            and isinstance(sub.value, str)
            and id(sub) not in doc_ids
            and needle in sub.value
        ):
            return True
    return False


def _ast_references_ident(node: ast.AST, ident: str) -> bool:
    return any(
        (isinstance(sub, ast.Name) and sub.id == ident)
        or (isinstance(sub, ast.Attribute) and sub.attr == ident)
        for sub in ast.walk(node)
    )


def main() -> int:
    # 1. HTTP/1.1 keep-alive & explicit Content-Length on 416 in context_server.py
    ctx = read("Apps/MacApp/Context/context_server.py")
    check('protocol_version = "HTTP/1.1"' in ctx,
          "context_server.py: Handler must set protocol_version = 'HTTP/1.1' for keep-alive")
    m416 = re.search(r"send_response\(416\)[\s\S]{0,240}end_headers\(\)", ctx)
    check(bool(m416 and "Content-Length" in m416.group(0)),
          "context_server.py: HTTP 416 response must send explicit Content-Length for HTTP/1.1 keep-alive")

    # Direct background OpenAI clients must give retry ownership to the durable queue.
    for file in (
        "Runtime/superagent_gateway.py",
        "Runtime/backends/direct_http/oneshot.py",
        "Context/interest_reading.py",
        "Runtime/life_illustration_generator.py",
    ):
        module = ast.parse(read("Apps/MacApp/" + file))
        for node in ast.walk(module):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "OpenAI":
                if any(arg.arg is None for arg in node.keywords):
                    continue  # Configured kwargs also carry provider-specific headers and transports.
                check(any(arg.arg == "max_retries" and isinstance(arg.value, ast.Constant) and arg.value.value == 0
                          for arg in node.keywords), f"{file}:{node.lineno}: background OpenAI client must disable SDK retries")

    # 2. Voiceprint schema init caching (avoid per-request executescript)
    vp = read("Apps/MacApp/Context/voiceprint_store.py")
    check("_VOICEPRINT_SCHEMA_READY_PATHS" in vp,
          "voiceprint_store.py: init_voiceprint_schema must cache schema-ready DB paths")

    # 3. No per-chunk os.fsync inside normal batch/single ingestion hot path
    pipe = read("Apps/MacApp/Context/mac_audio_pipeline.py")
    for fn_name in ("def ingest_audio_chunk(", "def ingest_audio_chunks_batch("):
        idx = pipe.find(fn_name)
        check(idx != -1, f"mac_audio_pipeline.py: missing {fn_name}")
        if idx != -1:
            next_def = pipe.find("\n    def ", idx + len(fn_name))
            body = pipe[idx : next_def if next_def != -1 else len(pipe)]
            check("os.fsync(" not in body,
                  f"mac_audio_pipeline.py: {fn_name} must not call os.fsync() on normal ingestion hot path")

    # 4. Idempotency-Key on idempotent audio/speech POST endpoints + bounded status timeouts
    speech_client = read("Packages/MoMoAgentAgentClient/Sources/MoMoAgentClient/SpeechBackendClient.swift")
    for fn_sig in (
        "func uploadAudioChunk(",
        "func uploadAudioChunksBatch(",
        "func audioChunkBatchStatus(",
        "func requestRetranscribe(",
        "func dictateAudio(",
        "func rematchVoiceprints(",
    ):
        idx = speech_client.find(fn_sig)
        check(idx != -1, f"SpeechBackendClient.swift: missing {fn_sig}")
        if idx != -1:
            next_fn = speech_client.find("\n    public func ", idx + len(fn_sig))
            body = speech_client[idx : next_fn if next_fn != -1 else len(speech_client)]
            check('"Idempotency-Key"' in body,
                  f"SpeechBackendClient.swift: {fn_sig} must set Idempotency-Key for safe Tailscale retry")
    m_status = re.search(r"func transcriptionStatus\([\s\S]{0,220}timeout:\s*(\d+)", speech_client)
    check(bool(m_status and int(m_status.group(1)) <= 20),
          "SpeechBackendClient.swift: transcriptionStatus() must specify an explicit timeout <= 20s")

    # 5. EmbeddedTailnetTransport must not retry .timedOut on large bodies (> 32 KB)
    transport = read("Apps/ClientUI/Network/EmbeddedTailnetTransport.swift")
    check("code == .timedOut" in transport and "32 * 1024" in transport,
          "EmbeddedTailnetTransport.swift: must fail fast on .timedOut for bodies > 32 KB")

    # 5b. Rebindable per-lane h2c client bridge, h2c Mac proxy, in-memory wake/ping/login,
    #     submitMessage Idempotency-Key + scaled timeout, live-SSE isolation, and 10s/45s SSE headroom
    momo_proxy = read("Vendor/TailscaleKit/momo_proxy.go")
    check("h2c.NewHandler(" in momo_proxy
          and bool(re.search(r"ResponseHeaderTimeout:\s*310 \* time\.Second", momo_proxy))
          and bool(re.search(r"DisableCompression:\s*true", momo_proxy))
          and "momoTrackingListener" in momo_proxy
          and "CloseAll()" in momo_proxy,
          "momo_proxy.go: must serve h2c via h2c.NewHandler with ResponseHeaderTimeout >= 310s, DisableCompression, and CloseAll()")
    momo_bridge = read("Vendor/TailscaleKit/momo_client_bridge.go")
    for sym in ("func TsnetMoMoEnsureClientProxy(", "func TsnetMoMoWake(", "func TsnetMoMoPing(", "func TsnetMoMoLoginInteractive("):
        check(sym in momo_bridge, f"momo_client_bridge.go: missing {sym}")
    embedded_tailnet = read("Apps/ClientUI/Network/EmbeddedTailnet.swift")
    check("node.ensureClientProxy(" in embedded_tailnet
          and "configuration.connectionProxyDictionary = [:]" in embedded_tailnet
          and "configuration.proxyConfigurations = []" in embedded_tailnet
          and "X-MoMo-Lane" in embedded_tailnet
          and "interactiveConsecutiveTimeouts" in embedded_tailnet,
          "EmbeddedTailnet.swift: must use direct 127.0.0.1 per-lane h2c bridge and preserve interactiveSession on single timeout")
    shared_conv = read("Packages/MoMoAgentAgentClient/Sources/MoMoAgentClient/SharedConversation.swift")
    m_submit = re.search(r"public func submitMessage\([\s\S]{0,1400}", shared_conv)
    check(bool(m_submit and "operationID: operationID" in m_submit.group(0) and "32 * 1024" in m_submit.group(0)),
          "SharedConversation.swift: submitMessage must pass operationID (Idempotency-Key) and scale timeout for >32 KB bodies")
    remote_store = read("Packages/MoMoAgentAgentClient/Sources/MoMoAgentClient/RemoteTaskStore.swift")
    check("subscription?.isConnected == true" in remote_store and "confirmedInCurrentForeground" in remote_store,
          "RemoteTaskStore.swift: must keep global connection ready on single RPC timeout while live SSE is healthy")
    agent_client = read("Packages/MoMoAgentAgentClient/Sources/MoMoAgentClient/AgentClient.swift")
    check("idleTimeout: TimeInterval = 45" in agent_client,
          "AgentClient.swift: conversationEvents default idleTimeout must be 45s")
    conv_events = read("Apps/MacApp/Runtime/conversation_events.py")
    check("heartbeat=10" in conv_events,
          "conversation_events.py: subscribe default heartbeat must be 10s")
    access_py = read("Apps/MacApp/Access/access_server.py")
    check("timeout=10.0" in access_py,
          "access_server.py: SSE keepalive interval must be 10.0s")

    # 6. MacAudioUploadStore must skip legacy complete chunks when upload_state IS NULL
    store = read("Packages/MoMoAgentKit/Sources/MoMoArchive/MacAudioUploadStore.swift")
    check("u.upload_state IS NULL AND (j.state IS NULL OR j.state != 'complete')" in store,
          "MacAudioUploadStore.swift: must exclude legacy settled chunks (j.state = 'complete') from auto-backfill")

    # 7. AudioUploadCoordinator adaptive sizing + non-blocking pollTask
    uploader = read("Apps/iPhoneApp/Application/Uploading/AudioUploadCoordinator.swift")
    check("adaptiveMaxChunksPerBatch" in uploader and "downshiftAfterTransportFailure" in uploader,
          "AudioUploadCoordinator.swift: must implement adaptive slow-start and transport-failure downshift")
    m_poll = re.search(r"pollTask = Task[\s\S]{0,3200}?\n        \}\n    \}", uploader)
    check(bool(m_poll), "AudioUploadCoordinator.swift: could not inspect pollTask")
    if m_poll:
        poll_body = m_poll.group(0)
        # Disallow direct synchronous await on syncRemoteTranscriptsFromMac inside pollTask while loop
        lines = [ln.strip() for ln in poll_body.splitlines()]
        sync_direct_await = any(
            ln == "await self.syncRemoteTranscriptsFromMac()" for ln in lines
        )
        check(not sync_direct_await,
              "AudioUploadCoordinator.swift: pollTask must not synchronously await syncRemoteTranscriptsFromMac()")

    # 8. Audio route observability in BOTH TailnetDiagnostics.swift and access_server.py
    diag = read("Apps/ClientUI/Network/TailnetDiagnostics.swift")
    access = read("Apps/MacApp/Access/access_server.py")
    for route in (
        "/context/v1/audio/chunks",
        "/context/v1/audio/chunks/batch",
        "/context/v1/audio/chunks/batch-status",
        "/context/v1/audio/stream",
        "/context/v1/transcription/status",
    ):
        check(f'"{route}"' in diag,
              f"TailnetDiagnostics.swift: missing route category for {route}")
        check(f"'{route}'" in access or f'"{route}"' in access,
              f"access_server.py: missing phone-link.log route for {route}")

    # 8b. Dynamic bijection: every exact static route in TailnetDiagnostics.category(_:) must match
    #     access_server.py public_application routes (and vice versa), preventing one-sided observability drift.
    m_diag_cat = re.search(r"static func category\(_ url: URL\?\) -> String\? \{([\s\S]*?)^\s*default:", diag, re.M)
    m_access_routes = re.search(r"routes = \{([\s\S]*?)\}", access)
    check(bool(m_diag_cat and m_access_routes),
          "TailnetDiagnostics.swift / access_server.py: could not locate route observability allowlists")
    if m_diag_cat and m_access_routes:
        diag_exact = set(re.findall(r'case "(/[^"]+)":', m_diag_cat.group(1)))
        access_exact = set(re.findall(r"""['"](/[^'"]+)['"]""", m_access_routes.group(1)))
        check(len(diag_exact) >= 20 and diag_exact == access_exact,
              f"TailnetDiagnostics.swift vs access_server.py route observability mismatch: "
              f"only_in_swift={sorted(diag_exact - access_exact)}, only_in_mac={sorted(access_exact - diag_exact)}")

    # 8c. Chat renderer raw-HTML escape invariant: marked.use must keep escaping raw HTML tokens so
    #     model output cannot inject live <pre><code class="language-momo-choices"> or raw DOM tags.
    chat_js_early = read("Apps/iPhoneApp/Features/Assistant/Rendering/Web/chat.js")
    check("html(token) { return escape(token.text); }" in chat_js_early,
          "chat.js: marked renderer must escape raw HTML tokens via html(token) { return escape(token.text); }")

    # 9. Retention reclaim must require verified upload_state = 'uploaded' + remote_sha256 + j.state = 'complete'
    retention = read("Packages/MoMoAgentKit/Sources/MoMoArchive/Retention.swift")
    check("func pruneUploadedMacAudio(" in retention
          and "u.upload_state = 'uploaded'" in retention
          and "u.remote_sha256 IS NOT NULL" in retention
          and "j.state = 'complete'" in retention,
          "Retention.swift: pruneUploadedMacAudio must require verified upload_state, remote_sha256, and settled transcription")

    # 10. Connection Manager T3/Orca invariants & persistent multiplexed Relay
    conn_mgr = read("Apps/iPhoneApp/Features/RemoteAgent/PhoneMacConnectionManager.swift")
    check("case longForeground" in conn_mgr
          and "func reportUnansweredRequest(" in conn_mgr
          and "backoffResetAfter" in conn_mgr
          and "isProbingLiveSession" in conn_mgr
          and "case liveness" in conn_mgr
          and "func recordRuntimeEpoch(" in conn_mgr,
          "PhoneMacConnectionManager.swift: must implement long-resume fast probe, silent-socket check, stability window, non-disruptive live probe, liveness lease, and runtime_epoch tracking")
    relay_transport = read("Packages/MoMoAgentAgentClient/Sources/MoMoAgentClient/RelayTransport.swift")
    check("private actor RelaySessionPool" in relay_transport
          and "t: \"hcancel\"" in relay_transport
          and "struct RelayPingPolicy" in relay_transport
          and "poolGeneration" in relay_transport
          and "func probeFresh(" in relay_transport,
          "RelayTransport.swift: must multiplex concurrent streams with hcancel, 2-strike traffic-aware ping policy, poolGeneration fencing, and probeFresh")
    relay_py = read("Apps/MacApp/Access/relay_access.py")
    check("STABILITY_RESET_SECONDS" in relay_py
          and "IDLE_ROOM_SECONDS" in relay_py
          and "CONTROL_SEND_TIMEOUT_SECONDS" in relay_py,
          "relay_access.py: must enforce stability-window backoff reset, idle room reaping, and bounded control writes")
    check("runtime_epoch" in access_py,
          "access_server.py: must emit runtime_epoch in connection_metadata for stale-handle detection")

    # 11. Remote Desktop UU-style low-latency invariants (zero-alloc multi-source UDP bridge, NV12 zero-copy, async capture, fast in-process input)
    momo_media = read("Vendor/TailscaleKit/momo_media.go")
    check("ReadFromUDPAddrPort" in momo_media and "allowedSources" in momo_media,
          "momo_media.go: must use zero-alloc ReadFromUDPAddrPort and multi-source local candidate pinning")
    vid_capture = read("Apps/MacApp/Desktop/DesktopVideoCapture.swift")
    check("kCVPixelFormatType_420YpCbCr8BiPlanarFullRange" in vid_capture,
          "DesktopVideoCapture.swift: must capture native hardware zero-copy NV12 (420f) directly for VideoToolbox")
    vid_host = read("Apps/MacApp/Desktop/DesktopVideoHost.swift")
    check("captureStartTask = Task" in vid_host and "performFastInput(" in vid_host,
          "DesktopVideoHost.swift: must start SCStream asynchronously after offer answer and use in-process fast input")
    desktop_rtc = read("Packages/MoMoAgentAgentClient/Sources/MoMoAgentRTC/DesktopRTC.swift")
    check("momo-desktop-fast-v1" in desktop_rtc
          and "iceCheckMinInterval" in desktop_rtc
          and "maintainResolution" in desktop_rtc
          and "maintainFramerate.rawValue" not in desktop_rtc
          and "setBweMinBitrateBps(" in desktop_rtc,
          "DesktopRTC.swift: must configure 20ms ICE pacing, fast DataChannel, maintainResolution (never maintainFramerate), and explicit BWE floor")
    desktop_view = read("Apps/iPhoneApp/Features/RemoteAgent/PhoneDesktopView.swift")
    desktop_canvas = read("Apps/iPhoneApp/Features/RemoteAgent/PhoneDesktopCanvas.swift")
    check(".ignoresSafeArea(.keyboard" in desktop_view
          and "keyboardWillChangeFrameNotification" in desktop_canvas
          and "enum DesktopInputMode" in desktop_canvas,
          "PhoneDesktopView/Canvas: must ignore keyboard safe area (adjusting scroll inset instead of shrinking screen) and support direct+trackpad interaction")

    # 12. Connection robustness overhaul invariants (Direct in-memory FFI, smart auto proxy,
    #     chunked 8 MiB E2EE relay + wake, active multi-route failover, silent-recovery grace UI)
    direct_go = read("Vendor/TailscaleKit/momo_direct_http.go")
    for sym in ("func TsnetMoMoStreamAlloc(", "func TsnetMoMoStreamOpenWithID(", "func TsnetMoMoStreamOpen(", "func TsnetMoMoStreamRead(", "func TsnetMoMoStreamClose(", "func TsnetMoMoResetLane("):
        check(sym in direct_go, f"momo_direct_http.go: missing {sym}")
    proxy_go = read("Vendor/TailscaleKit/momo_proxy_apple.go")
    check('policy.mode == "auto"' in proxy_go and "clearAutoDirectCache" in proxy_go and "isDirectPublicIP" in proxy_go,
          "momo_proxy_apple.go: must implement direct-first auto proxy mode with Fake-IP rejection and cache clearing")
    proxy_swift = read("Apps/ClientUI/Network/TailnetProxySettings.swift")
    check("case auto" in proxy_swift and "mode: Mode = .auto" in proxy_swift,
          "TailnetProxySettings.swift: must default to smart direct-first .auto proxy mode")
    check("openDirectByteStream(" in embedded_tailnet and "usesDirectInMemoryStream" in embedded_tailnet and "controlPlaneHealthy" in embedded_tailnet,
          "EmbeddedTailnet.swift: must support direct in-memory FFI streaming and control-plane health self-healing")
    check("openDirectByteStream(" in transport,
          "EmbeddedTailnetTransport.swift: must route production traffic through direct in-memory FFI")
    check("isSilentRecovering" in conn_mgr,
          "PhoneMacConnectionManager.swift: must expose isSilentRecovering grace window for 1st automatic retry")
    check("hreq_start" in relay_transport and "hreq_chunk" in relay_transport and "hreq_end" in relay_transport,
          "RelayTransport.swift: must support chunked encrypted request streaming (>256 KiB up to 8 MiB)")
    check("hreq_start" in relay_py and "async def wake(" in relay_py,
          "relay_access.py: must reassemble chunked uploads and support immediate wake() reconnect")
    check("'/tunnel/wake'" in access_py and "'/tunnel/backup-relay'" in access_py,
          "access_server.py: must expose /tunnel/wake and /tunnel/backup-relay control routes")
    phone_remote = read("Apps/iPhoneApp/Features/RemoteAgent/PhoneRemoteAgent.swift")
    check("func failoverToAlternateRoute(" in phone_remote and "ConnectionRouteRacer.selectRoute(" in phone_remote,
          "PhoneRemoteAgent.swift: must actively race & fail over to alternate routes on transient disconnect")

    # 13. Red-team hardening invariants (no ping deadlock, OS-routed netns-disabled tsnet + PAC/SOCKS5,
    #     route catalog reconciliation/failover backoff, backupRelay UI diff, native macOS Swift relay host)
    check("PingRaceState" in relay_transport,
          "RelayTransport.swift: ping timeout must use one-shot PingRaceState instead of blocking TaskGroup")
    socks_go = read("Vendor/TailscaleKit/momo_socks_bridge.go")
    check("netns.SetEnabled(false)" in proxy_go
          and "makePhysicalBoundDialer" not in proxy_go
          and "autoDirectInFlight" in proxy_go
          and "momo_eval_pac_script" in proxy_go
          and "socksBridgeURL" in proxy_go
          and "func socksBridgeURL(" in socks_go,
          "TailscaleKit proxy: must disable netns IP_BOUND_IF, singleflight-dedupe OS-routed probes, and support native PAC + authenticated SOCKS5 bridge")
    native_relay_swift = read("Packages/MoMoAgentAgentClient/Sources/MoMoAgentClient/NativeRelayHost.swift")
    desktop_relay_coord = read("Apps/MacApp/Desktop/DesktopRelayCoordinator.swift")
    desktop_model = read("Apps/MacApp/Desktop/DesktopModel.swift")
    check("public actor NativeRelayHost" in native_relay_swift
          and "final class DesktopRelayCoordinator" in desktop_relay_coord
          and '"--native-relay"' in desktop_model
          and "handleNetworkPathChange(" in relay_transport
          and "handleNetworkPathChange(" in phone_remote,
          "Native Relay stack: Mac must run NativeRelayHost via URLSessionWebSocketTask (--native-relay) and iPhone RelayTransport must reset on NWPathMonitor route changes")
    check("struct NetworkPathChangeEvaluator" in embedded_tailnet
          and "primaryBypassProxy = (settings.mode == .direct)" in embedded_tailnet
          and '"startup-auto-wake-break-derp"' in embedded_tailnet,
          "EmbeddedTailnet.swift: must detect VPN/TUN toggles via NetworkPathChangeEvaluator, probe DERP via OS stack in .auto mode, and self-heal NoState control-plane stalls")
    routes_swift = read("Packages/MoMoAgentAgentClient/Sources/MoMoAgentClient/ConnectionRoutes.swift")
    check("func eligibleFailoverRoutes(" in routes_swift and "func promoting(" in routes_swift,
          "ConnectionRoutes.swift: must provide backoff-aware eligibleFailoverRoutes and history-preserving promoting")
    check("a.backupRelay == b.backupRelay" in desktop_model,
          "DesktopModel.swift: isStatusEquivalentIgnoringMinorHeartbeat must compare backupRelay changes")

    # 14. High-RTT Today API budget, SQLite single-connection archive caching, prefetch lane isolation,
    #     and iOS horizontal pager anti-freeze invariants
    ir_py = read("Apps/MacApp/Context/interest_reading.py")
    check("_CONV_BRIEFING_CACHE" in ir_py
          and '"edition_summaries": editions' in ir_py
          and "def _load_feedback_sets_conn(" in ir_py,
          "interest_reading.py: load_today_edition must cache conversation.sqlite scan, avoid N+1 queries, and embed edition_summaries for single-RTT refresh")
    ir_store = read("Packages/MoMoAgentAgentClient/Sources/MoMoAgentClient/InterestReadingStore.swift")
    check("today-cache.json" in ir_store
          and "inFlightDayTasks" in ir_store
          and "edition.editionSummaries.isEmpty" in ir_store,
          "InterestReadingStore.swift: must use single-RTT embedded summaries, coalesce in-flight day fetches, and persist multi-day cache")
    check('X-MoMo-Prefetch' in transport,
          "EmbeddedTailnetTransport.swift: must isolate X-MoMo-Prefetch background prefetches off the .interactive lane")
    today_ui = read("Apps/ClientUI/TodayMagazineView.swift")
    check("struct TodayPagerSnapshot" in today_ui
          and "class TodayPagerController" in today_ui
          and "func snapMisalignedPager(" in today_ui
          and "@State private var pagerPhase" not in today_ui,
          "TodayMagazineView.swift: horizontal day pager must keep phase in non-Observable controller and auto-snap idle misalignment")

    # 15. Source-revision/job consistency, non-blocking local-first tab appear, and idle foreground polling budgets
    ctx_store = read("Apps/MacApp/Context/context_store.py")
    m_speaker_refresh = re.search(r"def refresh_mac_source_speakers\([\s\S]{0,6000}?return updated_count", ctx_store)
    check(bool(m_speaker_refresh
               and "UPDATE jobs SET state='superseded'" in m_speaker_refresh.group(0)
               and "INSERT OR IGNORE INTO jobs" in m_speaker_refresh.group(0)),
          "context_store.py: refresh_mac_source_speakers must supersede old unadmitted jobs and enqueue the new revision")
    daily_py = read("Apps/MacApp/Context/daily_review.py")
    check("def _reconcile_pending_source_jobs_in_transaction(" in daily_py
          and "_reconcile_pending_source_jobs_in_transaction(store)" in daily_py,
          "daily_review.py: enqueue must reconcile stale/deleted unadmitted pending jobs to prevent Conflict loops")
    phone_runtime = read("Apps/iPhoneApp/Bootstrap/PhoneRuntime.swift")
    m_lib_appear = re.search(r"func refreshLibraryOnAppear\(\) async \{[\s\S]{0,1200}?\n    \}", phone_runtime)
    check(bool(m_lib_appear
               and m_lib_appear.group(0).find("await library.timeline.refresh()") != -1
               and m_lib_appear.group(0).find("await library.timeline.refresh()")
               < m_lib_appear.group(0).find("syncRemoteTranscriptsFromMac")),
          "PhoneRuntime.swift: refreshLibraryOnAppear must refresh local timeline before launching remote DERP sync")
    phone_remote_view = read("Apps/iPhoneApp/Features/RemoteAgent/PhoneRemoteView.swift")
    check("async let memories:" in phone_remote_view and "async let reading:" in phone_remote_view,
          "PhoneRemoteView.swift: chat tab .task must refresh memories and Today concurrently with async let")
    phone_ctx_sync = read("Apps/iPhoneApp/Features/RemoteAgent/PhoneContextSync.swift")
    check("var foregroundPollInterval: Duration" in phone_ctx_sync
          and "func refreshMemories(minimumInterval:" in phone_ctx_sync
          and "lastReviewStatusAt" in phone_ctx_sync,
          "PhoneContextSync.swift: must use adaptive idle foreground polling, minimumInterval throttling, and throttled /v1/status")
    life_store = read("Packages/MoMoAgentAgentClient/Sources/MoMoAgentClient/LifeIllustrationStore.swift")
    check("private var pollingInterval: Duration" in life_store and ".seconds(60)" in life_store,
          "LifeIllustrationStore.swift: must relax idle foreground polling to 60s when no illustrations are pending")
    check("hasUnsettledRemote" in uploader and "syncInterval: TimeInterval = (busyUploading || hasUnsettledRemote) ? 10 : 45" in uploader,
          "AudioUploadCoordinator.swift: idle foreground transcript polling must back off to 45s when no uploads or unsettled chunks exist")
    timeline_model = read("Apps/iPhoneApp/Features/Library/TimelineModel.swift")
    check("timeline-cache-v1.json" in timeline_model
          and "func preloadAdjacentDays(" in timeline_model
          and "loaded.archive == currentRevision" in timeline_model
          and "hydrateCachedSummaries(for: filtered)" in timeline_model
          and "queueSummaries([value])" in timeline_model
          and not re.search(r"queueSummaries\((?:filtered|(?:currentW|w)indows)\b", timeline_model),
          "TimelineModel.swift: must persist local timeline-cache-v1.json, preload adjacent days, reuse unchanged day in loadWindow, and avoid full-day reload storm on summary completion")
    check("awaitRemoteSync: Bool = false" in phone_runtime,
          "PhoneRuntime.swift: refresh() must default awaitRemoteSync=false so cold start and foreground resume never block local transcripts on DERP")
    timeline_archive = read("Packages/MoMoAgentKit/Sources/MoMoArchive/Timeline.swift")
    check("cachedLatestTimelineDay" in timeline_archive,
          "Timeline.swift: latestTimelineDay() must cache by (dataVersion, timelineRevision) alongside earliestTimelineDay()")

    # 16. Repo-wide structural pattern sweeps (prevent fix-one-site, miss-siblings regressions)
    swift_roots = [ROOT / "Apps", ROOT / "Packages"]
    pager_state_re = re.compile(r"@State\s+(?:private\s+)?var\s+\w*pagerPhase\b")
    for base_dir in swift_roots:
        if not base_dir.exists():
            continue
        for swift_file in sorted(base_dir.rglob("*.swift")):
            rel = swift_file.relative_to(ROOT).as_posix()
            text = swift_file.read_text(encoding="utf-8", errors="replace")
            if pager_state_re.search(text):
                FAILURES.append(
                    f"{rel}: horizontal pager must keep pagerPhase in a non-@Observable controller, never @State"
                )
            # Strip single-line comments before scanning for active .maintainFramerate usage
            code_only = "\n".join(ln.split("//", 1)[0] for ln in text.splitlines())
            if "normalizedHTML" in code_only:
                for match in re.finditer(r"func\s+normalizedHTML\s*\(\s*_\s+(\w+)\s*:\s*String\s*\)[^{]*\{(.*?)\n    \}", code_only, re.S):
                    source, body = match.groups()
                    check(not re.search(rf"\b{source}\s*\.\s*(?:lowercased|range|trimmingCharacters)\s*\(", body),
                          f"{rel}: inspect a bounded HTML header before scanning for preview metadata")
            if ".maintainFramerate" in code_only:
                FAILURES.append(
                    f"{rel}: must not use .maintainFramerate degradation preference (crushes crisp desktop text to 360p under RTT jitter)"
                )

    # Every SQL producer under Apps/MacApp/Context/ that mutates sources.revision must reconcile unadmitted jobs
    context_dir = ROOT / "Apps/MacApp/Context"
    update_sources_rev_re = re.compile(
        r"(?:UPDATE\s+sources\s+SET[\s\S]{0,180}\brevision\s*=|ON\s+CONFLICT[\s\S]{0,120}DO\s+UPDATE[\s\S]{0,160}\brevision\s*=)",
        re.IGNORECASE,
    )
    for py_file in sorted(context_dir.glob("*.py")):
        rel = py_file.relative_to(ROOT).as_posix()
        text = py_file.read_text(encoding="utf-8", errors="replace")
        for match in update_sources_rev_re.finditer(text):
            # Ignore non-sources tables (e.g. facts/documents/metadata ON CONFLICT)
            snippet_before = text[max(0, match.start() - 120) : match.end()]
            if "sources" not in snippet_before.lower():
                continue
            if rel != "Apps/MacApp/Context/context_store.py":
                FAILURES.append(
                    f"{rel}: must not mutate sources.revision outside context_store.py atomic job reconciliation"
                )
            else:
                # Inspect the enclosing method body to verify jobs are reconciled alongside sources.revision
                method_start = text.rfind("\n    def ", 0, match.start())
                method_end = text.find("\n    def ", match.end())
                method_body = text[
                    (method_start if method_start != -1 else 0) : (method_end if method_end != -1 else len(text))
                ]
                check(
                    "UPDATE jobs SET state='superseded'" in method_body,
                    f"{rel}: method updating sources.revision near offset {match.start()} must atomically supersede stale unadmitted jobs",
                )

    # 17. iOS pure UIKit chat composer (zero UIHostingController / TextKit 1 / markedTextRange isolation) and non-blocking JournalWriter
    client_controls = read("Apps/ClientUI/ClientControls.swift")
    composer_surface = read("Apps/ClientUI/ComposerSurface.swift")
    personal_agent_brand = read("Apps/ClientUI/PersonalAgentBrand.swift")
    check(".onChange(of: text) { if focused { onCompose() } }" not in client_controls
          and "@State private var nativeFocused" not in client_controls
          and "NativeChatComposerBarRepresentable(" in client_controls
          and "store?.hasDraftContent" in client_controls,
          "ClientControls.swift: must delegate iOS ClientComposer to NativeChatComposerBarRepresentable, avoid @State nativeFocused rebuilds, check store?.hasDraftContent on macOS, and never fire onCompose() on every keystroke")
    check("final class NativeChatComposerBarView: UIView" in composer_surface
          and "final class ComposerUITextView: UITextView" in composer_surface
          and "makeTextKit1Stack()" in composer_surface
          and "NSLayoutManager()" in composer_surface
          and "let composerBar: NativeChatComposerBarView" in composer_surface
          and "composerHost" not in composer_surface
          and "sizingOptions = [.intrinsicContentSize]" not in composer_surface
          and "struct NativeComposerTextView: UIViewRepresentable" not in composer_surface
          and "func closestPosition(to point: CGPoint)" not in composer_surface
          and "recalculateHeightIfNeeded" not in composer_surface
          and "override var intrinsicContentSize: CGSize" in composer_surface
          and "UIView.noIntrinsicMetric" in composer_surface
          and "setContentCompressionResistancePriority(.defaultLow, for: .horizontal)" in composer_surface
          and "isScrollEnabled = true" in composer_surface
          and "isScrollEnabled = shouldScroll" not in composer_surface
          and "supportsAdaptiveImageGlyph = false" in composer_surface
          and "guard !isMarked else { return }" in composer_surface
          and "private func scheduleFocus(" in composer_surface
          and "contentBottomConstraint" in composer_surface
          and "contentHost.view.bottomAnchor.constraint(equalTo: composerBar.topAnchor" not in composer_surface
          and "preferredAssetRepresentationMode = .current" in composer_surface
          and "withThrowingTaskGroup" in composer_surface
          and "addAttachmentsAsync(" in composer_surface,
          "ComposerSurface.swift: iOS composer must be pure UIKit NativeChatComposerBarView with TextKit 1 NSLayoutManager, decoupled contentHost (no keyboard/composer frame resize), concurrent native-format photo import, off-MainActor addAttachmentsAsync, zero composerHost UIHostingController/sizingOptions, zero closestPosition override or layoutSubviews height loop, strict markedTextRange isolation, permanent isScrollEnabled=true, disabled adaptive image glyphs, and deferred programmatic focus")
    check("NonFocusableAvatarWKWebView" in personal_agent_brand
          and "override var canBecomeFirstResponder: Bool { false }" in personal_agent_brand,
          "PersonalAgentBrand.swift: iOS Avatar WKWebView must refuse firstResponder so it never competes with ComposerUITextView")
    check("draftExternalRevision" in remote_store
          and "private let stateLock = NSLock()" in remote_store
          and "private let ioLock = NSLock()" in remote_store
          and "func scheduleBackgroundDrain(" in remote_store,
          "RemoteTaskStore.swift: must track draftExternalRevision separately from user typing and separate JournalWriter stateLock from disk ioLock to avoid MainActor priority inversion")
    check("struct PhoneTranscriptHost" in phone_remote_view
          and "struct PhoneHomeSuggestionsHost" in phone_remote_view
          and "final class ConversationViewportState" in phone_remote_view
          and "@State private var viewport = CGRect.zero" not in phone_remote_view,
          "PhoneRemoteView.swift: must isolate transcript/suggestions/viewport hosts so typing and keyboard animations never rebuild the conversation or WKWebView")
    page_surface = read("Apps/ClientUI/ClientPageSurface.swift")
    check("onGeometryChange(for: CGFloat.self)" in page_surface and "visibleMinY" in page_surface,
          "ClientPageSurface.swift: PhoneHeaderViewport must track minY via onGeometryChange instead of GeometryReader height rebuilds during keyboard animation")

    # 18. Context-pack per-section budgeting & full-window connector retention
    ir_py = read("Apps/MacApp/Context/interest_reading.py")
    check("pack_json[:" not in ir_py and "_serialize_budgeted_context_pack(" in ir_py,
          "interest_reading.py: must use per-section budgeting (_serialize_budgeted_context_pack) instead of global pack_json[:N] truncation")
    conn_py = read("Apps/MacApp/Context/connectors.py")
    check('"awaiting_reply"' in conn_py and "int(limit) * 6" not in conn_py,
          "connectors.py: recent_connector_digest must scan the full window per thread and reserve awaiting_reply DMs instead of limit * 6 truncation")

    # 19. Master orchestrator terminal turn/end error projection, bundle sync, and unified CI runner
    sa_retry = read("Vendor/SuperAgent/src/app/retry-health.ts")
    sa_sessions = read("Vendor/SuperAgent/src/app/sessions.ts")
    sa_http = read("Vendor/SuperAgent/src/app/http.ts")
    sa_bundle = read("Vendor/SuperAgent/lib/index.js")
    gateway_py = read("Apps/MacApp/Runtime/superagent_gateway.py")
    check("export interface TurnErrorStatus" in sa_retry and "turnError(" in sa_retry and "clearTurnError(" in sa_retry,
          "Vendor/SuperAgent/src/app/retry-health.ts: must project terminal turn/end errors via TurnErrorStatus")
    check("turnError(" in sa_sessions and "clearTurnError(" in sa_sessions,
          "Vendor/SuperAgent/src/app/sessions.ts: must expose turnError() and clear it on agent/disposed")
    check("orchestratorError" in sa_http and "sessions.turnError(" in sa_http,
          "Vendor/SuperAgent/src/app/http.ts: /orchestrator/api/state must expose orchestratorError from sessions.turnError()")
    check("orchestratorError" in sa_bundle and "clearTurnError" in sa_bundle,
          "Vendor/SuperAgent/lib/index.js: compiled bundle must include orchestratorError projection (rebuild with pnpm --dir Vendor/SuperAgent build)")
    check("def _parse_orchestrator_error(" in gateway_py
          and "def _is_non_retryable_orchestrator_error(" in gateway_py
          and "_orchestrator_error_matches_run(" in gateway_py,
          "superagent_gateway.py: must fast-fail active chat_runs on matching non-retryable orchestratorError instead of 240s idle retry")
    ci_yml = read(".github/workflows/ci.yml")
    runner_py = read("Tests/Support/run-agent-runtime-tests.py")
    check("Tests/Support/run-agent-runtime-tests.py" in ci_yml
          and "test_superagent_runtime.py" in runner_py
          and "pnpm --dir Vendor/SuperAgent test" in ci_yml,
          "ci.yml & run-agent-runtime-tests.py: CI must run unified AgentRuntime tests (including superagent_runtime) and Vendor/SuperAgent checks")

    # 20. Cross-source Today visible pulse contract & general Action Disclosure contract
    mb_py = read("Apps/MacApp/Context/morning_briefing.py")
    mr_py = read("Apps/MacApp/Context/memory_review.py")
    sa_rt = read("Apps/MacApp/Runtime/superagent_runtime.py")
    check("2–5 条" in mb_py
          and "不再输出 `## 今日焦点与必办` 或 `## 卡片：`" in mb_py
          and "## 今日焦点与必办\\n" not in mb_py
          and "## 卡片：<简短行动标题" not in mb_py
          and "无论来自哪一个外部渠道" in mb_py
          and "2–5 条" in mr_py
          and "不再重复生成 `## 今日焦点与必办` 或 `## 卡片：`" in mr_py,
          "morning_briefing.py & memory_review.py: Today briefing prompt must stay source-agnostic (2-5 visible pulse items) and omit UI-stripped ## 今日焦点与必办 / ## 卡片： sections")
    check("行动知会原则" in sa_rt
          and "仅当未对任何用户可见状态或外部对象做变更" in sa_rt
          and "行动知会硬规则（通用，不限工具类型）" in sa_rt,
          "superagent_runtime.py: MOMO_PROMPT_CONFIG must enforce general Action Disclosure across user-visible mutations while preserving [deposited] silent memory updates")

    # 21. Today reading cover OCR filtering/backfill/prefetch & Health/Telemetry poison-pill recovery
    ir_store_swift = read("Packages/MoMoAgentAgentClient/Sources/MoMoAgentClient/InterestReadingStore.swift")
    ir_client_swift = read("Packages/MoMoAgentAgentClient/Sources/MoMoAgentClient/InterestReadingClient.swift")
    health_sync_swift = read("Apps/iPhoneApp/Features/RemoteAgent/PhoneHealthSync.swift")
    health_reader_swift = read("Apps/iPhoneApp/Features/RemoteAgent/PhoneHealthReader.swift")
    sources_sync_swift = read("Apps/iPhoneApp/Features/RemoteAgent/PhoneSourcesSync.swift")
    check("def _detect_title_card_bytes_vision(" in ir_py
          and "def item_needs_cover_backfill(" in ir_py
          and "check_title_card=False" in ir_py,
          "interest_reading.py: must run server-side Vision OCR title-card filtering and backfill legacy text banners")
    check("item_needs_cover_backfill(it, store.images_dir, allow_ocr=False)" in gateway_py,
          "superagent_gateway.py: _maybe_ensure_today_interest_reading must check item_needs_cover_backfill(..., allow_ocr=False) without blocking the event loop")
    check("bypassDataChannel: true" in ir_client_swift
          and "loadOrClassifyTitleCard(at: fileURL)" in ir_store_swift
          and ir_store_swift.count("prefetchImages(for: items)") >= 3,
          "InterestReadingStore/Client: must bypass WebRTC DataChannel for covers, resume prefetchImages on reconnect/hydration/throttled refresh, and classify Vision OCR before publishing localImageURLs")
    check("where code == 400 || code == 409 || code == 413 || code == 422" in health_sync_swift
          and sources_sync_swift.count("where code == 400 || code == 409 || code == 413 || code == 422") >= 2,
          "PhoneHealthSync.swift & PhoneSourcesSync.swift: Health, PhoneSources, and DeviceTelemetry sync must drop poisoned 400/409/413/422 pending snapshots instead of wedging forever")
    check("func sanitizedProvenance(" in health_reader_swift
          and "func finiteNonNegative(" in health_reader_swift
          and "max: 3 * 86400" in health_reader_swift,
          "PhoneHealthReader.swift: must clamp workout/sleep durations and sanitize provenance/observation bounds before upload")
    for route in ("/context/v1/health", "/momo/v1/briefing/reading/image/"):
        check(f'"{route}"' in diag, f"TailnetDiagnostics.swift: missing route observability for {route}")
        check(f"'{route}'" in access or f'"{route}"' in access, f"access_server.py: missing phone-link.log route observability for {route}")

    # 22. Pre-connection lag elimination & cold-start chat scroll anchoring invariants
    m_record_chat = re.search(r"func recordChat\([\s\S]{0,3500}?\n    \}", diag)
    check(bool(m_record_chat and "queue.sync" not in m_record_chat.group(0) and "queue.async" in m_record_chat.group(0)),
          "TailnetDiagnostics.swift: recordChat must use non-blocking queue.async instead of queue.sync on MainActor")
    check("recordParsedStatus(" in diag and "recordParsedStatus(" in embedded_tailnet,
          "EmbeddedTailnet & TailnetDiagnostics: must pass pre-parsed status summary instead of double-parsing statusJSON")
    check("statusRefreshTask" in embedded_tailnet and "readinessPollTask" in embedded_tailnet,
          "EmbeddedTailnet.swift: must single-flight refreshStatus and share one readinessPollTask across concurrent waiters")
    check('"context-meta.json"' in phone_ctx_sync
          and "private actor ContextDiskWriter" in phone_ctx_sync
          and "private actor MemoryCacheWriter" in phone_ctx_sync,
          "PhoneContextSync.swift: must persist tiny metadata to context-meta.json and write multi-MB caches off MainActor")
    rec_summaries = read("Apps/iPhoneApp/Features/RemoteAgent/PhoneRecordingSummaries.swift")
    check("strippedLegacyWindow" in rec_summaries
          and "rawData.count > 256 * 1024" not in rec_summaries
          and "private actor SummaryDiskWriter" in rec_summaries,
          "PhoneRecordingSummaries.swift: must only compact legacy terminal windows and write recording-summaries.json off MainActor")
    m_sub_failed = re.search(r"failed:\s*\{\s*\[weak self\] error in[\s\S]{0,1400}?recordConnectionFailure", remote_store)
    check(bool(m_sub_failed and "self.flushPendingPersistence()" not in m_sub_failed.group(0)),
          "RemoteTaskStore.swift: ConversationSubscription failure callback must not call blocking flushPendingPersistence() mid-typing")
    check("localBridgesSnapshot" in remote_store,
          "RemoteTaskStore.swift: applyConversationSnapshot must preserve olderMessagesBefore when local history bridges contiguously")
    check("guard agent.connectionManager.state == .ready else { return }" in phone_remote_view,
          "PhoneRemoteView.swift: chat .task must wait until connectionManager.state == .ready before firing ancillary refreshes")
    chat_js = read("Apps/iPhoneApp/Features/Assistant/Rendering/Web/chat.js")
    chat_renderer = read("Apps/ClientUI/ChatRendererView.swift")
    check("function armEntryGuard(" in chat_js and "function applyEntryGuardNow(" in chat_js and "syncEntryScroll" in chat_js,
          "chat.js: must guard cold-start entry scroll placement against non-user stale scrollY=0 events and sync native scrollView")
    check("nativeEntryPlaced = false" in chat_renderer and "sentScroll = nil" in chat_renderer and "syncNativeEntryScroll(" in chat_renderer,
          "ChatRendererView.swift: must reset nativeEntryPlaced on recovery, reset sentScroll on reloadDocument, and sync native UIScrollView on cold start")
    recovery_view = read("Apps/ClientUI/RemoteTaskRecoveryView.swift")
    personal_brand = read("Apps/ClientUI/PersonalAgentBrand.swift")
    phone_root = read("Apps/iPhoneApp/Bootstrap/PhoneRootView.swift")
    check("var isConnecting: Bool = false" in recovery_view
          and "var suppressCalmConnectingBanner: Bool = false" in recovery_view
          and "var showsActionableBanner: Bool" in recovery_view
          and "suppressCalmConnectingBanner: true" in phone_remote_view
          and "private struct RemoteIdentityHeader: View" in phone_remote_view
          and '"正在连接 Mac"' not in phone_remote_view
          and "ConnectingHeaderSublabel" not in phone_remote_view
          and "PhoneTabConnectingOverlay" not in phone_root
          and "private struct ConnectingOrbitRing: View" in personal_brand
          and "private struct WordmarkShimmerSweep: View" in personal_brand
          and "case present, listening, thinking, working, speaking, settled, concerned, greeting, connecting" in personal_brand,
          "Mac-as-Backend UI contract: Chat & Local-First tabs must stay calm without transient '正在连接 Mac'/'正在连接中' overlays while keeping actionable outage recovery in RemoteTaskRecoveryView")
    check("breakDERP: Bool = false" in embedded_tailnet
          and "breakDERP: trigger == .longForeground || trigger == .manual" in phone_remote
          and "!Task.isCancelled && AgentTransportFailure.isCancelled(mapped)" in embedded_tailnet
          and "!Task.isCancelled && AgentTransportFailure.isCancelled(error)" in phone_remote,
          "EmbeddedTailnet & PhoneRemoteAgent: must break half-open DERP on long resume/manual and remap uncancelled internal CancellationError to link loss")
    check("defaultMaxRetryBackoff: TimeInterval = 20.0" in conn_mgr
          and "func wakeIfBackedOff()" in conn_mgr
          and "wakeIfBackedOff()" in phone_remote_view
          and "wakeIfBackedOff()" in phone_root,
          "PhoneMacConnectionManager & views: must bound foreground retry backoff at 20s and wake immediately on explicit user send")
    archive_sqlite = read("Packages/MoMoAgentKit/Sources/MoMoArchive/SQLite.swift")
    archive_reconcile = read("Packages/MoMoAgentKit/Sources/MoMoArchive/Reconciliation.swift")
    phone_receive = read("Apps/iPhoneApp/Application/Receiving/PhoneReceiveCoordinator.swift")
    check("reconcile_requests_response_id ON reconcile_requests(response_id)" in archive_sqlite
          and "sessions_source_deleted ON sessions(source_device, deleted, id)" in archive_sqlite
          and "receipt_outbox_sent_chunk ON receipt_outbox(sent, chunk_id)" in archive_sqlite
          and "mac_audio_uploads_uploaded ON mac_audio_uploads(upload_state, uploaded_at DESC, chunk_id)" in archive_sqlite
          and "func pruneExcessReconcileRequests(" in archive_sqlite
          and "func pendingReconcileResponseCount(" in archive_reconcile
          and "archive.pendingReconcileResponseCount(" in phone_receive
          and "reclaimFreelistStorage()" in phone_runtime,
          "MoMoArchive & PhoneReceiveCoordinator: must index reconcile_requests(response_id) and mac_audio_uploads_uploaded, prune stale reconcile rows, use index-only pendingReconcileResponseCount in recovery, and reclaim freelist pages")

    # 23. Full-stack iOS performance hygiene (history compaction, skip-unchanged diagnostics, upload query memoization, idle push backoff, off-MainActor disk writes, leaf SwiftUI isolation)
    sync_diag = read("Packages/MoMoAgentKit/Sources/MoMoArchive/ArchiveSyncDiagnostic.swift")
    mac_upload_store = read("Packages/MoMoAgentKit/Sources/MoMoArchive/MacAudioUploadStore.swift")
    phone_notifications = read("Apps/iPhoneApp/Features/RemoteAgent/PhoneNotifications.swift")
    check("compactTranscriptHistoryBatch(" in phone_runtime
          and "reclaimCompactedTranscriptStorage(fullVacuum: false)" in phone_runtime
          and "await refresh(reconcileFiles: false)" in phone_runtime,
          "PhoneRuntime.swift: must compact legacy transcript_versions in bounded maintenance batches and avoid cold-start full-archive file scans")
    check("skipIfUnchanged: Bool = false" in sync_diag
          and "syncDiagnosticRevision" in archive_sqlite
          and "skipIfUnchanged:" in phone_receive,
          "ArchiveSyncDiagnostic & PhoneReceiveCoordinator: must skip rewriting sync-receive-diagnostic.json when archive state is unchanged")
    check("macUploadRevision" in archive_sqlite
          and "cachedMacAudioUploadCounts" in mac_upload_store
          and "cachedUnsettledMacAudioEmpty" in mac_upload_store
          and "anchors.last(where:" not in mac_upload_store
          and "(self.pendingCount > 0 || self.failedCount > 0)" in uploader,
          "MacAudioUploadStore & AudioUploadCoordinator: must memoize upload counts/unsettled-empty by revision, binary-search transcript anchors, and skip idle pendingMacAudioUploads polls")
    check("private var foregroundPollInterval: Duration" in phone_notifications
          and ".seconds(300)" in phone_notifications
          and _phone_notifications_open_restores_final_target(phone_notifications),
          "PhoneNotifications.swift: must relax settled foreground push polling to 300s and call restoreTarget() for kind == \"final\" taps too")
    check("private actor HealthDiskWriter" in health_sync_swift
          and "private actor SourcesDiskWriter" in sources_sync_swift
          and "private actor TelemetryDiskWriter" in sources_sync_swift
          and "private actor VoiceprintCacheWriter" in phone_remote,
          "PhoneHealthSync, PhoneSourcesSync & PhoneRemoteAgent: must encode and write JSON state caches off MainActor")
    check("private struct RemoteWatchBadgeHost: View" in phone_remote_view
          and "private struct PhoneTodayTabHost: View" in phone_root
          and "private struct PhoneTabBarEdgeTouchOverlay: UIViewRepresentable" in phone_root,
          "PhoneRootView & PhoneRemoteView: must isolate watchStatus and memories into leaf hosts and cover floating TabBar edge margins")

    # 24. Unified DSH forked/isolated recursive Dream Agent (minimal harness, read-only recursive subagents, newest-first time-windowed tools, voiceprint auto-linking)
    context_store_py = read("Apps/MacApp/Context/context_store.py")
    connectors_py = read("Apps/MacApp/Context/connectors.py")
    memory_review_py = read("Apps/MacApp/Context/memory_review.py")
    daily_review_py = read("Apps/MacApp/Context/daily_review.py")
    transcript_ingestion_py = read("Apps/MacApp/Context/transcript_ingestion.py")
    gateway_py = read("Apps/MacApp/Runtime/superagent_gateway.py")
    sa_sessions_ts = read("Vendor/SuperAgent/src/app/sessions.ts")
    sa_http_ts = read("Vendor/SuperAgent/src/app/http.ts")
    sa_pim_ts = read("Vendor/SuperAgent/src/app/tools/momo-pim.ts")
    check("def list_sources_in_window(" in context_store_py and "def parse_time_bound(" in context_store_py,
          "context_store.py: must provide newest-first time-windowed list_sources_in_window with parse_time_bound")
    check("def list_connector_activity_in_window(" in connectors_py,
          "connectors.py: must provide time-windowed/sender-filtered list_connector_activity_in_window")
    check("def people_context(" in memory_review_py
          and "def auto_link_voiceprint_memory_file(" in memory_review_py
          and "subagent" in memory_review_py,
          "memory_review.py: must provide minimal factual people_context, voiceprint auto-link, and recursive subagent guidance")
    check('"window_start": window_start' in daily_review_py
          and 'if not evidence["has_more_batches"]:' in daily_review_py
          and "def _build_recording_window_pointer(" in daily_review_py,
          "daily_review.py: must persist review window, condense large recordings into lightweight recording_window_pointer, and attach final_synthesis_context on single-batch Dreams")
    check('speaker_role != "unattributed"' in transcript_ingestion_py,
          "transcript_ingestion.py: anonymous speaker cluster renumbering must not invalidate already-reviewed span hashes")
    check("def _call_dsh_memory_review(" in gateway_py
          and "def _run_memory_tool_op(" in gateway_py
          and "_MEMORY_READ_OPS" in gateway_py
          and "memory_session_id" in gateway_py
          and "auto_link_voiceprint_memory_file(" in gateway_py,
          "superagent_gateway.py: must route live Dream into DSH memory sessions, unify memory tool dispatch, enforce read-only subagent boundary, and auto-link voiceprints")
    check("export const isMemorySession" in sa_sessions_ts
          and "async runMemoryReview(" in sa_sessions_ts
          and "momoMemorySessionTools(parent, true)" in sa_sessions_ts
          and "'POST memory-review':" in sa_http_ts
          and "export function momoMemorySessionTools(" in sa_pim_ts,
          "Vendor/SuperAgent: must expose isolated DSH memory-review session with read-only recursive subagents and no host shell/PIM side effects")

    # 25. Orchestrator prefix-cache preservation, tail momo-memory context, and router pruner isolation (#259)
    m_policy_sec = re.search(
        r"systemPrompt\.section\(\{\s*name:\s*'dsh-superagent-policy'[\s\S]{0,1200}?\}\)",
        sa_sessions,
    )
    check(
        bool(
            m_policy_sec
            and "momoMemoryPromptBlock" not in m_policy_sec.group(0)
            and "BRIEFING.md" not in m_policy_sec.group(0)
        ),
        "Vendor/SuperAgent/src/app/sessions.ts: surface-0 dsh-superagent-policy section must not embed dynamic momoMemoryPromptBlock or BRIEFING.md",
    )
    check(
        bool(
            re.search(
                r"systemPrompt\.context\(\{\s*name:\s*'momo-memory'[\s\S]{0,300}?momoMemoryPromptBlock\(\{\s*includeBriefing:\s*!master\s*\}\)",
                sa_sessions,
            )
        ),
        "Vendor/SuperAgent/src/app/sessions.ts: dynamic momo-memory must be injected via tail systemPrompt.context with includeBriefing: !master",
    )
    cordis_patch = read("Vendor/SuperAgent/cordis.patch.yml")
    router_idx = cordis_patch.find("id: dsh-superagent-router-preset")
    router_block = cordis_patch[router_idx:] if router_idx != -1 else ""
    check(
        router_idx != -1
        and "toolResultPruner: true" in router_block
        and "dsh-compaction-tool-result-pruner" not in router_block
        and "retainTokens:" not in router_block,
        "Vendor/SuperAgent/cordis.patch.yml: dsh-superagent-router-preset must isolate toolResultPruner: true, omit tool-result-pruner, and avoid hardcoding retainTokens",
    )

    # 26. Connecting-state tab-switch & keyboard responsiveness + anti-storm invariants
    brand_swift = read("Apps/ClientUI/PersonalAgentBrand.swift")
    orbit_idx = brand_swift.find("private struct ConnectingOrbitRing:")
    orbit_block = brand_swift[orbit_idx:] if orbit_idx != -1 else ""
    check(
        orbit_idx != -1
        and "if visible {" in orbit_block
        and "ConnectingOrbitLayerView(" in orbit_block
        and 'CABasicAnimation(keyPath: "transform.rotation.z")' in orbit_block,
        "PersonalAgentBrand.swift: ConnectingOrbitRing must mount only if visible and drive iOS orbit rotation on Render Server via CABasicAnimation",
    )
    shimmer_idx = brand_swift.find("private struct WordmarkShimmerSweep:")
    shimmer_block = brand_swift[shimmer_idx:orbit_idx] if (shimmer_idx != -1 and orbit_idx > shimmer_idx) else ""
    check(
        shimmer_idx != -1
        and "WordmarkShimmerLayerView(" in shimmer_block
        and 'CABasicAnimation(keyPath: "transform.translation.x")' in shimmer_block,
        "PersonalAgentBrand.swift: WordmarkShimmerSweep must drive iOS shimmer sweep on Render Server via CABasicAnimation",
    )

    context_sync_swift = read("Apps/iPhoneApp/Features/RemoteAgent/PhoneContextSync.swift")
    check(
        "private(set) var cachedFallbackBriefing: DreamBriefingDocument?" in context_sync_swift
        and "cachedFallbackBriefing = resolved" in context_sync_swift,
        "PhoneContextSync.swift: must precompute cachedFallbackBriefing off SwiftUI body inside setMemories",
    )

    remote_view_swift = read("Apps/iPhoneApp/Features/RemoteAgent/PhoneRemoteView.swift")
    check(
        "private struct PhoneTaskRecoveryHost:" in remote_view_swift
        and "PersonalAgentSlot(size: size, active: active" in remote_view_swift
        and "PersonalAgentSlot(size: size, active: true" not in remote_view_swift
        and "RemoteWatchBadgeHost(active: active" in remote_view_swift
        and "agent.context?.cachedFallbackBriefing" in remote_view_swift
        and "DreamBriefingDocument.resolve(" not in remote_view_swift
        and "ConnectingHeaderSublabel" not in remote_view_swift
        and ".scrollDismissesKeyboard(.interactively)" not in remote_view_swift
        and "PhoneConversationViewportObserver(" in remote_view_swift,
        "PhoneRemoteView.swift: must isolate PhoneTaskRecoveryHost, gate avatar/watch activity on active, keep header free of transient connecting overlays, isolate viewport geometry observer, and avoid competing .scrollDismissesKeyboard(.interactively)",
    )

    # 27. iOS keyboard expand/collapse & 3rd-party IME stability invariants
    chat_renderer_swift = read("Apps/ClientUI/ChatRendererView.swift")
    dismiss_idx = chat_renderer_swift.find("func dismissKeyboardOnDrag(")
    dismiss_block = chat_renderer_swift[dismiss_idx:dismiss_idx + 1200] if dismiss_idx != -1 else ""
    check(
        "web.scrollView.keyboardDismissMode = .none" in chat_renderer_swift
        and "web.scrollView.keyboardDismissMode = .interactive" not in chat_renderer_swift
        and "didDismissKeyboardForCurrentDrag" in dismiss_block
        and "case .changed:" in dismiss_block
        and "resignFirstResponder" in dismiss_block
        and "lastAppliedDark" in chat_renderer_swift,
        "ChatRendererView.swift: must keep WKWebView.scrollView.keyboardDismissMode = .none, use single-shot .changed-only resignFirstResponder in dismissKeyboardOnDrag, and diff-guard configureBackground via lastAppliedDark",
    )
    composer_surface_swift = read("Apps/ClientUI/ComposerSurface.swift")
    client_controls_swift = read("Apps/ClientUI/ClientControls.swift")
    check(
        "func handleFocusChange(" in composer_surface_swift
        and "controller?.handleFocusChange(" in composer_surface_swift
        and "@State private var nativeFocused" not in client_controls_swift
        and "@State private var focusComposeTask" not in client_controls_swift,
        "ComposerSurface & ClientControls: must own focus/scroll timer in NativeComposerController without mutating SwiftUI @State during textViewDidBeginEditing/EndEditing",
    )

    root_view_swift = read("Apps/iPhoneApp/Bootstrap/PhoneRootView.swift")
    check(
        "PhoneTabConnectingOverlay" not in root_view_swift
        and "agent.context?.cachedFallbackBriefing" in root_view_swift
        and root_view_swift.count("allowsAutoRefresh:") >= 2
        and "!isKeyboardVisible" in root_view_swift,
        "PhoneRootView.swift: must omit transient PhoneTabConnectingOverlay, reuse cachedFallbackBriefing, pass allowsAutoRefresh to Today/Memory, and yield tab-bar edge overlay when keyboard is visible",
    )

    today_view_swift = read("Apps/ClientUI/TodayMagazineView.swift")
    check(
        "var allowsAutoRefresh: () -> Bool = { true }" in today_view_swift
        and ".task {\n            guard allowsAutoRefresh() else { return }" in today_view_swift,
        "TodayMagazineView.swift: .task auto-refresh must be gated by allowsAutoRefresh()",
    )

    memory_view_swift = read("Apps/iPhoneApp/Features/RemoteAgent/RemoteMemoryView.swift")
    check(
        "var allowsAutoRefresh: () -> Bool = { true }" in memory_view_swift
        and ".task {\n            guard allowsAutoRefresh() else { return }" in memory_view_swift
        and ".scrollDismissesKeyboard(.interactively)" not in memory_view_swift,
        "RemoteMemoryView.swift: .task auto-refresh must be gated by allowsAutoRefresh() and avoid .scrollDismissesKeyboard(.interactively)",
    )

    runtime_swift = read("Apps/iPhoneApp/Bootstrap/PhoneRuntime.swift")
    check(
        runtime_swift.count("remoteAgent.connectionManager.permitsForegroundTransfers") >= 3
        and runtime_swift.count("self.remoteAgent.connectionManager.permitsForegroundTransfers") >= 2,
        "PhoneRuntime.swift: must gate foreground syncRemoteTranscriptsFromMac / lifeIllustrations behind permitsForegroundTransfers",
    )

    avatar_html = read("Apps/iPhoneApp/Features/Assistant/Rendering/Web/agent-avatar.html")
    check(
        "actor.setLowPower(appearance.lowPower || expression === 'connecting');" in avatar_html,
        "agent-avatar.html: must enable low-power 15fps breathing cadence when expression === 'connecting'",
    )

    remote_task_store = read("Packages/MoMoAgentAgentClient/Sources/MoMoAgentClient/RemoteTaskStore.swift")
    check(
        "final class DraftWriter" in remote_task_store
        and "persistDraftInBackground()" in remote_task_store
        and "private func resolveTaskActivity()" in remote_task_store
        and "public private(set) var isEmpty" in remote_task_store,
        "RemoteTaskStore.swift: must persist typing drafts via tiny DraftWriter sidecar (not multi-MB tasks.json), cache O(N) waitingForReply/hasActiveTask, and store isEmpty",
    )

    phone_remote_view = read("Apps/iPhoneApp/Features/RemoteAgent/PhoneRemoteView.swift")
    check(
        "private struct PhoneTasksHeaderButton: View" in phone_remote_view
        and "let avatarActive = active && !editingState.isEditing" in phone_remote_view,
        "PhoneRemoteView.swift: must isolate PhoneTasksHeaderButton from PhoneRemoteView and pause Avatar WKWebView while ComposerEditingState.isEditing",
    )

    chat_renderer = read("Apps/ClientUI/ChatRendererView.swift")
    check(
        "let payloadRenderChanged = sent.map { !payload.isSameSessionRenderEquivalent(to: $0) } ?? true" in chat_renderer
        and "let needsFullPayload = (tailPatch == nil && payloadRenderChanged)" in chat_renderer,
        "ChatRendererView.swift: scrollRequest updates must check isSameSessionRenderEquivalent before triggering full JSON payload re-encode",
    )

    chat_js = read("Apps/iPhoneApp/Features/Assistant/Rendering/Web/chat.js")
    check(
        "function handleViewportResize()" in chat_js and "syncBubbleRegions(140)" in chat_js,
        "chat.js: must coalesce bubble-region IPC on viewport/keyboard resize instead of posting every animation frame",
    )

    archive_sqlite = read("Packages/MoMoAgentKit/Sources/MoMoArchive/SQLite.swift")
    mac_audio_store = read("Packages/MoMoAgentKit/Sources/MoMoArchive/MacAudioUploadStore.swift")
    check(
        "transcription_jobs_incomplete" in archive_sqlite
        and "mac_audio_uploads_actionable" in archive_sqlite
        and "WITH candidates(chunk_id) AS MATERIALIZED" in mac_audio_store
        and "CROSS JOIN chunks c ON c.id = cand.chunk_id" in mac_audio_store
        and "FROM transcription_jobs j" in mac_audio_store,
        "SQLite.swift / MacAudioUploadStore.swift: must maintain partial indexes and CROSS JOIN index-driven upload queries without scanning 40k+ completed chunks",
    )

    rec_summaries = read("Apps/iPhoneApp/Features/RemoteAgent/PhoneRecordingSummaries.swift")
    check(
        "archive.timelineRevisionToken()" in rec_summaries
        and "idlePollStreak" in rec_summaries,
        "PhoneRecordingSummaries.swift: must gate validTimelineSummaryRevisions behind timelineRevisionToken() and apply adaptive poll backoff",
    )

    # 27. Watch recording continuity & reconciliation receipt-hold anti-storm invariants
    watch_audio_swift = read("Apps/WatchApp/Platform/WatchAudioSession.swift")
    occupied_idx = watch_audio_swift.find("static func microphoneIsOccupied(")
    occupied_block = watch_audio_swift[occupied_idx:occupied_idx + 500] if occupied_idx != -1 else ""
    check(
        occupied_idx != -1
        and ".insufficientPriority" in occupied_block
        and ".cannotInterruptOthers" in occupied_block
        and ".siriIsRecording" in occupied_block
        and ".isBusy" in occupied_block,
        "WatchAudioSession.swift: microphoneIsOccupied must include cannotInterruptOthers/siriIsRecording/isBusy alongside insufficientPriority",
    )

    watch_runtime_swift = read("Apps/WatchApp/Application/WatchRuntime.swift")
    recover_idx = watch_runtime_swift.find("private func recoverCapture(")
    recover_block = watch_runtime_swift[recover_idx:recover_idx + 1400] if recover_idx != -1 else ""
    check(
        "preferImmediate: true" in watch_runtime_swift
        and recover_idx != -1
        and "continuitySession.ensureActive()" in recover_block,
        "WatchRuntime.swift: interruptionEnded must seize immediate recovery window and recoverCapture must ensure WatchContinuitySession is active",
    )

    reconcile_swift = read("Packages/MoMoAgentKit/Sources/MoMoRecording/Ledger/RecordingReconciliation.swift")
    recording_store_swift = read("Packages/MoMoAgentKit/Sources/MoMoRecording/Ledger/RecordingStore.swift")
    recording_db_swift = read("Packages/MoMoAgentKit/Sources/MoMoRecording/Ledger/RecordingDatabase.swift")
    expired_idx = reconcile_swift.find("case .expired:")
    expired_block = reconcile_swift[expired_idx:expired_idx + 400] if expired_idx != -1 else ""
    check(
        expired_idx != -1
        and "if chunk.state == .removed { continue }" in expired_block
        and "state NOT IN ('acknowledged','removed','deleted')" in reconcile_swift
        and "reconciliation_receipt_holds" not in reconcile_swift
        and "receiptNeedsReconciliation" not in recording_store_swift,
        "RecordingReconciliation.swift / RecordingStore.swift: reconciliation must stay strictly pending-only, treat removed chunks as terminal, and never re-introduce circular receipt holds",
    )

    # 28. iOS tab-switch WebKit IPC, Today toolbar/pager isolation, and Library O(1) illustration lookup invariants
    check(
        "final class TabSwitchPreservingWebContainer<" in brand_swift
        and "tabContainerView.insertSubview(webView, at: 0)" in brand_swift
        and "isFraudulentWebsiteWarningEnabled = false" in brand_swift
        and "decidePolicyFor action: WKNavigationAction) async ->" not in brand_swift,
        "PersonalAgentBrand.swift: must wrap iOS WKWebView in TabSwitchPreservingWebContainer scoped to UITabBarController.view, disable SafeBrowsing for local files, and avoid async decidePolicyFor",
    )
    check(
        "TabSwitchPreservingWebContainer(webView: makeWebView(context: context))" in chat_renderer_swift
        and "isFraudulentWebsiteWarningEnabled = false" in chat_renderer_swift,
        "ChatRendererView.swift: must wrap iOS Chat WKWebView in TabSwitchPreservingWebContainer and disable SafeBrowsing for local files",
    )
    interest_store_swift = read("Packages/MoMoAgentAgentClient/Sources/MoMoAgentClient/InterestReadingStore.swift")
    check(
        "public private(set) var editionSummaryByDay: [String: TodayEditionSummary]" in interest_store_swift
        and "if currentEdition != resolved" in interest_store_swift
        and "availableDays != nextAvailableDays" in interest_store_swift,
        "InterestReadingStore.swift: must maintain O(1) editionSummaryByDay index and diff-guard @Observable writes in applyEdition",
    )
    check(
        "private struct TodayEditionSwitcherBar: View" in today_view_swift
        and "private struct TodayRefreshMenuButton: View" in today_view_swift
        and "store.editionSummaryByDay" in today_view_swift
        and "var isTabSelected: Bool = true" in today_view_swift
        and "syncPagerToActiveDayIfNeeded" in today_view_swift
        and "private var summaryByDay:" not in today_view_swift,
        "TodayMagazineView.swift: must isolate TodayEditionSwitcherBar/TodayRefreshMenuButton toolbar leaves, use O(1) editionSummaryByDay, and gate horizontal pager scrollTo behind isTabSelected + alignment",
    )
    interest_views_swift = read("Apps/ClientUI/InterestReadingViews.swift")
    check(
        "private struct InterestReadingRefreshButton: View" in interest_views_swift
        and "self.isRefreshing = store.isRefreshing" not in interest_views_swift,
        "InterestReadingViews.swift: must isolate store.isRefreshing into leaf InterestReadingRefreshButton",
    )
    library_view_swift = read("Apps/iPhoneApp/Features/Library/LibraryView.swift")
    check(
        "illustrations.readyItems(forDay: dayKey(day))" in library_view_swift
        and "(illustrations?.items ?? []).filter" not in library_view_swift
        and "var isTabSelected: Bool = true" in library_view_swift
        and "syncPagerToSelectedDayIfNeeded" in library_view_swift,
        "LibraryView.swift: must use O(1) illustrations.readyItems(forDay:) and gate horizontal pager scrollTo behind isTabSelected + alignment",
    )
    check(
        "isTabSelected: selectedTab == .today" in root_view_swift
        and "isTabSelected: selectedTab == .transcripts" in root_view_swift,
        "PhoneRootView.swift: must pass isTabSelected to Today and Transcripts tabs",
    )

    # 29. Watch battery endurance (preserving HKWorkoutSession keep-alive), Today vertical scroll smoothness,
    #     and Mac Home DERP silent brownout auto-recovery invariants
    watch_continuity_swift = read("Apps/WatchApp/Platform/WatchContinuitySession.swift")
    check(
        "configuration.activityType = .mindAndBody" in watch_continuity_swift
        and "configuration.locationType = .indoor" in watch_continuity_swift
        and "HKWorkoutSession(" in watch_continuity_swift
        and "associatedWorkoutBuilder(" not in watch_continuity_swift
        and "HKLiveWorkoutDataSource(" not in watch_continuity_swift,
        "WatchContinuitySession.swift: must preserve indoor .mindAndBody HKWorkoutSession keep-alive without HKLiveWorkoutBuilder/HR collection wakeups",
    )
    check(
        "history_audit_cursor" not in reconcile_swift
        and "allowHistoricalAudit" not in reconcile_swift
        and "retentionInterval: TimeInterval = 86_400" in reconcile_swift
        and "func compactStorageIfNeeded(" in reconcile_swift
        and "if admitted > maxRowID" in reconcile_swift
        and "PRAGMA auto_vacuum = INCREMENTAL" in recording_db_swift
        and "PRAGMA incremental_vacuum(" in reconcile_swift
        and "SELECT r.rowid,r.application FROM receipts r\n                JOIN chunks c ON c.id=r.chunk_id" in recording_store_swift,
        "RecordingReconciliation.swift / RecordingStore.swift / RecordingDatabase.swift: must eliminate full-history removed-chunk audits, join chunks in receipt outbox queries, tighten retention to 24h, clamp audio_batch across VACUUM, and enable incremental SQLite compaction",
    )
    admit_idx = watch_runtime_swift.find("private func admitAudioBatch(")
    admit_end = watch_runtime_swift.find("private func submitFileBatch(", admit_idx) if admit_idx != -1 else -1
    admit_block = watch_runtime_swift[admit_idx:admit_end] if admit_idx != -1 and admit_end != -1 else ""
    sealed_idx = watch_runtime_swift.find("if hasSealedChunk {")
    sealed_block = watch_runtime_swift[sealed_idx:sealed_idx + 300] if sealed_idx != -1 else ""
    compact_idx = watch_runtime_swift.find("store.compactStorageIfNeeded()")
    compact_context = watch_runtime_swift[max(0, compact_idx - 350):compact_idx + 100] if compact_idx != -1 else ""
    check(
        admit_idx != -1
        and "transport.isReachable" not in admit_block
        and "hasLocalSyncEndpoint" not in admit_block
        and "pendingAudioSubmissionTimes.removeAll()" in admit_block
        and "pendingChunkPage(after: previous, through: end, limit: 64)" in admit_block
        and sealed_idx != -1
        and "requestReconciliation(flushAudio: false)" in sealed_block
        and "requestReconciliation(flushAudio: true)" not in sealed_block
        and "reconciliationGraceInterval" in watch_runtime_swift
        and "pendingAudioSubmissionTimes" in watch_runtime_swift
        and "lastHistoricalAuditPageAt" not in watch_runtime_swift
        and compact_idx != -1
        and "worker == nil" in compact_context
        and "captureState.activity != .recording" in compact_context,
        "WatchRuntime.swift: must preserve 5-minute unattended battery batching (hasSealedChunk flushAudio: false), guard periodic reconcileRequest with per-chunk submission grace timestamps, eliminate historical audit polling, and run SQLite compaction strictly while capture is idle",
    )
    wc_transport_swift = (ROOT / "Packages/MoMoAgentKit/Sources/MoMoLink/WatchConnectivity/WatchConnectivityTransport.swift").read_text()
    watch_status_view_swift = (ROOT / "Apps/iPhoneApp/Features/Library/WatchStatusView.swift").read_text()
    reconcile_section_idx = watch_runtime_swift.find("if linkActivated, pendingReceiver == nil")
    reconcile_section = watch_runtime_swift[reconcile_section_idx:reconcile_section_idx + 1500] if reconcile_section_idx != -1 else ""
    reconcile_bulk_idx = reconcile_section.find("startLocalBulkSyncIfPossible()")
    reconcile_file_idx = reconcile_section.find("try await submitFileBatch(")
    check(
        "fallbackCandidates" not in watch_runtime_swift
        and "transport.isReachable ? 90 : 300" not in watch_runtime_swift
        and "saveControlPosition(0, kind: .receipt)" not in watch_runtime_swift
        and "WatchTransportPolicy" in watch_runtime_swift
        and "shouldAllowInteractiveReceiptBatch(" in watch_runtime_swift
        and "hasPendingControlMessages(afterSavedPositions: true" in watch_runtime_swift
        and "if localBulkSyncTask == nil {" in reconcile_section
        and reconcile_bulk_idx != -1
        and reconcile_file_idx != -1
        and reconcile_bulk_idx < reconcile_file_idx
        and "statusRequestBudget.reachabilityRestored(" in wc_transport_swift
        and "pendingReceiptBucket(" in wc_transport_swift
        and "guard self.session.activationState == .activated, self.session.isReachable else {" in wc_transport_swift
        and "initialViewing: false, continuousViewing: false" in remote_view_swift
        and "initialViewing: true, continuousViewing: true, intervalSeconds: 5" in watch_status_view_swift,
        "Watch transport power invariants: must enforce single-channel localBulkSync vs BLE transferFile ordering, remove AudioBlock fallbackCandidates overlay, pace unattended reconciliation/receiptApplied with monotonic cursors, bucket phone receipt counts, suppress idle reachability status_request flaps, and avoid continuous viewing:true polling on Chat",
    )
    check(
        "actor VisionTitleCardClassifier" in interest_store_swift
        and "kCGImageSourceThumbnailMaxPixelSize: 512" in interest_store_swift
        and "final class EditionSlot" in interest_store_swift
        and "final class CoverImageSlot" in interest_store_swift
        and "func setVerticalScrolling(" in interest_store_swift,
        "InterestReadingStore.swift: must serialize Vision OCR on <=512px thumbnails, isolate per-day/per-image Observation slots, and pause background prefetch/OCR during vertical scroll",
    )
    check(
        "private struct InterestReadingCardHost: View" in interest_views_swift
        and ".lineLimit(2, reservesSpace: true)" in interest_views_swift
        and ".frame(width: 12, height: 12)" in interest_views_swift,
        "InterestReadingViews.swift: must isolate per-card cover observation, reserve 2-line title space, and fix mini ProgressView frame to prevent mid-scroll height jumps",
    )
    phone_sources_reader = read("Apps/iPhoneApp/Features/RemoteAgent/PhoneSourcesReader.swift")
    check(
        "eventKitQueue" in phone_sources_reader
        and "motionQueue" in phone_sources_reader
        and "to: .main)" not in phone_sources_reader,
        "PhoneSourcesReader.swift: must execute synchronous EventKit calendar reads and CoreMotion queries strictly off MainActor",
    )
    check(
        "struct HomeDERPHealthPolicy" in embedded_tailnet
        and "func checkHomeDERPHealthOnce(" in embedded_tailnet
        and '"brownout-break-derp"' in embedded_tailnet,
        "EmbeddedTailnet.swift: must monitor Home DERP silent brownouts on macOS with anti-thrashing HomeDERPHealthPolicy and wake(breakDERP: true)",
    )

    # 30. Pure UIKit ChatKeyboardDockedContainer, zero toxic IME watchdogs, off-main Swift 6 callbacks, and WC cancel hygiene
    desktop_kb_swift = read("Apps/iPhoneApp/Features/RemoteAgent/PhoneDesktopKeyboard.swift")
    wc_transport_swift = read("Packages/MoMoAgentKit/Sources/MoMoLink/WatchConnectivity/WatchConnectivityTransport.swift")
    check(
        "final class ChatKeyboardDockedViewController<" in composer_surface_swift
        and "let composerBar: NativeChatComposerBarView" in composer_surface_swift
        and "view.safeAreaLayoutGuide.bottomAnchor" in composer_surface_swift
        and "keyboardWillChangeFrameNotification" in composer_surface_swift
        and "contentHost.safeAreaRegions = [.container]" in composer_surface_swift
        and "override func viewWillDisappear(" in composer_surface_swift
        and "didEnterBackgroundNotification" in composer_surface_swift
        and "final class ComposerHostBridge" in composer_surface_swift
        and '"markedBegin"' in composer_surface_swift
        and '"markedCommit"' in composer_surface_swift
        and "zombieResign" not in composer_surface_swift
        and "watchdogReload" not in composer_surface_swift
        and "reloadInputViews(" not in composer_surface_swift
        and "performBoundedSessionReset" not in composer_surface_swift
        and "focusedTapProbe" not in composer_surface_swift
        and "UIGestureRecognizerDelegate" not in composer_surface_swift,
        "ComposerSurface.swift: must dock pure-UIKit NativeChatComposerBarView directly inside ChatKeyboardDockedViewController, resign cleanly on viewWillDisappear/didEnterBackground, record privacy-safe UITextInput milestones, and never run zombieResign/watchdogReload/reloadInputViews/session-reset/custom tap probes",
    )
    check(
        "ChatKeyboardDockedContainer(\n            store: store,\n            composerController: composerController," in phone_remote_view
        and ".safeAreaInset(edge: .bottom)" not in phone_remote_view,
        "PhoneRemoteView.swift: must host chat transcript + pure-UIKit composer in ChatKeyboardDockedContainer instead of SwiftUI .safeAreaInset(edge: .bottom)",
    )
    phone_remote_agent_swift = read("Apps/iPhoneApp/Features/RemoteAgent/PhoneRemoteAgent.swift")
    check(
        "public func rebindConnection(" in remote_store
        and "existingStore.rebindConnection(" in phone_remote_agent_swift,
        "RemoteTaskStore.swift + PhoneRemoteAgent.swift: route failover/promotion must rebind transport in-place via rebindConnection() instead of destroying/re-decoding RemoteTaskStore on MainActor",
    )
    check(
        "override var canBecomeFirstResponder: Bool { false }" in chat_renderer_swift
        and "var onDismissKeyboard: (() -> Void)? = nil" in chat_renderer_swift,
        "ChatRendererView.swift: read-only ChatWKWebView must refuse firstResponder and route drag dismissal through targeted onDismissKeyboard",
    )
    check(
        "hasActiveTextInputFirstResponder" in root_view_swift
        and "Tab(String(localized: \"聊天\"), systemImage: \"bubble.left.and.bubble.right\", value: .chat) {\n                // Mount PhoneRemoteView directly" in root_view_swift,
        "PhoneRootView.swift: must mount PhoneRemoteView directly without empty NavigationStack wrapper and yield PhoneTabBarEdgeTouchOverlay whenever any text input is firstResponder",
    )
    check(
        "func setKeyboardActive(" in desktop_kb_swift
        and "didEnterBackgroundNotification" in desktop_kb_swift,
        "PhoneDesktopKeyboard.swift: must defer becomeFirstResponder off SwiftUI updates and resign on background",
    )
    check(
        "nonisolated static func queryMergedMotionRecords(" in phone_sources_reader
        and "private nonisolated static func queryCalendarRecords(" in phone_sources_reader
        and "private nonisolated static func queryRemindersRecords(" in phone_sources_reader
        and "private nonisolated static func writeVisits(" in phone_sources_reader,
        "PhoneSourcesReader.swift: off-main Objective-C callback wrappers (CoreMotion, EventKit, visits disk I/O) must be nonisolated static so Swift 6 never traps on @MainActor executor checks",
    )
    check(
        "Self.cancelQueue.async" in wc_transport_swift,
        "WatchConnectivityTransport.swift: confirmControlDelivery must cancel outstandingUserInfoTransfers off MainActor to avoid 0x8BADF00D watchdog stalls",
    )

    # 31. Mac-as-Backend full refactor invariants: hot-swappable RoutedBackendEndpoint (zero-rebuild route switch),
    #     concurrent plain-text sends, Relay prewarm/reuse, compose prewarm, opt-in SSE domain invalidation,
    #     calm backend UI (zero magic-number suppression patches), plain-text prepareSubmission short-circuit,
    #     and deferred diagnostic persists
    phone_context_sync = read("Apps/iPhoneApp/Features/RemoteAgent/PhoneContextSync.swift")
    rtc_transport_py = read("Apps/MacApp/Access/rtc_transport.py")
    check(
        "public final class RoutedBackendEndpoint" in agent_client
        and "func update(baseURL: URL, transport: (any AgentTransport)?) throws" in agent_client
        and "mainEndpoint.update(baseURL: promoted.baseURL" in phone_remote_agent_swift
        and "private(set) var backendDataClient: AgentClient?" in phone_remote_agent_swift,
        "AgentClient.swift + PhoneRemoteAgent.swift: must hot-swap (baseURL, transport) in-place via RoutedBackendEndpoint without reconstructing ancillary stores on route switch",
    )
    check(
        "defaultShortBackgroundResumeThreshold" not in conn_mgr
        and "PendingOutboxBannerPolicy" not in recovery_view
        and "var showsActionableBanner: Bool" in recovery_view
        and '"正在恢复同步"' not in recovery_view
        and '"正在连接中"' not in recovery_view
        and '"正在恢复连接…"' not in recovery_view,
        "PhoneMacConnectionManager + RemoteTaskRecoveryView: must rely on single-source-of-truth showsActionableBanner without 15s/3s magic-number suppression patches or transient retry/connecting banner strings",
    )
    check(
        "private var inFlightSubmissions: Set<UUID>" in remote_store
        and "private var pendingMessagePosts: [UUID: Task<AgentRun, Error>]" in remote_store
        and "func canSubmitConcurrently(" in remote_store
        and "isSubmitting" not in remote_store,
        "RemoteTaskStore.swift: must allow independent plain-text shared messages to submit concurrently without single-slot isSubmitting head-of-line blocking",
    )
    check(
        "public func prewarm()" in relay_transport
        and "func prewarm() async" in relay_transport,
        "RelayTransport.swift: must expose single-flight prewarm() so launch/foreground/compose can warm E2EE WebSocket ahead of send",
    )
    check(
        "func prewarmForCompose()" in phone_remote_agent_swift
        and "reusedTransport: (any AgentTransport)? = nil" in phone_remote_agent_swift
        and "relayTransport?.prewarm()" in phone_remote_agent_swift
        and "agent.prewarmForCompose()" in phone_remote_view,
        "PhoneRemoteAgent.swift + PhoneRemoteView.swift: must prewarm Relay/Tailnet on launch/compose, start store.foreground() in parallel, and reuse verified transports across switchRoute/connect",
    )
    check(
        "def publish_ephemeral(" in conv_events
        and "domain_events=True" in gateway_py
        and 'suffix == "/invalidate"' in gateway_py
        and "def notify_domain_changed(" in ctx
        and "{'after', 'domains'}" in rtc_transport_py
        and "onResourceInvalidated" in remote_store
        and "func handleResourceInvalidated(" in phone_remote_agent_swift,
        "Mac + iOS SSE domain invalidation: must support opt-in domains=1 ephemeral resource.changed wakeups without mutating conversation cursor",
    )
    check(
        "guard hasRecordingAttachments || hasSourceLinks else { return }" in phone_context_sync,
        "PhoneContextSync.swift: prepareSubmission must short-circuit plain-text messages before querying archive or running regex",
    )
    check(
        "try update(id, persistImmediately: false) { $0.deliveryStartedAt = now() }" in remote_store
        and "try update(id, persistImmediately: false) { $0.sourcesPreparedAt = now() }" in remote_store,
        "RemoteTaskStore.swift: diagnostic timestamps deliveryStartedAt/sourcesPreparedAt must piggyback on firstAttemptAt persist instead of writing full tasks.json synchronously",
    )

    # 32. Chat cold-launch & WeType fast-typing decoupling invariants:
    #     - Off-main/lazy hydration for context.json (15+ MB), memories-cache.json, and recording-summaries.json
    #     - Tiny WAL OutboxWriter (`tasks.json.outbox`) on send/submit/SSE instead of synchronous multi-MB tasks.json rewrites
    #     - Chat-first cold start (deferred non-Chat library/ancillary sync storm, 25-row placeholder transcript, deferred Avatar WKWebView)
    #     - WeType 75pt dock-only boot guard + prefix-preserving send clear
    check(
        "deferHeavyDiskLoad: Bool = false" in phone_context_sync
        and "func ensureSourcesHydrated() async throws" in phone_context_sync
        and "func ensureMemoriesHydrated() async" in phone_context_sync
        and "deferHeavyDiskLoad: true" in phone_remote_agent_swift
        and "deferDiskLoad: Bool = false" in rec_summaries
        and "func ensureHydrated() async throws" in rec_summaries,
        "PhoneContextSync + PhoneRecordingSummaries + PhoneRemoteAgent: must defer multi-MB context.json/memories-cache/recording-summaries disk decoding off MainActor on cold launch",
    )
    check(
        "private final class OutboxWriter:" in remote_store
        and "private func persistOutbox(" in remote_store
        and "outboxCursorBlockedGeneration" in remote_store
        and 'journalFile.appendingPathExtension("outbox")' in remote_store,
        "RemoteTaskStore.swift: must persist send/submit/SSE mutations via tiny OutboxWriter WAL sidecar with cursor-safety barrier instead of synchronously re-encoding multi-MB tasks.json on MainActor",
    )
    check(
        "func setActiveTabIsChat(_ active: Bool)" in phone_runtime
        and "scheduleDeferredForegroundLibraryWork()" in phone_runtime
        and "scheduleDeferredAncillaryStart()" in phone_remote_agent_swift
        and "func ensureAncillaryServicesStarted()" in phone_remote_agent_swift
        and "snapshot.messages.suffix(25)" in chat_renderer
        and "PersonalAgentActorColdMountGate" in brand_swift,
        "Cold-launch Chat isolation: must defer non-Chat Library/ancillary sync storms, slice transient plainTranscript to 25 tail messages, and defer cold Avatar WKWebView mount behind MoMoStill",
    )
    chat_snapshot = read("Apps/ClientUI/ChatRenderSnapshot.swift")
    desktop_views = read("Apps/MacApp/Desktop/DesktopViews.swift")
    chat_html = read("Apps/iPhoneApp/Features/Assistant/Rendering/Web/index.html")
    check(
        "public static let persistedHotTailLimit = 50" in remote_store
        and "public func loadOlderPage(" in remote_store
        and "private static func trimToHotTail(" in remote_store
        and "self.store.page(before=top + 1, limit=50)" in gateway_py
        and "var hasOlderMessages = false" in chat_snapshot
        and "var loadingOlderMessages = false" in chat_snapshot
        and "await store.loadOlderPage()" in phone_remote_view
        and "await store.loadOlderPage()" in desktop_views
        and 'case "loadOlder":' in chat_renderer
        and "function scheduleLoadOlderIfNeeded()" in chat_js
        and 'id="history-loader"' in chat_html,
        "Dots-style end-to-end cursor chat pagination: Mac live_snapshot (50) + RemoteTaskStore hot-tail disk cache (50) + on-demand loadOlderPage() wired into iPhone/Mac ChatRendererView and chat.js (scrollY<=200 debounce + auto-fill + zero-jump anchor + #history-loader)",
    )
    check(
        "isMidDockOnlyKeyboardBoot" in composer_surface_swift
        and "dockBootMaxWait" in composer_surface_swift
        and "isDidSettle" in composer_surface_swift
        and "liveText.hasPrefix(finalText)" in composer_surface_swift
        and "lastHasStoreForAttachmentButton" in composer_surface_swift,
        "ComposerSurface.swift: must hold onCompose/Avatar pause during WeType 75pt dock-only boot (releasing on didShow/didChangeFrame >= 120 or dockBootMaxWait), keep attachment constraint updates idempotent, and preserve trailing text arriving during Send",
    )

    # 33. Horizontal day-pager prepend anti-blank alignment + fresh-install audio restore & gzip invariants
    check(
        "expectedContentWidth" in library_view_swift
        and "page.scrollTo(x: targetX)" in library_view_swift
        and "Task { @MainActor in\n                        syncPagerToSelectedDayIfNeeded()" in library_view_swift
        and "expectedContentWidth" in today_view_swift
        and "scrollPosition.scrollTo(x: targetX)" in today_view_swift,
        "LibraryView & TodayMagazineView: horizontal day pagers must verify contentWidth against days.count, defer geometry sync off-frame, and align via deterministic scrollTo(x:) when earlier days are prepended",
    )
    speech_client_swift = read("Packages/MoMoAgentAgentClient/Sources/MoMoAgentClient/SpeechBackendClient.swift")
    check(
        "try? await client.sourceAudioChunks(" not in uploader
        and "fetchRemoteAudioChunksForRestore(" in uploader
        and "macRestoredPlaceholderSessions(" in uploader
        and "upgradeRestoredSessionAudioChunks(" in uploader
        and "public func sourceAudioChunks(sourceID: String, timeout: TimeInterval = 30)" in speech_client_swift
        and "bypassDataChannel: true" in speech_client_swift.split("public func sourceAudioChunks(")[1][:400],
        "AudioUploadCoordinator & SpeechBackendClient: sourceAudioChunks must set explicit timeout + bypassDataChannel, never swallow cancellation/transport failures via try?, and self-heal unverified placeholder sessions",
    )
    check(
        "path == '/context/v1/audio/chunks' and request.method == 'GET'" in access,
        "access_server.py: GET /context/v1/audio/chunks must enable gzip compression so full-day chunk lists stay well below Relay 512 KB cap",
    )

    # 34. Pluggable AGY ACP security invariants & momo_cli.py allow_abbrev=False enforcement
    agy_acp = read("Apps/MacApp/Runtime/backends/agy/acp_client.py")
    m_build_cmd = re.search(r"def _build_command\(self\)\s*->\s*list\[str\]:[\s\S]{0,1600}?\n        return cmd", agy_acp)
    check(
        bool(
            m_build_cmd
            and '"--sandbox"' in m_build_cmd.group(0)
            and '"--disable-telemetry"' in m_build_cmd.group(0)
            and '"--include-default-customizations=false"' in m_build_cmd.group(0)
        ),
        "backends/agy/acp_client.py: _build_command() must always include --sandbox, --disable-telemetry, and --include-default-customizations=false",
    )
    agy_dir = ROOT / "Apps/MacApp/Runtime/backends/agy"
    for py_file in sorted(agy_dir.glob("*.py")):
        rel = py_file.relative_to(ROOT).as_posix()
        try:
            FAILURES.extend(_find_unsafe_add_dir_violations(py_file.read_text(encoding="utf-8"), rel))
        except SyntaxError as exc:
            FAILURES.append(f"{rel}: syntax error during AST add_dirs invariant check: {exc}")
    agy_policies = read("Apps/MacApp/Runtime/backends/agy/policies.py")
    m_ro_tools = re.search(r"MOMO_MCP_READONLY_TOOLS\s*:\s*frozenset\[str\]\s*=\s*frozenset\(\{[\s\S]*?\}\)", agy_policies)
    check(
        bool(m_ro_tools and "momo_read_daily_evidence" not in m_ro_tools.group(0)),
        "backends/agy/policies.py: MOMO_MCP_READONLY_TOOLS must NOT expose momo_read_daily_evidence (strictly confined to active momo-review-* Dream sessions)",
    )
    try:
        pol_ast = ast.parse(agy_policies, filename="policies.py")
        acp_ast = ast.parse(agy_acp, filename="acp_client.py")
        img_policy_cls = _find_class_ast(pol_ast, "ImageGeneratorOnlyPolicy")
        img_policy_eval = _find_func_ast(pol_ast, "evaluate", class_name="ImageGeneratorOnlyPolicy")
        reexported_in_acp = any(
            isinstance(n, ast.ImportFrom)
            and (n.module or "").endswith("policies")
            and any(alias.name == "ImageGeneratorOnlyPolicy" for alias in n.names)
            for n in ast.walk(acp_ast)
        )
        check(
            bool(
                img_policy_cls is not None
                and img_policy_eval is not None
                and _ast_has_str_compare(img_policy_eval, "invoke_subagent")
                and _ast_has_str_compare(img_policy_eval, "image-generator")
                and _ast_has_call(img_policy_eval, "_pick_option_id", required_keywords={"allow": True})
                and not _ast_contains_non_docstring_str(img_policy_cls, "allow_always")
                and reexported_in_acp
            ),
            "backends/agy/policies.py + acp_client.py: ImageGeneratorOnlyPolicy.evaluate must enforce AST comparisons on 'invoke_subagent' and 'image-generator' via _pick_option_id(allow=True), never select allow_always, and be re-exported by acp_client.py",
        )
    except SyntaxError as exc:
        FAILURES.append(f"backends/agy/policies.py or acp_client.py: syntax error during AST invariant check: {exc}")

    agy_illust = read("Apps/MacApp/Runtime/backends/agy/illustrations.py")
    try:
        illust_ast = ast.parse(agy_illust, filename="illustrations.py")
        fn_owned = _find_func_ast(illust_ast, "_is_turn_owned_brain_path")
        fn_validate = _find_func_ast(illust_ast, "_validate_brain_image_path")
        fn_open = _find_func_ast(illust_ast, "_open_verified_brain_image")
        fn_scan = _find_func_ast(illust_ast, "_scan_new_brain_images")
        fn_scene = _find_func_ast(illust_ast, "_extract_scene_text", class_name="AgyIllustrationGenerator")
        fn_prepare = _find_func_ast(illust_ast, "prepare", class_name="AgyIllustrationGenerator")
        fn_turn = _find_func_ast(illust_ast, "_run_image_subagent_turn", class_name="AgyIllustrationGenerator")

        owned_checks_depth = fn_owned is not None and any(
            isinstance(n, ast.Compare)
            and any(isinstance(c, ast.Constant) and c.value == 2 for c in (n.left, *n.comparators))
            and _ast_has_call(n, "len")
            for n in ast.walk(fn_owned)
        )
        open_has_bare_unlink = fn_open is not None and any(
            isinstance(n, ast.Call)
            and isinstance(n.func, ast.Attribute)
            and n.func.attr == "unlink"
            and not any(kw.arg == "dir_fd" for kw in n.keywords)
            for n in ast.walk(fn_open)
        )

        check(
            bool(
                fn_owned is not None
                and _ast_has_call(fn_owned, "relative_to", attr_only=True)
                and owned_checks_depth
                and _ast_references_ident(fn_owned, "slug")
                and _ast_references_ident(fn_owned, "owned_dirs")
            ),
            "backends/agy/illustrations.py: _is_turn_owned_brain_path must enforce relative_to(brain_root), depth >= 2, and slug/owned_dirs ownership check",
        )
        check(
            bool(
                fn_validate is not None
                and _ast_has_call(fn_validate, "is_relative_to", attr_only=True)
                and _ast_has_call(fn_validate, "is_symlink", attr_only=True)
                and _ast_has_call(
                    fn_validate,
                    "_is_turn_owned_brain_path",
                    required_kw_names={"slug", "owned_dirs"},
                )
            ),
            "backends/agy/illustrations.py: _validate_brain_image_path must enforce is_relative_to, is_symlink rejection, and _is_turn_owned_brain_path(slug=..., owned_dirs=...)",
        )
        check(
            bool(
                fn_open is not None
                and _ast_has_call(fn_open, "is_relative_to", attr_only=True)
                and _ast_has_call(
                    fn_open,
                    "_is_turn_owned_brain_path",
                    required_kw_names={"slug", "owned_dirs"},
                )
                and _ast_has_call(fn_open, "open", required_kw_names={"dir_fd"}, attr_only=True)
                and _ast_references_ident(fn_open, "O_NOFOLLOW")
                and _ast_references_ident(fn_open, "O_DIRECTORY")
                and _ast_has_call(
                    fn_open,
                    "stat",
                    required_keywords={"follow_symlinks": False},
                    required_kw_names={"dir_fd"},
                    attr_only=True,
                )
                and _ast_has_call(fn_open, "unlink", required_kw_names={"dir_fd"}, attr_only=True)
                and not open_has_bare_unlink
            ),
            "backends/agy/illustrations.py: _open_verified_brain_image must enforce dir_fd + O_DIRECTORY + O_NOFOLLOW walk, _is_turn_owned_brain_path, and (dev, ino)-verified dir_fd os.unlink without bare unlink()",
        )
        check(
            bool(
                fn_scan is not None
                and _ast_has_call(
                    fn_scan,
                    "_is_turn_owned_brain_path",
                    required_kw_names={"slug", "owned_dirs"},
                )
            ),
            "backends/agy/illustrations.py: _scan_new_brain_images must strictly gate fallback candidates via _is_turn_owned_brain_path",
        )
        check(
            bool(
                fn_scene is not None
                and _ast_has_call(fn_scene, "McpOnlyPolicy")
                and _ast_has_call(fn_scene, "EphemeralMcpHttpServer")
                and _ast_has_call(fn_scene, "background_provider_request")
                and fn_prepare is not None
                and _ast_has_call(fn_prepare, "_acquire_image_lock", attr_only=True)
                and fn_turn is not None
                and _ast_has_call(fn_turn, "ImageGeneratorOnlyPolicy")
                and _ast_has_call(fn_turn, "background_provider_request")
                and _ast_has_call(fn_turn, "_acquire_image_lock", attr_only=True)
                and _ast_has_call(fn_turn, "_extract_owned_brain_dirs")
                and _ast_has_call(fn_turn, "_validate_brain_image_path")
                and _ast_has_call(fn_turn, "_read_decode_and_cleanup_brain_image")
                and not _ast_contains_non_docstring_str(illust_ast, "allow_always")
            ),
            "backends/agy/illustrations.py: AgyIllustrationGenerator must enforce ImageGeneratorOnlyPolicy, EphemeralMcpHttpServer + McpOnlyPolicy, single-concurrency lock across prepare/generate, background_provider_request cooldowns, and turn ownership without allow_always",
        )
    except SyntaxError as exc:
        FAILURES.append(f"backends/agy/illustrations.py: syntax error during AST invariant check: {exc}")
    momo_cli_src = read("Apps/MacApp/Runtime/momo_cli.py")
    try:
        momo_cli_ast = ast.parse(momo_cli_src, filename="momo_cli.py")
        parser_calls = 0
        subparser_calls = 0
        missing_abbrev: list[str] = []
        for node in ast.walk(momo_cli_ast):
            if not isinstance(node, ast.Call):
                continue
            fn_name = (
                node.func.attr
                if isinstance(node.func, ast.Attribute)
                else (node.func.id if isinstance(node.func, ast.Name) else "")
            )
            if fn_name not in ("ArgumentParser", "add_parser"):
                continue
            if fn_name == "ArgumentParser":
                parser_calls += 1
            else:
                subparser_calls += 1
            has_false = any(
                kw.arg == "allow_abbrev" and isinstance(kw.value, ast.Constant) and kw.value.value is False
                for kw in node.keywords
            )
            if not has_false:
                missing_abbrev.append(f"{fn_name}@L{node.lineno}")
        check(
            parser_calls >= 1 and subparser_calls >= 20 and not missing_abbrev,
            f"momo_cli.py: ArgumentParser and every sub.add_parser() must explicitly set allow_abbrev=False (missing: {missing_abbrev})",
        )
    except SyntaxError as exc:
        FAILURES.append(f"momo_cli.py: syntax error during AST invariant check: {exc}")

    # 35. Inline source-link non-blocking submission, non-transient retry stop & anchored failed-message ordering
    prepare_submission_body = phone_context_sync.split("func prepareSubmission(", 1)[1].split("func tombstoneMacSession(", 1)[0]
    android_conv_store = read("Apps/AndroidApp/app/src/main/java/com/momoagent/android/remote/ConversationStore.kt")
    check(
        "throw SyncError.sourceChanged" not in prepare_submission_body
        and "if source.receipt == nil" in prepare_submission_body
        and "(!task.needsReview && connectionState != .unavailable)" not in remote_store
        and "(!task.deliveryFailed || task.backgroundMessageIDs != nil)" in remote_store,
        "PhoneContextSync & RemoteTaskStore: inline momoagent://source/ links in text must never throw SyncError.sourceChanged or redundantly re-POST synced sources, and deliverPending must never auto-retry permanently failed tasks",
    )
    check(
        "var afterMessageSeq: Int? = nil" in remote_store
        and "insertedFailedBuckets" in chat_snapshot
        and "func failedInsertionIndex(" in chat_snapshot
        and "val afterMessageSeq: Int? = null" in android_conv_store
        and "insertedFailedBuckets" in android_conv_store,
        "RemoteTaskStore + ChatRenderSnapshot + Android ConversationStore: failed outbox messages must anchor via afterMessageSeq (with chronological fallback) instead of appending below newer confirmed messages",
    )

    # 36. First-principles iOS concurrency hygiene: zero blocking FFI on Swift cooperative pool,
    #     nonisolated Tailnet streaming, off-MainActor HealthKit collection queries, feedback-loop-free
    #     PhoneSources sync, and zero per-keystroke Task allocation in RemoteTaskStore.setDraft
    tailscale_node_swift = read("Vendor/TailscaleKit/swift/TailscaleKit/TailscaleNode.swift")
    check(
        "Task.detached" not in tailscale_node_swift
        and "TsnetMoMoStreamOpenAsync(" in tailscale_node_swift
        and "TsnetMoMoStreamReadAsync(" in tailscale_node_swift
        and "blockingFFIQueue" in tailscale_node_swift
        and "//export TsnetMoMoStreamOpenAsync" in direct_go
        and "//export TsnetMoMoStreamReadAsync" in direct_go
        and "private nonisolated static func makeDirectChunkStream(" in embedded_tailnet
        and "TailscaleNode.create(" in embedded_tailnet,
        "TailscaleKit & EmbeddedTailnet: must never run blocking CGo FFI inside Task.detached on Swift's cooperative pool; hot-path streams must use goroutine-backed async callbacks and nonisolated chunk unfolding",
    )
    sources_read_body = phone_sources_reader.split("func read(", 1)[1].split("private nonisolated static func queryCalendarRecords", 1)[0]
    check(
        "updateMonitoring()" not in sources_read_body
        and "guard didAppend else { return }" in phone_sources_reader
        and "lastLocationRequestAt" in phone_sources_reader
        and "lastSyncedDigest" in sources_sync_swift
        and "handleSourceChange(" in sources_sync_swift,
        "PhoneSourcesReader & PhoneSourcesSync: read(.visits) must not call updateMonitoring(), didUpdateLocations must only notify on actual appends, and PhoneSourcesSync must coalesce per-kind changes with content-digest idempotency",
    )
    check(
        "private nonisolated static func readSnapshotOffMain(" in health_reader_swift
        and "HKStatisticsCollectionQuery(" in health_reader_swift
        and "lastSyncedDigest" in health_sync_swift
        and "draftSaveWorkItem: DispatchWorkItem?" in remote_store
        and "draftSaveTask" not in remote_store,
        "PhoneHealthReader/Sync & RemoteTaskStore: HealthKit reads must run off MainActor via HKStatisticsCollectionQuery with digest idempotency, and RemoteTaskStore.setDraft must debounce via DispatchWorkItem without per-keystroke Task allocation",
    )

    # 37. Android transport security, multi-locale strings.xml parity, and WebView recovery/sanitizer parity
    android_net_sec = read("Apps/AndroidApp/app/src/main/res/xml/network_security_config.xml")
    android_agent_api = read("Apps/AndroidApp/app/src/main/java/com/momoagent/android/data/AgentApi.kt")
    android_markdown_js = read("Apps/AndroidApp/app/src/main/assets/chat/markdown-document.js")
    for violation in _find_android_cleartext_guard_violations(android_net_sec, android_agent_api):
        FAILURES.append(f"Android cleartext security: {violation}")
    for violation in _find_android_strings_violations(ROOT / "Apps/AndroidApp/app/src/main/res"):
        FAILURES.append(f"Android strings.xml parity: {violation}")
    for violation in _find_android_webview_violations(
        ROOT / "Apps/AndroidApp/app/src/main/java",
        android_markdown_js,
    ):
        FAILURES.append(f"Android WebView contract: {violation}")

    if FAILURES:
        print(f"FAIL: {len(FAILURES)} architecture invariant(s) violated:", file=sys.stderr)
        for item in FAILURES:
            print(f"  - {item}", file=sys.stderr)
        return 1

    print("PASS: all MoMo Agent architecture invariants verified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
