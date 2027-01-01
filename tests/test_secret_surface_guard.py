"""Deterministic CI guardrails for credential and secret surfaces.

Covers two checks without slow ``initialize_mcp_server`` loops:
1. AST response-redaction audit ensuring handwritten tools touching credential,
   secret, certificate, token, or password endpoints do not pass raw upstream
   variables to ``create_response(data=...)``, do not return raw ``.login()``
   bearers, and do not expose raw ``str(exc)`` / ``repr(exc)`` / ``f"{exc}"``
   on upstream or broad error paths (including same-module error helpers).
2. Secret-surface matrix locking the exact ``SideEffect`` classification and
   flag gating (``catalog_tool_enabled`` / ``write_tool_enabled``) for every
   OpenAPI and handwritten tool touching credentials, secrets, certs, tokens,
   API keys, auth settings, or signed download URLs.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

import pytest
from fastmcp import FastMCP

from config.config import Settings, reload_config
from pkg.startup_checks import check_tool_controls
from pkg.tool_classification import (
    HANDWRITTEN_SIDE_EFFECTS,
    SIDE_EFFECT_EXTENSION,
    SideEffect,
    catalog_classifications,
    catalog_tool_enabled,
    description_matches_side_effect,
    handwritten_side_effect,
    requires_confirmation,
    write_tool_enabled,
)
from pkg.util import bundle_openapi_from_folders
from usecase.module_util import discover_and_register_modules

SRC_ROOT = Path(__file__).resolve().parents[1] / "src"

_HTTP_METHODS: frozenset[str] = frozenset({"get", "post", "put", "patch", "delete"})

# Methods whose return value represents raw upstream data from a Cortex tenant
# or Broker VM appliance.
_UPSTREAM_CALL_METHODS: frozenset[str] = frozenset({"send_request", "request", "login", "authorized"})
_AWAITED_HTTP_METHODS: frozenset[str] = frozenset({"get", "post", "put", "patch", "delete"})

_BROAD_OR_PAPI_EXC_NAMES: frozenset[str] = frozenset({"Exception", "BaseException", "_PAPI_ERRORS"})
_TAINT_PASSTHROUGH_BUILTINS: frozenset[str] = frozenset(
    {"dict", "list", "tuple", "set", "str", "repr", "ascii", "format"}
)
_TAINT_PASSTHROUGH_METHODS: frozenset[str] = frozenset({"get", "copy", "items", "values", "pop", "setdefault", "json"})
_TAINT_PASSTHROUGH_ATTRS: frozenset[str] = frozenset({"text", "content", "body", "data"})
_LOGGER_LOG_METHODS: frozenset[str] = frozenset({"debug", "info", "warning", "warn", "error", "critical", "exception"})

_FLAG_ENV_VARS: tuple[str, ...] = (
    "MCP_WRITE_TOOLS_ENABLED",
    "MCP_SECRET_TOOLS_ENABLED",
    "MCP_ISOLATE_ENDPOINT_TOOL_ENABLED",
    "MCP_TOOLS_ALLOW",
    "MCP_TOOLS_DENY",
)

# Keywords identifying tools touching credentials, secrets, certs, tokens,
# API keys, auth settings, or signed download URLs.
_OPENAPI_SECRET_SURFACE_RE = re.compile(
    r"(?:secret|credential|wef_cert|ssl_cert|certificate|trusted_ca|"
    r"registration_token|auth[-_]?token|authentication-settings|"
    r"api[-_]?keys?|dist_url|brokers/images|engines/download|signed\s+url|"
    r"private\s+key|password|pfx)",
    re.IGNORECASE,
)

_HANDWRITTEN_SECRET_SURFACE_RE = re.compile(
    r"(?:secret|credential|auth[-_]?token|/auth/|password|ssl_cert|" r"trusted_ca|certificate|wef_cert|/register\b)",
    re.IGNORECASE,
)
_HANDWRITTEN_SECRET_PARAM_NAMES: frozenset[str] = frozenset(
    {
        "credential_fields",
        "credentials",
        "new_password",
        "password",
        "pwd",
        "secret",
        "ssl_key",
        "ssl_cert",
        "token",
        "api_key",
    }
)

# Exact OpenAPI secret-surface matrix: every catalog operation touching
# credentials, secrets, certs, tokens, API keys, auth settings, or signed
# download URLs, pinned to its exact SideEffect class.
OPENAPI_SECRET_SURFACE_MATRIX: dict[str, SideEffect] = {
    # Secret-returning endpoints (require BOTH write + secret flags; never lifted by MCP_TOOLS_ALLOW).
    "get_brokers_images": "secret",
    "get_engines_download_by_id": "secret",
    "post_brokers_by_device_id_applets_wec_wef_cert": "secret",
    "post_distributions_get_dist_url": "secret",
    "post_settings_credentials": "secret",
    # Mutating credential / token / API-key / SSO-auth endpoints (require write flag or MCP_TOOLS_ALLOW).
    "post_api_keys_delete": "write",
    "post_api_keys_generate": "write",
    "post_authentication_settings_create": "write",
    "post_authentication_settings_delete": "write",
    "post_authentication_settings_update": "write",
    "post_brokers_registration_token": "write",
    "post_settings_credentials_delete": "write",
    "put_iam_v1_api_key_by_api_key_id": "write",
    # Metadata-only read endpoints for API keys and IdP/SSO auth settings (always registered unless denied).
    "get_iam_v1_api_key_by_api_key_id": "read",
    "post_api_keys_get_api_keys": "read",
    "post_authentication_settings_get_metadata": "read",
    "post_authentication_settings_get_settings": "read",
}

# Exact handwritten secret-surface matrix: every handwritten tool touching
# credentials, secrets, certs, tokens, or passwords, pinned to its SideEffect.
HANDWRITTEN_SECRET_SURFACE_MATRIX: dict[str, SideEffect] = {
    "post_auth_reset_initial_password": "write",
    "post_auth_token": "write",
    "post_network_proxy": "write",
    "post_network_ssl_certificate": "write",
    "post_network_trusted_ca": "write",
    "post_register": "write",
    "put_settings_credentials": "write",
}

# ---------------------------------------------------------------------------
# AST discovery & response-redaction audit helpers
# ---------------------------------------------------------------------------


def _discover_handwritten_tool_defs(
    src_root: Path | None = None,
) -> dict[str, tuple[Path, ast.Module, ast.FunctionDef | ast.AsyncFunctionDef]]:
    """AST-discover every registered handwritten tool and its defining AST node."""
    root = src_root if src_root is not None else SRC_ROOT
    registered_names: set[str] = set()
    defined_funcs: dict[str, tuple[Path, ast.Module, ast.FunctionDef | ast.AsyncFunctionDef]] = {}

    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for stmt in tree.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                defined_funcs[stmt.name] = (path, tree, stmt)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "_add_tool":
                if not node.args:
                    raise AssertionError(f"{rel}:{node.lineno}: unsupported _add_tool first arg missing")
                arg = node.args[0]
                if isinstance(arg, ast.Name):
                    if arg.id != "tool":
                        registered_names.add(arg.id)
                elif isinstance(arg, ast.Attribute):
                    registered_names.add(arg.attr)
                else:
                    raise AssertionError(f"{rel}:{node.lineno}: unsupported _add_tool first arg {type(arg).__name__}")
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if (
                        isinstance(target, ast.Name)
                        and target.id == "_BROKER_TOOLS"
                        and isinstance(node.value, (ast.Tuple, ast.List))
                    ):
                        for elt in node.value.elts:
                            if isinstance(elt, ast.Name):
                                registered_names.add(elt.id)

    missing = sorted(registered_names - set(defined_funcs))
    assert not missing, f"Registered handwritten tools without top-level def: {missing}"
    return {name: defined_funcs[name] for name in sorted(registered_names)}


_ENDPOINT_PATH_TOKEN_RE = re.compile(r"/[A-Za-z0-9_./{}-]+")


def _is_handwritten_secret_surface_tool(fn_node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Return True when a handwritten tool touches credentials, secrets, certs, tokens, or passwords."""
    if _HANDWRITTEN_SECRET_SURFACE_RE.search(fn_node.name):
        return True
    param_names = {arg.arg for arg in (*fn_node.args.posonlyargs, *fn_node.args.args, *fn_node.args.kwonlyargs)}
    if param_names & _HANDWRITTEN_SECRET_PARAM_NAMES:
        return True

    docstring = ast.get_docstring(fn_node) or ""
    for path_token in _ENDPOINT_PATH_TOKEN_RE.findall(docstring):
        if _HANDWRITTEN_SECRET_SURFACE_RE.search(path_token):
            return True

    body_stmts = fn_node.body
    if (
        body_stmts
        and isinstance(body_stmts[0], ast.Expr)
        and isinstance(body_stmts[0].value, ast.Constant)
        and isinstance(body_stmts[0].value.value, str)
    ):
        body_stmts = body_stmts[1:]

    for stmt in body_stmts:
        for node in ast.walk(stmt):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and "/" in node.value:
                if _HANDWRITTEN_SECRET_SURFACE_RE.search(node.value):
                    return True
    return False


