#!/usr/bin/env python3
"""Cross-agent append-only session archiver, redacted synthesizer, and local search CLI.

Zero third-party dependencies (Python 3.10+ stdlib only). Portable across Linux,
macOS, and WSL. Never uses --delete so archived transcripts survive X-day pruning.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import fnmatch
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

HOME = Path.home()

REDACT_PATTERNS = [
    (
        re.compile(
            r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|secret|password|passwd|bearer)\s*[:=]\s*['\"]?[^\s'\",;]+"
        ),
        r"\1=[REDACTED]",
    ),
    (
        re.compile(
            r"\b(?:sk-[A-Za-z0-9\-_]{16,}|ghp_[A-Za-z0-9]{20,}|gho_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AIza[0-9A-Za-z\-_]{20,}|hf_[A-Za-z0-9]{20,}|xox[bp]-[A-Za-z0-9\-]{16,})\b"
        ),
        "[REDACTED_TOKEN]",
    ),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_AWS_KEY]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"), "[REDACTED_JWT]"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), "[REDACTED_PEM_KEY]"),
    (re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b"), "[REDACTED_BOT_TOKEN]"),
    (re.compile(r"://[^\s:@/]+:[^\s@/]+@"), "://[REDACTED_CREDS]@"),
    (re.compile(r"\b192\.168\.\d{1,3}\.\d{1,3}\b"), "[REDACTED_LAN_IP]"),
    (re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b"), "[REDACTED_TAILNET_IP]"),
    (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "[REDACTED_EMAIL]"),
    (re.compile(r"\b[A-Fa-f0-9]{40,}\b"), "[REDACTED_HEX]"),
]

SKIP_DIRS = {"node_modules", "cache", ".cache", "bin", "__pycache__", ".git", "venv", ".venv"}
SKIP_FILES = {"auth.json", "credentials.json", "cookies.json", "tokens.json"}
# Antigravity brain subdirs that contain tool outputs/artifacts/media, never transcript*.jsonl
_TRANSCRIPT_SKIP_DIRS = SKIP_DIRS | {"steps", "tasks", "scratch", "browser", "media", "blobs", "artifacts"}

_PAT_KV = REDACT_PATTERNS[0][0]
_PAT_TOK = REDACT_PATTERNS[1][0]
_PAT_AWS = REDACT_PATTERNS[2][0]
_PAT_JWT = REDACT_PATTERNS[3][0]
_PAT_PEM = REDACT_PATTERNS[4][0]
_PAT_BOT = REDACT_PATTERNS[5][0]
_PAT_URL_CREDS = REDACT_PATTERNS[6][0]
_PAT_LAN_IP = REDACT_PATTERNS[7][0]
_PAT_TAILNET_IP = REDACT_PATTERNS[8][0]
_PAT_HEX = REDACT_PATTERNS[10][0]
_WS_RE = re.compile(r"\s")
_LOCAL_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._%+-")
_ASCII_WORD_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_")
_UNICODE_WORD_RE = re.compile(r"\w")
_DOMAIN_RE = re.compile(r"[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")


def _find_first_non_ws(text: str) -> int:
    """Return index of first non-whitespace char, or -1 if text is all whitespace."""
    n = len(text)
    if n <= 65536:
        stripped = text.lstrip()
        return -1 if not stripped else n - len(stripped)
    head = text[:4096]
    if not head.isspace():
        return 4096 - len(head.lstrip())
    if text.isspace():
        return -1
    pos = 4096
    while pos < n:
        end = pos + 65536
        seg = text[pos:end]
        if not seg.isspace():
            return pos + len(seg) - len(seg.lstrip())
        pos = end
    return -1


def _sub_emails_linear(s: str) -> str:
    """Strictly O(N) email redaction matching REDACT_PATTERNS[2] semantics exactly."""
    find = s.find
    at = find("@")
    if at == -1:
        return s
    local_chars = _LOCAL_CHARS
    ascii_word = _ASCII_WORD_CHARS
    uword_match = _UNICODE_WORD_RE.match
    domain_match = _DOMAIN_RE.match
    out: list[str] = []
    pos = 0
    while at != -1:
        start = at
        while start > pos and s[start - 1] in local_chars:
            start -= 1
        while start < at:
            c = s[start]
            ch_cur = (c in ascii_word) if c < "\x80" else (uword_match(c) is not None)
            if start > 0:
                p = s[start - 1]
                ch_prev = (p in ascii_word) if p < "\x80" else (uword_match(p) is not None)
            else:
                ch_prev = False
            if ch_cur != ch_prev:
                break
            start += 1
        if start < at:
            m = domain_match(s, at + 1)
            if m is not None:
                out.append(s[pos:start])
                out.append("[REDACTED_EMAIL]")
                pos = m.end()
                at = find("@", pos)
                continue
        at = find("@", at + 1)
    if pos == 0:
        return s
    out.append(s[pos:])
    return "".join(out)


def _redact_chunk(s: str) -> str:
    if ":" in s or "=" in s:
        s = _PAT_KV.sub(r"\1=[REDACTED]", s)
    if (
        ("-" in s and ("sk-" in s or "xoxb-" in s or "xoxp-" in s))
        or ("_" in s and ("ghp_" in s or "gho_" in s or "github_pat_" in s or "hf_" in s))
        or "AIza" in s
    ):
        s = _PAT_TOK.sub("[REDACTED_TOKEN]", s)
    if "AKIA" in s:
        s = _PAT_AWS.sub("[REDACTED_AWS_KEY]", s)
    if "eyJ" in s and "." in s:
        s = _PAT_JWT.sub("[REDACTED_JWT]", s)
    if "-----BEGIN " in s:
        s = _PAT_PEM.sub("[REDACTED_PEM_KEY]", s)
    if ":" in s and len(s) >= 44:
        s = _PAT_BOT.sub("[REDACTED_BOT_TOKEN]", s)
    if "://" in s and "@" in s:
        s = _PAT_URL_CREDS.sub("://[REDACTED_CREDS]@", s)
    if "192.168." in s:
        s = _PAT_LAN_IP.sub("[REDACTED_LAN_IP]", s)
    if "100." in s:
        s = _PAT_TAILNET_IP.sub("[REDACTED_TAILNET_IP]", s)
    if "@" in s:
        s = _sub_emails_linear(s)
    if len(s) >= 40:
        s = _PAT_HEX.sub("[REDACTED_HEX]", s)
    return s


def redact(text: str, max_len: int = 280) -> str:
    if not text:
        return ""
    start = 0
    if text[0].isspace():
        start = _find_first_non_ws(text)
        if start == -1:
            return ""
    n = len(text)
    rem = n - start
    base_win = max(max_len * 8, 2048) if max_len > 0 else rem
    if max_len <= 0 or rem <= base_win:
        s = " ".join((text[start:] if start else text).split())
        s = _redact_chunk(s)
        return (s[: max_len - 1].rstrip() + "…") if len(s) > max_len else s

    # Safety margin (> max KV/PEM prefix spanning `cut`) guarantees any match
    # spanning `cut` cannot modify s[:max_len].
    safe_len = max_len + 64
    win = base_win
    step = base_win
    while start + win < n:
        pos = start + win
        cut = text.find(" ", pos, pos + 512)
        if cut == -1:
            c_sp = text.find(" ", pos)
            c_nl = text.find("\n", pos)
            if c_sp != -1 and c_nl != -1:
                cut = c_sp if c_sp < c_nl else c_nl
            elif c_sp != -1:
                cut = c_sp
            elif c_nl != -1:
                cut = c_nl
            else:
                m = _WS_RE.search(text, pos)
                if m is None:
                    break
                cut = m.start()
        if cut + base_win >= n:
            break
        s = " ".join(text[start:cut].split())
        s = _redact_chunk(s)
        if len(s) >= safe_len:
            return s[: max_len - 1].rstrip() + "…"
        step *= 2
        win = (cut - start) + step

    s = " ".join((text[start:] if start else text).split())
    s = _redact_chunk(s)
    return (s[: max_len - 1].rstrip() + "…") if len(s) > max_len else s


SCHEMA_VERSION = 1


class UnsafePathError(ValueError):
    """Raised when an output path would follow a symlink or escape the output dir."""

_PROJECT_KEYS = ("cwd", "working_directory", "project", "project_path", "repo_root", "workspace")
_MAX_PROJECT_DEPTH = 8


def safe_slug(text: object, fallback: str = "unknown") -> str:
    """Make a short, filesystem-safe, traversal-proof slug (never '', '.' or '..')."""
    if text is None:
        return fallback
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", str(text)).lower()[:64].strip(".-")
    if not slug or slug in (".", ".."):
        return fallback
    return slug


def _slug_map(keys: list[str]) -> dict[str, str]:
    """Map each key to a unique directory slug (disambiguate on collision)."""
    out: dict[str, str] = {}
    used: set[str] = set()
    for key in keys:
        base = safe_slug(key)
        slug = base
        n = 2
        while slug in used:
            slug = f"{base[:56]}-{n}"
            n += 1
        used.add(slug)
        out[key] = slug
    return out


def project_slug(project_path: str | None) -> str:
    """Derive a short, filesystem-safe project slug for derived indexes."""
    if not project_path:
        return "unknown"
    p = Path(project_path.rstrip("/"))
    parts = p.parts
    if len(parts) == 3 and parts[1].lower() in ("home", "users"):
        return "home"  # never put the OS username into a folder name
    if len(parts) == 5 and parts[1] == "mnt" and parts[3].lower() == "users":
        return "home"  # WSL /mnt/c/Users/<name>
    if not p.name:
        return "unknown"
    return safe_slug(p.name)


def project_from_obj(obj: object, depth: int = 0) -> str | None:
    """Find a workspace/repo path hint in one parsed session record."""
    if depth > _MAX_PROJECT_DEPTH:
        return None
    if isinstance(obj, dict):
        for key in _PROJECT_KEYS:
            val = obj.get(key)
            if isinstance(val, str) and val.strip().startswith("/"):
                return val.strip()
        for key in ("payload", "message", "data", "context"):
            if key in obj:
                found = project_from_obj(obj[key], depth + 1)
                if found:
                    return found
    elif isinstance(obj, list):
        for item in obj[:8]:
            found = project_from_obj(item, depth + 1)
            if found:
                return found
    return None


def project_from_prompts(prompts: list[str]) -> str | None:
    """Fallback: most agents print `Working repository: /path` in the first prompt."""
    for text in prompts[:3]:
        m = re.search(r"working repository:\s*`?(/[^\s`\"']+)", text, re.IGNORECASE)
        if m:
            return m.group(1).rstrip("/")
    return None


def _iter_matching_entries(
    base: Path, suffixes: tuple[str, ...], name_glob: str | None = None, *, with_stat: bool = False
) -> Iterator[tuple[Path, os.stat_result | None]]:
    """Fast os.scandir walker with suffix-first filtering and known-irrelevant subtree pruning."""
    if not base.exists():
        return
    if base.is_file():
        if base.is_symlink() or base.name.lower() in SKIP_FILES:
            return
        st: os.stat_result | None = None
        if with_stat:
            try:
                st = base.stat()
            except OSError:
                st = None
        yield base, st
        return
    skip = _TRANSCRIPT_SKIP_DIRS if name_glob == "transcript*.jsonl" else SKIP_DIRS
    simple_glob = bool(name_glob and "/" not in name_glob and os.sep not in name_glob)
    glob_match = fnmatch.fnmatchcase if os.name == "posix" else fnmatch.fnmatch
    parent_dir_req: str | None = None
    if name_glob and not simple_glob:
        parts = name_glob.split("/")
        if (
            len(parts) == 3
            and parts[0] == "*"
            and parts[2] == "*"
            and "*" not in parts[1]
            and "?" not in parts[1]
            and "[" not in parts[1]
        ):
            parent_dir_req = parts[1]

    stack = [str(base)]
    while stack:
        cur = stack.pop()
        try:
            it = os.scandir(cur)
        except OSError:
            continue
        match_parent = (parent_dir_req is None) or (os.path.basename(cur) == parent_dir_req)
        subdirs: list[str] = []
        with it:
            for entry in it:
                name = entry.name
                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                except OSError:
                    continue
                if is_dir:
                    if name not in skip:
                        subdirs.append(entry.path)
                    continue
                try:
                    if entry.is_symlink():
                        continue
                except OSError:
                    continue
                if name.lower() in SKIP_FILES:
                    continue
                if suffixes and not name.endswith(suffixes):
                    continue
                matched_path: Path | None = None
                if parent_dir_req is not None:
                    if not match_parent:
                        continue
                    p = Path(entry.path)
                    if p.match(name_glob):  # type: ignore[arg-type]
                        matched_path = p
                elif simple_glob:
                    if glob_match(name, name_glob):  # type: ignore[arg-type]
                        matched_path = Path(entry.path)
                elif name_glob:
                    p = Path(entry.path)
                    if p.match(name_glob):
                        matched_path = p
                else:
                    matched_path = Path(entry.path)
                if matched_path is not None:
                    entry_st: os.stat_result | None = None
                    if with_stat:
                        try:
                            entry_st = entry.stat(follow_symlinks=True)
                        except OSError:
                            entry_st = None
                    yield matched_path, entry_st
        if subdirs:
            stack.extend(reversed(subdirs))


def iter_matching_files(
    base: Path, suffixes: tuple[str, ...], name_glob: str | None = None
) -> Iterator[Path]:
    for fp, _st in _iter_matching_entries(base, suffixes, name_glob, with_stat=False):
        yield fp


def agent_registry(home: Path = HOME) -> dict[str, dict]:
    return {
        "antigravity-cli": {
            "sources": [(home / ".gemini/antigravity-cli/brain", (".jsonl",), "transcript*.jsonl")],
            "sqlite": [],
            "risk": "medium (brain cleanup / reinstall)",
        },
        "antigravity-desktop": {
            "sources": [(home / ".gemini/antigravity/brain", (".jsonl",), "transcript*.jsonl")],
            "sqlite": [],
            "risk": "medium (desktop cleanup)",
        },
        "claude": {
            "sources": [
                (home / ".claude/transcripts", (".jsonl",), None),
                (home / ".claude/projects", (".jsonl",), None),
                (home / ".claude/history.jsonl", (".jsonl",), None),
            ],
            "sqlite": [],
            "risk": "high (.last-cleanup auto-prune)",
        },
        "codex": {
            "sources": [
                (home / ".codex/sessions", (".jsonl", ".json"), None),
                (home / ".codex/archived_sessions", (".jsonl", ".json"), None),
                (home / ".codex/history.jsonl", (".jsonl",), None),
            ],
            "sqlite": [],
            "risk": "medium (session rotation)",
        },
        "gemini-cli": {
            "sources": [
                (home / ".gemini/history", (".jsonl", ".json", ".txt"), None),
                (home / ".gemini/tmp", (".jsonl", ".json"), "*/chats/*"),
            ],
            "sqlite": [],
            "risk": "high (stored under tmp/)",
        },
        "hermes": {
            "sources": [(home / ".hermes/sessions", (".jsonl", ".json"), None)],
            "sqlite": [home / ".hermes/state.db"],
            "risk": "low-medium (DB upgrades)",
        },
        "opencode": {
            "sources": [(home / ".local/share/opencode", (".jsonl", ".json"), None)],
            "sqlite": [home / ".local/share/opencode/opencode.db"],
            "risk": "medium (reinstall / migration)",
        },
        "pi": {
            "sources": [
                (home / ".pi/agent/sessions", (".jsonl", ".json"), None),
                (home / ".pi/sessions", (".jsonl", ".json"), None),
            ],
            "sqlite": [],
            "risk": "medium (manual cleanup)",
        },
        "cursor": {
            "sources": [(home / ".cursor/projects", (".jsonl", ".json"), None)],
            "sqlite": [],
            "risk": "medium (IDE cache reset)",
        },
        "kiro": {
            "sources": [(home / ".kiro/sessions", (".jsonl", ".json"), None)],
            "sqlite": [],
            "risk": "medium (IDE cache reset)",
        },
    }


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def cmd_discover(args: argparse.Namespace) -> int:
    reg = agent_registry(Path(args.home) if args.home else HOME)
    report = []
    for name, cfg in reg.items():
        count, total_bytes = 0, 0
        for src, suffixes, glob_pat in cfg["sources"]:
            for fp, st in _iter_matching_entries(src, suffixes, glob_pat, with_stat=True):
                try:
                    total_bytes += st.st_size if st is not None else fp.stat().st_size
                    count += 1
                except OSError:
                    pass
        for db in cfg["sqlite"]:
            if db.is_file():
                try:
                    total_bytes += db.stat().st_size
                    count += 1
                except OSError:
                    pass
        if count > 0 or args.all:
            report.append(
                {
                    "agent": name,
                    "files": count,
                    "size_mib": round(total_bytes / 1048576.0, 2),
                    "retention_risk": cfg["risk"],
                }
            )

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"{'Agent':<20} {'Files':>8} {'Size (MiB)':>12}  Retention Risk")
        print("-" * 74)
        for r in report:
            print(f"{r['agent']:<20} {r['files']:>8} {r['size_mib']:>12.2f}  {r['retention_risk']}")
        if not report:
            print("No local agent session stores found.")
    return 0


def copy_if_newer(src: Path, dst: Path) -> bool:
    try:
        d_st = dst.stat()
    except FileNotFoundError:
        dst.parent.mkdir(parents=True, exist_ok=True)
    else:
        s_st = src.stat()
        if s_st.st_size == d_st.st_size and int(s_st.st_mtime) <= int(d_st.st_mtime):
            return False
    shutil.copy2(src, dst)
    return True


def _sqlite_needs_backup(src: Path, dst: Path) -> bool:
    if not dst.exists():
        return True
    try:
        s_st = src.stat()
        d_st = dst.stat()
    except OSError:
        return True
    wal = Path(f"{src}-wal")
    try:
        if wal.exists() and wal.stat().st_size > 0:
            return True
    except OSError:
        return True
    return not (s_st.st_size == d_st.st_size and s_st.st_mtime_ns <= d_st.st_mtime_ns)


def backup_sqlite_safe(src: Path, dst: Path) -> bool:
    if not _sqlite_needs_backup(src, dst):
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(dst.suffix + ".tmp")
    if tmp.exists():
        tmp.unlink()
    with sqlite3.connect(f"file:{src}?mode=ro", uri=True) as s, sqlite3.connect(tmp) as d:
        s.backup(d)
    tmp.replace(dst)
    try:
        s_st = src.stat()
        os.utime(dst, ns=(s_st.st_atime_ns, s_st.st_mtime_ns))
    except OSError:
        pass
    return True


def cmd_archive(args: argparse.Namespace) -> int:
    home = Path(args.home) if args.home else HOME
    dest = Path(args.dest).expanduser().resolve()
    dest.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(dest, 0o700)
    except OSError:
        pass

    reg = agent_registry(home)
    selected = (
        [a.strip() for a in args.agents.split(",") if a.strip()]
        if args.agents
        else list(reg.keys())
    )

    copied_total = 0
    skipped_total = 0

    for name in selected:
        if name not in reg:
            print(f"WARN: unknown agent '{name}', skipping", file=sys.stderr)
            continue
        cfg = reg[name]
        agent_dir = dest / name
        agent_copied = 0
        for src, suffixes, glob_pat in cfg["sources"]:
            if not src.exists():
                continue
            src_is_file = src.is_file()
            for fp in iter_matching_files(src, suffixes, glob_pat):
                rel = fp.name if src_is_file else fp.relative_to(src)
                out_fp = agent_dir / src.name / rel if not src_is_file else agent_dir / rel
                try:
                    if copy_if_newer(fp, out_fp):
                        agent_copied += 1
                        copied_total += 1
                    else:
                        skipped_total += 1
                except OSError as exc:
                    print(f"WARN: could not archive {fp}: {exc}", file=sys.stderr)
        for db in cfg["sqlite"]:
            if db.is_file():
                out_db = agent_dir / db.name
                try:
                    if backup_sqlite_safe(db, out_db):
                        agent_copied += 1
                        copied_total += 1
                    else:
                        skipped_total += 1
                except Exception as exc:
                    print(f"WARN: sqlite backup failed for {db}: {exc}", file=sys.stderr)
        if agent_copied:
            print(f"  OK {name}: archived/updated {agent_copied} file(s)")

    manifest_entries: list[tuple[list[str], str]] = []
    dest_str = str(dest)
    manifest_suffixes = {".jsonl", ".json", ".txt", ".db"}
    stack = [dest_str]
    while stack:
        cur = stack.pop()
        try:
            it = os.scandir(cur)
        except OSError:
            continue
        with it:
            for entry in it:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
                        continue
                    name = entry.name
                    if (
                        name == "MANIFEST.sha256"
                        or name.lower() in SKIP_FILES
                        or os.path.splitext(name)[1] not in manifest_suffixes
                    ):
                        continue
                    if not entry.is_file(follow_symlinks=True):
                        continue
                    digest = sha256_file(Path(entry.path))
                except OSError:
                    continue
                rel = os.path.relpath(entry.path, dest_str).replace(os.sep, "/")
                manifest_entries.append((rel.split("/"), f"{digest}  {rel}"))
    manifest_entries.sort(key=lambda item: item[0])
    manifest_lines = [line for _, line in manifest_entries]
    (dest / "MANIFEST.sha256").write_text("\n".join(manifest_lines) + "\n", encoding="utf-8")

    if args.remote:
        rsync = shutil.which("rsync")
        if not rsync:
            print("ERROR: rsync not found for --remote mirror", file=sys.stderr)
            return 2
        cmd = [
            rsync,
            "-az",
            "-e",
            "ssh -o ConnectTimeout=8 -o BatchMode=yes",
            f"{dest}/",
            f"{args.remote.rstrip('/')}/",
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if res.returncode != 0:
            print(f"ERROR: remote mirror failed: {res.stderr.strip()}", file=sys.stderr)
            return res.returncode or 1
        print(f"  OK append-only remote mirror -> {args.remote}")

    print(f"Archive complete at {dest}: {copied_total} updated, {skipped_total} unchanged (append-only).")
    return 0


def extract_user_prompts_from_obj(obj: object) -> list[str]:
    prompts: list[str] = []
    if not isinstance(obj, dict):
        return prompts

    role = str(obj.get("role") or obj.get("type") or obj.get("sender") or obj.get("source") or "").lower()
    if role in ("user", "human", "user_message", "user_input"):
        for key in ("content", "text", "message", "prompt", "display"):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                prompts.append(val)
                break
            if isinstance(val, list):
                parts = [
                    str(x.get("text") or x.get("content") or "")
                    for x in val
                    if isinstance(x, dict) and (x.get("text") or x.get("content"))
                ]
                joined = " ".join(parts).strip()
                if joined:
                    prompts.append(joined)
                    break

    for nested_key in ("message", "payload", "$set"):
        nested = obj.get(nested_key)
        if isinstance(nested, dict):
            prompts.extend(extract_user_prompts_from_obj(nested))

    if not prompts and isinstance(obj.get("display"), str) and obj["display"].strip():
        prompts.append(obj["display"])

    msgs = obj.get("messages") or obj.get("history")
    if isinstance(msgs, list):
        for m in msgs[:40]:
            prompts.extend(extract_user_prompts_from_obj(m))

    return prompts


def parse_session_file(path: Path, agent: str, vault_root: Path) -> dict | None:
    if path.name == "sessions.json" or path.name.lower() in SKIP_FILES:
        return None
    if agent == "gemini-cli" and "-a2a-serv" in path.name:
        return None
    try:
        st = path.stat()
    except OSError:
        return None
    if st.st_size == 0 or st.st_size > 80 * 1024 * 1024:
        return None

    prompts: list[str] = []
    msg_count = 0
    project: str | None = None

    try:
        if path.suffix == ".jsonl":
            with path.open("r", encoding="utf-8", errors="ignore") as f:
                for idx, line in enumerate(f):
                    line = line.strip()
                    if not line:
                        continue
                    msg_count += 1
                    need_prompts = len(prompts) < 12
                    need_project = project is None and idx < 200
                    if not (need_prompts or need_project):
                        # Fast tail line count once prompts and project are extracted
                        msg_count += sum(1 for rest in f if rest.strip())
                        break
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if project is None:
                        project = project_from_obj(obj)
                    if need_prompts:
                        for pr in extract_user_prompts_from_obj(obj):
                            cleaned = redact(pr)
                            if cleaned and (not prompts or prompts[-1] != cleaned):
                                prompts.append(cleaned)
        elif path.suffix == ".json":
            raw = path.read_text(encoding="utf-8", errors="ignore")
            obj = json.loads(raw)
            project = project_from_obj(obj)
            extracted = extract_user_prompts_from_obj(obj)
            msg_count = (
                len(obj.get("messages", []))
                if isinstance(obj, dict) and isinstance(obj.get("messages"), list)
                else max(1, len(extracted))
            )
            for pr in extracted[:12]:
                cleaned = redact(pr)
                if cleaned:
                    prompts.append(cleaned)
    except Exception:
        return None

    if not project:
        project = project_from_prompts(prompts)

    dt = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
    rel = path.relative_to(vault_root).as_posix()
    if path.name.startswith("transcript") and path.parent.name == "logs" and len(path.parents) >= 3:
        sess_id = path.parents[2].name
    elif path.name.startswith("transcript"):
        sess_id = path.parent.name
    else:
        sess_id = path.stem
    return {
        "schema_version": SCHEMA_VERSION,
        "agent": agent,
        "session_id": sess_id[:48],
        "date": dt.strftime("%Y-%m-%d"),
        "mtime_iso": dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "project": project_slug(project),
        "size_kib": round(st.st_size / 1024.0, 1),
        "records": msg_count,
        "first_prompt": prompts[0] if prompts else "(no extractable user prompt text)",
        "recent_prompts": prompts[-3:] if len(prompts) > 1 else prompts,
        "source_relpath": rel,
    }


def _md_cell(text: object) -> str:
    """Escape a value for a Markdown table cell / backtick span."""
    s = str(text).replace("\\", "\\\\").replace("|", "\\|").replace("`", "'")
    return " ".join(s.splitlines())


def _reset_dir(path: Path) -> None:
    """Remove and recreate a derived-view directory (symlink-safe)."""
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)
    path.mkdir(parents=True, exist_ok=True)


def _safe_write(path: Path, root: Path, text: str, mode: str = "w") -> None:
    """Write text under root, refusing symlinks (file or parent) and paths escaping root."""
    root_res = root.resolve()
    try:
        rel = path.relative_to(root)
    except ValueError:
        raise UnsafePathError(f"path escapes output dir: {path}") from None
    if path.is_symlink():
        raise UnsafePathError(f"refusing to write through symlink: {path}")
    cur = root
    for part in rel.parts[:-1]:
        cur = cur / part
        if cur.is_symlink():
            raise UnsafePathError(f"refusing to write through symlink dir: {cur}")
    if not path.resolve().is_relative_to(root_res):
        raise UnsafePathError(f"path escapes output dir: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open(mode, encoding="utf-8") as fh:
        fh.write(text)


def _write_derived_index(dest: Path, root: Path, label: str, items: list[dict]) -> None:
    """Write a derived index page (links to by-day files only; never copies text)."""
    lines = [
        f"# {label} — derived index",
        "",
        f"Sessions: **{len(items)}**",
        "",
        "| Date | Agent | Session |",
        "|---|---|---|",
    ]
    for r in items:
        lines.append(
            f"| [{r['date']}](../../by-day/{r['date']}.md) | `{_md_cell(r['agent'])}` | `{_md_cell(r['session_id'])}` |"
        )
    _safe_write(dest / "index.md", root, "\n".join(lines) + "\n")


def _parse_session_worker(item: tuple[str, str, str, int, int]) -> tuple[str, int, int, dict | None]:
    fp_str, agent, vault_str, mtime_ns, size = item
    rec = parse_session_file(Path(fp_str), agent, Path(vault_str))
    return fp_str, mtime_ns, size, rec


def _walk_vault_sessions(agent_dir: Path, vault_res: Path) -> list[tuple[Path, os.stat_result]]:
    """Symlink-safe os.scandir walk under an agent archive directory."""
    found: list[tuple[Path, os.stat_result]] = []
    stack: list[str] = [str(agent_dir)]
    while stack:
        cur = stack.pop()
        try:
            it = os.scandir(cur)
        except OSError:
            continue
        with it:
            entries = list(it)
        names_in_dir = {e.name for e in entries}
        for entry in entries:
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    stack.append(entry.path)
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
            except OSError:
                continue
            name = entry.name
            if name.lower() in SKIP_FILES or not (name.endswith(".jsonl") or name.endswith(".json")):
                continue
            if name == "transcript_full.jsonl" and "transcript.jsonl" in names_in_dir:
                continue
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            found.append((Path(entry.path), st))
    found.sort(key=lambda pair: pair[0])
    return found


def cmd_synthesize(args: argparse.Namespace) -> int:
    demo = bool(getattr(args, "demo", False))
    if demo:
        here = Path(__file__).resolve()
        sample = None
        for parent in here.parents:
            cand = parent / "examples" / "sample-vault"
            if cand.is_dir():
                sample = cand
                break
        if sample is None:
            print("ERROR: bundled sample vault not found (examples/sample-vault).", file=sys.stderr)
            return 1
        vault = sample.resolve()
        out_dir = (
            Path(args.out).expanduser().resolve()
            if getattr(args, "out", None)
            else Path(tempfile.mkdtemp(prefix="asv-demo-")).resolve()
        )
    else:
        vault = Path(args.vault).expanduser().resolve()
        out_dir = Path(args.out or "~/backups/agent-sessions-synth").expanduser().resolve()

    if not vault.is_dir():
        label = "examples/sample-vault" if demo else str(args.vault)
        print(f"ERROR: vault directory does not exist: {label}", file=sys.stderr)
        return 1

    days = args.days
    if days is None:
        days = 0 if demo else 30

    out_dir.mkdir(parents=True, exist_ok=True)
    by_day_dir = out_dir / "by-day"
    by_day_dir.mkdir(parents=True, exist_ok=True)

    cutoff_ts = 0.0
    if days and days > 0:
        # snap to UTC midnight so a boundary day is always complete (no partial-day rewrite)
        boundary = (datetime.now(tz=timezone.utc) - timedelta(days=days)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        cutoff_ts = boundary.timestamp()

    # Load incremental parse cache keyed by source_relpath -> [mtime_ns, size, schema_version, rec]
    cache_path = out_dir / ".parse-cache.json"
    parse_cache: dict[str, list] = {}
    if cache_path.is_file() and not cache_path.is_symlink():
        try:
            loaded = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                parse_cache = loaded
        except Exception:
            parse_cache = {}

    records: list[dict] = []
    to_parse: list[tuple[str, str, str, int, int, str]] = []
    new_cache: dict[str, list] = {}
    vault_res = vault.resolve()
    vault_str = str(vault)
    for agent_dir in sorted(p for p in vault.iterdir() if p.is_dir() and not p.is_symlink()):
        if not agent_dir.resolve().is_relative_to(vault_res):
            continue
        agent = agent_dir.name
        for fp, st in _walk_vault_sessions(agent_dir, vault_res):
            if cutoff_ts and st.st_mtime < cutoff_ts:
                continue
            rel = fp.relative_to(vault).as_posix()
            cached = parse_cache.get(rel)
            if (
                isinstance(cached, list)
                and len(cached) == 4
                and cached[0] == st.st_mtime_ns
                and cached[1] == st.st_size
                and cached[2] == SCHEMA_VERSION
            ):
                new_cache[rel] = cached
                if isinstance(cached[3], dict):
                    records.append(cached[3])
                continue
            to_parse.append((str(fp), agent, vault_str, st.st_mtime_ns, st.st_size, rel))

    if len(to_parse) >= 64:
        workers = min(8, os.cpu_count() or 4)
        work_items = [(fp_s, ag, vs, mns, sz) for fp_s, ag, vs, mns, sz, _rel in to_parse]
        rel_by_fp = {fp_s: rel for fp_s, _ag, _vs, _mns, _sz, rel in to_parse}
        with concurrent.futures.ProcessPoolExecutor(max_workers=workers) as pool:
            for fp_s, mns, sz, rec in pool.map(_parse_session_worker, work_items, chunksize=32):
                rel = rel_by_fp[fp_s]
                new_cache[rel] = [mns, sz, SCHEMA_VERSION, rec]
                if rec:
                    records.append(rec)
    else:
        for fp_s, ag, vs, mns, sz, rel in to_parse:
            rec = parse_session_file(Path(fp_s), ag, Path(vs))
            new_cache[rel] = [mns, sz, SCHEMA_VERSION, rec]
            if rec:
                records.append(rec)

    records.sort(key=lambda r: r["mtime_iso"], reverse=True)

    digest_path = out_dir / "digest.jsonl"
    digest_text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)
    _safe_write(digest_path, out_dir, digest_text)
    if new_cache:
        _safe_write(cache_path, out_dir, json.dumps(new_cache, ensure_ascii=False, separators=(",", ":")))

    grouped: dict[str, list[dict]] = defaultdict(list)
    for r in records:
        grouped[r["date"]].append(r)

    now_rfc3339 = datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    today_str = datetime.now(tz=timezone.utc).strftime("%Y-%m-%d")

    for day, items in sorted(grouped.items(), reverse=True):
        day_agents = sorted({r["agent"] for r in items})
        tags_yaml = ", ".join(json.dumps(t) for t in ["agent-sessions", *day_agents])
        lines = [
            "---",
            "type: session-log",
            f'title: "Agent Sessions — {day}"',
            f'description: "Redacted cross-agent session digest for {day} ({len(items)} sessions)."',
            f"tags: [{tags_yaml}]",
            "status: stable",
            f"created: {day}",
            f"updated: {day}",
            f'generated: {{ by: "process:agent-session-vault", at: "{now_rfc3339}" }}',
            "---",
            "",
            f"# Agent Sessions — {day}",
            "",
            f"Total synthesized sessions: **{len(items)}**",
            "",
        ]
        for r in items:
            lines.append(
                f"## `{_md_cell(r['agent'])}` · `{_md_cell(r['session_id'])}` ({r['mtime_iso']}, {r['records']} records, {r['size_kib']} KiB)"
            )
            lines.append(f"- **First prompt:** {r['first_prompt']}")
            if len(r["recent_prompts"]) > 1:
                lines.append(f"- **Later prompt:** {r['recent_prompts'][-1]}")
            lines.append(f"- **Vault path:** `{_md_cell(r['source_relpath'])}`")
            lines.append("")
        _safe_write(by_day_dir / f"{day}.md", out_dir, "\n".join(lines))

    # OKF v0.3 subdirectory index.md (NO frontmatter per OKF §8)
    by_day_idx = ["# Daily Session Logs", ""]
    for day, items in sorted(grouped.items(), reverse=True):
        day_agents = ", ".join(sorted({_md_cell(r["agent"]) for r in items}))
        by_day_idx.append(
            f"* [Agent Sessions — {day}]({day}.md) - {len(items)} sessions across {day_agents}"
        )
    _safe_write(by_day_dir / "index.md", out_dir, "\n".join(by_day_idx) + "\n")

    # OKF v0.3 root index.md (WITH frontmatter per OKF §8.1)
    by_agent: Counter[str] = Counter(r["agent"] for r in records)
    now_iso = datetime.now(tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    window_label = f"last {days} days" if days and days > 0 else "all archived time"
    root_idx = [
        "---",
        'okf_version: "0.3"',
        'title: "Unified Agent Session Vault"',
        'description: "Redacted cross-agent AI coding session history in OKF v0.3 format."',
        "---",
        "",
        "# Unified Agent Session Vault",
        "",
        f"> Generated: **{now_iso}** · Scope: **{window_label}** · Total sessions: **{len(records)}** · Secrets & emails redacted.",
        "",
        "## Daily Session Logs",
        "",
    ]
    for day, items in sorted(grouped.items(), reverse=True):
        day_agents = ", ".join(sorted({_md_cell(r["agent"]) for r in items}))
        root_idx.append(
            f"* [Agent Sessions — {day}](by-day/{day}.md) - {len(items)} sessions across {day_agents}"
        )

    # OKF v0.3 root log.md (NO frontmatter per OKF §9) — append-only
    log_path = out_dir / "log.md"
    if not log_path.exists():
        _safe_write(log_path, out_dir, "# Vault Update Log\n")
    _safe_write(
        log_path,
        out_dir,
        f"\n## {today_str}\n* **Synthesis**: Synthesized {len(records)} sessions "
        f"across {len(grouped)} day(s).\n",
        "a",
    )

    # Derived indexes — links only (regenerated from digest.jsonl; never copies of text)
    by_agent_groups: dict[str, list[dict]] = defaultdict(list)
    by_project_groups: dict[str, list[dict]] = defaultdict(list)
    for r in records:
        by_agent_groups[r["agent"]].append(r)
        by_project_groups[r.get("project") or "unknown"].append(r)

    # rebuild the derived views from scratch so stale ghosts never survive a re-run
    for sub in ("by-agent", "by-project"):
        _reset_dir(out_dir / sub)

    agent_slugs = _slug_map(sorted(by_agent_groups))
    for ag, items in sorted(by_agent_groups.items()):
        _write_derived_index(out_dir / "by-agent" / agent_slugs[ag], out_dir, f"agent: {_md_cell(ag)}", items)
    proj_slugs = _slug_map(sorted(by_project_groups))
    for proj, items in sorted(by_project_groups.items()):
        _write_derived_index(out_dir / "by-project" / proj_slugs[proj], out_dir, f"project: {_md_cell(proj)}", items)

    root_idx += ["", "## Sessions by Agent", "", "| Agent | Sessions | Derived index |", "|---|---:|---|"]
    for ag, cnt in by_agent.most_common():
        s = agent_slugs[ag]
        root_idx.append(f"| `{_md_cell(ag)}` | {cnt} | [by-agent/{s}/index.md](by-agent/{s}/index.md) |")

    root_idx += ["", "## Sessions by Project", "", "| Project | Sessions | Derived index |", "|---|---:|---|"]
    for proj, items in sorted(by_project_groups.items()):
        s = proj_slugs[proj]
        root_idx.append(f"| `{_md_cell(proj)}` | {len(items)} | [by-project/{s}/index.md](by-project/{s}/index.md) |")

    root_idx += [
        "",
        "## Recent Cross-Agent Activity (Latest 30)",
        "",
        "| Date | Agent | Session | First Redacted Prompt |",
        "|---|---|---|---|",
    ]
    for r in records[:30]:
        root_idx.append(
            f"| [{r['date']}](by-day/{r['date']}.md) | `{_md_cell(r['agent'])}` | `{_md_cell(r['session_id'])}` | {_md_cell(r['first_prompt'])} |"
        )

    _safe_write(out_dir / "index.md", out_dir, "\n".join(root_idx) + "\n")

    print(f"Synthesized {len(records)} sessions across {len(by_agent)} agents into {out_dir}")
    print(f"  - {out_dir / 'index.md'}")
    print(f"  - {digest_path}")
    print(f"  - {len(grouped)} daily files in {by_day_dir}")
    print(f"  - {len(by_agent_groups)} agent indexes, {len(by_project_groups)} project index(es) (derived, links only)")
    return 0


_SEARCH_CHUNK_BYTES = 512 * 1024


def _record_matches(rec: dict, agent: str, terms: list[str]) -> bool:
    if agent and rec.get("agent") != agent:
        return False
    hay = " ".join(
        (
            str(rec.get("agent", "")),
            str(rec.get("session_id", "")),
            str(rec.get("project", "")),
            str(rec.get("first_prompt", "")),
            " ".join(rec.get("recent_prompts", ())),
            str(rec.get("source_relpath", "")),
        )
    ).lower()
    return all(t in hay for t in terms)


def _check_raw_search_line(
    raw: bytes, agent: str, terms: list[str], limit: int, shown: list[dict]
) -> int:
    raw = raw.strip()
    if not raw:
        return 0
    try:
        rec = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return 0
    if _record_matches(rec, agent, terms):
        if len(shown) < limit:
            shown.append(rec)
        return 1
    return 0


def _search_digest(
    digest: Path, query: str, agent: str, limit: int, chunk_bytes: int = _SEARCH_CHUNK_BYTES
) -> tuple[int, list[dict]]:
    terms = [t.lower() for t in query.split() if t.strip()]
    terms_check = sorted(terms, key=len, reverse=True)
    can_fast = (
        bool(terms_check)
        and limit >= 0
        and all(all(0x20 <= ord(c) < 0x80 and c not in '"\\' for c in t) for t in terms_check)
        and (not agent or all(0x20 <= ord(c) < 0x80 and c not in '"\\' for c in agent))
    )
    if not can_fast:
        hits: list[dict] = []
        with digest.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if _record_matches(rec, agent, terms_check):
                    hits.append(rec)
        return len(hits), hits[:limit]

    b_terms = [t.encode("ascii") for t in terms_check]
    anchor = b_terms[0]
    other_terms = b_terms[1:]
    need_i_guard = any(b"i" in bt for bt in b_terms)
    need_k_guard = any(b"k" in bt for bt in b_terms)
    need_slash_guard = any(b"/" in bt for bt in b_terms) or (bool(agent) and "/" in agent)
    need_null_guard = any(t in "none" for t in terms_check)
    b_agent = json.dumps(agent, ensure_ascii=False).encode("ascii") if agent else b""

    total_hits = 0
    shown: list[dict] = []
    carry = b""

    with digest.open("rb") as f:
        while True:
            buf = f.read(chunk_bytes)
            if not buf:
                if carry:
                    total_hits += _check_raw_search_line(carry, agent, terms_check, limit, shown)
                break

            start_off = 0
            if carry:
                nl = buf.find(b"\n")
                if nl == -1:
                    carry += buf
                    continue
                total_hits += _check_raw_search_line(carry + buf[:nl], agent, terms_check, limit, shown)
                carry = b""
                start_off = nl + 1

            last_nl = buf.rfind(b"\n", start_off)
            if last_nl == -1:
                carry = buf[start_off:]
                continue
            end_off = last_nl + 1
            carry = buf[end_off:]

            needs_fallback = False
            if b"\\" in buf:
                if b"\\u" in buf or (need_slash_guard and b"\\/" in buf):
                    needs_fallback = True
            if not needs_fallback and (need_i_guard or need_k_guard) and not buf.isascii():
                if (need_i_guard and b"\xc4\xb0" in buf) or (need_k_guard and b"\xe2\x84\xaa" in buf):
                    needs_fallback = True
            if not needs_fallback and need_null_guard and (b": null" in buf or b":null" in buf):
                needs_fallback = True

            if needs_fallback:
                for raw_line in buf[start_off:end_off].split(b"\n"):
                    total_hits += _check_raw_search_line(raw_line, agent, terms_check, limit, shown)
                continue

            buf_low = buf.lower()
            find = buf_low.find
            cursor = start_off
            while cursor < end_off:
                idx = find(anchor, cursor, end_off)
                if idx == -1:
                    break
                ls = buf.rfind(b"\n", start_off, idx)
                ls = start_off if ls == -1 else ls + 1
                le = buf.find(b"\n", idx, end_off)
                if le == -1:
                    le = end_off
                cursor = le + 1
                raw = buf[ls:le]
                if b_agent and b_agent not in raw:
                    continue
                if other_terms:
                    low_line = buf_low[ls:le]
                    matched = True
                    for bt in other_terms:
                        if bt not in low_line:
                            matched = False
                            break
                    if not matched:
                        continue
                try:
                    rec = json.loads(raw)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                if _record_matches(rec, agent, terms_check):
                    total_hits += 1
                    if len(shown) < limit:
                        shown.append(rec)

    return total_hits, shown


def cmd_search(args: argparse.Namespace) -> int:
    digest = Path(args.synth).expanduser().resolve() / "digest.jsonl"
    if not digest.exists():
        print(f"ERROR: digest not found at {digest}. Run `synthesize` first.", file=sys.stderr)
        return 1

    total_hits, shown = _search_digest(digest, args.query, args.agent, args.limit)
    if args.json:
        print(json.dumps(shown, indent=2, ensure_ascii=False))
        return 0

    print(f"Found {total_hits} matching session(s) for '{args.query}' (showing {len(shown)}):")
    for r in shown:
        print(f"- [{r['date']}] {r['agent']} | {r['session_id']} | {r['first_prompt']}")
        print(f"    path: {r['source_relpath']}")
    return 0


def cmd_install_cron(args: argparse.Namespace) -> int:
    script = Path(__file__).resolve()
    dest = Path(args.dest).expanduser().resolve()
    synth = Path(args.synth_out).expanduser().resolve()
    remote_arg = f" --remote {args.remote}" if args.remote else ""
    log_file = dest / "vault-cron.log"
    cron_cmd = (
        f"{args.schedule} /usr/bin/env python3 {script} archive --dest {dest}{remote_arg} "
        f"&& /usr/bin/env python3 {script} synthesize --vault {dest} --out {synth} --days {args.days} "
        f">> {log_file} 2>&1"
    )
    if not args.apply:
        print("# Dry-run (pass --apply to install in your user crontab):")
        print(cron_cmd)
        return 0
    existing = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=15).stdout
    filtered = [ln for ln in existing.splitlines() if "session_vault.py" not in ln]
    filtered.append(cron_cmd)
    proc = subprocess.run(
        ["crontab", "-"], input="\n".join(filtered) + "\n", text=True, capture_output=True, timeout=15
    )
    if proc.returncode != 0:
        print(f"ERROR installing crontab: {proc.stderr}", file=sys.stderr)
        return 1
    print("Installed nightly session_vault.py cron entry:")
    print(cron_cmd)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(
        prog="agent-session-vault",
        description="Append-only cross-agent session vault, redacted synthesizer, and local search CLI.",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_disc = sub.add_parser("discover", help="Scan home directory for installed AI agent session stores")
    p_disc.add_argument("--home", default=None, help="Override home directory (testing)")
    p_disc.add_argument("--all", action="store_true", help="Include agents with 0 files")
    p_disc.add_argument("--json", action="store_true", help="Emit JSON output")
    p_disc.set_defaults(func=cmd_discover)

    p_arch = sub.add_parser("archive", help="Append-only backup of agent transcripts and SQLite stores")
    p_arch.add_argument("--home", default=None, help="Override home directory (testing)")
    p_arch.add_argument("--dest", default="~/backups/agent-sessions", help="Vault directory")
    p_arch.add_argument("--agents", default="", help="Comma-separated agent subset (default: all)")
    p_arch.add_argument("--remote", default="", help="Optional append-only SSH rsync target user@host:/path")
    p_arch.set_defaults(func=cmd_archive)

    p_syn = sub.add_parser("synthesize", help="Redact and synthesize archived sessions into index.md + digest.jsonl")
    p_syn.add_argument("--vault", default="~/backups/agent-sessions", help="Archived vault directory")
    p_syn.add_argument("--out", default=None, help="Synthesized output directory (default: ~/backups/agent-sessions-synth)")
    p_syn.add_argument("--days", type=int, default=None, help="Lookback window in days (0 = all time; default 30, or 0 with --demo)")
    p_syn.add_argument("--demo", action="store_true", help="Synthesize the bundled examples/sample-vault (no personal data)")
    p_syn.set_defaults(func=cmd_synthesize)

    p_srch = sub.add_parser("search", help="Search synthesized cross-agent sessions instantly offline")
    p_srch.add_argument("query", help="Keywords to match across all archived agents")
    p_srch.add_argument("--synth", default="~/backups/agent-sessions-synth", help="Synthesized output directory")
    p_srch.add_argument("--agent", default="", help="Optional filter by agent key (e.g. codex, claude)")
    p_srch.add_argument("--limit", type=int, default=20, help="Max results to display")
    p_srch.add_argument("--json", action="store_true", help="Emit JSON output")
    p_srch.set_defaults(func=cmd_search)

    p_cron = sub.add_parser("install-cron", help="Print or install nightly append-only archive + synthesize cron")
    p_cron.add_argument("--schedule", default="40 4 * * *", help="5-field cron schedule")
    p_cron.add_argument("--dest", default="~/backups/agent-sessions", help="Vault directory")
    p_cron.add_argument("--synth-out", default="~/backups/agent-sessions-synth", help="Synthesized output directory")
    p_cron.add_argument("--days", type=int, default=30, help="Synthesis window in days")
    p_cron.add_argument("--remote", default="", help="Optional SSH rsync target user@host:/path")
    p_cron.add_argument("--apply", action="store_true", help="Write entry to user crontab")
    p_cron.set_defaults(func=cmd_install_cron)

    args = ap.parse_args()
    try:
        return args.func(args)
    except UnsafePathError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
