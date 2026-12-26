---
name: agent-session-vault
description: Discover, append-only archive, redact, synthesize, and search AI coding agent session histories across Antigravity, Claude Code, Codex, Gemini CLI, Hermes, OpenCode, Pi, Cursor, and Kiro into one permanent vault. Use when a user wants to back up agent transcripts before X-day auto-pruning or uninstall, consolidate history from multiple coding agents into one place, search past sessions across tools, generate redacted cross-agent daily digests, or schedule automatic local/LAN session archiving on Linux, macOS, or WSL.
---

# Agent Session Vault (Cross-Agent Append-Only Archiver & Synthesizer)

Portable, zero-dependency (Python 3.10+ stdlib) workflow to preserve, redact, synthesize, and search session transcripts across all AI coding agents on a workstation.

## Core Rules (Apply Every Run)

1. **Append-only by design.** Never pass `--delete` or prune older files from the vault. When an agent deletes sessions after 30–90 days (or is uninstalled), the vault keeps every archived transcript permanently.
2. **Never copy live SQLite databases with raw `cp`.** Always use online `sqlite3.backup()` (built into `scripts/session_vault.py`) so active agent databases never corrupt.
3. **Redact before synthesizing.** Never emit raw API keys, tokens, passwords, or email addresses into synthesized Markdown or `digest.jsonl`. Never touch `.env` files.
4. **Stay local or private LAN by default.** Never upload raw session histories to public cloud repos or external hosts without explicit user consent.

## Workflow

### Step 1 — Discover Installed Agents & Retention Risk

Scan `$HOME` read-only to see which agents have local transcripts, how much disk space they use, and which stores carry auto-pruning risk:

```bash
python3 scripts/session_vault.py discover
```

Read `references/agent-paths-and-privacy.md` if an agent uses a custom data directory or before uninstalling an agent (to check cross-agent skill symlinks first).

### Step 2 — Run an Append-Only Archive

Copy verbatim transcripts (and safe SQLite snapshots) into a permanent vault directory (defaults to `~/backups/agent-sessions`):

```bash
python3 scripts/session_vault.py archive --dest ~/backups/agent-sessions
```

Optional flags:
- `--agents antigravity-cli,codex,hermes,claude` — limit to specific agents
- `--remote user@lan-host:/path/to/backups/agent-sessions` — append-only `rsync` mirror over SSH/LAN (never passes `--delete`)

**Gate 1:** Exit code `0` and updated `MANIFEST.sha256` inside the vault directory.

### Step 3 — Redact & Synthesize All Agents Into One Place

Turn raw multi-agent JSON/JSONL transcripts into one unified, redacted, human- and LLM-searchable knowledge folder (`INDEX.md`, `digest.jsonl`, and `by-day/YYYY-MM-DD.md`):

```bash
python3 scripts/session_vault.py synthesize \
  --vault ~/backups/agent-sessions \
  --out ~/backups/agent-sessions-synth \
  --days 30
```

Pass `--days 0` to synthesize all archived history regardless of age. No archive yet?
`synthesize --demo` runs the whole pipeline on the bundled synthetic `examples/sample-vault/`.

**Gate 2:** `index.md`, `digest.jsonl`, `by-day/*.md`, `by-agent/*/index.md`,
`by-project/*/index.md` exist with zero unredacted secret tokens (`sk-`, `ghp_`, `AIza`,
`password=`, `api_key=`).

Layout: `by-day/YYYY-MM-DD.md` is canonical and append-only. `by-agent/` and `by-project/` are
derived views (links only, rebuilt from `digest.jsonl`). Each digest line has `schema_version: 1`
and a `project` slug.

### Step 4 — Search Across All Agents Instantly

Search every synthesized agent history in one command:

```bash
python3 scripts/session_vault.py search "docker sandbox" --synth ~/backups/agent-sessions-synth
```

### Step 5 — Schedule Automatic Nightly Archiving (Optional)

Preview the exact portable `cron` line (dry-run by default):

```bash
python3 scripts/session_vault.py install-cron --dest ~/backups/agent-sessions --synth-out ~/backups/agent-sessions-synth
```

Add `--apply` only when the user asks to install the cron entry automatically.

## Resources

- `references/agent-paths-and-privacy.md` — Read for supported agent paths across Linux/macOS/WSL, retention risks, secret-redaction rules, and safe uninstall checks.
- `scripts/session_vault.py` — Run directly (`discover`, `archive`, `synthesize`, `search`, `install-cron`) with zero third-party dependencies.