def _is_upstream_call(expr: ast.expr) -> bool:
    """Return True when *expr* invokes an upstream Cortex or Broker HTTP method."""
    if isinstance(expr, ast.Await):
        inner = expr.value
        if isinstance(inner, ast.Call) and isinstance(inner.func, ast.Attribute):
            return inner.func.attr in _UPSTREAM_CALL_METHODS or inner.func.attr in _AWAITED_HTTP_METHODS
        return False
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute):
        return expr.func.attr in _UPSTREAM_CALL_METHODS
    return False


def _is_login_call(expr: ast.expr) -> bool:
    """Return True when *expr* invokes ``.login(...)`` (which returns a raw bearer token)."""
    inner = expr.value if isinstance(expr, ast.Await) else expr
    return isinstance(inner, ast.Call) and isinstance(inner.func, ast.Attribute) and inner.func.attr == "login"


def _is_create_response_call(node: ast.Call) -> bool:
    return (isinstance(node.func, ast.Name) and node.func.id == "create_response") or (
        isinstance(node.func, ast.Attribute) and node.func.attr == "create_response"
    )


def _create_response_data_arg(call: ast.Call) -> ast.expr | None:
    for kw in call.keywords:
        if kw.arg == "data":
            return kw.value
    if call.args:
        return call.args[0]
    return None


