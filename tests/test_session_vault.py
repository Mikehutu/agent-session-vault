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


def _load_sv():
    import importlib.util

    spec = importlib.util.spec_from_file_location("session_vault_mod", SCRIPT)
    sv = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(sv)
    return sv


def _redact_reference(sv, text: str, max_len: int = 280) -> str:
    s = " ".join(text.split())
    for pat, repl in sv.REDACT_PATTERNS:
        s = pat.sub(repl, s)
    if len(s) > max_len:
        s = s[: max_len - 1].rstrip() + "…"
    return s


def test_redact_exact_equivalence_and_edge_cases() -> None:
    sv = _load_sv()

    fake_sk = "sk-" + "1234567890abcdefghij"
    fake_gho = "gho_" + "1234567890abcdef123456"
    fake_pat = "github_pat_" + "1234567890abcdef123456"
    fake_aiza = "AIza" + "SyFakeTestKey01234567890"
    fake_hf = "hf_" + "1234567890abcdefghij123456"
    fake_xoxb = "xoxb-" + "1234567890abcdef1234"
    fake_xoxp = "xoxp-" + "1234567890abcdef1234"
    hex40 = "a1b2c3d4e5" * 4

    cases = [
        "",
        "   \t\n\r  ",
        "Plain task description with no secrets at all",
        f"api_key=TOPSECRET123 access-token: 'abc_def' refresh_token = \"xyz\" password=pw bearer: tok123",
        f"tokens {fake_sk} {FAKE_GH_TOKEN} {fake_gho} {fake_pat} {fake_aiza} {fake_hf} {fake_xoxb} {fake_xoxp}",
        f"sha {hex40} shorthex {'a1b2' * 9} longhex {hex40 * 2}",
        "contact .dev@example.com or dev@example.com or a..b@x.io or -u@x.io or _u@x.io",
        "edge emails: .@x.io a.@x.io foo(.bar@x.io) foo(.@x.io) foo(bar@x.io) user@x.io. user@x.io_foo",
        "chained: a@b.co@d.ef a@b.c@d.ef a@b.com.123@d.ef a@b.com.foo@d.ef foo@.x.io",
        "unicode boundaries: édev@example.com é.dev@example.com α_b@x.io user@x.ioé",
        (" " * 50000) + f"Real prompt with {FAKE_GH_TOKEN} and user@corp.test",
        "api_key=" + ("A" * 50000) + " followed by actual task description",
        ("hello " * 45) + "api_key=TOPSECRET9999999999999 " + ("x " * 10000),
        # KV keyword landing right near the progressive window cut boundary
        ("api_key=" + "A" * 980 + " ") * 2 + ("x " * 119) + "secret = TOPSECRET " + ("y " * 5000),
        # Newline-only multiline transcript without ASCII spaces until near EOF
        ("line_without_spaces\n" * 500) + " final",
        # Tab-only whitespace
        ("tabword\t" * 500) + "end",
    ]
    for text in cases:
        assert sv.redact(text) == _redact_reference(sv, text), f"Mismatch for {text[:80]!r}"
        assert sv.redact(text, max_len=60) == _redact_reference(sv, text, max_len=60)
        assert sv.redact(text, max_len=1) == _redact_reference(sv, text, max_len=1)


