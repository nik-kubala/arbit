"""Static AST + literal zero-click / zero-mutation safety auditor for Phase B readers.

Verifies across all non-test modules in ``surebet/execution/readers/`` (and any extra
CLI / probe scripts) that ZERO browser clicks, fills, submits, JS evaluations, CDP
input/mutation/eval commands, or sandbox-disabling flags exist anywhere.
"""
from __future__ import annotations

import ast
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
        "submit",
        "request_submit",
        "submit_leg",
        "cancel_ticket",
        "evaluate",
        "evaluate_all",
        "evaluate_handle",
        "add_init_script",
        "add_script_tag",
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
    }
)

FORBIDDEN_STRING_PATTERNS: tuple[str, ...] = (
    ".click(",
    ".submit(",
    ".requestSubmit(",
    "dispatchEvent(",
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
    }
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


def _collect_self_exempt_constant_ids(tree: ast.Module) -> set[int]:
    """Skip string constants inside pattern-definition assignments in ``safety_audit.py`` itself."""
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
                if isinstance(sub, ast.Constant):
                    ids.add(id(sub))
    return ids


def _check_string_value(
    value: str,
    *,
    file_str: str,
    line: int,
    violations: list[SafetyViolation],
) -> None:
    for pattern in FORBIDDEN_STRING_PATTERNS:
        if pattern in value:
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
    for lineno, raw_line in enumerate(source.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        _check_string_value(stripped, file_str=file_str, line=lineno, violations=violations)
    return tuple(violations)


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
    exempt_const_ids = _collect_self_exempt_constant_ids(tree) if is_self_audit_module else set()
    violations: list[SafetyViolation] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            lineno = int(getattr(node, "lineno", 0))
            if isinstance(node.func, ast.Attribute):
                attr = node.func.attr
                if attr in FORBIDDEN_CALL_ATTRS:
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
                elif fname == "getattr" and len(node.args) >= 2:
                    arg2 = node.args[1]
                    if (
                        isinstance(arg2, ast.Constant)
                        and isinstance(arg2.value, str)
                        and arg2.value in FORBIDDEN_CALL_ATTRS
                    ):
                        violations.append(
                            SafetyViolation(
                                file=file_str,
                                line=lineno,
                                kind="forbidden_getattr",
                                detail=f"Forbidden dynamic getattr(..., {arg2.value!r})",
                            )
                        )
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            nid = id(node)
            if nid in docstring_ids or nid in exempt_const_ids:
                continue
            _check_string_value(
                node.value,
                file_str=file_str,
                line=int(getattr(node, "lineno", 0)),
                violations=violations,
            )
        elif isinstance(node, ast.JoinedStr):
            # Reconstruct static portions of f-strings to catch split patterns like f"--no-sandbox".
            static_joined = "".join(
                part.value
                for part in node.values
                if isinstance(part, ast.Constant) and isinstance(part.value, str)
            )
            if static_joined:
                _check_string_value(
                    static_joined,
                    file_str=file_str,
                    line=int(getattr(node, "lineno", 0)),
                    violations=violations,
                )

    return tuple(violations)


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
]
