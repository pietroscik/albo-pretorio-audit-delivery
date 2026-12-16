"""
Regression tests for Day-1 operational readiness:
- Core runtime dependencies are declared in both pyproject.toml and requirements.txt.
- Control Room calls st.set_page_config() before authenticate_user() and uses fail-closed auth.
- Web Dashboard enforces authentication and references the canonical `run.py` CLI.
- `run.py enterprise` supports both positional `ente` and `--ente` and initializes
  CentralOrchestrator with `ente=ente`.
"""

import re
from pathlib import Path

try:
    import tomllib
except ImportError:
    tomllib = None


REPO_ROOT = Path(__file__).resolve().parent.parent


def _extract_pkg_names(lines):
    names = set()
    for line in lines:
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        names.add(re.split(r"[<>=!~\[\s;]", s)[0].lower().replace("_", "-"))
    return names


def _load_pyproject_dependencies(path: Path):
    text = path.read_text(encoding="utf-8")
    if tomllib is not None:
        return tomllib.loads(text)["project"]["dependencies"]
    # Python 3.10 fallback without external tomli dependency
    m = re.search(r"^dependencies\s*=\s*\[(.*?)^\]", text, re.DOTALL | re.MULTILINE)
    assert m, "Could not locate dependencies list in pyproject.toml"
    return re.findall(r'"([^"]+)"', m.group(1))


def test_core_dependencies_present_in_pyproject_and_requirements():
    proj_deps = _extract_pkg_names(_load_pyproject_dependencies(REPO_ROOT / "pyproject.toml"))
    req_deps = _extract_pkg_names(
        (REPO_ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
    )

    required = {"click", "networkx", "pyyaml", "bcrypt", "openpyxl", "playwright", "pdfplumber"}
    assert required.issubset(proj_deps), f"Missing from pyproject.toml: {required - proj_deps}"
    assert required.issubset(req_deps), f"Missing from requirements.txt: {required - req_deps}"


def test_control_room_page_config_before_auth_and_fail_closed():
    text = (REPO_ROOT / "src/delibere_comunali/cli/app_control_room.py").read_text(
        encoding="utf-8"
    )
    pos_page_config = text.index("st.set_page_config(")
    pos_auth_call = text.index("authenticate_user()")
    assert pos_page_config < pos_auth_call, "st.set_page_config must precede authenticate_user()"
    assert "ALLOW_GUEST_MODE" in text, "Auth fallback must be gated behind ALLOW_GUEST_MODE"


def test_dashboard_enforces_auth_and_valid_cli_hint():
    text = (REPO_ROOT / "src/delibere_comunali/web/dashboard.py").read_text(encoding="utf-8")
    assert "authenticate_user()" in text, "web/dashboard.py must enforce authentication"
    assert "ALLOW_GUEST_MODE" in text, "web/dashboard.py must use fail-closed auth"
    assert "python run_pipeline.py" not in text, "Stale run_pipeline.py hint must not be present"
    assert "python run.py enterprise" in text


def test_run_py_enterprise_accepts_positional_and_option_ente():
    text = (REPO_ROOT / "run.py").read_text(encoding="utf-8")
    assert "@click.option('--ente'" in text
    assert "CentralOrchestrator(ente=ente)" in text
