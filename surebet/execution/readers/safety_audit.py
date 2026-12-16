"""Static AST + literal zero-click / zero-mutation safety auditor for Phase B readers.

Verifies across all non-test modules in ``surebet/execution/readers/`` (and any extra
CLI / probe scripts) that ZERO browser clicks, fills, submits, JS evaluations, CDP
input/mutation/eval commands, or sandbox-disabling flags exist anywhere.
"""
from __future__ import annotations

import ast
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

FORBIDDEN_CALL_ATTRS: frozenset[str] = frozenset(
    {
        "click",
        "dblclick",
        "tap",
        "fill",
        "type",
        "press",
        "press_sequentially",
        "check",
        "uncheck",
        "select_option",
        "set_input_files",
        "drag_to",
        "dispatch_event",
        "down",
        "up",
        "move",
        "wheel",
        "insert_text",
        "keyboard",
        "mouse",
        "touchscreen",
        "submit",
        "request_submit",
        "submit_leg",
        "cancel_ticket",
        "evaluate",
        "evaluate_all",
        "evaluate_handle",
        "add_init_script",
        "add_script_tag",
        "eval",
        "exec",
        "compile",
        "__import__",
        "methodcaller",
        "attrgetter",
        "setattr",
        "delattr",
        "post",
        "put",
        "patch",
        "delete",
    }
)

FORBIDDEN_BARE_CALLS: frozenset[str] = frozenset(
    {
        "submit_leg",
        "cancel_ticket",
        "eval",
        "exec",
        "compile",
        "__import__",
        "methodcaller",
        "attrgetter",
        "setattr",
        "delattr",
    }
)

_FORBIDDEN_ATTR_ACCESSES: frozenset[str] = frozenset(
    {
        "keyboard",
        "mouse",
        "touchscreen",
    }
)

_FORBIDDEN_IMPORT_NAMES: frozenset[str] = frozenset(
    {
        "eval",
        "exec",
        "compile",
        "__import__",
        "methodcaller",
        "attrgetter",
        "setattr",
        "delattr",
    }
)

FORBIDDEN_STRING_PATTERNS: tuple[str, ...] = (
    ".click(",
    ".submit(",
    ".requestSubmit(",
    "dispatchEvent(",
    "javascript:",
    "--no-sandbox",
    "--disable-setuid-sandbox",
    "--disable-web-security",
)

FORBIDDEN_CDP_METHOD_PREFIXES: tuple[str, ...] = (
    "Input.dispatch",
    "Input.insertText",
    "Input.emulateTouch",
    "Input.synthesize",
    "Runtime.evaluate",
    "Runtime.callFunctionOn",
    "Runtime.runScript",
    "Runtime.compileScript",
    "DOM.set",
    "DOM.focus",
    "DOM.removeNode",
    "DOM.removeAttribute",
    "DOM.moveTo",
    "Page.addScriptToEvaluateOnNewDocument",
    "Page.setDocumentContent",
    "Network.setCookie",
    "Network.setCookies",
    "Network.deleteCookies",
    "Fetch.continueRequest",
    "Fetch.fulfillRequest",
)

_SELF_EXEMPT_PATTERN_CONSTANTS: frozenset[str] = frozenset(
    {
        "FORBIDDEN_CALL_ATTRS",
        "FORBIDDEN_BARE_CALLS",
        "FORBIDDEN_STRING_PATTERNS",
        "FORBIDDEN_CDP_METHOD_PREFIXES",
        "_FORBIDDEN_ATTR_ACCESSES",
        "_FORBIDDEN_IMPORT_NAMES",
    }
)

