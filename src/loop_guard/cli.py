"""Command-line interface.

Subcommands:

* ``loop-guard hook --event pre``   - Claude Code PreToolUse hook entry.
  Reads the hook JSON from stdin, records the event, runs detection.
  Exit 0 = allow, exit 2 = block (Claude Code convention).
* ``loop-guard hook --event post``  - Claude Code PostToolUse hook entry.
  Record-only, always exits 0.
* ``loop-guard status [--session ID]`` - print the current session summary.
* ``loop-guard reset [--session ID]``  - clear breaker state (audited).

Environment:

* ``LOOP_GUARD_YOLO=1`` - emergency bypass. The bypass itself is written to
  the ledger as an audit event, so "who skipped the breaker" is on record.
* ``LOOP_GUARD_DIR`` - data directory (default ~/.config/loop-guard).
* ``LOOP_GUARD_MAX_FILE_EDITS`` / ``LOOP_GUARD_MAX_TEST_RUNS`` /
  ``LOOP_GUARD_MAX_TOOL_CALLS`` - threshold overrides.
"""

import argparse
import json
import os
import sys
import time

from . import __version__, detect, ledger

BLOCK_EXIT = 2


def load_config():
    """Config file values, overridden by environment variables."""
    cfg = {}
    path = os.path.join(ledger.data_dir(), "config.json")
    try:
        with open(path, encoding="utf-8-sig") as f:
            obj = json.load(f)
            if isinstance(obj, dict):
                cfg.update(obj)
    except (OSError, ValueError):
        pass
    thresholds = dict(detect.DEFAULTS)
    for key, env in (("max_file_edits", "LOOP_GUARD_MAX_FILE_EDITS"),
                     ("max_test_runs", "LOOP_GUARD_MAX_TEST_RUNS"),
                     ("max_tool_calls", "LOOP_GUARD_MAX_TOOL_CALLS")):
        value = os.environ.get(env, cfg.get(key, detect.DEFAULTS[key]))
        thresholds[key] = detect.threshold(value, detect.DEFAULTS[key])
    return thresholds


def read_stdin_json():
    try:
        raw = sys.stdin.read()
        obj = json.loads(raw) if raw.strip() else {}
        return obj if isinstance(obj, dict) else {}
    except ValueError:
        return {}


def event_from_hook(payload):
    """Translate a Claude Code hook payload into a ledger event (or None)."""
    tool = payload.get("tool_name", "")
    if not isinstance(tool, str):
        return None
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        tool_input = {}
    if tool in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
        path = tool_input.get("notebook_path" if tool == "NotebookEdit" else "file_path")
        if isinstance(path, str) and path:
            cwd = payload.get("cwd")
            if isinstance(cwd, str) and not os.path.isabs(path):
                path = os.path.join(cwd, path)
            return {"kind": "edit", "file": path, "tool": tool}
    elif tool == "Bash":
        cmd = tool_input.get("command")
        if isinstance(cmd, str) and cmd:
            return {"kind": "bash", "command": detect.normalize_command(cmd),
                    "is_test": detect.is_test_command(cmd)}
    if tool:
        return {"kind": "other", "tool": tool}
    return None


def cmd_hook(args):
    payload = read_stdin_json()
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        session_id = "default"
    if args.event == "post":
        ev = event_from_hook(payload) or {}
        tool = payload.get("tool_name")
        post = {"kind": "post", "tool": tool if isinstance(tool, str) else ""}
        if ev.get("kind") == "bash":
            post.update(command=ev["command"], is_test=ev["is_test"])
        response = payload.get("tool_response")
        post["is_error"] = bool(isinstance(response, dict) and (response.get("is_error") or response.get("error")))
        ledger.append(session_id, post)
        return 0
    yolo = os.environ.get("LOOP_GUARD_YOLO") == "1"

    if yolo:
        ledger.append(session_id, {"kind": "bypass",
                                   "note": "LOOP_GUARD_YOLO=1"})
        return 0

    state = ledger.load_state(session_id)
    if state.get("breaker_tripped") and args.event == "pre":
        # Stay tripped until a human resets; keep showing the summary.
        finding = state.get("finding") or {}
        sys.stderr.write(detect.format_finding(finding) + "\n")
        return BLOCK_EXIT

    if args.event == "pre":
        ev = event_from_hook(payload)
        if ev:
            ledger.append(session_id, ev)
        findings = detect.detect(ledger.read(session_id), load_config())
        blocks = [f for f in findings if f["severity"] == "block"]
        warns = [f for f in findings if f["severity"] == "warn"]
        for w in warns:
            sys.stderr.write("loop-guard warning: %s\n" % w["summary"])
        if blocks:
            finding = blocks[0]
            ledger.save_state(session_id, {
                "breaker_tripped": True,
                "tripped_at": time.time(),
                "finding": finding,
            })
            sys.stderr.write(detect.format_finding(finding) + "\n")
            return BLOCK_EXIT
    return 0


def cmd_status(args):
    session_id = args.session or "default"
    events = ledger.read(session_id)
    state = ledger.load_state(session_id)
    epoch = detect.current_epoch(events)
    resets = sum(1 for e in events if e.get("kind") == "reset")
    edits = sum(1 for e in epoch if e.get("kind") == "edit")
    bashes = sum(1 for e in epoch if e.get("kind") == "bash")
    tests = sum(1 for e in epoch if e.get("kind") == "bash" and e.get("is_test"))
    findings = detect.detect(events, load_config())
    if getattr(args, "json", False):
        print(json.dumps({"session": ledger.safe_session(session_id), "events": len(events),
                          "edits": edits, "bash": bashes, "test_runs": tests,
                          "resets": resets, "breaker_tripped": bool(state.get("breaker_tripped")),
                          "findings": findings}))
        return 0
    print("session: %s" % ledger.safe_session(session_id))
    print("events: %d (edits: %d, bash: %d, test runs: %d)"
          % (len(events), edits, bashes, tests))
    print("breaker: %s" % ("TRIPPED" if state.get("breaker_tripped")
                           else "ok"))
    print("resets: %d" % resets)
    for f in findings:
        print("[%s] %s: %s" % (f["severity"], f["signal"], f["summary"]))
    return 0


def cmd_reset(args):
    session_id = args.session or "default"
    # Audit the reset before clearing, so the bypass trail survives.
    ledger.append(session_id, {"kind": "reset",
                               "note": "breaker state cleared by human"})
    ledger.clear_state(session_id)
    print("loop-guard: breaker reset for session %s"
          % ledger.safe_session(session_id))
    return 0


def build_parser():
    p = argparse.ArgumentParser(
        prog="loop-guard",
        description="Circuit breaker for runaway loops in coding-agent sessions.")
    p.add_argument("--version", action="version", version="%(prog)s " + __version__)
    sub = p.add_subparsers(dest="cmd", required=True)

    h = sub.add_parser("hook", help="Claude Code hook entry point")
    h.add_argument("--event", choices=("pre", "post"), required=True)
    h.set_defaults(func=cmd_hook)

    s = sub.add_parser("status", help="Show session summary")
    s.add_argument("--session", default=None)
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_status)

    r = sub.add_parser("reset", help="Clear breaker state (audited)")
    r.add_argument("--session", default=None)
    r.set_defaults(func=cmd_reset)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except BrokenPipeError:
        return 0
    except Exception as exc:
        if args.cmd != "hook":
            raise
        sys.stderr.write("loop-guard: hook failed open (%s)\n" % exc)
        return 0


if __name__ == "__main__":
    sys.exit(main())
