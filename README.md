# loop-guard

Circuit breaker for runaway loops in coding-agent sessions. Standard library only, no dependencies.

Coding agents fail in loops, not in single mistakes. Real cases:

- An agent stuck in **edit → test → fail → edit** burned 53% → 14% of a 5-hour quota in 7 minutes.
- An unattended agent's "infinite monitor loop" ran up **$900 in extra usage** while its owner was at dinner.
- An agent "testing" a paid API fired 16 requests and triggered a **$10 auto-recharge** — with zero approval.

`loop-guard` watches a session through Claude Code hooks, detects the loop patterns, and trips a breaker: the agent is stopped and forced to output a stuck-summary plus three questions for the human, instead of burning more tokens.

## How it works

Two hooks, one append-only ledger (`~/.config/loop-guard/<session>.jsonl`):

| Hook | What it does |
|---|---|
| `PreToolUse` | Records the tool call, runs detection. Exit `2` blocks the call when a loop is found. |
| `PostToolUse` | Records the tool name, result error flag, and Bash command/test classification; never blocks. |

Three signals:

- **`churn_loop`** (block) — the same file edited N times, with at least two test runs each between edits of that file. Default N=6.
- **`test_loop`** (block) — the same test command re-run N times. Default N=6.
- **`burn`** (warn) — the session passed N tool calls and is still going. Default N=200. Advisory only.

Once tripped, the breaker **stays tripped** until a human runs `loop-guard reset` (the reset is written to the ledger and starts a new detection epoch). Emergency bypass: `LOOP_GUARD_YOLO=1` — audited on pre hooks; post hooks still record results.

## Install

```bash
pip install loop-guard
```

## Hook setup (Claude Code)

Add to your Claude Code settings (see `snippets/hooks.json`):

```json
{
  "hooks": {
    "PreToolUse": [
      {"matcher": "Edit|Write|MultiEdit|NotebookEdit|Bash",
       "hooks": [{"type": "command", "command": "loop-guard hook --event pre"}]}
    ],
    "PostToolUse": [
      {"matcher": "Bash",
       "hooks": [{"type": "command", "command": "loop-guard hook --event post"}]}
    ]
  }
}
```

## CLI

```bash
loop-guard status [--session ID] [--json]   # session summary + current findings
loop-guard reset [--session ID]    # clear the breaker (audited)
```

Status reports the total number of ledger events and resets, while edit, Bash, and test-run counts and findings cover only the current epoch after the latest reset. JSON status includes these counts, breaker state, and findings. Reset clears breaker state but retains the audit ledger.

Test detection recognizes common runners and shell command segments, including common environment and package-manager wrappers. Relative edit paths are resolved against the hook payload’s `cwd` when provided.

## Configuration

`~/.config/loop-guard/config.json` (or environment overrides):

```json
{"max_file_edits": 6, "max_test_runs": 6, "max_tool_calls": 200}
```

Thresholds must be positive integers; integral floats and numeric strings are accepted. Invalid values fall back to defaults. Configuration files may include a UTF-8 BOM.

Environment: `LOOP_GUARD_DIR`, `LOOP_GUARD_MAX_FILE_EDITS`, `LOOP_GUARD_MAX_TEST_RUNS`, `LOOP_GUARD_MAX_TOOL_CALLS`, `LOOP_GUARD_YOLO=1`.

## Design notes

- **Fail-open.** Detection failures never block the agent; only a confidently detected loop trips the breaker.
- **No network.** Everything is local. The ledger is plain JSONL you can read.
- **Audited escape hatches.** Both `reset` and `YOLO=1` leave a record — a breaker you can silently bypass is not a breaker.
- **Thresholds, not magic.** Repetition counting is a heuristic. Tune the numbers to your workflow; the summary always shows the evidence.

## License

MIT