def _expr_exposes_vars_or_calls(expr: ast.expr, tainted_vars: set[str], call_matcher) -> bool:
    """True when *expr* directly returns/embeds a tainted variable or matching upstream call."""
    if call_matcher(expr):
        return True
    if isinstance(expr, ast.Name) and expr.id in tainted_vars:
        return True
    if isinstance(expr, ast.Dict):
        return any(
            v is not None and _expr_exposes_vars_or_calls(v, tainted_vars, call_matcher) for v in expr.values
        ) or any(k is not None and _expr_exposes_vars_or_calls(k, tainted_vars, call_matcher) for k in expr.keys)
    if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
        return any(_expr_exposes_vars_or_calls(elt, tainted_vars, call_matcher) for elt in expr.elts)
    if isinstance(expr, ast.Subscript):
        return _expr_exposes_vars_or_calls(expr.value, tainted_vars, call_matcher)
    if isinstance(expr, ast.IfExp):
        return _expr_exposes_vars_or_calls(expr.body, tainted_vars, call_matcher) or _expr_exposes_vars_or_calls(
            expr.orelse, tainted_vars, call_matcher
        )
    if isinstance(expr, ast.BoolOp):
        return any(_expr_exposes_vars_or_calls(v, tainted_vars, call_matcher) for v in expr.values)
    if isinstance(expr, ast.BinOp):
        return _expr_exposes_vars_or_calls(expr.left, tainted_vars, call_matcher) or _expr_exposes_vars_or_calls(
            expr.right, tainted_vars, call_matcher
        )
    if isinstance(expr, ast.JoinedStr):
        return any(_expr_exposes_vars_or_calls(v, tainted_vars, call_matcher) for v in expr.values)
    if isinstance(expr, ast.FormattedValue):
        return _expr_exposes_vars_or_calls(expr.value, tainted_vars, call_matcher)
    if isinstance(expr, ast.NamedExpr):
        return _expr_exposes_vars_or_calls(expr.value, tainted_vars, call_matcher)
    if isinstance(expr, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
        return _expr_exposes_vars_or_calls(expr.elt, tainted_vars, call_matcher) or any(
            _expr_exposes_vars_or_calls(gen.iter, tainted_vars, call_matcher) for gen in expr.generators
        )
    if isinstance(expr, ast.DictComp):
        return (
            _expr_exposes_vars_or_calls(expr.key, tainted_vars, call_matcher)
            or _expr_exposes_vars_or_calls(expr.value, tainted_vars, call_matcher)
            or any(_expr_exposes_vars_or_calls(gen.iter, tainted_vars, call_matcher) for gen in expr.generators)
        )
    if isinstance(expr, ast.Attribute) and expr.attr in _TAINT_PASSTHROUGH_ATTRS:
        return _expr_exposes_vars_or_calls(expr.value, tainted_vars, call_matcher)
    if isinstance(expr, ast.Call):
        if isinstance(expr.func, ast.Name) and expr.func.id in _TAINT_PASSTHROUGH_BUILTINS:
            return any(_expr_exposes_vars_or_calls(a, tainted_vars, call_matcher) for a in expr.args) or any(
                _expr_exposes_vars_or_calls(kw.value, tainted_vars, call_matcher) for kw in expr.keywords
            )
        if isinstance(expr.func, ast.Attribute):
            if expr.func.attr in _TAINT_PASSTHROUGH_METHODS:
                return _expr_exposes_vars_or_calls(expr.func.value, tainted_vars, call_matcher)
            if expr.func.attr == "dumps":
                return any(_expr_exposes_vars_or_calls(a, tainted_vars, call_matcher) for a in expr.args) or any(
                    _expr_exposes_vars_or_calls(kw.value, tainted_vars, call_matcher) for kw in expr.keywords
                )
    if isinstance(expr, ast.Starred):
        return _expr_exposes_vars_or_calls(expr.value, tainted_vars, call_matcher)
    return False


def _assign_target_names(target: ast.expr) -> set[str]:
    if isinstance(target, ast.Name):
        return {target.id}
    if isinstance(target, (ast.Tuple, ast.List)):
        out: set[str] = set()
        for elt in target.elts:
            out.update(_assign_target_names(elt))
        return out
    return set()


def _collect_tainted_vars(fn_node: ast.AST, call_matcher) -> set[str]:
    """Fixed-point propagation of variables holding raw upstream/login values."""
    assignments: list[tuple[set[str], ast.expr]] = []
    for node in ast.walk(fn_node):
        if isinstance(node, ast.Assign):
            targets: set[str] = set()
            for t in node.targets:
                targets.update(_assign_target_names(t))
            if targets:
                assignments.append((targets, node.value))
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = _assign_target_names(node.target)
            if targets:
                assignments.append((targets, node.value))
        elif isinstance(node, ast.NamedExpr):
            assignments.append(({node.target.id}, node.value))

    tainted: set[str] = set()
    changed = True
    while changed:
        changed = False
        for targets, rhs in assignments:
            if _expr_exposes_vars_or_calls(rhs, tainted, call_matcher):
                before = len(tainted)
                tainted.update(targets)
                if len(tainted) > before:
                    changed = True
    return tainted


def _catches_broad_or_papi(exc_type: ast.expr | None) -> bool:
    """Return True for bare except, Exception/BaseException, _PAPI_ERRORS, or PAPI* classes."""
    if exc_type is None:
        return True
    for node in ast.walk(exc_type):
        if isinstance(node, ast.Name) and (node.id in _BROAD_OR_PAPI_EXC_NAMES or node.id.startswith("PAPI")):
            return True
        if isinstance(node, ast.Attribute) and (node.attr in _BROAD_OR_PAPI_EXC_NAMES or node.attr.startswith("PAPI")):
            return True
    return False


def _collect_exc_aliases(root: ast.AST, exc_name: str) -> set[str]:
    """Fixed-point collection of local aliases referring to a caught exception variable."""
    aliases: set[str] = {exc_name}
    assignments: list[tuple[set[str], ast.expr]] = []
    for node in ast.walk(root):
        if isinstance(node, ast.Assign):
            targets: set[str] = set()
            for t in node.targets:
                targets.update(_assign_target_names(t))
            if targets:
                assignments.append((targets, node.value))
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = _assign_target_names(node.target)
            if targets:
                assignments.append((targets, node.value))
        elif isinstance(node, ast.NamedExpr):
            assignments.append(({node.target.id}, node.value))

    changed = True
    while changed:
        changed = False
        for targets, rhs in assignments:
            if isinstance(rhs, ast.Name) and rhs.id in aliases:
                before = len(aliases)
                aliases.update(targets)
                if len(aliases) > before:
                    changed = True
    return aliases


def _raw_exc_stringification_nodes(
    root: ast.AST, exc_name: str, *, include_logger_exception: bool = False
) -> list[tuple[int, str]]:
    """Find ``str(exc)``, ``repr(exc)``, ``ascii(exc)``, ``format(exc)``, ``exc.args``,
    ``f"...{exc}..."``, ``.format(exc)``, ``% exc``, or raw logger exposure under *root*."""
    exc_names = _collect_exc_aliases(root, exc_name)
    hits: list[tuple[int, str]] = []
    for node in ast.walk(root):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in {"str", "repr", "ascii", "format"}
            and len(node.args) >= 1
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id in exc_names
        ):
            hits.append((node.lineno, f"{node.func.id}({node.args[0].id})"))
        elif isinstance(node, ast.Attribute) and node.attr == "args":
            if isinstance(node.value, ast.Name) and node.value.id in exc_names:
                hits.append((node.lineno, f"{node.value.id}.args"))
        elif isinstance(node, ast.FormattedValue):
            val = node.value
            if isinstance(val, ast.Name) and val.id in exc_names:
                hits.append((node.lineno, f"f-string {{{val.id}}}"))
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "format"
            and (
                any(isinstance(a, ast.Name) and a.id in exc_names for a in node.args)
                or any(isinstance(kw.value, ast.Name) and kw.value.id in exc_names for kw in node.keywords)
            )
        ):
            hits.append((node.lineno, f".format({exc_name})"))
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
            right = node.right
            if (isinstance(right, ast.Name) and right.id in exc_names) or (
                isinstance(right, ast.Tuple) and any(isinstance(e, ast.Name) and e.id in exc_names for e in right.elts)
            ):
                hits.append((node.lineno, f"% {exc_name}"))
        elif (
            include_logger_exception
            and isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in _LOGGER_LOG_METHODS
            and isinstance(node.func.value, ast.Name)
            and "log" in node.func.value.id.lower()
        ):
            if node.func.attr == "exception":
                hits.append((node.lineno, f"{node.func.value.id}.exception(...)"))
            elif any(isinstance(a, ast.Name) and a.id in exc_names for a in node.args) or any(
                isinstance(kw.value, ast.Name) and kw.value.id in exc_names for kw in node.keywords
            ):
                hits.append((node.lineno, f"{node.func.value.id}.{node.func.attr}({exc_name})"))
    return hits


