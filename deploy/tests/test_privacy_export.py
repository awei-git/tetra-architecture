"""Privacy scan and the no-history server export."""

from __future__ import annotations

import gzip
import io
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from deploy import privacy_scan

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy"

# synthetic identifiers only; the real list never enters the tree
IDS = "brand\tzorblax\nalias\tcs:Qwyx\nname\tre:\\bFoo\\s+Barqux\\b\n"


def _ids(tmp_path: Path) -> Path:
    p = tmp_path / "ids.txt"
    p.write_text("# comment\n\n" + IDS)
    return p


def test_identifier_rules_literal_case_sensitive_and_regex(tmp_path):
    rules = privacy_scan.load_identifiers(_ids(tmp_path))
    by_cat = {c: rx for c, rx in rules}
    assert by_cat["brand"].search("the ZORBLAX book")
    assert by_cat["alias"].search("Qwyx") and not by_cat["alias"].search("qwyx")
    assert by_cat["name"].search("Foo  Barqux") and not by_cat["name"].search("FooBarquxx")


def test_bad_identifier_line_is_an_error(tmp_path):
    p = tmp_path / "ids.txt"
    p.write_text("no tab here\n")
    with pytest.raises(ValueError):
        privacy_scan.load_identifiers(p)


def test_builtin_rules_flag_people_not_placeholders(tmp_path):
    # assembled at run time so this file does not trip the full-tree scan itself
    home, mail, team = "/Users/" + "somebody/x", "someone@" + "gmail.com", "DEVELOPMENT_" + "TEAM = AB12CD34EF"
    (tmp_path / "a.txt").write_text(
        f"{home}\n/home/runner/work\n/Users/<user>/x\n/home/airflow/dags\n"
        f"mail {mail}\nbot@users.noreply.github.com\n{team}\n")
    hits, _ = privacy_scan.scan(tmp_path, privacy_scan.BUILTIN_RULES)
    assert [(h.line, h.category) for h in hits] == [(1, "home_path"), (5, "consumer_email"), (7, "apple_team_id")]


def test_main_prints_locations_not_text_and_exit_codes(tmp_path, capsys):
    tree = tmp_path / "tree"
    (tree / "sub").mkdir(parents=True)
    (tree / "sub" / "f.py").write_text("x = 1\nlabel = 'Zorblax Household'\n")
    (tree / "zorblax.md").write_text("clean\n")
    (tree / "blob.bin").write_bytes(b"\0zorblax")
    ids = _ids(tmp_path)
    assert privacy_scan.main(["--root", str(tree), "--identifiers", str(ids)]) == 1
    out = capsys.readouterr().out
    assert "sub/f.py:2: brand" in out and "zorblax.md:0: brand" in out
    assert "Zorblax" not in out.replace("zorblax.md", "")  # the matched text stays out of the report
    assert "1 binary/large files skipped" in out
    (tree / "sub" / "f.py").write_text("clean\n")
    (tree / "zorblax.md").unlink()
    assert privacy_scan.main(["--root", str(tree), "--identifiers", str(ids)]) == 0
    missing = tmp_path / "none.txt"
    assert privacy_scan.main(["--root", str(tree), "--identifiers", str(missing), "--require-identifiers"]) == 2
    assert privacy_scan.main(["--root", str(tree), "--identifiers", str(missing)]) == 0


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


def _export_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "deploy").mkdir(parents=True)
    for name in ("export_tree.py", "privacy_scan.py"):
        shutil.copy2(DEPLOY / name, repo / "deploy" / name)
    (repo / "deploy" / "export-exclude.txt").write_text("# test exclude list\ntests/\nmobile/\n")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("print('ok')\n")
    (repo / "run.sh").write_text("#!/bin/sh\n")
    (repo / "run.sh").chmod(0o755)
    (repo / "tests").mkdir()
    (repo / "tests" / "t.py").write_text("zorblax = 1\n")  # excluded, so it may hold anything
    (repo / "mobile").mkdir()
    (repo / "mobile" / "x").write_text("zorblax\n")
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    return repo


