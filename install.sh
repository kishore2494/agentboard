#!/bin/sh
# Install agentboard into ~/.claude/agent-board and put `agentboard` and `run` on your PATH.
# Then add the hooks shown in README.md to ~/.claude/settings.json.
set -e
HERE="$(cd "$(dirname "$0")" && pwd)"
DEST="$HOME/.claude/agent-board"
BIN="$HOME/.local/bin"
mkdir -p "$DEST" "$BIN"
cp "$HERE/agentboard.py" "$HERE/agentboard_server.py" "$HERE/template.html" "$DEST/"
printf '#!/bin/sh\nexec python3 "$HOME/.claude/agent-board/agentboard.py" "$@"\n' > "$BIN/agentboard"
printf '#!/bin/sh\nexec python3 "$HOME/.claude/agent-board/agentboard.py" run "$@"\n' > "$BIN/run"
chmod +x "$BIN/agentboard" "$BIN/run"
echo "Installed to $DEST. Make sure $BIN is on your PATH, then add the hooks from README.md."
