"""Unit tests validating the Cloud Run Dockerfile, .dockerignore, and entrypoint script."""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def test_docker_files_exist_and_exclude_secrets():
    dockerfile = (PROJECT_ROOT / "Dockerfile").read_text()
    dockerignore = (PROJECT_ROOT / ".dockerignore").read_text()
    entrypoint = PROJECT_ROOT / "docker-entrypoint.sh"

    assert entrypoint.exists()
    assert "USER appuser" in dockerfile
    assert "EXPOSE 8080" in dockerfile
    assert 'ENTRYPOINT ["/app/docker-entrypoint.sh"]' in dockerfile

    for excluded in (".env", ".venv/", ".git/", "data/", "downloads/"):
        assert excluded in dockerignore, f"{excluded} must be listed in .dockerignore"


def test_entrypoint_shell_syntax_is_valid():
    result = subprocess.run(
        ["sh", "-n", str(PROJECT_ROOT / "docker-entrypoint.sh")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def _run_entrypoint_with_stub_adk(
    tmp_path: Path, extra_env: dict[str, str]
) -> list[str]:
    """Run docker-entrypoint.sh with a stub `adk` binary that prints its argv."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    stub_adk = bin_dir / "adk"
    stub_adk.write_text("#!/bin/sh\nfor arg in \"$@\"; do printf '%s\\n' \"$arg\"; done\n")
    stub_adk.chmod(stub_adk.stat().st_mode | stat.S_IXUSR)

    env = {
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "FLIGHT_HISTORY_DB": str(tmp_path / "db" / "history.db"),
        "DOWNLOADS_DIR": str(tmp_path / "downloads"),
        "ADK_AGENTS_DIR": str(PROJECT_ROOT),
        **extra_env,
    }
    proc = subprocess.run(
        ["sh", str(PROJECT_ROOT / "docker-entrypoint.sh")],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.splitlines()


def test_entrypoint_default_cloud_run_args(tmp_path: Path):
    argv = _run_entrypoint_with_stub_adk(tmp_path, {})
    assert argv[0] == "web"
    assert "--host=0.0.0.0" in argv
    assert "--port=8080" in argv
    assert "--no-reload" in argv
    assert "--no_use_local_storage" in argv
    assert not any(a.startswith("--logo-text=") for a in argv)
    assert argv[-1] == str(PROJECT_ROOT)


def test_entrypoint_logo_flags_only_passed_when_both_set(tmp_path: Path):
    only_text = _run_entrypoint_with_stub_adk(tmp_path, {"ADK_LOGO_TEXT": "Flight Planner"})
    assert not any(a.startswith("--logo-text=") for a in only_text)

    both = _run_entrypoint_with_stub_adk(
        tmp_path,
        {
            "ADK_LOGO_TEXT": "Flight Planner",
            "ADK_LOGO_IMAGE_URL": "https://example.com/logo.png",
        },
    )
    assert "--logo-text=Flight Planner" in both
    assert "--logo-image-url=https://example.com/logo.png" in both


def test_entrypoint_explicit_service_uri_omits_no_use_local_storage(tmp_path: Path):
    argv = _run_entrypoint_with_stub_adk(
        tmp_path,
        {
            "PORT": "9090",
            "SESSION_SERVICE_URI": "memory://",
            "ARTIFACT_SERVICE_URI": "gs://my-flight-artifacts",
            "ADK_TRACE_TO_CLOUD": "true",
        },
    )
    assert "--port=9090" in argv
    assert "--session_service_uri=memory://" in argv
    assert "--artifact_service_uri=gs://my-flight-artifacts" in argv
    assert "--trace_to_cloud" in argv
    # ADK forbids combining --no_use_local_storage with explicit service URIs
    assert "--no_use_local_storage" not in argv


def test_entrypoint_artifact_uri_only_sets_memory_session_service(tmp_path: Path):
    argv = _run_entrypoint_with_stub_adk(
        tmp_path,
        {"ARTIFACT_SERVICE_URI": "gs://my-flight-artifacts"},
    )
    assert "--artifact_service_uri=gs://my-flight-artifacts" in argv
    assert "--session_service_uri=memory://" in argv
    assert "--no_use_local_storage" not in argv
