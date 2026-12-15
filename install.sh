#!/usr/bin/env bash
# Zero-friction installer for agent-session-vault (CLI + cross-agent skill).
# Safe to run repeatedly; only links into agent directories that already exist
# (plus ~/.agents/skills and ~/.local/bin).
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SKILL_SRC="$REPO_DIR/skills/agent-session-vault"
SCRIPT_SRC="$SKILL_SRC/scripts/session_vault.py"

chmod +x "$SCRIPT_SRC"

# 1. Install `agent-session-vault` CLI command into ~/.local/bin
mkdir -p "$HOME/.local/bin"
ln -sfn "$SCRIPT_SRC" "$HOME/.local/bin/agent-session-vault"
echo "Installed CLI: $HOME/.local/bin/agent-session-vault"

# 2. Install cross-agent skill into ~/.agents/skills (universal standard)
mkdir -p "$HOME/.agents/skills"
ln -sfn "$SKILL_SRC" "$HOME/.agents/skills/agent-session-vault"
echo "Installed skill: $HOME/.agents/skills/agent-session-vault"

# 3. Auto-link into any other installed AI agent skill directories found on this machine
for d in \
  "$HOME/.claude/skills" \
  "$HOME/.gemini/skills" \
  "$HOME/.hermes/skills" \
  "$HOME/.codex/skills" \
  "$HOME/.config/opencode/skills" \
  "$HOME/.cursor/skills"; do
  if [ -d "$d" ]; then
    ln -sfn "$SKILL_SRC" "$d/agent-session-vault"
    echo "Linked skill: $d/agent-session-vault"
  fi
done

echo ""
if ! command -v agent-session-vault >/dev/null 2>&1; then
  echo "Tip: add ~/.local/bin to your PATH:"
  echo '  export PATH="$HOME/.local/bin:$PATH"'
  echo ""
fi

echo "Ready! Try running:"
echo "  $HOME/.local/bin/agent-session-vault discover"
