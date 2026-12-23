"""检查插件源码按上游要求使用 Python 3.12+ 语法，并禁止重新引入已移除的 Python 3.10/3.11 兼容层。"""

import ast
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
COMPAT_SHIM = PLUGIN_ROOT / "core" / "parser_engine" / "compat.py"
REMOVED_SHIM_NAMES = {"StrEnum", "timeout", "timeout_at"}


def _source_files():
    return [PLUGIN_ROOT / "main.py", *sorted((PLUGIN_ROOT / "core").rglob("*.py"))]


def _dotted_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _dotted_name(node.value)
        return f"{parent}.{node.attr}" if parent else node.attr
    return ""


def _removed_shim_uses(path: Path) -> list[str]:
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    findings: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module == "compat" or module.endswith(".compat"):
                for alias in node.names:
                    if alias.name in REMOVED_SHIM_NAMES:
                        findings.append(f"{node.lineno}: from {module} import {alias.name}")
        elif isinstance(node, ast.Attribute):
            full = _dotted_name(node)
            for name in REMOVED_SHIM_NAMES:
                if full == f"compat.{name}" or full.endswith(f".compat.{name}"):
                    findings.append(f"{node.lineno}: {full}")
    return findings


def test_plugin_sources_parse_with_python_312_grammar():
    errors = []
    for path in _source_files():
        try:
            ast.parse(
                path.read_text(encoding="utf-8"),
                filename=str(path),
                feature_version=(3, 12),
            )
        except SyntaxError as exc:
            errors.append(f"{path.relative_to(PLUGIN_ROOT)}:{exc.lineno}: {exc.msg}")
    assert errors == []


def test_sources_do_not_import_removed_python_310_shims():
    findings = {}
    for path in _source_files():
        if path == COMPAT_SHIM:
            continue
        used = _removed_shim_uses(path)
        if used:
            findings[str(path.relative_to(PLUGIN_ROOT))] = used
    assert findings == {}, (
        "以下源码仍在从 compat 导入已移除的 Python 3.10 兼容层；"
        "请直接使用上游写法（asyncio.timeout、asyncio.timeout_at、enum.StrEnum）。"
    )


def test_compat_exports_only_logger_helpers():
    from video_insight_plugin.core.parser_engine import compat

    assert callable(getattr(compat.logger, "info", None))
    assert callable(compat.set_logger_sink)
    for name in REMOVED_SHIM_NAMES:
        assert not hasattr(compat, name), name
