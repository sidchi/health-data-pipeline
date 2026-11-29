"""Static checks on the Docker Compose stack.

CI's ``compose`` job builds and runs the real thing (``tools/compose_smoke.py``);
these tests pin the properties that matter for privacy and correctness without
needing Docker, so they fail fast and locally.
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path
from typing import Any

import pytest

yaml = pytest.importorskip("yaml")

REPO_ROOT = Path(__file__).resolve().parent.parent
FIRST_PARTY = {"health_pipeline", "whoop_exporter", "tools", "tests", "main"}

#: Patterns that guard credentials and personal health data. Each must be both
#: git-ignored and docker-ignored, so nothing personal can reach a commit or an
#: image's build context.
SENSITIVE_PATTERNS = (
    ".config.json",
    ".whoop_token.json",
    ".gdrive_token.json",
    "credentials.json",
    ".env",
    "WhoopExport-*.json",
    "exports/",
    "/insights/",
    "*.duckdb",
    "*.duckdb.wal",
    ".local-run/",
)


def _lines(path: Path) -> set[str]:
    return {
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }


def _compose(*names: str) -> dict[str, Any]:
    """A minimal merge of Compose files: enough for the keys these tests read."""
    merged: dict[str, Any] = {"services": {}, "volumes": {}}
    for name in names:
        doc = yaml.safe_load((REPO_ROOT / name).read_text(encoding="utf-8"))
        merged["volumes"].update(doc.get("volumes") or {})
        for svc, spec in doc["services"].items():
            base = merged["services"].setdefault(svc, {})
            for key, value in spec.items():
                if key == "volumes":  # Compose merges volumes by container path
                    by_target = {v.split(":")[1]: v for v in base.get("volumes", [])}
                    by_target.update({v.split(":")[1]: v for v in value})
                    base["volumes"] = list(by_target.values())
                else:
                    base[key] = value
    return merged


def _volume_at(service: dict[str, Any], target: str) -> tuple[str, str]:
    for spec in service["volumes"]:
        source, path, *mode = spec.split(":")
        if path == target:
            return source, (mode[0] if mode else "rw")
    raise AssertionError(f"no volume mounted at {target}")


# ------------------------------------------------------------- ignore files


@pytest.mark.parametrize("pattern", SENSITIVE_PATTERNS)
def test_sensitive_paths_are_git_and_docker_ignored(pattern: str) -> None:
    assert pattern in _lines(REPO_ROOT / ".gitignore")
    assert pattern in _lines(REPO_ROOT / ".dockerignore")


def test_dashboard_build_context_excludes_local_data() -> None:
    ignored = _lines(REPO_ROOT / "dashboard" / ".dockerignore")
    assert {"node_modules/", "dist/", "public/local/"} <= ignored


# --------------------------------------------------------------- Dockerfiles


def _instructions(path: Path) -> list[tuple[str, str]]:
    text = re.sub(r"\\\n\s*", " ", path.read_text(encoding="utf-8"))
    out = []
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            op, _, rest = line.partition(" ")
            out.append((op.upper(), rest.strip()))
    return out


def test_pipeline_image_copies_only_what_it_needs_and_runs_unprivileged() -> None:
    steps = _instructions(REPO_ROOT / "Dockerfile")
    copies = [rest for op, rest in steps if op == "COPY"]
    assert copies == [
        "requirements-pipeline.txt ./",
        "health_pipeline/ health_pipeline/",
        "sample_data/ sample_data/",
    ]
    users = [rest for op, rest in steps if op == "USER"]
    assert users and users[-1] not in ("root", "0")
    entrypoint = next(rest for op, rest in steps if op == "ENTRYPOINT")
    assert entrypoint == '["python", "-m", "health_pipeline.run"]'


def test_dashboard_image_is_multi_stage_and_unprivileged() -> None:
    steps = _instructions(REPO_ROOT / "dashboard" / "Dockerfile")
    stages = [rest for op, rest in steps if op == "FROM"]
    assert len(stages) == 2
    assert stages[-1].startswith("nginxinc/nginx-unprivileged:")
    assert ("COPY", "--from=build /app/dist /usr/share/nginx/html") in steps
    assert any(op == "HEALTHCHECK" and "/healthz" in rest for op, rest in steps)


def test_nginx_never_serves_the_store() -> None:
    """Only the volume's public/ directory is a document root."""
    conf = (REPO_ROOT / "dashboard" / "nginx.conf").read_text(encoding="utf-8")
    roots = re.findall(r"^\s*(?:root|alias)\s+([^;]+);", conf, flags=re.MULTILINE)
    volume_roots = [r for r in roots if r.startswith("/srv/pipeline")]
    assert volume_roots and all(r == "/srv/pipeline/public" for r in volume_roots)


def _third_party_imports(package: Path) -> set[str]:
    found: set[str] = set()
    for path in package.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                found |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                found.add(node.module.split(".")[0])
    return found - set(sys.stdlib_module_names) - FIRST_PARTY - {"__future__"}


def test_pipeline_requirements_cover_every_import() -> None:
    """The image installs only requirements-pipeline.txt, so it must be complete."""
    requirements = {
        re.split(r"[<>=!~\[ ;]", line, maxsplit=1)[0].lower()
        for line in _lines(REPO_ROOT / "requirements-pipeline.txt")
    }
    assert _third_party_imports(REPO_ROOT / "health_pipeline") <= requirements
    # The image has no whoop_exporter, so health_pipeline must not need it.
    assert "whoop_exporter" not in {
        n.module.split(".")[0]
        for p in (REPO_ROOT / "health_pipeline").rglob("*.py")
        for n in ast.walk(ast.parse(p.read_text(encoding="utf-8")))
        if isinstance(n, ast.ImportFrom) and n.level == 0 and n.module
    }


def test_local_requirements_include_the_pipeline_set() -> None:
    assert "-r requirements-pipeline.txt" in _lines(REPO_ROOT / "requirements-local.txt")


# ------------------------------------------------------------------ Compose


def test_dashboard_waits_for_a_successful_pipeline_run() -> None:
    dashboard = _compose("compose.yaml")["services"]["dashboard"]
    assert dashboard["depends_on"] == {"pipeline": {"condition": "service_completed_successfully"}}


def test_dashboard_is_published_on_loopback_only() -> None:
    [port] = _compose("compose.yaml")["services"]["dashboard"]["ports"]
    assert port.startswith("127.0.0.1:")
    assert port.endswith(":8080")


def test_pipeline_is_offline_and_dashboard_reads_only() -> None:
    services = _compose("compose.yaml")["services"]
    assert services["pipeline"]["network_mode"] == "none"
    for svc in services.values():
        assert svc["read_only"] is True
        assert svc["cap_drop"] == ["ALL"]
    assert _volume_at(services["pipeline"], "/data") == ("pipeline-data", "rw")
    assert _volume_at(services["dashboard"], "/srv/pipeline") == ("pipeline-data", "ro")


def test_own_data_overlay_never_shares_the_sample_volume() -> None:
    base = _compose("compose.yaml")["services"]
    own = _compose("compose.yaml", "compose.own-data.yaml")["services"]

    assert _volume_at(own["pipeline"], "/data")[0] == "own-data"
    assert _volume_at(own["dashboard"], "/srv/pipeline") == ("own-data", "ro")
    assert _volume_at(own["pipeline"], "/input") == ("./exports", "ro")
    assert _volume_at(base["pipeline"], "/data")[0] != "own-data"
    # The export to load is required, not silently defaulted to something.
    assert any("${WHOOP_EXPORT:?" in arg for arg in own["pipeline"]["command"])
