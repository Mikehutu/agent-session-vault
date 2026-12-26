#!/usr/bin/env python3
"""Cross-agent append-only session archiver, redacted synthesizer, and local search CLI.

Zero third-party dependencies (Python 3.10+ stdlib only). Portable across Linux,
macOS, and WSL. Never uses --delete so archived transcripts survive X-day pruning.
"""
from __future__ import annotations

import argparse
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
    (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "[REDACTED_EMAIL]"),
    (re.compile(r"\b[A-Fa-f0-9]{40,}\b"), "[REDACTED_HEX]"),
]

SKIP_DIRS = {"node_modules", "cache", ".cache", "bin", "__pycache__", ".git", "venv", ".venv"}


def redact(text: str, max_len: int = 280) -> str:
    s = " ".join(text.split())
    for pat, repl in REDACT_PATTERNS:
        s = pat.sub(repl, s)
    if len(s) > max_len:
        s = s[: max_len - 1].rstrip() + "…"
    return s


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


def iter_matching_files(
    base: Path, suffixes: tuple[str, ...], name_glob: str | None = None
) -> Iterator[Path]:
    if not base.exists():
        return
    if base.is_file():
        yield base
        return
    for root, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for fn in files:
            p = Path(root) / fn
            if name_glob and not p.match(name_glob):
                continue
            if suffixes and not fn.endswith(suffixes):
                continue
            yield p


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
            for fp in iter_matching_files(src, suffixes, glob_pat):
                try:
                    total_bytes += fp.stat().st_size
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
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        s_st, d_st = src.stat(), dst.stat()
        if s_st.st_size == d_st.st_size and int(s_st.st_mtime) <= int(d_st.st_mtime):
            return False
    shutil.copy2(src, dst)
    return True


def backup_sqlite_safe(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(dst.suffix + ".tmp")
    if tmp.exists():
        tmp.unlink()
    with sqlite3.connect(f"file:{src}?mode=ro", uri=True) as s, sqlite3.connect(tmp) as d:
        s.backup(d)
    tmp.replace(dst)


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
    manifest_lines = []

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
            for fp in iter_matching_files(src, suffixes, glob_pat):
                rel = fp.name if src.is_file() else fp.relative_to(src)
                out_fp = agent_dir / src.name / rel if not src.is_file() else agent_dir / rel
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
                    backup_sqlite_safe(db, out_db)
                    agent_copied += 1
                    copied_total += 1
                except Exception as exc:
                    print(f"WARN: sqlite backup failed for {db}: {exc}", file=sys.stderr)
        if agent_copied:
            print(f"  OK {name}: archived/updated {agent_copied} file(s)")

    for p in sorted(dest.rglob("*")):
        if p.is_file() and p.name != "MANIFEST.sha256" and p.suffix in (".jsonl", ".json", ".txt", ".db"):
            rel = p.relative_to(dest).as_posix()
            st = p.stat()
            manifest_lines.append(f"{st.st_size}\t{int(st.st_mtime)}\t{rel}")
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
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            print(f"WARN: remote mirror failed: {res.stderr.strip()}", file=sys.stderr)
        else:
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

    for nested_key in ("message", "payload"):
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
    if path.name == "sessions.json":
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
                        continue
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

    records: list[dict] = []
    vault_res = vault.resolve()
    for agent_dir in sorted(p for p in vault.iterdir() if p.is_dir() and not p.is_symlink()):
        if not agent_dir.resolve().is_relative_to(vault_res):
            continue
        agent = agent_dir.name
        for fp in sorted(agent_dir.rglob("*")):
            if fp.is_symlink() or not fp.is_file() or fp.suffix not in (".jsonl", ".json"):
                continue
            if not fp.resolve().is_relative_to(vault_res):
                continue
            if fp.name == "transcript_full.jsonl" and (fp.parent / "transcript.jsonl").exists():
                continue
            try:
                if cutoff_ts and fp.stat().st_mtime < cutoff_ts:
                    continue
            except OSError:
                continue
            rec = parse_session_file(fp, agent, vault)
            if rec:
                records.append(rec)

    records.sort(key=lambda r: r["mtime_iso"], reverse=True)

    digest_path = out_dir / "digest.jsonl"
    digest_text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)
    _safe_write(digest_path, out_dir, digest_text)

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


def cmd_search(args: argparse.Namespace) -> int:
    digest = Path(args.synth).expanduser().resolve() / "digest.jsonl"
    if not digest.exists():
        print(f"ERROR: digest not found at {digest}. Run `synthesize` first.", file=sys.stderr)
        return 1

    terms = [t.lower() for t in args.query.split() if t.strip()]
    hits = []
    with digest.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if args.agent and rec.get("agent") != args.agent:
                continue
            hay = " ".join(
                [
                    str(rec.get("agent", "")),
                    str(rec.get("session_id", "")),
                    str(rec.get("project", "")),
                    str(rec.get("first_prompt", "")),
                    " ".join(rec.get("recent_prompts", [])),
                    str(rec.get("source_relpath", "")),
                ]
            ).lower()
            if all(t in hay for t in terms):
                hits.append(rec)

    shown = hits[: args.limit]
    if args.json:
        print(json.dumps(shown, indent=2, ensure_ascii=False))
        return 0

    print(f"Found {len(hits)} matching session(s) for '{args.query}' (showing {len(shown)}):")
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
    existing = subprocess.run(["crontab", "-l"], capture_output=True, text=True).stdout
    filtered = [ln for ln in existing.splitlines() if "session_vault.py" not in ln]
    filtered.append(cron_cmd)
    proc = subprocess.run(["crontab", "-"], input="\n".join(filtered) + "\n", text=True, capture_output=True)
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
