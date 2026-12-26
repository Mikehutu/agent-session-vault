# agent-session-vault

**Your AI coding agents are quietly forgetting your best work.**

Every week you solve hard architecture problems, debug gnarly production issues, and craft killer prompts across **Antigravity, Claude Code, Codex, Gemini CLI, Hermes, OpenCode, Pi, Cursor, and Kiro**. Those transcripts sit scattered across hidden folders (`~/.claude`, `~/.codex`, `~/.gemini/tmp`, `~/.local/share/opencode`) — and several agents **auto-prune old sessions after 30–90 days**, wipe `tmp/` caches, or erase everything when you uninstall a tool.

**`agent-session-vault`** is a **zero-dependency, append-only CLI and cross-agent Skill** (Python 3.10+ stdlib only) that collects, preserves, redacts, synthesizes, and searches all of your AI coding sessions in **one permanent local vault** — in 30 seconds.

---

## Plain-English Summary (ELI5)

Think of `agent-session-vault` as a **flight data recorder (black box)** for every AI coding assistant on your computer:

1. **Append-only backup:** Normal sync tools delete old backup files when the source disappears. `agent-session-vault` **never deletes** from your vault. Even if an agent wipes 30-day-old chats — or you uninstall that agent completely — your vault keeps every transcript forever.
2. **Safe database snapshots:** Copying an open SQLite database with `cp` can corrupt it. `agent-session-vault` uses Python's online `sqlite3.backup()` API so live agent databases stay safe.
3. **One clean, redacted index:** Raw agent logs are noisy, huge, and full of accidental secrets. `agent-session-vault synthesize` automatically **redacts API keys, tokens, passwords, and emails**, then turns 10 different agent formats into one clean `INDEX.md`, `digest.jsonl`, and daily `by-day/YYYY-MM-DD.md` notes you can search in 0.1 seconds.

```text
┌─────────────────────────────────────────────────────────────────────────┐
│  10 AI Coding Agents on Your Machine                                    │
│  Antigravity · Claude Code · Codex · Gemini CLI · Hermes · OpenCode ·   │
│  Pi · Cursor · Kiro                                                     │
└────────────────────────────────────┬────────────────────────────────────┘
                                     │ 1. agent-session-vault archive
                                     │    (append-only · NEVER --delete ·
                                     │     safe online sqlite3.backup())
                                     ▼
┌─────────────────────────────────────────────────────────────────────────┐
│  Private Raw Vault  (~/backups/agent-sessions, chmod 0700)              │
│  • Verbatim transcripts + MANIFEST.sha256 + optional LAN SSH mirror     │
└────────────────────────────────────┬────────────────────────────────────┘
                                     │ 2. agent-session-vault synthesize
                                     │    (auto-redacts keys, tokens, emails)
                                     ▼
┌─────────────────────────────────────────────────────────────────────────┐
│  Unified Searchable Knowledge Vault  (~/backups/agent-sessions-synth)   │
│  • INDEX.md          (cross-agent overview + latest activity table)     │
│  • digest.jsonl      (structured JSONL ready for search / local RAG)    │
│  • by-day/*.md       (chronological daily journal across all agents)    │
└─────────────────────────────────────────────────────────────────────────┘
```

---

## 30-Second Quickstart (Zero `pip install`)

Requires only **Python 3.10+** (uses 100% standard library — zero third-party packages, zero telemetry, zero cloud accounts).

1. Clone the repository and run the 1-line installer:

```bash
git clone https://github.com/Mikehutu/agent-session-vault.git
cd agent-session-vault
./install.sh
```

`install.sh` does two things automatically:
- Installs the `agent-session-vault` CLI into `~/.local/bin/agent-session-vault`.
- Installs the cross-agent **Skill** (`skills/agent-session-vault/`) into `~/.agents/skills/` and auto-links it into any existing agent skill folders found on your machine (`~/.claude/skills`, `~/.gemini/skills`, `~/.hermes/skills`, `~/.codex/skills`, `~/.config/opencode/skills`, `~/.cursor/skills`).

2. Run all four commands to see your entire AI history come together:

```bash
# 1. Discover every agent session store on your machine + auto-prune risk
agent-session-vault discover

# 2. Back up all sessions append-only into ~/backups/agent-sessions
agent-session-vault archive

# 3. Redact secrets and synthesize into INDEX.md + digest.jsonl + by-day/*.md
agent-session-vault synthesize --days 0

# 4. Search across ALL agents instantly offline
agent-session-vault search "docker"
```

3. Optional — schedule an automatic nightly backup + synthesis at `04:40`:

```bash
# Preview the exact cron line first (safe dry-run)
agent-session-vault install-cron

# Install it into your user crontab
agent-session-vault install-cron --apply
```

4. Try the pipeline on synthetic data first (no personal files touched):

```bash
agent-session-vault synthesize --demo
```

Uses 2 fake sessions in `examples/sample-vault/` and prints the temp output directory.

---

## What `synthesize` writes

```text
<out>/
  index.md                     # OKF v0.3 overview: daily links + agent/project tables
  digest.jsonl                 # one redacted record per session (schema_version: 1, project)
  log.md
  by-day/YYYY-MM-DD.md         # canonical, append-only (one file per day)
  by-day/index.md
  by-agent/<agent>/index.md    # derived index — links only
  by-project/<slug>/index.md   # derived index — links only
```

`by-day` is the canonical sort: one session → one date, deterministic, nothing rewritten when
tags change. `by-agent` and `by-project` are regenerated views built from `digest.jsonl` — they
link into `by-day/`, never copy transcript text.

---

## Why Use This? (6 High-Value Use Cases)

1. **Defeat silent X-day auto-pruning:** Claude Code runs `.last-cleanup`, Gemini CLI stores chats under `~/.gemini/tmp/`, and IDE agents rotate caches. An append-only nightly archive guarantees you never lose last quarter's root-cause investigation.
2. **Search across every agent at once:** Stop guessing *"Did I solve that Nginx bug in Codex, Claude, Antigravity, or Pi?"* Run `agent-session-vault search "nginx"` and get the exact date, agent, prompt, and transcript path in milliseconds.
3. **Uninstall old agents safely:** Archive an agent's complete history before removing it — and follow the bundled pre-uninstall symlink checklist in [`references/agent-paths-and-privacy.md`](skills/agent-session-vault/references/agent-paths-and-privacy.md) so deleting one agent never breaks skills shared with other agents.
4. **Turn your AI history into an Obsidian daily journal:** Point `--out` straight into an Obsidian folder (`agent-session-vault synthesize --out ~/ObsidianVault/AI-Sessions --days 0`) to browse every prompt by day with backlinks and full-text search.
5. **Feed a private local RAG or wiki:** Pipe the redacted `digest.jsonl` into Qdrant, Chroma, SQLite-FTS, or a local LLM to ask *"What architectural decisions did I make about authentication last month?"* — without leaking API keys into your vector index.
6. **Air-gapped & enterprise workstation continuity:** Runs 100% offline on Linux, macOS, and WSL with zero outbound connections, `0700` vault permissions, and optional local-LAN SSH mirroring.

---

## Where Can You Store Your Vault?

Pick the storage strategy that fits your workflow and privacy bar:

| Destination | What to Store | Command / Setup | Best For |
|---|---|---|---|
| **Local Workstation** *(default)* | Raw vault (`0700`) + synthesized vault | `agent-session-vault archive --dest ~/backups/agent-sessions` | Fast daily search, zero setup |
| **Obsidian Vault** | Synthesized `INDEX.md` + `by-day/*.md` | `agent-session-vault synthesize --out ~/Obsidian/Agent-Vault --days 0` | Visual daily notes, tags, backlinks, personal knowledge base |
| **Home Server / NAS (Local LAN)** | Raw vault mirrored over SSH (no cloud) | `agent-session-vault archive --remote user@nas:/backups/agent-sessions` | Survives laptop theft or SSD failure with zero cloud exposure |
| **Syncthing (Encrypted P2P)** | Synthesized folder synced across devices | Sync `~/backups/agent-sessions-synth` between laptop & desktop | Multi-machine developers avoiding cloud drives |
| **Private Git Repo** | **Redacted** `synth/` folder ONLY | Commit `INDEX.md` + `by-day/*.md` (never raw transcripts!) | Lightweight versioned engineering journal |
| **Local RAG / Vector DB** | Redacted `digest.jsonl` | Ingest `digest.jsonl` into local Qdrant / Chroma / SQLite-FTS | Semantic recall across months of cross-agent work |