def _module_functions(tree: ast.Module) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    return {stmt.name: stmt for stmt in tree.body if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))}


def _try_node_types() -> tuple[type[ast.AST], ...]:
    types: list[type[ast.AST]] = [ast.Try]
    try_star = getattr(ast, "TryStar", None)
    if try_star is not None:
        types.append(try_star)
    return tuple(types)


def audit_handwritten_response_redaction(
    tree: ast.Module,
    fn_node: ast.FunctionDef | ast.AsyncFunctionDef,
    *,
    filename: str = "<synthetic>",
    _visited: set[str] | None = None,
    _call_chain: str | None = None,
) -> list[str]:
    """Audit a handwritten credential/secret tool AST for unredacted responses or errors.

    Also follows same-module helpers directly invoked by the tool (e.g., shared
    upload/request wrappers or error formatters) so indirection cannot bypass
    response-redaction or error-sanitization checks.

    Returns a list of human-readable violation strings (empty when clean).
    """
    visited = _visited if _visited is not None else set()
    if fn_node.name in visited:
        return []
    visited.add(fn_node.name)

    label = _call_chain or fn_node.name
    violations: list[str] = []
    upstream_vars = _collect_tainted_vars(fn_node, _is_upstream_call)
    login_vars = _collect_tainted_vars(fn_node, _is_login_call)

    # 1. Raw upstream response variables or calls passed to create_response(data=...).
    for node in ast.walk(fn_node):
        if isinstance(node, ast.Call) and _is_create_response_call(node):
            data_arg = _create_response_data_arg(node)
            if data_arg is not None and _expr_exposes_vars_or_calls(data_arg, upstream_vars, _is_upstream_call):
                violations.append(
                    f"{filename}:{node.lineno} ({label}): raw upstream data passed to "
                    f"create_response(data={ast.unparse(data_arg)})"
                )

    # 2. Raw bearer returned from .login() anywhere inside the tool or nested helpers.
    for node in ast.walk(fn_node):
        if (
            isinstance(node, ast.Return)
            and node.value is not None
            and _expr_exposes_vars_or_calls(node.value, login_vars, _is_login_call)
        ):
            violations.append(
                f"{filename}:{node.lineno} ({label}): raw .login() token returned via "
                f"return {ast.unparse(node.value)}"
            )

    # 3. Raw str(exc) / repr(exc) / f"{exc}" / logger.exception on error paths (and same-module helpers).
    mod_funcs = _module_functions(tree)
    try_types = _try_node_types()
    for node in ast.walk(fn_node):
        if not isinstance(node, try_types):
            continue
        try_body_has_upstream = any(_is_upstream_call(sub) for stmt in node.body for sub in ast.walk(stmt))
        for handler in node.handlers:
            exc_name = handler.name
            broad_or_papi = _catches_broad_or_papi(handler.type)

            if not exc_name:
                if try_body_has_upstream or broad_or_papi:
                    for sub in ast.walk(handler):
                        if (
                            isinstance(sub, ast.Call)
                            and isinstance(sub.func, ast.Attribute)
                            and sub.func.attr == "exception"
                            and isinstance(sub.func.value, ast.Name)
                            and "log" in sub.func.value.id.lower()
                        ):
                            violations.append(
                                f"{filename}:{sub.lineno} ({label}): raw exception exposure "
                                f"{sub.func.value.id}.exception(...) on error path"
                            )
                continue

            if try_body_has_upstream or broad_or_papi:
                for lineno, pattern in _raw_exc_stringification_nodes(handler, exc_name, include_logger_exception=True):
                    violations.append(f"{filename}:{lineno} ({label}): raw exception exposure {pattern} on error path")
            else:
                # Even on narrow non-upstream handlers, never pass raw str(exc) directly into create_response.
                for sub in ast.walk(handler):
                    if isinstance(sub, ast.Call) and _is_create_response_call(sub):
                        for lineno, pattern in _raw_exc_stringification_nodes(sub, exc_name):
                            violations.append(
                                f"{filename}:{lineno} ({label}): raw exception exposure {pattern} "
                                "in create_response()"
                            )

            # Inspect same-module error helpers invoked with the caught exception (e.g., _sanitized_credentials_error).
            if try_body_has_upstream or broad_or_papi:
                exc_aliases = _collect_exc_aliases(handler, exc_name)
                for sub in ast.walk(handler):
                    if not (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name)):
                        continue
                    helper = mod_funcs.get(sub.func.id)
                    if helper is None:
                        continue
                    helper_params = [a.arg for a in (*helper.args.posonlyargs, *helper.args.args)]
                    for idx, arg in enumerate(sub.args):
                        if isinstance(arg, ast.Name) and arg.id in exc_aliases and idx < len(helper_params):
                            param_name = helper_params[idx]
                            for lineno, pattern in _raw_exc_stringification_nodes(helper, param_name):
                                violations.append(
                                    f"{filename}:{lineno} ({label} -> {helper.name}): "
                                    f"raw exception exposure {pattern} inside error helper"
                                )
                    for kw in sub.keywords:
                        if kw.arg and isinstance(kw.value, ast.Name) and kw.value.id in exc_aliases:
                            for lineno, pattern in _raw_exc_stringification_nodes(helper, kw.arg):
                                violations.append(
                                    f"{filename}:{lineno} ({label} -> {helper.name}): "
                                    f"raw exception exposure {pattern} inside error helper"
                                )

    # 4. Follow same-module helper functions directly called by this tool (e.g., _post_multipart).
    for node in ast.walk(fn_node):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            helper = mod_funcs.get(node.func.id)
            if helper is not None and helper.name not in visited:
                violations.extend(
                    audit_handwritten_response_redaction(
                        tree,
                        helper,
                        filename=filename,
                        _visited=visited,
                        _call_chain=f"{label} -> {helper.name}",
                    )
                )

    return violations


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def bundled_spec() -> dict[str, Any]:
    spec = bundle_openapi_from_folders()
    assert spec is not None
    return spec


