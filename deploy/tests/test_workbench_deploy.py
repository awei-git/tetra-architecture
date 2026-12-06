"""The workbench deploy package: units, scripts, env template and wb_check."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PKG = ROOT / "deploy"
sys.path.insert(0, str(PKG))
import wb_check  # noqa: E402

DB_SETTINGS = ("DATABASE_HOST", "DATABASE_PORT", "DATABASE_NAME", "DATABASE_USER", "TETRA_DATABASE_PASSWORD")
GENERATED = ("TETRA_DATABASE_PASSWORD", "TETRA_SECRET_KEY", "TETRA_API_KEY_SALT")   # bootstrap.sh fills these


def _env_example() -> dict[str, str]:
    lines = [l for l in (PKG / "env.example").read_text().splitlines() if l and not l.startswith("#")]
    return dict(l.split("=", 1) for l in lines)


def test_env_example_carries_every_key_the_scripts_read_and_no_values():
    env = _env_example()
    wanted = {name for names in wb_check.STAGE_KEYS.values() for name in names}
    wanted |= set(DB_SETTINGS) | set(GENERATED)
    for name in sorted(wanted):
        assert name in env, name
    for name, value in env.items():
        if re.search(r"KEY|PASSWORD|SALT|SECRET|USER_AGENT", name):
            assert value == "", f"{name} must stay empty in the template"
    bootstrap = (PKG / "bootstrap.sh").read_text()
    assert f"for name in {' '.join(GENERATED)}; do" in bootstrap


def test_units_point_at_files_in_this_package_and_keep_their_hardening():
    hardening = ("NoNewPrivileges=yes", "ProtectSystem=strict", "ProtectHome=yes", "PrivateTmp=yes",
                 "PrivateDevices=yes", "RestrictSUIDSGID=yes", "UMask=0027")
    services = list((PKG / "systemd").glob("*.service"))
    assert services
    for unit in services:
        text = unit.read_text()
        assert "User=tetra" in text, unit.name
        assert "EnvironmentFile=/etc/tetra-workbench/env" in text
        for option in hardening:
            assert option in text, f"{unit.name}: {option}"
        for path in re.findall(r"^ExecStart=/opt/tetra-workbench/src/(\S+)", text, re.M):
            assert (ROOT / path).exists(), f"{unit.name}: {path}"
    api = (PKG / "systemd" / "tetra-workbench-api.service").read_text()
    assert "--host 127.0.0.1" in api   # never listens beyond the box
    for timer in (PKG / "systemd").glob("*.timer"):
        assert (PKG / "systemd" / timer.name.replace(".timer", ".service")).exists()


def test_scripts_parse_and_are_executable():
    for script in PKG.glob("*.sh"):
        subprocess.run(["bash", "-n", str(script)], check=True)
        if script.name != "lib.sh":
            assert script.stat().st_mode & 0o111, f"{script.name} not executable"


def test_package_lists_are_non_empty():
    for name in ("packages-al2023.txt", "packages-debian.txt"):
        pkgs = [l for l in (PKG / name).read_text().splitlines() if l and not l.startswith("#")]
        assert "git" in pkgs and any(p.startswith("postgresql") for p in pkgs), name


def test_al2023_packages_avoid_curl_minimal_conflict():
    pkgs = [l for l in (PKG / "packages-al2023.txt").read_text().splitlines() if l and not l.startswith("#")]
    # AL2023 preinstalls curl-minimal, which conflicts with the full curl package.
    assert "curl" not in pkgs
    # google-noto-sans-cjk-fonts does not exist on AL2023; the per-language package does.
    assert "google-noto-sans-cjk-sc-fonts" in pkgs and "google-noto-sans-cjk-fonts" not in pkgs


def test_wb_check_keys_prints_names_never_values():
    env = {"FRED_API_KEY": "fred-secret-value", "PATH": "/usr/bin:/bin", "PYTHONPATH": str(ROOT)}
    out = subprocess.run(
        [sys.executable, str(PKG / "wb_check.py"), "keys", "ingest", "deepseek"],
        env=env, capture_output=True, text=True, check=True,
    ).stdout
    assert "fred-secret-value" not in out
    assert "set=FRED_API_KEY" in out
    assert "unset=DEEPSEEK_API_KEY" in out


def test_wb_check_database_url_comes_from_the_env_file_and_errors_are_redacted():
    pytest.importorskip("sqlalchemy")
    env = {"DATABASE_HOST": "127.0.0.1", "DATABASE_PORT": "5433", "DATABASE_NAME": "tetra",
           "DATABASE_USER": "tetra_user", "TETRA_DATABASE_PASSWORD": "s3cret-pw"}
    url = wb_check.database_url(env)
    assert (url.host, url.port, url.database, url.username) == ("127.0.0.1", 5433, "tetra", "tetra_user")
    assert "s3cret-pw" not in str(url)   # SQLAlchemy masks the password when printed
    message = 'connection failed: password authentication failed (password "s3cret-pw")\nDETAIL: more'
    assert wb_check._redact(message, env) == 'connection failed: password authentication failed (password "***")'


def test_wb_check_usage_exit_code():
    assert wb_check.main([]) == 64
