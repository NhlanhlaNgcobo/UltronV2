"""Automated re-scan for the excluded compiler / wallet-funding workflow
(v1.3 "Excluded dependencies"; docs/AUDIT.md section 2; matrix R13-EX1).

The patterns are assembled from fragments so this file itself never contains
them. Inert, defanged mentions are allowed only in the audit/handover docs;
an undefanged URL is allowed only in the user's own governing prompt.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = {".venv", "node_modules", "__pycache__", ".pytest_cache", "data", ".git", "dist"}
TEXT_SUFFIXES = {".py", ".md", ".toml", ".json", ".ts", ".tsx", ".js", ".html", ".css", ".txt", ".yml", ".yaml",
                 ".cfg", ".ini", ".sql", ".sh", ".ps1", ".env", ""}

FRAGMENTS = ("ide" + "-compile", "paste" + ".debian", "33f5" + "a388", "PRECOMPILED" + "_CONTRACT")
LIVE_URLS = ("s3.amazonaws" + ".com/ide" + "-compile", "paste" + ".debian" + ".net/plainh")
GOVERNING_PROMPT = "UltronV2_Enhanced_Claude_Prompt.md"
ALLOWED_INERT = {GOVERNING_PROMPT, "docs/AUDIT.md", "docs/PROGRESS.md", "docs/REQUIREMENTS_MATRIX.md"}


def _files() -> list[Path]:
    out: list[Path] = []
    stack = [ROOT]
    while stack:
        d = stack.pop()
        for p in d.iterdir():
            if p.is_dir():
                if p.name not in SKIP_DIRS:
                    stack.append(p)
            elif p.suffix.lower() in TEXT_SUFFIXES and p.stat().st_size < 2_000_000:
                out.append(p)
    return out


def test_excluded_workflow_is_not_referenced() -> None:
    findings: list[str] = []
    for path in _files():
        rel = path.relative_to(ROOT).as_posix()
        text = path.read_text(encoding="utf-8", errors="replace")
        lower = text.lower()
        for url in LIVE_URLS:
            if url.lower() in lower and rel != GOVERNING_PROMPT:
                findings.append(f"{rel}: undefanged excluded URL")
        if rel not in ALLOWED_INERT and any(f.lower() in lower for f in FRAGMENTS):
            findings.append(f"{rel}: excluded-workflow reference")
    assert not findings, findings