@pytest.fixture
def flag_env(monkeypatch):
    for var in _FLAG_ENV_VARS:
        monkeypatch.delenv(var, raising=False)

    def apply(**values: str):
        for var in _FLAG_ENV_VARS:
            monkeypatch.delenv(var, raising=False)
        for var, val in values.items():
            monkeypatch.setenv(var, val)
        return reload_config()

    yield apply
    monkeypatch.undo()
    reload_config()


# ---------------------------------------------------------------------------
# 1. AST response-redaction audit (production + synthetic negative tests)
# ---------------------------------------------------------------------------


def test_ast_discovers_exact_handwritten_secret_surface_tools():
    tool_defs = _discover_handwritten_tool_defs()
    discovered = {
        name for name, (_path, _tree, fn_node) in tool_defs.items() if _is_handwritten_secret_surface_tool(fn_node)
    }
    assert {"put_settings_credentials", "post_auth_token"} <= discovered
    assert discovered == set(HANDWRITTEN_SECRET_SURFACE_MATRIX), (
        f"Unexpected handwritten secret-surface tools: {sorted(discovered - set(HANDWRITTEN_SECRET_SURFACE_MATRIX))}; "
        f"missing: {sorted(set(HANDWRITTEN_SECRET_SURFACE_MATRIX) - discovered)}"
    )


def test_handwritten_secret_surface_tools_pass_ast_response_redaction_audit():
    tool_defs = _discover_handwritten_tool_defs()
    violations: list[str] = []
    audited: set[str] = set()
    for name in sorted(HANDWRITTEN_SECRET_SURFACE_MATRIX):
        path, tree, fn_node = tool_defs[name]
        audited.add(name)
        violations.extend(
            audit_handwritten_response_redaction(tree, fn_node, filename=str(path.relative_to(SRC_ROOT.parent)))
        )
    assert audited == set(HANDWRITTEN_SECRET_SURFACE_MATRIX)
    assert violations == [], "Response-redaction audit violations:\n" + "\n".join(violations)


def _audit_snippet(source: str, func_name: str) -> list[str]:
    tree = ast.parse(source, filename="<synthetic>")
    fn_node = next(
        stmt
        for stmt in tree.body
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name == func_name
    )
    return audit_handwritten_response_redaction(tree, fn_node, filename="<synthetic>")


@pytest.mark.parametrize(
    ("label", "snippet"),
    [
        (
            "keyword_upstream_var",
            """
async def put_settings_credentials(ctx, credential_fields):
    fetcher = await get_fetcher(ctx)
    upstream_var = await fetcher.send_request("/xsoar/public/v1/settings/credentials", method="PUT", data=credential_fields)
    return create_response(data=upstream_var)
""",
        ),
        (
            "positional_upstream_var",
            """
async def put_settings_credentials(ctx, credential_fields):
    fetcher = await get_fetcher(ctx)
    upstream_var = await fetcher.send_request("/xsoar/public/v1/settings/credentials", method="PUT", data=credential_fields)
    return create_response(upstream_var)
""",
        ),
        (
            "inline_upstream_call",
            """
async def put_settings_credentials(ctx, credential_fields):
    fetcher = await get_fetcher(ctx)
    return create_response(data=await fetcher.send_request("/xsoar/public/v1/settings/credentials", method="PUT"))
""",
        ),
        (
            "aliased_and_wrapped_upstream_var",
            """
async def put_settings_credentials(ctx, credential_fields):
    fetcher = await get_fetcher(ctx)
    raw = await fetcher.send_request("/xsoar/public/v1/settings/credentials", method="PUT")
    aliased = raw
    return create_response(data={"reply": aliased})
""",
        ),
        (
            "subscripted_upstream_var",
            """
async def put_settings_credentials(ctx, credential_fields):
    fetcher = await get_fetcher(ctx)
    raw = await fetcher.send_request("/xsoar/public/v1/settings/credentials", method="PUT")
    return create_response(data=raw["reply"])
""",
        ),
        (
            "ternary_and_boolop_upstream_var",
            """
async def put_settings_credentials(ctx, credential_fields):
    fetcher = await get_fetcher(ctx)
    raw = await fetcher.send_request("/xsoar/public/v1/settings/credentials", method="PUT")
    return create_response(data=raw or {"message": "empty"})
""",
        ),
        (
            "merged_dict_and_fstring_upstream_var",
            """
async def put_settings_credentials(ctx, credential_fields):
    fetcher = await get_fetcher(ctx)
    raw = await fetcher.send_request("/xsoar/public/v1/settings/credentials", method="PUT")
    return create_response(data={"summary": f"saved {raw}"})
""",
        ),
        (
            "delegated_same_module_helper",
            """
async def _post_multipart(ctx, path, files, label):
    fetcher = await get_fetcher(ctx)
    response_data = await fetcher.send_request(path, method="POST", files=files)
    return create_response(data=response_data)

async def put_settings_credentials(ctx, credential_fields):
    return await _post_multipart(ctx, "/xsoar/public/v1/settings/credentials", {}, "credentials")
""",
        ),
    ],
)
def test_synthetic_ast_negative_catches_raw_upstream_create_response(label: str, snippet: str):
    findings = _audit_snippet(snippet, "put_settings_credentials")
    assert findings, f"Audit failed to catch raw upstream data leak ({label})"
    assert any("raw upstream data passed to create_response" in f for f in findings), findings