def test_redact_redos_linear_time_and_multimegabyte() -> None:
    import time

    sv = _load_sv()

    adversarial = [
        ("dotted_30kb", "a." * 15000 + "end"),
        ("dotted_30kb_with_at", "a." * 15000 + " dev@example.com"),
        ("hyphen_15kb", "x-" * 7500 + "end"),
        ("semver_20kb", "1.2.3.4." * 2500),
        ("domain_30kb", "user@" + "x." * 15000 + "1"),
    ]
    for label, payload in adversarial:
        t0 = time.perf_counter()
        out = sv.redact(payload)
        elapsed_ms = (time.perf_counter() - t0) * 1000
        assert elapsed_ms < 50.0, f"ReDoS regression on {label}: {elapsed_ms:.1f} ms"
        assert len(out) <= 280
        assert "dev@example.com" not in out

    # Multi-megabyte transcripts: exact prefix semantics and fast completion
    big_prose = "Implement caching layer for query engine and fix bug #42. " * 40000  # ~2.3 MiB
    t0 = time.perf_counter()
    out_prose = sv.redact(big_prose)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert elapsed_ms < 50.0, f"2 MiB prose too slow: {elapsed_ms:.1f} ms"
    expected_prefix = ("Implement caching layer for query engine and fix bug #42. " * 10)[:279].rstrip() + "…"
    assert out_prose == expected_prefix

    big_hex = "0123456789abcdef" * 131072  # 2 MiB single hex token
    assert sv.redact(big_hex) == "[REDACTED_HEX]"

    big_spaces = " " * 2_000_000
    assert sv.redact(big_spaces) == ""


def _search_reference(sv, digest: Path, query: str, agent: str, limit: int) -> tuple[int, list[dict]]:
    terms = [t.lower() for t in query.split() if t.strip()]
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
            if agent and rec.get("agent") != agent:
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
    return len(hits), hits[:limit]


def test_search_exact_parity_edge_cases_and_chunk_boundaries(tmp_path: Path) -> None:
    sv = _load_sv()
    digest = tmp_path / "digest.jsonl"

    def make_rec(i: int, agent: str, prompt: str, proj: str = "proj-a", rel: str | None = None) -> dict:
        return {
            "schema_version": 1,
            "agent": agent,
            "session_id": f"sess-{i:04d}",
            "date": "2026-12-20",
            "mtime_iso": "2026-12-20T12:00:00Z",
            "project": proj,
            "size_kib": 1.5,
            "records": 10,
            "first_prompt": prompt,
            "recent_prompts": [prompt, f"follow-up {i}"],
            "source_relpath": rel or f"{agent}/sessions/s-{i:04d}.jsonl",
        }

    raw_lines = [
        json.dumps(make_rec(1, "claude", "Fix Docker Sandbox networking"), ensure_ascii=False),
        json.dumps(make_rec(2, "codex", 'Fix "quoted" docker bug with C:\\path\\file'), ensure_ascii=False),
        json.dumps(make_rec(3, "hermes", "Café résumé 日本語テスト optimization"), ensure_ascii=False),
        # Explicit JSON \u0064 escape for ASCII 'd' in 'docker'
        json.dumps(make_rec(4, "pi", "Placeholder"), ensure_ascii=False).replace("Placeholder", r"\u0064ocker escaped"),
        # Explicit JSON \/ escaped forward slash
        json.dumps(make_rec(5, "codex", "Path slash check"), ensure_ascii=False).replace("codex/sessions", r"codex\/sessions"),
        # Unicode characters whose str.lower() contains ASCII ('İ' -> 'i\u0307', 'K' -> 'k')
        json.dumps(make_rec(6, "claude", "İstanbul Kelvin scale"), ensure_ascii=False),
        # Record with explicit JSON null field (str(None).lower() == 'none')
        json.dumps({**make_rec(7, "claude", "Null project field"), "project": None}, ensure_ascii=False),
        # Malformed JSON line that must be skipped identically
        "{broken json line with docker sandbox",
        # Empty/blank line
        "   ",
        # No-trailing-newline EOF record
        json.dumps(make_rec(8, "antigravity-cli", "Final EOF marker_eof_xyz"), ensure_ascii=False),
    ]
    digest.write_text("\n".join(raw_lines), encoding="utf-8")  # intentionally no trailing \n

    queries = [
        ("docker", "", 20),
        ("DOCKER SANDBOX", "", 20),
        ("docker", "claude", 20),
        ("docker", "pi", 20),
        ('"quoted"', "", 20),
        (r"C:\path\file", "", 20),
        ("café 日本語", "", 20),
        ("codex/sessions", "", 20),
        ("istanbul", "", 20),
        ("kelvin", "", 20),
        ("none", "", 20),
        ("marker_eof_xyz", "", 20),
        ("nonexistent_xyz_token", "", 20),
        ("", "", 20),
        ("docker", "", 0),
        ("docker", "", 1),
    ]
    # Test both default chunk size and forced tiny 64-byte chunks (every line straddles boundaries!)
    for chunk_sz in (sv._SEARCH_CHUNK_BYTES, 64):
        for q, ag, lim in queries:
            ref = _search_reference(sv, digest, q, ag, lim)
            got = sv._search_digest(digest, q, ag, lim, chunk_bytes=chunk_sz)
            assert got == ref, f"Parity mismatch for q={q!r} ag={ag!r} lim={lim} chunk={chunk_sz}"


