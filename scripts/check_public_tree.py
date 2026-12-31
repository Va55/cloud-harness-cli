#!/usr/bin/env python3
"""Refuse-to-publish scanner for the PUBLIC tree.

Generic, allowlist-based check (no real values are stored in this file):
- AWS access key IDs / IAM IDs (AKIA/ASIA/AIDA)
- PEM private key blocks
- 12-digit values that are not known documentation/test placeholders
- email addresses outside example/noreply domains
- AWS Organization IDs outside the documented placeholder
- developer home paths (/home/<user>/)
Binaries are covered: PDFs via pdftotext (if installed), .xlsx via zip XML.

Usage:
    python3 scripts/check_public_tree.py [PATH]     # default: repo root
Exit code 0 = clean, 1 = findings.
"""

from __future__ import annotations

import pathlib
import re
import subprocess
import sys
import zipfile

SKIP_DIRS = {
    ".git", ".venv", "venv", "build", "dist", "__pycache__",
    ".pytest_cache", ".ruff_cache", ".mypy_cache", ".tox",
    "cloud_harness_cli.egg-info", "node_modules",
}
SKIP_SUFFIXES_FOR_TEXT = {
    ".png", ".jpg", ".jpeg", ".gif", ".ico", ".so", ".pyc",
    ".db", ".sqlite", ".coverage", ".whl", ".gz", ".zip",
}

# Documentation/test placeholders that legitimately appear in the tree.
ALLOWED_ACCOUNT_IDS = {
    "000000000000", "111111111111", "222222222222", "333333333333",
    "444444444444", "123456789012", "999999999999", "987654321098",
    "000000000982", "111111111112",
} | {f"1000000000{i:02d}" for i in range(1, 25)}

ALLOWED_EMAILS = {
    "user@example.com", "user+mgmt@example.com",
    "Va55@users.noreply.github.com", "noreply@anthropic.com",
    "git@github.com", "user@llm-host", "user@host",
}
ALLOWED_EMAIL_SUFFIXES = (
    "@example.com", "@example.org", "@example.net",
    "@users.noreply.github.com", "@anthropic.com",
)
ALLOWED_ORG_IDS = {"o-xxxxxxxxxxxx"}
ALLOWED_HOME_PLACEHOLDERS = {"/home/USER/", "/home/user/"}

TEXT_PATTERNS = {
    "AWS_KEY_ID": re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    "AIDA_ID": re.compile(r"\bAIDA[0-9A-Z]{17}\b"),
    "PRIVATE_KEY_BLOCK": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY"),
    "ACCOUNT_ID": re.compile(r"(?<![0-9])[0-9]{12}(?![0-9])"),
    "EMAIL": re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
    "ORG_ID": re.compile(r"\bo-[a-z0-9]{10}\b"),
    "HOME_PATH": re.compile(r"/home/[A-Za-z0-9._-]+/"),
}


def _text_of(path: pathlib.Path) -> str | None:
    """Text content for scanning, including PDF/XLSX extraction."""
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        try:
            out = subprocess.run(
                ["pdftotext", str(path), "-"],
                capture_output=True, text=True, timeout=30,
            )
            return out.stdout if out.returncode == 0 else None
        except (OSError, subprocess.SubprocessError):
            return None
    if suffix == ".xlsx":
        try:
            with zipfile.ZipFile(path) as z:
                return "\n".join(
                    z.read(n).decode("utf-8", "ignore") for n in z.namelist()
                )
        except (zipfile.BadZipFile, OSError):
            return None
    if suffix in SKIP_SUFFIXES_FOR_TEXT:
        return None
    try:
        return path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return None


def scan(root: pathlib.Path) -> list[str]:
    issues: list[str] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or (set(path.parts) & SKIP_DIRS):
            continue
        # raw-byte scan catches key material even inside binaries
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        raw_text = raw.decode("utf-8", "ignore")
        for name in ("AWS_KEY_ID", "AIDA_ID", "PRIVATE_KEY_BLOCK"):
            m = TEXT_PATTERNS[name].search(raw_text)
            if m:
                issues.append(f"{path}: {name} {m.group(0)[:40]!r}")
        text = _text_of(path)
        if text is None:
            continue
        for name, pat in TEXT_PATTERNS.items():
            for m in pat.finditer(text):
                v = m.group(0)
                if name == "ACCOUNT_ID" and v in ALLOWED_ACCOUNT_IDS:
                    continue
                if name == "EMAIL" and (
                    v in ALLOWED_EMAILS
                    or v.endswith(ALLOWED_EMAIL_SUFFIXES)
                ):
                    continue
                if name == "ORG_ID" and v in ALLOWED_ORG_IDS:
                    continue
                if name == "HOME_PATH" and v in ALLOWED_HOME_PLACEHOLDERS:
                    continue
                line = text.count("\n", 0, m.start()) + 1
                issues.append(f"{path}:{line}: {name} {v[:60]!r}")
    return issues


def main() -> int:
    root = pathlib.Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else \
        pathlib.Path(__file__).resolve().parent.parent
    issues = scan(root)
    if issues:
        for issue in issues:
            print(issue, file=sys.stderr)
        print(f"FAIL: {len(issues)} potential leak(s) in {root}", file=sys.stderr)
        return 1
    print(f"OK: public tree clean ({root})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