def test_synthetic_ast_negative_catches_raw_login_token_return():
    snippet = """
async def post_auth_token(ctx):
    async def action():
        client = get_broker_client()
        tok = await client.login()
        return {"reply": {"token": tok}}
    return await _call(action)
"""
    findings = _audit_snippet(snippet, "post_auth_token")
    assert findings
    assert any("raw .login() token returned" in f for f in findings), findings


@pytest.mark.parametrize(
    ("label", "snippet"),
    [
        (
            "str_exc_papi_errors",
            """
async def put_settings_credentials(ctx, credential_fields):
    try:
        fetcher = await get_fetcher(ctx)
        await fetcher.send_request("/xsoar/public/v1/settings/credentials", method="PUT", data=credential_fields)
        return create_response(data={"message": "ok"})
    except _PAPI_ERRORS as exc:
        return create_response(data={"error": str(exc)}, is_error=True)
""",
        ),
        (
            "str_exc_generic_exception",
            """
async def put_settings_credentials(ctx, credential_fields):
    try:
        fetcher = await get_fetcher(ctx)
        await fetcher.send_request("/xsoar/public/v1/settings/credentials", method="PUT", data=credential_fields)
        return create_response(data={"message": "ok"})
    except Exception as exc:
        return create_response(data={"error": str(exc)}, is_error=True)
""",
        ),
        (
            "repr_exc_and_fstring_exc",
            """
async def put_settings_credentials(ctx, credential_fields):
    try:
        fetcher = await get_fetcher(ctx)
        await fetcher.send_request("/xsoar/public/v1/settings/credentials", method="PUT", data=credential_fields)
        return create_response(data={"message": "ok"})
    except Exception as exc:
        logger.error(f"failed: {exc}")
        return create_response(data={"error": repr(exc)}, is_error=True)
""",
        ),
        (
            "str_exc_hidden_in_helper",
            """
def _leaky_helper(err):
    return f"upstream failed: {str(err)}"

async def put_settings_credentials(ctx, credential_fields):
    try:
        fetcher = await get_fetcher(ctx)
        await fetcher.send_request("/xsoar/public/v1/settings/credentials", method="PUT", data=credential_fields)
        return create_response(data={"message": "ok"})
    except _PAPI_ERRORS as exc:
        return create_response(data={"error": _leaky_helper(exc)}, is_error=True)
""",
        ),
        (
            "aliased_str_exc_and_args",
            """
async def put_settings_credentials(ctx, credential_fields):
    try:
        fetcher = await get_fetcher(ctx)
        await fetcher.send_request("/xsoar/public/v1/settings/credentials", method="PUT", data=credential_fields)
        return create_response(data={"message": "ok"})
    except _PAPI_ERRORS as exc:
        err = exc
        return create_response(data={"error": str(err), "args": err.args}, is_error=True)
""",
        ),
        (
            "logger_exception_without_fstring",
            """
async def put_settings_credentials(ctx, credential_fields):
    try:
        fetcher = await get_fetcher(ctx)
        await fetcher.send_request("/xsoar/public/v1/settings/credentials", method="PUT", data=credential_fields)
        return create_response(data={"message": "ok"})
    except _PAPI_ERRORS as exc:
        logger.exception("PAPI error while saving credentials")
        return create_response(data={"error": "failed"}, is_error=True)
""",
        ),
    ],
)
def test_synthetic_ast_negative_catches_raw_str_exc(label: str, snippet: str):
    findings = _audit_snippet(snippet, "put_settings_credentials")
    assert findings, f"Audit failed to catch raw exception exposure ({label})"
    assert any("raw exception exposure" in f for f in findings), findings


def test_synthetic_ast_negative_catches_combined_raw_response_and_str_exc():
    """Exact regression shape from pre-fix put_settings_credentials."""
    snippet = """
async def put_settings_credentials(ctx, credential_fields):
    try:
        fetcher = await get_fetcher(ctx)
        response_data = await fetcher.send_request(
            "/xsoar/public/v1/settings/credentials",
            method="PUT",
            data=credential_fields,
            omit_papi_prefix=True,
        )
        return create_response(data=response_data)
    except _PAPI_ERRORS as exc:
        logger.exception(f"PAPI error while saving credentials: {exc}")
        return create_response(data={"error": str(exc)}, is_error=True)
    except Exception as exc:
        logger.exception(f"Unexpected error while saving credentials: {exc}")
        return create_response(data={"error": str(exc)}, is_error=True)
"""
    findings = _audit_snippet(snippet, "put_settings_credentials")
    assert any("raw upstream data passed to create_response(data=response_data)" in f for f in findings), findings
    assert sum("str(exc)" in f for f in findings) == 2, findings
    assert sum("f-string {exc}" in f for f in findings) == 2, findings


def test_synthetic_ast_positive_accepts_redacted_tool_and_sanitized_helper():
    snippet = """
def _safe_error(exc):
    return f"Failed ({type(exc).__name__}). Upstream error details omitted."

async def put_settings_credentials(ctx, credential_fields):
    try:
        fetcher = await get_fetcher(ctx)
        await fetcher.send_request("/xsoar/public/v1/settings/credentials", method="PUT", data=credential_fields)
        return create_response(data={"message": "Credentials saved."})
    except _PAPI_ERRORS as exc:
        logger.error("PAPI error (%s)", type(exc).__name__)
        return create_response(data={"error": _safe_error(exc)}, is_error=True)
    except Exception as exc:
        logger.error("Unexpected error (%s)", type(exc).__name__)
        return create_response(data={"error": _safe_error(exc)}, is_error=True)
"""
    assert _audit_snippet(snippet, "put_settings_credentials") == []


