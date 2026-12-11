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


# --- pipeline.sh: per-stage time limit -----------------------------------------------------

_TIMEOUT_STAND_IN = '''#!{python}
# Test stand-in for coreutils timeout on a machine without it (macOS):
# timeout --kill-after=N SECONDS COMMAND...; exit 124 after TERM, 137 after KILL.
import subprocess, sys
args, grace = sys.argv[1:], None
while args[0].startswith("--"):
    opt = args.pop(0)
    if opt.startswith("--kill-after="):
        grace = float(opt.split("=", 1)[1])
limit = float(args.pop(0))
proc = subprocess.Popen(args)
try:
    sys.exit(proc.wait(timeout=limit))
except subprocess.TimeoutExpired:
    proc.terminate()
    try:
        proc.wait(timeout=grace)
        sys.exit(124)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        sys.exit(137)
'''


def _fake_pipeline_tree(tmp_path, *, with_timeout: bool = True):
    """A tree pipeline.sh can run against: a stand-in python whose factors stage hangs and whose
    report stage exits 3, and a PATH holding only the tools the script needs."""
    import shutil

    src = tmp_path / "src"
    (src / "deploy").mkdir(parents=True)
    (src / "EXPORT_VERSION").write_text("commit\tabc123def4567890\n")
    state = tmp_path / "state"
    (state / "runs").mkdir(parents=True)
    calls = tmp_path / "calls.txt"
    py = tmp_path / "python"
    py.write_text(
        "#!/bin/bash\n"
        f'echo "$*" >> {calls}\n'
        'case "$1 $2" in\n'
        '    *" --help") exit 0 ;;\n'
        '    "scripts/run_daily_factors.py "*) exec sleep 30 ;;\n'
        '    "scripts/run_report.py "*) echo report broke; exit 3 ;;\n'
        'esac\n'
        'exit 0\n'
    )
    py.chmod(0o755)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("awk", "date", "mkdir", "cat", "ln", "tail", "sed", "sleep", "curl"):
        if shutil.which(tool):
            (bin_dir / tool).symlink_to(shutil.which(tool))
    if with_timeout:
        real = shutil.which("timeout")
        if real:
            (bin_dir / "timeout").symlink_to(real)
        else:
            (bin_dir / "timeout").write_text(_TIMEOUT_STAND_IN.format(python=sys.executable))
            (bin_dir / "timeout").chmod(0o755)
    env = {"PATH": str(bin_dir), "TETRA_SRC": str(src), "TETRA_PYTHON": str(py),
           "STATE_DIRECTORY": str(state), "TETRA_WB_NO_LLM": "1"}
    return env, state, calls


def _pipeline(env, *args):
    return subprocess.run([str(PKG / "pipeline.sh"), *args], env=env, capture_output=True, text=True)


def test_pipeline_stage_timeout_is_recorded_and_later_stages_still_run(tmp_path):
    import time

    env, state, calls = _fake_pipeline_tree(tmp_path)
    started = time.monotonic()
    out = _pipeline({**env, "TETRA_WB_STAGE_TIMEOUT": "1"}, "--mode", "weekday")
    assert time.monotonic() - started < 20      # the hanging stage did not run its 30 s
    assert out.returncode == 1, out.stdout + out.stderr

    rows = [line.split("\t") for line in (state / "runs" / "latest" / "receipt.tsv").read_text().splitlines()]
    assert rows[:3] == [["commit", "abc123def4567890"], ["mode", "weekday"], ["stage_timeout", "1"]]
    stages = {row[0]: row[1:] for row in rows[3:]}
    assert list(stages) == ["ingest", "factors", "analysis", "report"]      # every stage ran
    assert stages["ingest"][0] == "0" and len(stages["ingest"]) == 2
    assert stages["factors"][0] == "124" and stages["factors"][2] == "timeout"
    assert stages["analysis"][0] == "0" and len(stages["analysis"]) == 2
    assert stages["report"][0] == "3" and len(stages["report"]) == 2      # a plain failure is not a timeout
    assert "WARN stage factors timed out after 1s" in out.stdout
    assert "WARN stage report exit 3" in out.stdout
    ran = calls.read_text()
    assert "scripts/run_analysis.py --stage all --no-llm" in ran and "scripts/run_report.py" in ran
    assert "deploy/wb_check.py counts" in ran


def test_pipeline_default_stage_timeout_fits_inside_the_unit_limit(tmp_path):
    script = (PKG / "pipeline.sh").read_text()
    unit = (PKG / "systemd" / "tetra-workbench-pipeline.service").read_text()
    hours = int(re.search(r"^TimeoutStartSec=(\d+)h$", unit, flags=re.M).group(1))
    limit, budget, grace = (int(re.search(rf"\b{name}=(\d+)", script).group(1))
                            for name in ("UNIT_LIMIT", "RUN_BUDGET", "KILL_AFTER"))
    assert limit == hours * 3600 and budget < limit

    env, _, _ = _fake_pipeline_tree(tmp_path)
    for mode, stages in (("weekday", 4), ("weekend", 5)):
        out = _pipeline(env, "--dry-run", "--offline", "--mode", mode)
        assert out.returncode == 0, out.stdout + out.stderr
        per_stage = budget // stages
        assert f"stage timeout: {per_stage}s per stage" in out.stdout
        assert f"= {(per_stage + grace) * stages}s, inside the unit limit {limit}s" in out.stdout
        assert (per_stage + grace) * stages < limit


def test_pipeline_rejects_a_stage_timeout_that_is_not_a_number_or_breaks_the_unit_limit(tmp_path):
    env, state, calls = _fake_pipeline_tree(tmp_path)
    for bad in ("soon", "0", "-5", "1.5"):
        out = _pipeline({**env, "TETRA_WB_STAGE_TIMEOUT": bad}, "--mode", "weekday")
        assert out.returncode == 64 and "TETRA_WB_STAGE_TIMEOUT" in out.stderr, bad
    assert not calls.exists() and not list((state / "runs").iterdir())      # nothing ran

    out = _pipeline({**env, "TETRA_WB_STAGE_TIMEOUT": "5000"}, "--dry-run", "--offline", "--mode", "weekday")
    assert out.returncode == 1
    assert "FAIL worst case 4 stages x (5000s + 30s) = 20120s reaches the unit limit 10800s" in out.stdout


def test_pipeline_without_a_timeout_command_says_so(tmp_path):
    env, state, _ = _fake_pipeline_tree(tmp_path, with_timeout=False)
    dry = _pipeline(env, "--dry-run", "--offline", "--mode", "weekend")
    assert dry.returncode == 1 and "FAIL no timeout command" in dry.stdout

    # a real run still goes through its stages, unbounded, and the receipt says so
    env["TETRA_PYTHON"] = str(tmp_path / "quick-python")
    (tmp_path / "quick-python").write_text("#!/bin/bash\nexit 0\n")
    (tmp_path / "quick-python").chmod(0o755)
    out = _pipeline(env, "--mode", "weekend")
    assert out.returncode == 0, out.stdout + out.stderr
    receipt = (state / "runs" / "latest" / "receipt.tsv").read_text()
    assert "stage_timeout\tnone\n" in receipt and receipt.count("\t0\t") == 5
    assert "WARN no timeout command" in out.stdout