def test_search_large_4mib_chunk_boundary_straddle(tmp_path: Path) -> None:
    """Verify records straddling both 512 KiB and 4 MiB byte boundaries are never missed."""
    sv = _load_sv()
    digest = tmp_path / "digest.jsonl"

    pad_rec = {
        "schema_version": 1,
        "agent": "claude",
        "session_id": "sess-pad",
        "date": "2026-12-20",
        "mtime_iso": "2026-12-20T12:00:00Z",
        "project": "pad-proj",
        "size_kib": 1.0,
        "records": 5,
        "first_prompt": "Routine padding prompt " + ("p" * 180),
        "recent_prompts": ["Routine padding prompt"],
        "source_relpath": "claude/sessions/pad.jsonl",
    }
    pad_line = (json.dumps(pad_rec) + "\n").encode("utf-8")

    # Build >4.1 MiB digest placing target lines right across 512 KiB and 4 MiB boundaries
    targets = {512 * 1024: "STRADDLE_512K_NEEDLE", 4 * 1024 * 1024: "STRADDLE_4M_NEEDLE"}
    written = 0
    placed: set[int] = set()
    with digest.open("wb") as f:
        while written < 4 * 1024 * 1024 + 8192:
            wrote_target = False
            for boundary, marker in targets.items():
                if boundary not in placed and written + len(pad_line) >= boundary:
                    # Craft a line where the search marker ITSELF spans across `boundary`
                    prefix_len = max(0, boundary - written - 220)
                    rec = dict(
                        pad_rec,
                        session_id=f"sess-{marker}",
                        first_prompt=("x" * prefix_len) + f" {marker} " + ("q" * 600),
                    )
                    line = (json.dumps(rec) + "\n").encode("utf-8")
                    assert written < boundary < written + len(line)
                    f.write(line)
                    written += len(line)
                    placed.add(boundary)
                    wrote_target = True
                    break
            if not wrote_target:
                f.write(pad_line)
                written += len(pad_line)

    assert len(placed) == 2
    for marker in ("STRADDLE_512K_NEEDLE", "STRADDLE_4M_NEEDLE"):
        ref = _search_reference(sv, digest, marker, "", 10)
        got = sv._search_digest(digest, marker, "", 10)
        assert got == ref and got[0] == 1, f"Missed boundary-straddling record {marker}"
        # Also verify with 4 MiB chunk size directly
        got_4m = sv._search_digest(digest, marker, "", 10, chunk_bytes=4 * 1024 * 1024)
        assert got_4m == ref and got_4m[0] == 1


