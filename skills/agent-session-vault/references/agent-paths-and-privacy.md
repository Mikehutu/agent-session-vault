# Supported Agent Paths, Retention Risks & Privacy Rules

## 1. Default Session Stores Discovered by `session_vault.py`

| Agent Key | Default Source Path(s) | Captured Files | Retention / Pruning Risk |
|---|---|---|---|
| `antigravity-cli` | `~/.gemini/antigravity-cli/brain` | `transcript*.jsonl` (skips multi-GB binary/media caches) | Medium — brain cleanup or reinstall |
| `antigravity-desktop` | `~/.gemini/antigravity/brain` | `transcript*.jsonl` | Medium — desktop app cleanup |
| `claude` | `~/.claude/transcripts`, `~/.claude/projects`, `~/.claude/history.jsonl` | `*.jsonl` | High — `.last-cleanup` auto-pruning |
| `codex` | `~/.codex/sessions`, `~/.codex/archived_sessions`, `~/.codex/history.jsonl` | `*.jsonl`, `*.json` | Medium — session rotation |
| `gemini-cli` | `~/.gemini/tmp/*/chats`, `~/.gemini/history` | `*.jsonl`, `*.json`, `*.txt` | High — stored under `tmp/` |
| `hermes` | `~/.hermes/sessions`, `~/.hermes/state.db` | `*.json`, `*.jsonl` + safe online `sqlite3.backup()` | Low-Medium — DB upgrades |
| `opencode` | `~/.local/share/opencode` | session files + `opencode.db` (skips `cache/`, `node_modules/`, `bin/`) | Medium — reinstall / schema migration |
| `pi` | `~/.pi/agent/sessions`, `~/.pi/sessions` | `*.jsonl`, `*.json` | Medium — manual cleanup |
| `cursor` | `~/.cursor/projects` | transcript/chat exports when present | Medium — IDE cache reset |
| `kiro` | `~/.kiro/sessions` | `*.json`, `*.jsonl` when present | Medium — IDE cache reset |

## 2. Pre-Uninstall Safety Checklist

Before uninstalling any AI coding agent:
1. Run `agent-session-vault archive --agents <agent>` and verify `MANIFEST.sha256`.
2. Check whether other agents symlink shared skills into the folder you plan to delete:
   ```bash
   find "$HOME" -maxdepth 4 -type l -lname '*<agent-dir>*' -ls
   ```
3. Re-point any cross-agent symlinks to a shared directory (such as `~/.agents/skills/`) and verify `0` broken symlinks before deleting the old agent directory.

## 3. Secret & PII Redaction in `synthesize`

The synthesizer scrubs extracted snippets before writing `INDEX.md`, `digest.jsonl`, or `by-day/*.md`:
- Key/value assignments (`api_key`, `access_token`, `refresh_token`, `secret`, `password`, `bearer`)
- Provider key prefixes (`sk-`, `ghp_`, `gho_`, `github_pat_`, `AIza`, `hf_`, `xoxb-`, `xoxp-`)
- Email addresses and 40+ character hex tokens
- Raw transcripts in the private vault stay verbatim (`0700` permissions) for forensic recovery — never push raw vault folders to public repositories.