# ---------------------------------------------------------------------------
# 2. Secret-surface classification & flag-gating matrix (OpenAPI + handwritten)
# ---------------------------------------------------------------------------


def _discover_openapi_secret_surface_ops(spec: dict[str, Any]) -> dict[str, dict[str, Any]]:
    discovered: dict[str, dict[str, Any]] = {}
    for path, methods in spec.get("paths", {}).items():
        if not isinstance(methods, dict):
            continue
        for method, operation in methods.items():
            if method.lower() not in _HTTP_METHODS or not isinstance(operation, dict):
                continue
            op_id = operation.get("operationId")
            if not isinstance(op_id, str):
                continue
            kind = operation.get(SIDE_EFFECT_EXTENSION)
            summary = operation.get("summary") or ""
            description = operation.get("description") or ""
            if (
                kind == "secret"
                or _OPENAPI_SECRET_SURFACE_RE.search(op_id)
                or _OPENAPI_SECRET_SURFACE_RE.search(path)
                or _OPENAPI_SECRET_SURFACE_RE.search(summary)
                or _OPENAPI_SECRET_SURFACE_RE.search(description)
            ):
                discovered[op_id] = operation
    return discovered


def test_openapi_secret_surface_matrix_is_complete_and_locked(bundled_spec):
    discovered = _discover_openapi_secret_surface_ops(bundled_spec)
    assert set(discovered) == set(OPENAPI_SECRET_SURFACE_MATRIX), (
        f"Unlisted OpenAPI secret-surface ops: {sorted(set(discovered) - set(OPENAPI_SECRET_SURFACE_MATRIX))}; "
        f"missing from spec: {sorted(set(OPENAPI_SECRET_SURFACE_MATRIX) - set(discovered))}"
    )

    classifications = catalog_classifications()
    all_secret_ops = {op_id for op_id, kind in classifications.items() if kind == "secret"}
    expected_secret_ops = {op_id for op_id, kind in OPENAPI_SECRET_SURFACE_MATRIX.items() if kind == "secret"}
    assert all_secret_ops == expected_secret_ops

    for op_id, expected_kind in sorted(OPENAPI_SECRET_SURFACE_MATRIX.items()):
        assert classifications.get(op_id) == expected_kind, f"{op_id}: expected {expected_kind!r}"
        assert requires_confirmation(expected_kind) is (expected_kind != "read"), op_id
        assert description_matches_side_effect(
            discovered[op_id].get("description"), expected_kind
        ), f"{op_id}: description disagrees with side-effect class {expected_kind!r}"


def test_handwritten_secret_surface_matrix_is_complete_and_locked():
    # Every secret-classified handwritten tool (if any is ever added) must be in the matrix.
    handwritten_secrets = {name for name, kind in HANDWRITTEN_SIDE_EFFECTS.items() if kind == "secret"}
    assert handwritten_secrets <= set(HANDWRITTEN_SECRET_SURFACE_MATRIX)

    for name, expected_kind in sorted(HANDWRITTEN_SECRET_SURFACE_MATRIX.items()):
        assert HANDWRITTEN_SIDE_EFFECTS.get(name) == expected_kind, f"{name}: expected {expected_kind!r}"
        assert handwritten_side_effect(name) == expected_kind, name
        assert requires_confirmation(expected_kind) is (expected_kind != "read"), name


def test_openapi_secret_surface_flag_gating_matrix(flag_env):
    """Fast unit verification of catalog_tool_enabled across the full flag matrix."""
    # (write, secret) -> expected enabled per SideEffect
    base_matrix: tuple[tuple[bool, bool, dict[SideEffect, bool]], ...] = (
        (False, False, {"read": True, "write": False, "secret": False}),
        (True, False, {"read": True, "write": True, "secret": False}),
        (False, True, {"read": True, "write": False, "secret": False}),
        (True, True, {"read": True, "write": True, "secret": True}),
    )
    for write_on, secret_on, expected_by_kind in base_matrix:
        flag_env(
            MCP_WRITE_TOOLS_ENABLED="true" if write_on else "false",
            MCP_SECRET_TOOLS_ENABLED="true" if secret_on else "false",
        )
        for op_id, kind in sorted(OPENAPI_SECRET_SURFACE_MATRIX.items()):
            assert (
                catalog_tool_enabled(kind, op_id) is expected_by_kind[kind]
            ), f"{op_id} ({kind}) with write={write_on}, secret={secret_on}"

    # MCP_TOOLS_ALLOW lifts write tools without MCP_WRITE_TOOLS_ENABLED,
    # and NEVER lifts secret tools under any partial flag combination.
    for op_id, kind in sorted(OPENAPI_SECRET_SURFACE_MATRIX.items()):
        if kind == "write":
            flag_env(MCP_WRITE_TOOLS_ENABLED="false", MCP_SECRET_TOOLS_ENABLED="false", MCP_TOOLS_ALLOW=op_id)
            assert catalog_tool_enabled(kind, op_id) is True, f"allow failed to lift write tool {op_id}"
            flag_env(
                MCP_WRITE_TOOLS_ENABLED="false",
                MCP_SECRET_TOOLS_ENABLED="false",
                MCP_TOOLS_ALLOW=op_id,
                MCP_TOOLS_DENY=op_id,
            )
            assert catalog_tool_enabled(kind, op_id) is False, f"deny failed to beat allow on {op_id}"
        elif kind == "secret":
            for write_on, secret_on in ((False, False), (True, False), (False, True)):
                flag_env(
                    MCP_WRITE_TOOLS_ENABLED="true" if write_on else "false",
                    MCP_SECRET_TOOLS_ENABLED="true" if secret_on else "false",
                    MCP_TOOLS_ALLOW=op_id,
                )
                assert (
                    catalog_tool_enabled(kind, op_id) is False
                ), f"MCP_TOOLS_ALLOW must never lift secret tool {op_id} (write={write_on}, secret={secret_on})"

        # MCP_TOOLS_DENY always disables the tool, even with every flag on.
        flag_env(MCP_WRITE_TOOLS_ENABLED="true", MCP_SECRET_TOOLS_ENABLED="true", MCP_TOOLS_DENY=op_id)
        assert catalog_tool_enabled(kind, op_id) is False, f"MCP_TOOLS_DENY failed to block {op_id}"

    # Startup check_tool_controls mirrors the exact allow/deny policy (batched to avoid repeated YAML parses).
    openapi_write_ops = sorted(op_id for op_id, kind in OPENAPI_SECRET_SURFACE_MATRIX.items() if kind == "write")
    openapi_non_write_ops = sorted(op_id for op_id, kind in OPENAPI_SECRET_SURFACE_MATRIX.items() if kind != "write")
    flag_env(
        MCP_TOOLS_ALLOW=",".join(openapi_write_ops),
        MCP_TOOLS_DENY=",".join(sorted(OPENAPI_SECRET_SURFACE_MATRIX)),
    )
    check_tool_controls(Settings(_env_file=None))

    flag_env(MCP_TOOLS_ALLOW=",".join(openapi_non_write_ops))
    with pytest.raises(ValueError) as raised:
        check_tool_controls(Settings(_env_file=None))
    error_text = str(raised.value)
    for op_id in openapi_non_write_ops:
        assert op_id in error_text, f"check_tool_controls did not reject MCP_TOOLS_ALLOW for {op_id}"


