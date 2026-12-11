# agentboard

A Linear-style ticket board for Claude Code agents, one board per project.

Every message you send an agent becomes a ticket. That includes the messages you type while it is already working, which are the ones agents tend to lose. The agent splits each ticket into tasks, closes each one when it is done, and parks a task as "waiting on you" when it needs an answer. A Stop hook keeps a session from ending while one of its own tickets is still open (one reminder per set of open tickets, so it never loops).

Python 3.9+, standard library only. Runs on macOS and Windows.

## Install

```sh
./install.sh
```

This copies the files to `~/.claude/agent-board/` and puts two commands on your PATH (`~/.local/bin`): `agentboard` and `run`.

Then add the hooks to `~/.claude/settings.json`:

```json
{
  "hooks": {
    "SessionStart":     [{ "hooks": [{ "type": "command", "command": "python3 ~/.claude/agent-board/agentboard.py hook session", "timeout": 10 }] }],
    "UserPromptSubmit": [{ "hooks": [{ "type": "command", "command": "python3 ~/.claude/agent-board/agentboard.py hook prompt",  "timeout": 10 }] }],
    "PostToolUse":      [{ "matcher": "*", "hooks": [{ "type": "command", "command": "python3 ~/.claude/agent-board/agentboard.py hook tool", "timeout": 10 }] }],
    "Stop":             [{ "hooks": [{ "type": "command", "command": "python3 ~/.claude/agent-board/agentboard.py hook stop",   "timeout": 10 }] }]
  }
}
```

| Hook | What it does |
|---|---|
| `hook session` | tells a new session which tickets earlier sessions left open |
| `hook prompt` | logs your message as a ticket and tells the agent its id |
| `hook tool` | picks up messages you send while the agent is mid-run |
| `hook stop` | blocks the session from finishing while its own tickets are open |

## How an agent uses it

```sh
agentboard split AG-12 "find the bug" "fix it" "add a test"   # plan; the first task starts
agentboard done AG-13 -m "race in the cache refresh"          # the next task starts
agentboard wait AG-14 -m "keep the old API or break it?"      # needs you
agentboard drop AG-15 -m "already covered by AG-9"
agentboard now                                                # this session's open plan
```

## The board

`agentboard render` writes `~/.claude/agent-board/board.html`: every project's board on one page, with To do, In progress, Waiting on you and Done columns, and live counts of agents working, tickets waiting on you and tickets done in the last 24 hours.

To see several machines' boards on one page, run `agentboard_server.py` on one of them:

```sh
python3 agentboard_server.py --host 0.0.0.0 --port 8765
```

On every other machine, write `~/.claude/agent-board/sync.json` as `{"server": "http://<host>:8765", "machine": "<name>"}`, and put the same random secret in `~/.claude/agent-board/sync.token` on both machines. Changed boards are pushed in the background, so a slow network never slows a hook. Keep the server on a private network (a LAN or Tailscale): it serves your agents' tickets.

## Commands only you can run

Some commands need you: a sign-in, a pasted secret or an admin shell. The agent queues the command instead of asking you to copy a long line:

```sh
agentboard cmd add 'brew install ffmpeg' -m "the video render needs ffmpeg"   # prints 7
```

You type `run 7` (or just `run`) in a terminal. It shows the command and the reason, and runs it only after you press Enter. The agent's next step is told the exit code and can read the output with `agentboard cmd show 7`. Set `AGENTBOARD_REMOTE_HOST` to an ssh host to queue commands for another machine (`--on remote`).

## Data

Everything stays on your machine, under `~/.claude/agent-board/`: `boards/<project>/board.json`, the rendered `board.html` and the command queue. Nothing is sent anywhere unless you set up `sync.json`.

## License

MIT