def test_iter_matching_files_and_manifest_parity(tmp_path: Path) -> None:
    """Verify os.scandir traversal matches os.walk semantics (skip dirs, dir symlinks, globs)."""
    sv = _load_sv()

    root = tmp_path / "tree"
    (root / "hash-01" / "chats").mkdir(parents=True)
    (root / "hash-01" / "chats" / "s1.json").write_text("{}", encoding="utf-8")
    (root / "hash-01" / "chats" / "sub").mkdir()
    (root / "hash-01" / "chats" / "sub" / "nested.json").write_text("{}", encoding="utf-8")
    (root / "hash-01" / "scratch").mkdir()
    (root / "hash-01" / "scratch" / "junk.json").write_text("{}", encoding="utf-8")
    (root / "node_modules" / "chats").mkdir(parents=True)
    (root / "node_modules" / "chats" / "skip.json").write_text("{}", encoding="utf-8")

    # Symlink to a directory outside tree must NOT be traversed or yielded as a file
    outside = tmp_path / "outside_dir"
    outside.mkdir()
    (outside / "leak.json").write_text("{}", encoding="utf-8")
    (root / "hash-01" / "chats" / "link_dir.json").symlink_to(outside)

    found = sorted(sv.iter_matching_files(root, (".json", ".jsonl"), "*/chats/*"))
    assert found == [root / "hash-01" / "chats" / "s1.json"]

    # Simple glob (transcript*.jsonl)
    brain = tmp_path / "brain"
    (brain / "u1" / ".system_generated" / "logs").mkdir(parents=True)
    (brain / "u1" / ".system_generated" / "logs" / "transcript.jsonl").write_text("{}\n", encoding="utf-8")
    (brain / "u1" / ".system_generated" / "logs" / "other.jsonl").write_text("{}\n", encoding="utf-8")
    (brain / "u1" / ".system_generated" / "steps" / "0").mkdir(parents=True)
    (brain / "u1" / ".system_generated" / "steps" / "0" / "output.txt").write_text("ok", encoding="utf-8")
    found_t = sorted(sv.iter_matching_files(brain, (".jsonl",), "transcript*.jsonl"))
    assert found_t == [brain / "u1" / ".system_generated" / "logs" / "transcript.jsonl"]

    # copy_if_newer skips unchanged and copies updated files cleanly
    src = tmp_path / "src.jsonl"
    dst = tmp_path / "sub" / "dst.jsonl"
    src.write_text("v1\n", encoding="utf-8")
    assert sv.copy_if_newer(src, dst) is True
    assert sv.copy_if_newer(src, dst) is False
    src.write_text("v2 longer\n", encoding="utf-8")
    assert sv.copy_if_newer(src, dst) is True
    assert dst.read_text(encoding="utf-8") == "v2 longer\n"


