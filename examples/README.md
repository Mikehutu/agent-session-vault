# examples — synthetic sample vault

Two fake sessions (hermes + codex, fake `/workspace/...` paths). No personal data.

Run the demo without touching your own history:

```bash
python3 skills/agent-session-vault/scripts/session_vault.py synthesize --demo
```

It writes `index.md`, `digest.jsonl`, `by-day/`, `by-agent/`, `by-project/` into a fresh
temp dir and prints the path. `--demo` with `--out DIR` writes there instead.

`by-agent/` and `by-project/` are derived indexes: links to `by-day/` files only, never
copies of transcript text. `by-day/YYYY-MM-DD.md` is the canonical, append-only store.
