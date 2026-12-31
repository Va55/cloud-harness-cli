"""Guard: the public tree must never contain real identifiers/secrets.

Runs the generic allowlist scanner (scripts/check_public_tree.py) over the
repository; fails if any AWS key IDs, private keys, non-placeholder account
IDs, real emails/hosts or developer home paths appear (including PDF/XLSX).
"""

from pathlib import Path

from scripts.check_public_tree import scan

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_public_tree_is_clean():
    issues = scan(REPO_ROOT)
    assert issues == [], "potential leak(s):\n" + "\n".join(issues)
