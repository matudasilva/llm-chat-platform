"""AC2, AC3: framework types stay in the adapter and load only on demand."""

import ast
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FRAMEWORKS = ("langchain", "langchain_core", "langchain_aws", "langchain_google_genai",
              "langgraph", "langsmith", "deepagents")


def _imported_roots(path: Path) -> set[str]:
    roots = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            roots.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            roots.add(node.module or "")
    return roots


def test_only_the_adapter_folder_imports_an_agent_framework():
    offenders = [
        str(path.relative_to(ROOT))
        for path in (ROOT / "app").rglob("*.py")
        if "infra/agent" not in path.as_posix()
        and any(name.split(".")[0] in FRAMEWORKS for name in _imported_roots(path))
    ]

    assert offenders == []


def test_domain_routes_and_schemas_do_not_import_the_adapter():
    folders = ("core", "api/routes", "schemas", "services")
    offenders = [
        str(path.relative_to(ROOT))
        for folder in folders
        for path in (ROOT / "app" / folder).rglob("*.py")
        if any(name.startswith("app.infra.agent") for name in _imported_roots(path))
    ]

    assert offenders == []


def test_startup_and_plain_chat_wiring_load_no_agent_library():
    code = f"""
import sys
import app.main
from app.api.deps import ChatAdmission, get_chat_service
from app.core.settings import settings
get_chat_service(ChatAdmission(settings, None, "tenant-a", None))
loaded = sorted({{m.split(".")[0] for m in sys.modules}} & set({FRAMEWORKS!r}))
assert loaded == [] and "app.infra.agent.factory" not in sys.modules, loaded
"""
    env = {"PATH": "/usr/bin:/bin", "APP_SETTINGS_ENV_FILE": "", "PROVIDER": "stub", "PYTHONPATH": str(ROOT)}

    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=50)

    assert done.returncode == 0, done.stderr[-2000:]
