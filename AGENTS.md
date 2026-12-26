# AGENTS.md — agent-session-vault

Operating guide for an AI agent working in this repo on a user's machine. Goal: preserve,
redact, synthesize and search the user's AI coding-agent session history — 100 % locally,
without losing a single transcript.

## Loop (in order)

1. Read `skills/agent-session-vault/SKILL.md` and `skills/agent-session-vault/references/agent-paths-and-privacy.md`.
2. **Discover** (read-only):
   `python3 skills/agent-session-vault/scripts/session_vault.py discover --json`
   → which agents exist, how big their stores are, pruning risk. Show the user the table.
3. **Archive** (append-only):
   `python3 skills/agent-session-vault/scripts/session_vault.py archive --dest ~/backups/agent-sessions`
   Gate: exit 0 and `MANIFEST.sha256` in the vault.
4. **Synthesize** (redacted digest):
   `python3 skills/agent-session-vault/scripts/session_vault.py synthesize --vault ~/backups/agent-sessions --out ~/backups/agent-sessions-synth --days 0`
   Gate: `index.md`, `digest.jsonl`, `by-day/`, `by-agent/`, `by-project/`, `log.md` exist; zero raw secrets.
5. **Search**: `python3 skills/agent-session-vault/scripts/session_vault.py search "<words>" --synth ~/backups/agent-sessions-synth`
6. Offer nightly cron (dry-run first; `--apply` only on the user's explicit YES).

## Hard rules

- **Append-only**: never delete vault files, never pass `--delete`, never prune.
- Never `cp` a live SQLite DB — the tool uses `sqlite3.backup()` online snapshots.
- **Stay local**: never upload/paste raw sessions to a public repo, cloud or chat. Vault is chmod 700.
- Redact before printing: keys, tokens, passwords, emails. Do not read `.env` files.
- Ask before: `install-cron --apply`, `--remote`, any external write or delete.
- Report measured facts only: counts, paths, exit codes.

## Layout

- `skills/agent-session-vault/scripts/session_vault.py` — all commands (discover, archive, synthesize, search, install-cron)
- `skills/agent-session-vault/SKILL.md` — trigger + workflow
- `skills/agent-session-vault/references/agent-paths-and-privacy.md` — per-agent paths, retention, redaction
- `tests/test_session_vault.py` — pytest suite (`python3 -m pytest tests/ -q`)
- `examples/sample-vault/` — synthetic demo data; `synthesize --demo` runs on it

## Canonical output layout

`by-day/YYYY-MM-DD.md` is canonical and append-only. `by-agent/<agent>/index.md` and
`by-project/<slug>/index.md` are derived views (links only, regenerated from `digest.jsonl`).
Each `digest.jsonl` line carries `schema_version: 1` and `project`.

## Definition of done

- `python3 -m pytest tests/ -q` → all pass
- gates above passed with real output shown
- user has the vault path and the search command