> **Security Rule:** Keep the **raw vault** (`~/backups/agent-sessions`, chmod `0700`) strictly local or on an encrypted private LAN/NAS backup — never push raw transcripts to a public repository. Share or index only the **redacted synthesized output** after reviewing it.

---

## Supported Agents (Out of the Box)

| Agent Key | Default Session Path(s) | Captured Files | Pruning Risk |
|---|---|---|---|
| `antigravity-cli` | `~/.gemini/antigravity-cli/brain` | `transcript*.jsonl` *(skips multi-GB media caches)* | Medium |
| `antigravity-desktop` | `~/.gemini/antigravity/brain` | `transcript*.jsonl` | Medium |
| `claude` | `~/.claude/transcripts`, `~/.claude/projects`, `~/.claude/history.jsonl` | `*.jsonl` | **High** (`.last-cleanup`) |
| `codex` | `~/.codex/sessions`, `~/.codex/archived_sessions`, `~/.codex/history.jsonl` | `*.jsonl`, `*.json` | Medium |
| `gemini-cli` | `~/.gemini/tmp/*/chats`, `~/.gemini/history` | `*.jsonl`, `*.json`, `*.txt` | **High** (`tmp/`) |
| `hermes` | `~/.hermes/sessions`, `~/.hermes/state.db` | `*.json`/`*.jsonl` + online `sqlite3.backup()` | Low-Medium |
| `opencode` | `~/.local/share/opencode` | session files + `opencode.db` *(skips caches)* | Medium |
| `pi` | `~/.pi/agent/sessions`, `~/.pi/sessions` | `*.jsonl`, `*.json` | Medium |
| `cursor` | `~/.cursor/projects` | `*.jsonl`, `*.json` | Medium |
| `kiro` | `~/.kiro/sessions` | `*.jsonl`, `*.json` | Medium |

*(Want to archive only specific tools? Pass `--agents codex,claude,hermes`.)*

---

## Built-In Secret & PII Redaction

Before writing `INDEX.md`, `digest.jsonl`, or `by-day/*.md`, `synthesize` automatically masks:
- Key/value secrets: `api_key=...`, `access_token=...`, `refresh_token=...`, `secret=...`, `password=...`, `bearer ...`
- Provider tokens: `sk-...`, `ghp_...`, `gho_...`, `github_pat_...`, `AIza...`, `hf_...`, `xoxb-...`, `xoxp-...`
- Email addresses (`[REDACTED_EMAIL]`)
- 40+ character hex strings (`[REDACTED_HEX]`)

---

## Use as an AI Agent Skill

Because this repo ships a standard Agent Skill at [`skills/agent-session-vault/SKILL.md`](skills/agent-session-vault/SKILL.md), any compatible coding agent can run the entire workflow for you automatically after `./install.sh`. Just ask your agent:

> *"Discover all AI coding agent sessions on this machine, archive them append-only, and synthesize the last 30 days into my Obsidian vault."*

The repo-root [`AGENTS.md`](AGENTS.md) is the operating guide for that agent: the ordered loop
(discover → archive → synthesize → search → cron), hard rules (append-only, local-only,
redact-first) and the gates to check before it reports back.

---

## Run the Test Suite

```bash
pytest -v
```

Tests verify discovery, append-only survival when an agent deletes old files, safe online SQLite backup, multi-agent JSONL parsing (Antigravity, Codex, Pi, Claude, Hermes), secret/email redaction, cross-agent `search`, cron dry-run output, and repository privacy hygiene.

---

## License

MIT License — see [LICENSE](LICENSE). Built for every developer who refuses to lose hard-won engineering knowledge to silent session expiry.
