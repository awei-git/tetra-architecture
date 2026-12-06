#!/usr/bin/env python3
"""Scan a tree for personal identifiers before it leaves the build machine.

    python deploy/privacy_scan.py [--root DIR] [--identifiers FILE] [--require-identifiers] [--show]

Two kinds of rules:
- built-in, category-only rules that name nobody (an absolute macOS/Linux home path, a
  consumer-mail address, an Apple Developer Team ID);
- the identifier list, which names the real values (workspace brand, asset codes, user
  alias, full name, ...). It is never committed: it lives outside the repository
  (default: .config/tetra/privacy_identifiers.txt under the home directory), or in the file
  named by --identifiers / $TETRA_PRIVACY_IDENTIFIERS_FILE. CI gets it from a repository secret.

Identifier file format, one rule per line, blank lines and # comments ignored:
    <category><TAB><pattern>
<pattern> is a case-insensitive literal; prefix it with "cs:" for a case-sensitive literal or
"re:" for a Python regular expression (case-sensitive; use (?i) to fold case).

Output is one line per hit, "path:line: category", without the matched text, so it can be
pasted into a ticket; --show adds the matched text for local use only. File names are
scanned too (line 0). Binary files (a NUL byte in the first 8 KiB) and files over 5 MB are
skipped and counted. Exit: 0 no hits; 1 hits; 2 usage or a required identifier file missing.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

DEFAULT_IDENTIFIERS = Path.home() / ".config" / "tetra" / "privacy_identifiers.txt"
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".pytest_cache", "dist", ".mypy_cache"}
MAX_BYTES = 5 * 1024 * 1024

# Placeholder home directories that name nobody.
_GENERIC_HOMES = r"(?:Shared|runner|you|user|username|me|example|ubuntu|ec2-user|airflow|tetra|root|<[^>/]+>|\$\{?[A-Z_]+\}?)"
BUILTIN_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("home_path", re.compile(r"/(?:Users|home)/(?!" + _GENERIC_HOMES + r"(?:/|\b))[A-Za-z0-9._-]+/")),
    ("consumer_email", re.compile(
        r"[A-Za-z0-9._%+-]+@(?:gmail|googlemail|yahoo|hotmail|outlook|live|icloud|me|mac|"
        r"proton|protonmail|qq|163|126|aol)\.(?:com|me|net|cn)\b", re.I)),
    ("apple_team_id", re.compile(r"DEVELOPMENT_TEAM\s*[:=]\s*\"?[A-Z0-9]{10}\b")),
]


@dataclass(frozen=True)
class Hit:
    path: str
    line: int
    category: str
    text: str


def load_identifiers(path: Path) -> list[tuple[str, re.Pattern[str]]]:
    rules: list[tuple[str, re.Pattern[str]]] = []
    for n, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip("\r\n")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if "\t" not in line:
            raise ValueError(f"{path}:{n}: expected <category><TAB><pattern>")
        category, pattern = (part.strip() for part in line.split("\t", 1))
        if not category or not pattern:
            raise ValueError(f"{path}:{n}: empty category or pattern")
        if pattern.startswith("re:"):
            rx = re.compile(pattern[3:])
        elif pattern.startswith("cs:"):
            rx = re.compile(re.escape(pattern[3:]))
        else:
            rx = re.compile(re.escape(pattern), re.I)
        rules.append((category, rx))
    return rules


def list_files(root: Path, use_git: bool) -> list[Path]:
    if use_git:
        out = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], check=True,
                             capture_output=True).stdout.decode("utf-8", "surrogateescape")
        return sorted(root / p for p in out.split("\0") if p)
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        files.extend(Path(dirpath) / f for f in sorted(filenames))
    return files


def scan(root: Path, rules: list[tuple[str, re.Pattern[str]]], use_git: bool = False) -> tuple[list[Hit], int]:
    hits: list[Hit] = []
    skipped = 0
    for path in list_files(root, use_git):
        rel = path.relative_to(root).as_posix()
        for category, rx in rules:
            m = rx.search(rel)
            if m:
                hits.append(Hit(rel, 0, category, m.group(0)))
        if not path.is_file() or path.is_symlink():
            continue
        if path.stat().st_size > MAX_BYTES:
            skipped += 1
            continue
        data = path.read_bytes()
        if b"\0" in data[:8192]:
            skipped += 1
            continue
        text = data.decode("utf-8", "replace")
        for n, line in enumerate(text.splitlines(), 1):
            for category, rx in rules:
                m = rx.search(line)
                if m:
                    hits.append(Hit(rel, n, category, m.group(0)))
    return hits, skipped


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    ap.add_argument("--identifiers", type=Path,
                    default=Path(os.environ.get("TETRA_PRIVACY_IDENTIFIERS_FILE") or DEFAULT_IDENTIFIERS))
    ap.add_argument("--require-identifiers", action="store_true",
                    help="fail (exit 2) when the identifier file is missing or empty")
    ap.add_argument("--git", action="store_true", help="scan only git-tracked files under --root")
    ap.add_argument("--show", action="store_true", help="print the matched text (local use only)")
    args = ap.parse_args(argv)

    rules = list(BUILTIN_RULES)
    if args.identifiers.is_file():
        try:
            own = load_identifiers(args.identifiers)
        except (ValueError, re.error) as exc:
            print(f"privacy_scan: bad identifier file: {exc}", file=sys.stderr)
            return 2
        rules += own
    else:
        own = []
    if not own:
        msg = "privacy_scan: no identifier rules loaded; only the built-in category rules ran"
        if args.require_identifiers:
            print(msg.replace("only the built-in", "refusing (--require-identifiers); the built-in"),
                  file=sys.stderr)
            return 2
        print(f"WARNING {msg}", file=sys.stderr)

    hits, skipped = scan(args.root.resolve(), rules, use_git=args.git)
    for h in hits:
        print(f"{h.path}:{h.line}: {h.category}" + (f"  [{h.text}]" if args.show else ""))
    cats: dict[str, int] = {}
    for h in hits:
        cats[h.category] = cats.get(h.category, 0) + 1
    files = len({h.path for h in hits})
    summary = ", ".join(f"{c} {n}" for c, n in sorted(cats.items())) or "none"
    print(f"== privacy_scan: {len(hits)} hits in {files} files ({summary}); "
          f"{len(rules)} rules ({len(own)} from the identifier file); {skipped} binary/large files skipped")
    return 1 if hits else 0


if __name__ == "__main__":
    sys.exit(main())