def _run_export(repo: Path, ids: Path, out: Path) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(repo / "deploy" / "export_tree.py"),
                           "--identifiers", str(ids), "--out", str(out)], capture_output=True, text=True)


def test_export_has_no_history_no_owner_and_a_version_file(tmp_path):
    repo = _export_repo(tmp_path)
    ids = _ids(tmp_path)
    proc = _run_export(repo, ids, tmp_path / "out")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    commit = _git(repo, "rev-parse", "HEAD")
    archive = tmp_path / "out" / f"tetra-export-{commit[:12]}.tar.gz"
    digest = (tmp_path / "out" / (archive.name + ".sha256")).read_text().split()[0]
    assert digest in proc.stdout
    ctime = int(_git(repo, "show", "-s", "--format=%ct", "HEAD"))
    raw = archive.read_bytes()
    assert raw[3] & 0x08 == 0  # gzip FNAME flag unset: no file name in the header
    with tarfile.open(fileobj=io.BytesIO(gzip.decompress(raw))) as tar:
        members = tar.getmembers()
        names = [m.name for m in members]
        version = tar.extractfile("EXPORT_VERSION").read().decode()
    assert not any(n == ".git" or n.startswith(".git/") for n in names)
    assert not any(n.startswith(("tests", "mobile")) for n in names)
    assert {"src/app.py", "run.sh", "deploy/export_tree.py", "deploy/privacy_scan.py"} <= set(names)
    assert names == sorted(names)
    assert all(m.uid == 0 and m.gid == 0 and m.uname == "" and m.gname == "" and m.mtime == ctime for m in members)
    assert next(m for m in members if m.name == "run.sh").mode == 0o755
    assert f"commit\t{commit}\n" in version and version.startswith("format\t1\n")


def test_export_refuses_on_a_hit_or_without_identifiers(tmp_path):
    repo = _export_repo(tmp_path)
    (repo / "src" / "app.py").write_text("NAME = 'Zorblax Asset Management'\n")
    _git(repo, "commit", "-q", "-am", "leak")
    out = tmp_path / "out"
    proc = _run_export(repo, _ids(tmp_path), out)
    assert proc.returncode == 1 and "src/app.py:1: brand" in proc.stdout and "Zorblax" not in proc.stdout
    assert not out.exists() or not list(out.iterdir())
    proc = _run_export(repo, tmp_path / "missing.txt", out)
    assert proc.returncode == 2


def test_wb_version_reads_export_version(tmp_path):
    (tmp_path / "EXPORT_VERSION").write_text("format\t1\ncommit\tabc123\n")
    run = lambda d: subprocess.run(["bash", "-c", f'. "{DEPLOY}/lib.sh"; wb_version "{d}"'],
                                   capture_output=True, text=True, check=True).stdout.strip()
    assert run(tmp_path) == "abc123"
    assert run(tmp_path / "nowhere") == "unknown"


def test_no_server_script_asks_git():
    for name in ("bootstrap.sh", "selfcheck.sh", "pipeline.sh", "lib.sh", "install_export.sh"):
        text = (DEPLOY / name).read_text()
        assert "rev-parse" not in text and "git -C" not in text, name


def test_example_exclude_list_parses_and_matches_directories_and_files():
    from deploy import export_tree

    rules = export_tree.load_excludes(DEPLOY / "export-exclude.example.txt")
    assert rules and all("#" not in r for r in rules)
    assert export_tree.is_excluded("tests/x.py", ["tests/"]) and export_tree.is_excluded("tests", ["tests/"])
    assert not export_tree.is_excluded("pit/tests/x.py", ["tests/"])
    assert export_tree.is_excluded("PLAN.md", ["PLAN.md"]) and not export_tree.is_excluded("docs/PLAN.md", ["PLAN.md"])
