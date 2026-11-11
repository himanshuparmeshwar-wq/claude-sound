#!/bin/bash
# Claude Sound installer for macOS: puts the panel into Premiere Pro and connects the tools to Claude Code.
# Safe to re-run (also after `git pull`).
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
EXT="$HOME/Library/Application Support/Adobe/CEP/extensions/com.himanshucuts.claudesound"
export PATH="$HOME/.local/bin:$HOME/.claude/local:/opt/homebrew/bin:/usr/local/bin:$PATH"

missing=0
check() { if ! command -v "$1" >/dev/null 2>&1; then echo "Missing $1. Install it with:  $2"; missing=1; fi; }
check claude "curl -fsSL https://claude.ai/install.sh | bash   (then run  claude  once to log in)"
check ffmpeg "brew install ffmpeg"
check uv     "brew install uv"
if [ "$missing" = 1 ]; then echo; echo "Install the missing pieces above, then run ./install.sh again."; exit 1; fi

# Premiere only loads unsigned panels with debug mode on (one setting per CEP version).
for v in 9 10 11 12 13 14; do defaults write "com.adobe.CSXS.$v" PlayerDebugMode 1; done
mkdir -p "$(dirname "$EXT")"
if [ -e "$EXT" ] && [ ! -L "$EXT" ]; then echo "$EXT already exists and is not a link: move it away, then re-run."; exit 1; fi
ln -sfn "$HERE/panel" "$EXT"
echo "Panel installed:  $EXT"

claude mcp remove claude-sound -s user >/dev/null 2>&1 || true
claude mcp add claude-sound -s user -- "$(command -v uv)" run --script "$HERE/server.py"
echo
"$(command -v uv)" run --script "$HERE/server.py" --selftest
echo
echo "Done. Restart Premiere Pro, then open Window > Extensions > Claude Sound and dock it."
echo "Keep this folder where it is: Premiere and Claude run the copy in here."
