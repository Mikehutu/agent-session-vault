"""Automated tests for agent-session-vault (zero-dependency CLI + distributable skill)."""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "skills" / "agent-session-vault" / "scripts" / "session_vault.py"

FAKE_GH_TOKEN = "ghp_" + "1234567890abcdef123456"


def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        check=True,
    )


def test_discover_and_append_only_prune_survival(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    vault = tmp_path / "vault"

    # Populate synthetic sessions across 5 distinct agent schemas
    # 1. Codex rollout payload schema
    codex_dir = fake_home / ".codex" / "sessions" / "2026" / "12" / "15"
    codex_dir.mkdir(parents=True)
    codex_file = codex_dir / "rollout-001.jsonl"
    codex_file.write_text(
        json.dumps(
            {
                "type": "response_item",
                "payload": {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_text",
                            "text": "Fix docker sandbox with api_key=SUPERSECRET999 and contact dev@example.com",
                        }
                    ],
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    # 2. Antigravity CLI UUID/.system_generated/logs/transcript.jsonl schema
    agy_dir = fake_home / ".gemini" / "antigravity-cli" / "brain" / "11111111-2222-3333-4444-555555555555" / ".system_generated" / "logs"
    agy_dir.mkdir(parents=True)
    (agy_dir / "transcript.jsonl").write_text(
        json.dumps({"type": "USER_INPUT", "content": "Build a deterministic CAD evaluator using sk-1234567890abcdefghijklmnop"}) + "\n",
        encoding="utf-8",
    )

    # 3. Pi agent nested message schema
    pi_dir = fake_home / ".pi" / "agent" / "sessions" / "proj"
    pi_dir.mkdir(parents=True)
    (pi_dir / "pi-001.jsonl").write_text(
        json.dumps({"type": "message", "message": {"role": "user", "content": "Benchmark local Vulkan inference"}}) + "\n",
        encoding="utf-8",
    )

    # 4. Hermes sessions + live SQLite state.db
    hermes_dir = fake_home / ".hermes"
    (hermes_dir / "sessions").mkdir(parents=True)
    (hermes_dir / "sessions" / "sess-01.json").write_text(
        json.dumps({"messages": [{"role": "user", "content": "Audit backup cron job"}]}),
        encoding="utf-8",
    )
    (hermes_dir / "sessions" / "sessions.json").write_text(json.dumps({"_README": "index"}), encoding="utf-8")
    with sqlite3.connect(hermes_dir / "state.db") as conn:
        conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")
        conn.execute("INSERT INTO notes (body) VALUES ('preserved')")

    # 5. Claude Code history
    claude_dir = fake_home / ".claude"
    claude_dir.mkdir(parents=True)
    (claude_dir / "history.jsonl").write_text(
        json.dumps({"display": "Refactor SQLite backup helper"}) + "\n",
        encoding="utf-8",
    )

    # Discover JSON report
    disc = run_cli("discover", "--home", str(fake_home), "--json")
    discovered = {row["agent"]: row for row in json.loads(disc.stdout)}
    assert {"codex", "antigravity-cli", "pi", "hermes", "claude"} <= set(discovered.keys())

    # First archive
    run_cli("archive", "--home", str(fake_home), "--dest", str(vault))
    archived_codex = vault / "codex" / "sessions" / "2026" / "12" / "15" / "rollout-001.jsonl"
    assert archived_codex.exists()
    assert (vault / "MANIFEST.sha256").exists()

    # Verify SQLite backup integrity
    with sqlite3.connect(vault / "hermes" / "state.db") as conn:
        rows = conn.execute("SELECT body FROM notes").fetchall()
        assert rows == [("preserved",)]

    # Simulate X-day auto-pruning deleting the source Codex session!
    codex_file.unlink()
    codex_file_2 = codex_dir / "rollout-002.jsonl"
    codex_file_2.write_text(
        json.dumps({"role": "user", "content": "Follow-up after source session auto-pruned"}) + "\n",
        encoding="utf-8",
    )

    # Second archive MUST keep the deleted rollout-001.jsonl (append-only invariant!)
    run_cli("archive", "--home", str(fake_home), "--dest", str(vault))
    assert archived_codex.exists(), "Append-only invariant broken: pruned file disappeared from vault!"
    assert (vault / "codex" / "sessions" / "2026" / "12" / "15" / "rollout-002.jsonl").exists()


def test_synthesize_redaction_and_cross_agent_search(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    vault = tmp_path / "vault"
    synth = tmp_path / "synth"

    agy_dir = fake_home / ".gemini" / "antigravity-cli" / "brain" / "abcdef12-3456-7890-abcd-ef1234567890" / ".system_generated" / "logs"
    agy_dir.mkdir(parents=True)
    (agy_dir / "transcript.jsonl").write_text(
        json.dumps(
            {
                "type": "USER_INPUT",
                "content": f"Working repository: `/workspace/demo-app` — Configure docker sandbox with password=TopSecret42 token {FAKE_GH_TOKEN} email user@corp.test",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    codex_dir = fake_home / ".codex" / "sessions"
    codex_dir.mkdir(parents=True)
    (codex_dir / "c1.jsonl").write_text(
        json.dumps({"role": "user", "content": "Optimize PostgreSQL query index"}) + "\n",
        encoding="utf-8",
    )

    run_cli("archive", "--home", str(fake_home), "--dest", str(vault))
    run_cli("synthesize", "--vault", str(vault), "--out", str(synth), "--days", "0")

    index_md = (synth / "index.md").read_text(encoding="utf-8")
    digest_txt = (synth / "digest.jsonl").read_text(encoding="utf-8")

    # OKF v0.3 bundle structure
    assert 'okf_version: "0.3"' in index_md
    assert (synth / "by-day" / "index.md").is_file()
    assert (synth / "log.md").is_file()
    day_files = list((synth / "by-day").glob("20*.md"))
    assert day_files and "type: session-log" in day_files[0].read_text(encoding="utf-8")

    # UUID preserved (not "logs")
    assert "abcdef12-3456-7890-abcd-ef1234567890" in day_files[0].read_text(encoding="utf-8")

    # Zero unredacted secrets or emails
    for secret in ("TopSecret42", FAKE_GH_TOKEN, "user@corp.test"):
        assert secret not in index_md and secret not in digest_txt
    assert "[REDACTED]" in digest_txt
    assert "[REDACTED_TOKEN]" in digest_txt
    assert "[REDACTED_EMAIL]" in digest_txt

    # Derived indexes (links only) + digest schema
    import re as _re

    recs = {}
    for line in digest_txt.splitlines():
        if line.strip():
            rec = json.loads(line)
            recs[rec["agent"]] = rec
    assert recs["antigravity-cli"]["schema_version"] == 1
    assert recs["antigravity-cli"]["project"] == "demo-app"
    assert recs["codex"]["project"] == "unknown"
    assert (synth / "by-agent" / "antigravity-cli" / "index.md").is_file()
    proj_idx = synth / "by-project" / "demo-app" / "index.md"
    assert proj_idx.is_file()
    proj_txt = proj_idx.read_text(encoding="utf-8")
    assert "../../by-day/" in proj_txt
    assert "docker sandbox" not in proj_txt  # links only, no copied prompt text
    links = _re.findall(r"\]\(([^)]+)\)", proj_txt)
    assert links and all((proj_idx.parent / l).resolve().is_file() for l in links)

    # Cross-agent search
    srch = run_cli("search", "docker sandbox", "--synth", str(synth), "--json")
    hits = json.loads(srch.stdout)
    assert len(hits) == 1
    assert hits[0]["agent"] == "antigravity-cli"

    # Cron dry-run succeeds cleanly
    cron = run_cli("install-cron", "--dest", str(vault), "--synth-out", str(synth))
    assert "Dry-run" in cron.stdout and "session_vault.py" in cron.stdout


def test_skill_wiring_and_zero_personal_leaks() -> None:
    import re

    skill_dir = REPO_ROOT / "skills" / "agent-session-vault"
    skill_md = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
    assert skill_md.startswith("---\n") and "name: agent-session-vault" in skill_md

    for p in skill_dir.rglob("*"):
        if p.is_file() and p.name != "SKILL.md" and "__pycache__" not in p.parts:
            rel = p.relative_to(skill_dir).as_posix()
            assert rel in skill_md, f"Bundled skill file not referenced in SKILL.md: {rel}"

    # Verify zero hardcoded personal home paths, private IPs, tailnet domains, or real API keys
    leak_patterns = [
        ("unix_home", re.compile(r"/home/[a-zA-Z0-9._-]+/")),
        ("win_home", re.compile(r"C:\\\\Users\\\\[a-zA-Z0-9._-]+\\\\")),
        ("tailnet", re.compile(r"\.[a-z0-9-]+\.ts\.net\b", re.IGNORECASE)),
        ("lan_ip", re.compile(r"\b(?:192\.168\.\d+\.\d+|172\.(?:1[6-9]|2\d|3[01])\.\d+\.\d+)\b")),
    ]
    for p in REPO_ROOT.rglob("*"):
        if not p.is_file() or ".git" in p.parts or "__pycache__" in p.parts or ".pytest_cache" in p.parts:
            continue
        txt = p.read_text(encoding="utf-8", errors="ignore")
        for label, pat in leak_patterns:
            m = pat.search(txt)
            assert m is None, f"Leaked {label} '{m.group(0)}' in {p}"



def test_demo_mode_uses_bundled_sample_vault() -> None:
    import re as _re
    import shutil

    # bare --demo: no --out, no --days -> must use all sample sessions (day filter off)
    res = run_cli("synthesize", "--demo")
    assert "Synthesized 2 sessions" in res.stdout
    m = _re.search(r"into (.+)$", res.stdout, _re.M)
    assert m, res.stdout
    out = Path(m.group(1).strip())
    try:
        assert (out / "by-day" / "index.md").is_file()
        assert (out / "by-agent" / "codex" / "index.md").is_file()
        assert (out / "by-project" / "demo-docs" / "index.md").is_file()
        assert (out / "digest.jsonl").is_file()
        assert "all archived time" in (out / "index.md").read_text(encoding="utf-8")
    finally:
        shutil.rmtree(out, ignore_errors=True)


def test_project_slug_and_safe_slug_traversal_guard() -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location("session_vault", SCRIPT)
    sv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sv)

    for bad in ("/workspace/..", "/workspace/.", "/", "", None, "/a/.b/..", "/x/..!"):
        slug = sv.project_slug(bad)
        assert slug not in ("", ".", ".."), (bad, slug)
        assert "/" not in slug and "\\" not in slug

    assert sv.project_slug("/home/alice") == "home"
    assert sv.project_slug("/Users/bob") == "home"
    assert sv.project_slug("/mnt/c/Users/alice") == "home"
    assert sv.project_slug("/workspace/demo app") == "demo-app"
    assert sv.safe_slug("../..") == "unknown"
    assert sv.safe_slug("..") == "unknown"
    assert sv.safe_slug("a" * 63 + ".") == "a" * 63


def test_symlinks_are_skipped_in_synthesize(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    sess = vault / "hermes" / "sessions"
    sess.mkdir(parents=True)
    outside = tmp_path / "outside.jsonl"
    outside.write_text(
        json.dumps({"messages": [{"role": "user", "content": "OUTSIDE_SECRET_MARKER"}]}) + "\n",
        encoding="utf-8",
    )
    (sess / "ok.json").write_text(
        json.dumps({"messages": [{"role": "user", "content": "inside ok"}]}), encoding="utf-8"
    )
    (sess / "link.jsonl").symlink_to(outside)

    out = tmp_path / "synth"
    run_cli("synthesize", "--vault", str(vault), "--out", str(out), "--days", "0")
    dig = (out / "digest.jsonl").read_text(encoding="utf-8")
    assert "OUTSIDE_SECRET_MARKER" not in dig
    assert "inside ok" in dig


def test_derived_views_are_rebuilt_each_run(tmp_path: Path) -> None:
    import os
    import time

    vault = tmp_path / "vault"
    sess = vault / "hermes" / "sessions"
    sess.mkdir(parents=True)
    old = sess / "old.json"
    old.write_text(
        json.dumps({"messages": [{"role": "user", "content": "old project work"}], "cwd": "/workspace/oldproj"}),
        encoding="utf-8",
    )
    t = time.time() - 60 * 60 * 24 * 90
    os.utime(old, (t, t))
    (sess / "new.json").write_text(
        json.dumps({"messages": [{"role": "user", "content": "new project work"}], "cwd": "/workspace/newproj"}),
        encoding="utf-8",
    )

    out = tmp_path / "synth"
    run_cli("synthesize", "--vault", str(vault), "--out", str(out), "--days", "0")
    assert (out / "by-project" / "oldproj" / "index.md").is_file()
    run_cli("synthesize", "--vault", str(vault), "--out", str(out), "--days", "1")
    assert not (out / "by-project" / "oldproj").exists()
    assert (out / "by-project" / "newproj").is_dir()


def test_out_dir_symlink_is_refused(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    sess = vault / "hermes" / "sessions"
    sess.mkdir(parents=True)
    (sess / "ok.json").write_text(
        json.dumps({"messages": [{"role": "user", "content": "hello"}]}), encoding="utf-8"
    )
    out = tmp_path / "synth"
    outside = tmp_path / "outside"
    outside.mkdir()
    (out / "by-day").mkdir(parents=True)
    (out / "by-day").rmdir()
    (out / "by-day").symlink_to(outside)

    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "synthesize", "--vault", str(vault), "--out", str(out), "--days", "0"],
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0
    assert "escapes output dir" in proc.stderr or "symlink" in proc.stderr
    assert list(outside.iterdir()) == []


def test_out_file_symlink_is_refused(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    sess = vault / "hermes" / "sessions"
    sess.mkdir(parents=True)
    (sess / "ok.json").write_text(
        json.dumps({"messages": [{"role": "user", "content": "hello"}]}), encoding="utf-8"
    )
    out = tmp_path / "synth"
    out.mkdir(parents=True)
    target = tmp_path / "target.txt"
    target.write_text("keep", encoding="utf-8")
    (out / "digest.jsonl").symlink_to(target)

    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "synthesize", "--vault", str(vault), "--out", str(out), "--days", "0"],
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0
    assert "symlink" in proc.stderr
    assert target.read_text(encoding="utf-8") == "keep"


def test_log_appends_and_search_matches_project(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    sess = vault / "hermes" / "sessions"
    sess.mkdir(parents=True)
    (sess / "a.json").write_text(
        json.dumps({"messages": [{"role": "user", "content": "alpha"}], "cwd": "/workspace/alphaproj"}),
        encoding="utf-8",
    )
    out = tmp_path / "synth"
    run_cli("synthesize", "--vault", str(vault), "--out", str(out), "--days", "0")
    run_cli("synthesize", "--vault", str(vault), "--out", str(out), "--days", "0")
    log = (out / "log.md").read_text(encoding="utf-8")
    assert log.count("**Synthesis**") == 2
    srch = run_cli("search", "alphaproj", "--synth", str(out), "--json")
    assert len(json.loads(srch.stdout)) == 1


def test_agent_slug_collision_keeps_all_sessions(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    for name in ("codex", "codex!"):
        d = vault / name / "sessions"
        d.mkdir(parents=True, exist_ok=True)
        (d / "s.json").write_text(
            json.dumps({"messages": [{"role": "user", "content": f"work in {name}"}]}), encoding="utf-8"
        )
    out = tmp_path / "synth"
    run_cli("synthesize", "--vault", str(vault), "--out", str(out), "--days", "0")
    dirs = sorted(p.name for p in (out / "by-agent").iterdir() if p.is_dir())
    assert dirs == ["codex", "codex-2"]
    assert (out / "by-agent" / "codex" / "index.md").is_file()
    assert (out / "by-agent" / "codex-2" / "index.md").is_file()


def test_markdown_escaping_of_adversarial_cells() -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location("session_vault", SCRIPT)
    sv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sv)
    assert sv._md_cell("a|b`c") == "a\\|b'c"
