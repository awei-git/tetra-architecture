#!/usr/bin/env python3
"""Build the server export: the repository tree at one commit, with no git history.

    python3 deploy/export_tree.py [--ref HEAD] [--out DIR] [--identifiers FILE]
                                  [--exclude-file FILE] [--scan-only] [--allow-no-identifiers]

1. Takes the committed tree at --ref (uncommitted changes are not exported) through
   `git archive`, minus the paths in the exclude list (export-exclude.txt next to this file,
   else export-exclude.example.txt, or --exclude-file).
2. Writes EXPORT_VERSION at the top: format, commit, export time, sha256 of the exclude list.
   bootstrap.sh / selfcheck.sh / pipeline.sh read the commit from it instead of git.
3. Runs deploy/privacy_scan.py over the staged tree with --require-identifiers. Any hit, or
   no identifier file, stops here: no archive is written.
4. Packs tetra-export-<commit12>.tar.gz plus a .sha256 next to it: entries sorted, owner
   root:root with empty user/group names, one fixed mtime (the commit time), no .git, no
   extended attributes, so nothing in the archive names the person or the machine it came from.

--scan-only stops after step 3 (CI); --allow-no-identifiers lets step 3 run with the built-in
rules alone when no identifier file exists (CI without the secret; never for a real export).
Install on the server with install_export.sh.
Exit: 0 archive written; 1 the scan found hits; 2 usage or setup error.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import importlib.util
import io
import os
import subprocess
import sys
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
EXCLUDE_FILE = HERE / "export-exclude.txt"
EXAMPLE_EXCLUDE_FILE = HERE / "export-exclude.example.txt"
VERSION_FILE = "EXPORT_VERSION"
FORMAT = "1"


def default_exclude_file() -> Path:
    return EXCLUDE_FILE if EXCLUDE_FILE.is_file() else EXAMPLE_EXCLUDE_FILE


def load_excludes(path: Path | None = None) -> list[str]:
    path = path or default_exclude_file()
    out = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            out.append(line)
    return out


def is_excluded(rel: str, excludes: list[str]) -> bool:
    for pattern in excludes:
        if pattern.endswith("/"):
            if rel == pattern[:-1] or rel.startswith(pattern):
                return True
        elif rel == pattern:
            return True
    return False


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def stage_tree(repo: Path, commit: str, dest: Path, excludes: list[str]) -> int:
    """Extract the committed tree minus excludes into dest; returns the file count."""
    proc = subprocess.Popen(["git", "-C", str(repo), "archive", "--format=tar", commit],
                            stdout=subprocess.PIPE)
    assert proc.stdout is not None
    count = 0
    with tarfile.open(fileobj=proc.stdout, mode="r|") as tar:
        for member in tar:
            rel = member.name.rstrip("/")
            if not rel or is_excluded(rel, excludes) or rel.split("/")[0] == ".git":
                continue
            target = dest / rel
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isreg():
                target.parent.mkdir(parents=True, exist_ok=True)
                data = tar.extractfile(member)
                assert data is not None
                target.write_bytes(data.read())
                target.chmod(0o755 if member.mode & 0o111 else 0o644)
                count += 1
            elif member.issym():
                link = Path(os.path.normpath(Path(rel).parent / member.linkname))
                if link.is_absolute() or link.parts[:1] == ("..",):
                    raise SystemExit(f"export: symlink {rel} points outside the tree")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.symlink_to(member.linkname)
                count += 1
    if proc.wait() != 0:
        raise SystemExit("export: git archive failed")
    return count


def write_version(dest: Path, commit: str, excludes_sha: str, now: datetime) -> None:
    (dest / VERSION_FILE).write_text(
        f"format\t{FORMAT}\ncommit\t{commit}\nexported_at\t{now.strftime('%Y-%m-%dT%H:%M:%SZ')}\n"
        f"exclude_sha256\t{excludes_sha}\n", encoding="utf-8")


def run_scan(tree: Path, identifiers: Path | None, require: bool = True) -> int:
    spec = importlib.util.spec_from_file_location("privacy_scan", HERE / "privacy_scan.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # dataclasses look the module up while it loads
    spec.loader.exec_module(mod)
    argv = ["--root", str(tree)] + (["--require-identifiers"] if require else [])
    if identifiers is not None:
        argv += ["--identifiers", str(identifiers)]
    return mod.main(argv)


def pack(tree: Path, out: Path, mtime: int) -> None:
    """Deterministic tar.gz of tree: sorted, root-owned, no names, fixed mtime."""
    paths = sorted(p for p in tree.rglob("*"))
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for path in paths:
            rel = path.relative_to(tree).as_posix()
            info = tarfile.TarInfo(rel)
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            info.mtime = mtime
            if path.is_symlink():
                info.type = tarfile.SYMTYPE
                info.linkname = os.readlink(path)
                info.mode = 0o777
                tar.addfile(info)
            elif path.is_dir():
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                tar.addfile(info)
            else:
                data = path.read_bytes()
                info.size = len(data)
                info.mode = 0o755 if path.stat().st_mode & 0o111 else 0o644
                tar.addfile(info, io.BytesIO(data))
    # gzip header: no file name, fixed mtime
    with open(out, "wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=mtime) as gz:
        gz.write(buf.getvalue())


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--ref", default="HEAD")
    ap.add_argument("--out", type=Path, default=Path.cwd())
    ap.add_argument("--identifiers", type=Path, default=None)
    ap.add_argument("--exclude-file", type=Path, default=None)
    ap.add_argument("--scan-only", action="store_true", help="stage and scan, write no archive")
    ap.add_argument("--allow-no-identifiers", action="store_true",
                    help="scan with the built-in rules alone if no identifier file exists")
    args = ap.parse_args(argv)

    repo = Path(git(HERE, "rev-parse", "--show-toplevel"))
    try:
        commit = git(repo, "rev-parse", "--verify", f"{args.ref}^{{commit}}")
    except subprocess.CalledProcessError:
        print(f"export: cannot resolve {args.ref}", file=sys.stderr)
        return 2
    if git(repo, "status", "--porcelain", "--untracked-files=no"):
        print("export: note: uncommitted changes in the checkout are not exported", file=sys.stderr)
    if args.allow_no_identifiers and not args.scan_only:
        print("export: --allow-no-identifiers needs --scan-only (a real export always scans the identifiers)",
              file=sys.stderr)
        return 2
    exclude_file = args.exclude_file or default_exclude_file()
    excludes = load_excludes(exclude_file)
    excludes_sha = hashlib.sha256(exclude_file.read_bytes()).hexdigest()
    mtime = int(git(repo, "show", "-s", "--format=%ct", commit))

    with tempfile.TemporaryDirectory(prefix="tetra-export-") as tmp:
        tree = Path(tmp) / "tree"
        tree.mkdir()
        count = stage_tree(repo, commit, tree, excludes)
        write_version(tree, commit, excludes_sha, datetime.now(timezone.utc))
        print(f"export: staged {count} files from {commit[:12]} ({len(excludes)} exclude rules)")
        rc = run_scan(tree, args.identifiers, require=not args.allow_no_identifiers)
        if rc != 0:
            print("export: FAIL privacy scan did not pass; no archive written", file=sys.stderr)
            return rc
        if args.scan_only:
            print("export: scan passed (--scan-only: no archive written)")
            return 0
        args.out.mkdir(parents=True, exist_ok=True)
        out = args.out / f"tetra-export-{commit[:12]}.tar.gz"
        pack(tree, out, mtime)
    digest = hashlib.sha256(out.read_bytes()).hexdigest()
    out.with_name(out.name + ".sha256").write_text(f"{digest}  {out.name}\n", encoding="utf-8")
    print(f"export: wrote {out} ({out.stat().st_size} bytes)\nsha256 {digest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