def test_handwritten_secret_surface_flag_gating_matrix(flag_env):
    """Fast unit verification of write_tool_enabled and check_tool_controls across handwritten secret-surface tools."""
    base_matrix: tuple[tuple[bool, bool, dict[SideEffect, bool]], ...] = (
        (False, False, {"read": True, "write": False, "secret": False}),
        (False, True, {"read": True, "write": False, "secret": False}),
        (True, False, {"read": True, "write": True, "secret": False}),
        (True, True, {"read": True, "write": True, "secret": True}),
    )
    for write_on, secret_on, expected_by_kind in base_matrix:
        flag_env(
            MCP_WRITE_TOOLS_ENABLED="true" if write_on else "false",
            MCP_SECRET_TOOLS_ENABLED="true" if secret_on else "false",
        )
        for name, kind in sorted(HANDWRITTEN_SECRET_SURFACE_MATRIX.items()):
            assert (
                write_tool_enabled(name) is expected_by_kind[kind]
            ), f"{name} ({kind}) with write={write_on}, secret={secret_on}"

    for name, kind in sorted(HANDWRITTEN_SECRET_SURFACE_MATRIX.items()):
        if kind == "write":
            flag_env(MCP_WRITE_TOOLS_ENABLED="false", MCP_SECRET_TOOLS_ENABLED="false", MCP_TOOLS_ALLOW=name)
            assert write_tool_enabled(name) is True, f"MCP_TOOLS_ALLOW failed to enable {name}"

        flag_env(MCP_WRITE_TOOLS_ENABLED="true", MCP_SECRET_TOOLS_ENABLED="true", MCP_TOOLS_DENY=name)
        assert write_tool_enabled(name) is False, f"MCP_TOOLS_DENY failed to block {name}"

        flag_env(
            MCP_WRITE_TOOLS_ENABLED="false",
            MCP_SECRET_TOOLS_ENABLED="false",
            MCP_TOOLS_ALLOW=name,
            MCP_TOOLS_DENY=name,
        )
        assert write_tool_enabled(name) is False, f"MCP_TOOLS_DENY failed to beat allow on {name}"

    hw_write_ops = sorted(name for name, kind in HANDWRITTEN_SECRET_SURFACE_MATRIX.items() if kind == "write")
    hw_non_write_ops = sorted(name for name, kind in HANDWRITTEN_SECRET_SURFACE_MATRIX.items() if kind != "write")
    flag_env(
        MCP_TOOLS_ALLOW=",".join(hw_write_ops),
        MCP_TOOLS_DENY=",".join(sorted(HANDWRITTEN_SECRET_SURFACE_MATRIX)),
    )
    check_tool_controls(Settings(_env_file=None))
    if hw_non_write_ops:
        flag_env(MCP_TOOLS_ALLOW=",".join(hw_non_write_ops))
        with pytest.raises(ValueError) as raised:
            check_tool_controls(Settings(_env_file=None))
        for name in hw_non_write_ops:
            assert name in str(raised.value)


@pytest.mark.asyncio
async def test_handwritten_secret_surface_modules_enforce_flag_gating(flag_env):
    """Verify all handwritten modules enforce flag gating on every handwritten secret-surface tool."""
    expected_tools = set(HANDWRITTEN_SECRET_SURFACE_MATRIX)

    async def registered_names() -> set[str]:
        server = FastMCP("secret-surface-guard")
        discover_and_register_modules(server)
        return {tool.name for tool in await server.list_tools()}

    flag_env(MCP_WRITE_TOOLS_ENABLED="false", MCP_SECRET_TOOLS_ENABLED="false")
    assert expected_tools.isdisjoint(await registered_names())

    flag_env(MCP_WRITE_TOOLS_ENABLED="false", MCP_SECRET_TOOLS_ENABLED="true")
    assert expected_tools.isdisjoint(await registered_names())

    flag_env(MCP_WRITE_TOOLS_ENABLED="true", MCP_SECRET_TOOLS_ENABLED="false")
    assert expected_tools <= await registered_names()

    flag_env(MCP_WRITE_TOOLS_ENABLED="true", MCP_SECRET_TOOLS_ENABLED="true", MCP_TOOLS_DENY=",".join(expected_tools))
    assert expected_tools.isdisjoint(await registered_names())