# Catch `xauth ... add ...` passing an X11 cookie on CLI argv instead of stdin (`source -`).
_XAUTH_CLI_ADD_RE = re.compile(
    r"(?:^|[;&|]\s*|\s)(?:/[^\s;&|<>]*/)?xauth\b[^;&|<>\n]*?\badd\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class SafetyViolation:
    """Single static safety violation discovered by the AST/text auditor."""

    file: str
    line: int
    kind: str
    detail: str


@dataclass(frozen=True)
class SafetyAuditReport:
    """Result of auditing the Phase B read-only readers package and extra scripts."""

    passed: bool
    violations: tuple[SafetyViolation, ...]
    files_audited: tuple[str, ...]


def _collect_docstring_node_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.body:
                first = node.body[0]
                if (
                    isinstance(first, ast.Expr)
                    and isinstance(first.value, ast.Constant)
                    and isinstance(first.value.value, str)
                ):
                    ids.add(id(first.value))
    return ids


def _collect_self_exempt_node_ids(tree: ast.Module) -> set[int]:
    """Skip AST nodes inside pattern-definition assignments in ``safety_audit.py`` itself."""
    ids: set[int] = set()
    for stmt in tree.body:
        target_names: list[str] = []
        value_node: Optional[ast.AST] = None
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            target_names.append(stmt.target.id)
            value_node = stmt.value
        elif isinstance(stmt, ast.Assign):
            for tgt in stmt.targets:
                if isinstance(tgt, ast.Name):
                    target_names.append(tgt.id)
            value_node = stmt.value
        if value_node is not None and any(name in _SELF_EXEMPT_PATTERN_CONSTANTS for name in target_names):
            for sub in ast.walk(value_node):
                ids.add(id(sub))
    return ids


def _has_clean_stdlib_re_import(tree: ast.Module) -> bool:
    """Return True iff ``re`` is imported as stdlib ``import re`` and never rebound/shadowed."""
    imported_re = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                if bound == "re":
                    if alias.name == "re" and alias.asname is None:
                        imported_re = True
                    else:
                        return False
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                bound = alias.asname or alias.name
                if bound == "re":
                    return False
        elif isinstance(node, ast.Name) and node.id == "re" and isinstance(node.ctx, ast.Store):
            return False
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == "re":
            return False
        elif isinstance(node, ast.arg) and node.arg == "re":
            return False
    return imported_re


def _fold_constant_str(node: ast.AST) -> Optional[str]:
    """Fold constant strings, ``+`` string concatenations, and constant f-strings."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _fold_constant_str(node.left)
        right = _fold_constant_str(node.right)
        if left is not None and right is not None:
            return left + right
        return None
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for part in node.values:
            if isinstance(part, ast.Constant) and isinstance(part.value, str):
                parts.append(part.value)
            elif isinstance(part, ast.FormattedValue):
                folded = _fold_constant_str(part.value)
                if folded is None:
                    return None
                parts.append(folded)
            else:
                return None
        return "".join(parts)
    return None


def _flatten_add_operands(node: ast.BinOp) -> list[ast.AST]:
    operands: list[ast.AST] = []

    def _visit(cur: ast.AST) -> None:
        if isinstance(cur, ast.BinOp) and isinstance(cur.op, ast.Add):
            _visit(cur.left)
            _visit(cur.right)
        else:
            operands.append(cur)

    _visit(node)
    return operands


def _extract_joined_str_static_text(node: ast.JoinedStr) -> str:
    """Reconstruct static + constant-folded portions of an f-string."""
    parts: list[str] = []
    for part in node.values:
        if isinstance(part, ast.Constant) and isinstance(part.value, str):
            parts.append(part.value)
        elif isinstance(part, ast.FormattedValue):
            folded = _fold_constant_str(part.value)
            if folded is not None:
                parts.append(folded)
    return "".join(parts)


def _check_string_value(
    value: str,
    *,
    file_str: str,
    line: int,
    violations: list[SafetyViolation],
) -> None:
    value_low = value.lower()
    for pattern in FORBIDDEN_STRING_PATTERNS:
        if pattern.lower() in value_low:
            violations.append(
                SafetyViolation(
                    file=file_str,
                    line=line,
                    kind="forbidden_string_pattern",
                    detail=f"Found forbidden string pattern {pattern!r}",
                )
            )
    for cdp_prefix in FORBIDDEN_CDP_METHOD_PREFIXES:
        if cdp_prefix in value:
            violations.append(
                SafetyViolation(
                    file=file_str,
                    line=line,
                    kind="forbidden_cdp_method",
                    detail=f"Found forbidden CDP method pattern {cdp_prefix!r}",
                )
            )


def _strip_shell_comment(line: str) -> str:
    """Strip unquoted shell comments (# at line start or after whitespace/separator)."""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and not in_single:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            continue
        if ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1] in (" ", "\t", ";", "|", "&", "(", ")"):
                return line[:idx]
    return line


def _logical_shell_lines(source: str) -> list[tuple[int, str]]:
    """Join backslash-continued shell lines while preserving each command's starting line number."""
    logical: list[tuple[int, str]] = []
    buf: list[str] = []
    start_line: Optional[int] = None
    for lineno, raw_line in enumerate(source.splitlines(), start=1):
        stripped_end = raw_line.rstrip()
        if start_line is None:
            start_line = lineno
        if stripped_end.endswith("\\") and not stripped_end.lstrip().startswith("#"):
            buf.append(stripped_end[:-1])
            continue
        buf.append(raw_line)
        logical.append((start_line, " ".join(buf)))
        buf = []
        start_line = None
    if buf and start_line is not None:
        logical.append((start_line, " ".join(buf)))
    return logical


def _is_shell_script(path: Path, source: str) -> bool:
    if path.suffix.lower() in (".sh", ".bash", ".zsh"):
        return True
    first_line = source.splitlines()[0].strip() if source else ""
    return first_line.startswith("#!") and (
        "bash" in first_line or "sh" in first_line.split("/")[-1]
    ) and "python" not in first_line


def _audit_shell_source(path: Path, source: str) -> tuple[SafetyViolation, ...]:
    violations: list[SafetyViolation] = []
    file_str = str(path)
    for lineno, raw_line in _logical_shell_lines(source):
        code_line = _strip_shell_comment(raw_line).strip()
        if not code_line:
            continue
        _check_string_value(code_line, file_str=file_str, line=lineno, violations=violations)
        if _XAUTH_CLI_ADD_RE.search(code_line):
            violations.append(
                SafetyViolation(
                    file=file_str,
                    line=lineno,
                    kind="forbidden_xauth_cli_cookie",
                    detail=(
                        "xauth 'add' passes X11 auth cookie on CLI argv (visible in /proc/pid/cmdline); "
                        "use 'xauth ... source -' via stdin instead"
                    ),
                )
            )
    return tuple(dict.fromkeys(violations))


def _check_getattr_call(
    node: ast.Call,
    *,
    file_str: str,
    lineno: int,
    violations: list[SafetyViolation],
) -> None:
    """Enforce that every ``getattr(...)`` call uses a non-forbidden constant string literal."""
    if len(node.args) < 2 or isinstance(node.args[0], ast.Starred) or isinstance(node.args[1], ast.Starred):
        violations.append(
            SafetyViolation(
                file=file_str,
                line=lineno,
                kind="forbidden_dynamic_getattr",
                detail="Forbidden dynamic getattr(...) without a constant string attribute literal",
            )
        )
        return
    arg2 = node.args[1]
    if not (isinstance(arg2, ast.Constant) and isinstance(arg2.value, str)):
        violations.append(
            SafetyViolation(
                file=file_str,
                line=lineno,
                kind="forbidden_dynamic_getattr",
                detail="Forbidden non-literal getattr(obj, <dynamic>); attribute name must be a constant string literal",
            )
        )
        return
    if arg2.value in FORBIDDEN_CALL_ATTRS:
        violations.append(
            SafetyViolation(
                file=file_str,
                line=lineno,
                kind="forbidden_getattr",
                detail=f"Forbidden dynamic getattr(..., {arg2.value!r})",
            )
        )


def audit_python_source(
    source: str,
    *,
    file_path: Path | str,
    is_self_audit_module: bool = False,
) -> tuple[SafetyViolation, ...]:
    """Audit Python source code via AST for forbidden calls, attrs, JS strings, and CDP methods."""
    file_str = str(file_path)
    try:
        tree = ast.parse(source, filename=file_str)
    except SyntaxError as exc:
        return (
            SafetyViolation(
                file=file_str,
                line=int(exc.lineno or 0),
                kind="syntax_error",
                detail=f"Failed to parse Python AST: {exc.msg}",
            ),
        )

    docstring_ids = _collect_docstring_node_ids(tree)
    exempt_node_ids = _collect_self_exempt_node_ids(tree) if is_self_audit_module else set()
    clean_re_import = _has_clean_stdlib_re_import(tree)
    violations: list[SafetyViolation] = []

    for node in ast.walk(tree):
        if id(node) in exempt_node_ids:
            continue
        if isinstance(node, ast.ImportFrom):
            lineno = int(getattr(node, "lineno", 0))
            for alias in node.names:
                if alias.name in _FORBIDDEN_IMPORT_NAMES:
                    violations.append(
                        SafetyViolation(
                            file=file_str,
                            line=lineno,
                            kind="forbidden_import",
                            detail=f"Forbidden import of dynamic execution/dispatch helper {alias.name!r}",
                        )
                    )
        elif isinstance(node, ast.Attribute):
            if node.attr in _FORBIDDEN_ATTR_ACCESSES:
                violations.append(
                    SafetyViolation(
                        file=file_str,
                        line=int(getattr(node, "lineno", 0)),
                        kind="forbidden_attr_access",
                        detail=f"Forbidden Playwright input device attribute '.{node.attr}'",
                    )
                )
        elif isinstance(node, ast.Call):
            lineno = int(getattr(node, "lineno", 0))
            if isinstance(node.func, ast.Attribute):
                attr = node.func.attr
                if attr == "getattr":
                    _check_getattr_call(node, file_str=file_str, lineno=lineno, violations=violations)
                elif attr in FORBIDDEN_CALL_ATTRS:
                    is_stdlib_re_compile = (
                        attr == "compile"
                        and clean_re_import
                        and isinstance(node.func.value, ast.Name)
                        and node.func.value.id == "re"
                    )
                    if not is_stdlib_re_compile:
                        violations.append(
                            SafetyViolation(
                                file=file_str,
                                line=lineno,
                                kind="forbidden_call_attr",
                                detail=f"Forbidden call attribute '.{attr}(...)'",
                            )
                        )
            elif isinstance(node.func, ast.Name):
                fname = node.func.id
                if fname in FORBIDDEN_BARE_CALLS:
                    violations.append(
                        SafetyViolation(
                            file=file_str,
                            line=lineno,
                            kind="forbidden_bare_call",
                            detail=f"Forbidden call '{fname}(...)'",
                        )
                    )
                elif fname == "getattr":
                    _check_getattr_call(node, file_str=file_str, lineno=lineno, violations=violations)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            nid = id(node)
            if nid in docstring_ids:
                continue
            _check_string_value(
                node.value,
                file_str=file_str,
                line=int(getattr(node, "lineno", 0)),
                violations=violations,
            )
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            lineno = int(getattr(node, "lineno", 0))
            operands = _flatten_add_operands(node)
            run: list[str] = []
            for op in operands:
                folded = _fold_constant_str(op)
                if folded is not None:
                    run.append(folded)
                else:
                    if len(run) >= 2:
                        _check_string_value(
                            "".join(run),
                            file_str=file_str,
                            line=lineno,
                            violations=violations,
                        )
                    run = []
            if len(run) >= 2:
                _check_string_value(
                    "".join(run),
                    file_str=file_str,
                    line=lineno,
                    violations=violations,
                )
        elif isinstance(node, ast.JoinedStr):
            static_joined = _extract_joined_str_static_text(node)
            if static_joined:
                _check_string_value(
                    static_joined,
                    file_str=file_str,
                    line=int(getattr(node, "lineno", 0)),
                    violations=violations,
                )

    return tuple(dict.fromkeys(violations))


def audit_file(path: Path | str) -> tuple[SafetyViolation, ...]:
    """Audit a single Python or shell script file for read-only safety violations."""
    p = Path(path)
    if not p.is_file():
        return (
            SafetyViolation(
                file=str(p),
                line=0,
                kind="file_missing",
                detail=f"Audit target does not exist: {p}",
            ),
        )
    source = p.read_text(encoding="utf-8")
    if _is_shell_script(p, source):
        return _audit_shell_source(p, source)
    is_self = p.resolve() == Path(__file__).resolve()
    return audit_python_source(source, file_path=p, is_self_audit_module=is_self)


def audit_readonly_package(
    package_dir: Optional[Path | str] = None,
    extra_paths: Sequence[Path | str] = (),
) -> SafetyAuditReport:
    """Audit all non-test Python files in ``package_dir`` plus any ``extra_paths``."""
    self_dir = Path(__file__).resolve().parent
    target_dir = self_dir if package_dir is None else Path(package_dir).resolve()
    is_real_readers_pkg = target_dir == self_dir

    targets: list[Path] = []
    seen_resolved: set[Path] = set()

    if target_dir.is_dir():
        for py_file in sorted(target_dir.rglob("*.py")):
            rel_parts = py_file.relative_to(target_dir).parts
            if is_real_readers_pkg:
                if "fixtures" in rel_parts:
                    continue
                if py_file.name.startswith("test_") or py_file.name.startswith("tests_"):
                    continue
            if "__pycache__" in rel_parts:
                continue
            resolved = py_file.resolve()
            if resolved not in seen_resolved:
                seen_resolved.add(resolved)
                targets.append(py_file)
    elif target_dir.is_file():
        seen_resolved.add(target_dir)
        targets.append(target_dir)

    for raw_extra in extra_paths:
        ep = Path(raw_extra)
        if ep.is_dir():
            for child in sorted(ep.rglob("*.py")):
                res = child.resolve()
                if res not in seen_resolved:
                    seen_resolved.add(res)
                    targets.append(child)
        else:
            res = ep.resolve() if ep.exists() else ep
            if res not in seen_resolved:
                seen_resolved.add(res)
                targets.append(ep)

    all_violations: list[SafetyViolation] = []
    audited_files: list[str] = []
    for path in targets:
        audited_files.append(str(path))
        all_violations.extend(audit_file(path))

    return SafetyAuditReport(
        passed=len(all_violations) == 0,
        violations=tuple(all_violations),
        files_audited=tuple(audited_files),
    )


def audit_readonly_shell_scripts(
    shell_paths: Sequence[Path | str] | Path | str,
) -> SafetyAuditReport:
    """Audit Phase B read-only pilot shell scripts for forbidden flags, URIs, and CLI secrets."""
    raw_items: Sequence[Path | str] = (
        (shell_paths,) if isinstance(shell_paths, (str, Path)) else shell_paths
    )
    targets: list[Path] = []
    seen_resolved: set[Path] = set()
    for raw_item in raw_items:
        p = Path(raw_item)
        if p.is_dir():
            for child in sorted(p.rglob("*.sh")):
                res = child.resolve()
                if res not in seen_resolved:
                    seen_resolved.add(res)
                    targets.append(child)
        else:
            res = p.resolve() if p.exists() else p
            if res not in seen_resolved:
                seen_resolved.add(res)
                targets.append(p)

    all_violations: list[SafetyViolation] = []
    audited_files: list[str] = []
    for path in targets:
        audited_files.append(str(path))
        if not path.is_file():
            all_violations.append(
                SafetyViolation(
                    file=str(path),
                    line=0,
                    kind="file_missing",
                    detail=f"Shell audit target does not exist: {path}",
                )
            )
            continue
        source = path.read_text(encoding="utf-8")
        all_violations.extend(_audit_shell_source(path, source))

    return SafetyAuditReport(
        passed=len(all_violations) == 0,
        violations=tuple(all_violations),
        files_audited=tuple(audited_files),
    )


__all__ = [
    "FORBIDDEN_BARE_CALLS",
    "FORBIDDEN_CALL_ATTRS",
    "FORBIDDEN_CDP_METHOD_PREFIXES",
    "FORBIDDEN_STRING_PATTERNS",
    "SafetyAuditReport",
    "SafetyViolation",
    "audit_file",
    "audit_python_source",
    "audit_readonly_package",
    "audit_readonly_shell_scripts",
]