def test_discover_prunes_non_transcript_brain_subdirs(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    brain = fake_home / ".gemini" / "antigravity-cli" / "brain" / "sess-1"
    (brain / ".system_generated" / "logs").mkdir(parents=True)
    (brain / ".system_generated" / "logs" / "transcript.jsonl").write_text(
        json.dumps({"type": "USER_INPUT", "content": "real transcript"}) + "\n",
        encoding="utf-8",
    )
    # Thousands of noisy step outputs / task logs should be pruned without losing transcripts
    steps_dir = brain / ".system_generated" / "steps" / "1"
    steps_dir.mkdir(parents=True)
    (steps_dir / "output.txt").write_text("huge step output", encoding="utf-8")
    disc = json.loads(run_cli("discover", "--home", str(fake_home), "--json").stdout)
    agy = next(r for r in disc if r["agent"] == "antigravity-cli")
    assert agy["files"] == 1


def test_synthesize_incremental_cache_reuses_unchanged_and_updates_modified(tmp_path: Path) -> None:
    import os

    vault = tmp_path / "vault"
    sess = vault / "codex" / "sessions"
    sess.mkdir(parents=True)
    f1 = sess / "s1.jsonl"
    f1.write_text(json.dumps({"role": "user", "content": "initial prompt alpha"}) + "\n", encoding="utf-8")
    out = tmp_path / "synth"

    run_cli("synthesize", "--vault", str(vault), "--out", str(out), "--days", "0")
    assert (out / ".parse-cache.json").is_file()
    dig1 = (out / "digest.jsonl").read_text(encoding="utf-8")
    assert "initial prompt alpha" in dig1

    # Second run hits cache and emits identical digest
    run_cli("synthesize", "--vault", str(vault), "--out", str(out), "--days", "0")
    assert (out / "digest.jsonl").read_text(encoding="utf-8") == dig1

    # Modifying the file invalidates its cache entry cleanly
    f1.write_text(json.dumps({"role": "user", "content": "updated prompt beta"}) + "\n", encoding="utf-8")
    st = f1.stat()
    os.utime(f1, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
    run_cli("synthesize", "--vault", str(vault), "--out", str(out), "--days", "0")
    dig3 = (out / "digest.jsonl").read_text(encoding="utf-8")
    assert "updated prompt beta" in dig3 and "initial prompt alpha" not in dig3


def test_excludes_auth_json_and_filters_a2a_zombies_and_writes_real_sha256(tmp_path: Path) -> None:
    """Regression test from fleet eval DET-04: never archive/index auth.json, filter a2a-serv, parse $set.messages, write SHA-256."""
    import re

    fake_home = tmp_path / "home"
    vault_raw = tmp_path / "vault-raw"
    vault_synth = tmp_path / "vault-synth"

    oc = fake_home / ".local/share/opencode"
    oc.mkdir(parents=True)
    (oc / "auth.json").write_text(json.dumps({"openai": {"key": "sk-decoy-auth-9999999999999999"}}), encoding="utf-8")

    gem = fake_home / ".gemini/tmp/proj/chats"
    gem.mkdir(parents=True)
    (gem / "session-2026-06-21T11-16-a2a-serv.jsonl").write_text(
        json.dumps({"sessionId": "a2a-server"}) + "\n", encoding="utf-8"
    )
    (gem / "session-2026-06-10-real.jsonl").write_text(
        json.dumps({"$set": {"messages": [{"type": "user", "content": "Fix docker GPU passthrough"}]}}) + "\n",
        encoding="utf-8",
    )

    codex = fake_home / ".codex/sessions/2026/12/01"
    codex.mkdir(parents=True)
    (codex / "s1.jsonl").write_text(
        json.dumps(
            {
                "type": "response_item",
                "payload": {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_text",
                            "text": (
                                "Host "
                                + "192."
                                + "168.1.108 "
                                + "tailnet 100."
                                + "88.1.2 "
                                + "aws AKIAIOSFODNN7EXAMPLE "
                                + "jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcDEF1234567890 "
                                + "url https://alice:superpass@db.example.com/app"
                            ),
                        }
                    ],
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    run_cli("archive", "--home", str(fake_home), "--dest", str(vault_raw))
    run_cli("synthesize", "--vault", str(vault_raw), "--out", str(vault_synth), "--days", "0")

    assert not (vault_raw / "opencode/auth.json").exists()
    digest = (vault_synth / "digest.jsonl").read_text(encoding="utf-8")
    assert "auth.json" not in digest
    assert "a2a-serv" not in digest
    assert "Fix docker GPU passthrough" in digest
    assert ("192." + "168.1.108") not in digest
    assert ("100." + "88.1.2") not in digest
    assert "AKIAIOSFODNN7EXAMPLE" not in digest
    assert "eyJhbGciOiJIUzI1NiJ9" not in digest
    assert "superpass" not in digest

    manifest = [ln for ln in (vault_raw / "MANIFEST.sha256").read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert manifest and all(re.match(r"^[0-9a-f]{64}  ", ln) for ln in manifest)

    # Also verify O(N) _redact_chunk matches REDACT_PATTERNS exactly on all new secret types
    sv = _load_sv()
    extra_cases = [
        "aws AKIAIOSFODNN7EXAMPLE",
        "jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcDEF1234567890",
        "-----BEGIN OPENSSH PRIVATE KEY----- body",
        "tg 123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ012345678",
        "https://user:pass@host.example.org/db",
        "lan " + "192." + "168.1.55 and tailnet " + "100." + "100.10.20",
    ]
    for case in extra_cases:
        assert sv.redact(case) == _redact_reference(sv, case), f"Mismatch for {case!r}"
