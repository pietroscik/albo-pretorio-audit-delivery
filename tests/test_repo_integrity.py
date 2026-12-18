"""
Regression tests for repository structural integrity:
- All Python files compile without SyntaxError.
- No `src.delibere_comunali.*` imports remain (canonical namespace is `delibere_comunali`).
- No broken internal `delibere_comunali.*` module imports.
- No bare legacy PoC imports (`logger`, `validation_utils`, `analyze_albo`, etc.).
"""

import ast
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_PKG = REPO_ROOT / "src" / "delibere_comunali"

LEGACY_POC_MODULES = {
    "config",
    "cache",
    "logger",
    "metrics",
    "exceptions",
    "analyze_albo",
    "albo_scraper",
    "new_albo_scraper",
    "p7m_extractor",
    "enhanced_extractor",
    "validation_utils",
    "rag_app",
}


def _iter_repo_python_files():
    for path in sorted(REPO_ROOT.rglob("*.py")):
        if ".venv" in path.parts or ".git" in path.parts or "venv" in path.parts:
            continue
        yield path


def _existing_internal_modules():
    mods = set()
    for path in SRC_PKG.rglob("*.py"):
        rel = path.relative_to(REPO_ROOT / "src").with_suffix("")
        parts = list(rel.parts)
        if parts[-1] == "__init__":
            parts = parts[:-1]
        mods.add(".".join(parts))
    return mods


def test_all_python_files_parse_cleanly():
    errors = []
    for path in _iter_repo_python_files():
        rel = str(path.relative_to(REPO_ROOT))
        text = path.read_text(encoding="utf-8", errors="replace")
        try:
            ast.parse(text, filename=rel)
        except SyntaxError as exc:
            errors.append(f"{rel}:{exc.lineno}: {exc.msg}")
    assert not errors, "Syntax errors found:\n" + "\n".join(errors)


def test_no_src_prefix_or_broken_or_legacy_poc_imports():
    existing_mods = _existing_internal_modules()
    src_imports = []
    broken_internal = []
    legacy_poc = []

    for path in _iter_repo_python_files():
        rel = str(path.relative_to(REPO_ROOT))
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                mod = node.module
                if mod.startswith("src."):
                    src_imports.append(f"{rel}:{node.lineno} -> {mod}")
                if mod.split(".")[0] in LEGACY_POC_MODULES:
                    legacy_poc.append(f"{rel}:{node.lineno} -> {mod}")
                norm = mod[4:] if mod.startswith("src.") else mod
                if norm.startswith("delibere_comunali") and norm not in existing_mods:
                    broken_internal.append(f"{rel}:{node.lineno} -> {mod}")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    mod = alias.name
                    if mod.startswith("src."):
                        src_imports.append(f"{rel}:{node.lineno} -> {mod}")
                    if mod.split(".")[0] in LEGACY_POC_MODULES:
                        legacy_poc.append(f"{rel}:{node.lineno} -> {mod}")
                    norm = mod[4:] if mod.startswith("src.") else mod
                    if norm.startswith("delibere_comunali") and norm not in existing_mods:
                        broken_internal.append(f"{rel}:{node.lineno} -> {mod}")

    assert not src_imports, "Non-canonical `src.*` imports found:\n" + "\n".join(src_imports)
    assert not broken_internal, "Broken internal imports found:\n" + "\n".join(broken_internal)
    assert not legacy_poc, "Legacy bare PoC imports found:\n" + "\n".join(legacy_poc)


def test_p7m_import_safe_and_analyze_albo_no_regex_shadowing():
    """p7m/p7m_unwrapper must import without SystemExit and analyze_albo must not shadow centralized regexes."""
    import importlib

    p7m = importlib.import_module("delibere_comunali.utils.p7m")
    p7m_unwrapper = importlib.import_module("delibere_comunali.utils.p7m_unwrapper")
    assert hasattr(p7m, "extract_embedded_content")
    assert hasattr(p7m_unwrapper, "unwrap_p7m_file")

    analyze_src = (SRC_PKG / "parsing" / "analyze_albo.py").read_text(encoding="utf-8")
    tree = ast.parse(analyze_src)
    top_level_assigned = set()
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    top_level_assigned.add(t.id)
    for sym in ("RX_CIG", "RX_CUP", "RX_OGGETTO", "RX_BENEF", "RX_IBAN", "IMPORTI_REGEX"):
        assert sym not in top_level_assigned, (
            f"analyze_albo.py must not locally shadow centralized pattern `{sym}`"
        )

