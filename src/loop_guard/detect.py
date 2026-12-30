"""Loop detection. Pure functions: events in, findings out.

Three signals:

* ``churn_loop`` (block) - the same file is edited over and over again while
  tests keep being run: the classic "edit -> test -> fail -> edit" death
  spiral. Real case: a user watched an agent burn 53% -> 14% of a 5-hour
  quota in 7 minutes stuck in exactly this loop.
* ``test_loop`` (block) - the same test command is re-run again and again
  with no intervening source change.
* ``burn`` (warn) - the session is very large (many tool calls). Advisory
  only: big sessions can be legitimate.
"""

import math
import posixpath
import re
import shlex

TEST_RUNNERS = (
    "pytest",
    "py.test",
    "npm test",
    "yarn test",
    "pnpm test",
    "bun test",
    "go test",
    "cargo test",
    "jest",
    "vitest",
    "mocha",
    "rspec",
    "phpunit",
    "deno test",
)

DEFAULTS = {
    "max_file_edits": 6,   # edits of one file before churn_loop trips
    "max_test_runs": 6,     # identical test commands before test_loop trips
    "max_tool_calls": 200,  # tool calls before burn warns
}


def threshold(value, default):
    """Return a positive integral threshold, or its default."""
    if isinstance(value, bool):
        return default
    try:
        number = float(value)
        if math.isfinite(number) and number > 0 and number.is_integer():
            return int(number)
    except (TypeError, ValueError, OverflowError):
        pass
    return default


def current_epoch(events):
    """Select dictionary events after the most recent reset."""
    if not isinstance(events, (list, tuple)):
        return []
    result = []
    for event in events:
        if not isinstance(event, dict):
            continue
        if event.get("kind") == "reset":
            result = []
        else:
            result.append(event)
    return result


def is_test_command(command):
    """Identify test runners at the start of each shell command segment."""
    if not isinstance(command, str):
        return False
    for segment in re.split(r"&&|\|\||[;|]", command):
        try:
            words = shlex.split(segment)
        except ValueError:
            continue
        while words:
            if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0]):
                words.pop(0)
            elif words[:2] in (["uv", "run"], ["poetry", "run"], ["pipenv", "run"],
                                ["pnpm", "dlx"], ["pnpm", "exec"], ["bundle", "exec"]):
                del words[:2]
            elif words[0] in ("npx", "bunx", "sudo", "time", "env"):
                words.pop(0)
            else:
                break
        if not words:
            continue
        first = words[0].rsplit("/", 1)[-1]
        if first in ("pytest", "py.test", "jest", "vitest", "mocha", "tox", "nox", "ctest", "rspec", "phpunit"):
            return True
        if first in ("python", "python3", "py") and words[1:3] in (["-m", "pytest"], ["-m", "unittest"]):
            return True
        if first in ("npm", "yarn", "pnpm", "bun") and (words[1:2] == ["test"] or words[1:3] == ["run", "test"]):
            return True
        if first in ("go", "cargo", "deno", "dotnet", "swift", "flutter", "mix", "make", "bazel", "gradle", "gradlew", "./gradlew", "mvn", "rake") and (words[1:2] == ["test"] or first == "rake" and words[1:2] == ["spec"]):
            return True
        if any(segment.strip() == r or segment.strip().startswith(r + " ") for r in TEST_RUNNERS):
            return True
    return False


def normalize_command(command):
    """Collapse whitespace so trivially different invocations compare equal."""
    return " ".join(str(command or "").split())


def detect(events, thresholds=None):
    """Return a list of findings for the given ledger events.

    Each finding is a dict with ``signal``, ``severity`` ("block" or "warn"),
    ``summary`` and ``questions`` (3 questions for the human).
    """
    th = dict(DEFAULTS)
    if isinstance(thresholds, dict):
        for key, default in DEFAULTS.items():
            th[key] = threshold(thresholds.get(key, default), default)
    findings = []

    edits = {}        # file -> [event, ...]
    test_runs = {}    # normalized command -> count
    tool_calls = 0
    pending_tests = {}
    between_tests = {}

    for ev in current_epoch(events):
        kind = ev.get("kind")
        if kind == "edit":
            tool_calls += 1
            f = ev.get("file")
            f = posixpath.normpath(f.replace("\\", "/")) if isinstance(f, str) and f else ""
            if f in edits:
                between_tests[f] = between_tests.get(f, 0) + pending_tests.get(f, 0)
            pending_tests[f] = 0
            edits.setdefault(f, []).append(ev)
        elif kind == "bash":
            tool_calls += 1
            cmd = normalize_command(ev.get("command"))
            if is_test_command(cmd):
                test_runs[cmd] = test_runs.get(cmd, 0) + 1
                for f in edits:
                    pending_tests[f] = pending_tests.get(f, 0) + 1
        elif kind not in (None, "post", "bypass", "reset"):
            tool_calls += 1

    for f, evs in edits.items():
        if len(evs) >= th["max_file_edits"] and between_tests.get(f, 0) >= 2:
            findings.append({
                "signal": "churn_loop",
                "severity": "block",
                "summary": (
                    "File edited %d times with at least two test runs between edits: %s" % (len(evs), f or "(unknown file)")
                ),
                "detail": {"file": f, "edits": len(evs)},
                "questions": [
                    "What is the actual root cause here - the code, the test, or the spec?",
                    "What is the smallest change that would prove real progress?",
                    "Should a human take over this file now instead of another loop?",
                ],
            })

    for cmd, count in test_runs.items():
        if count >= th["max_test_runs"]:
            findings.append({
                "signal": "test_loop",
                "severity": "block",
                "summary": (
                    "Same test command run %d times: %s" % (count, cmd)
                ),
                "detail": {"command": cmd, "runs": count},
                "questions": [
                    "What did the last 3 runs change, if anything?",
                    "Is the failure in the test or in the code under test?",
                    "What would you try if you only had one run left?",
                ],
            })

    if tool_calls >= th["max_tool_calls"]:
        findings.append({
            "signal": "burn",
            "severity": "warn",
            "summary": (
                "Session has %d tool calls and is still going; large sessions "
                "burn quota fast when unattended." % tool_calls
            ),
            "detail": {"tool_calls": tool_calls},
            "questions": [
                "Is someone still watching this session?",
                "What is the single most valuable remaining step?",
                "At what point should this session be wrapped up?",
            ],
        })

    return findings


def format_finding(finding):
    """Render a finding as the block message shown to the agent."""
    if not isinstance(finding, dict):
        finding = {}
    lines = [
        "loop-guard: CIRCUIT BREAKER TRIPPED (%s)" % finding.get("signal", "unknown"),
        "",
        finding.get("summary", "No details available."),
        "",
        "Do not continue the loop. Summarize where you are stuck and answer:",
    ]
    questions = finding.get("questions")
    if not isinstance(questions, (list, tuple)):
        questions = []
    for i, q in enumerate(questions, 1):
        lines.append("  %d. %s" % (i, q))
    lines += [
        "",
        "To resume after a human has reviewed, run: loop-guard reset",
        "Emergency bypass (audited): LOOP_GUARD_YOLO=1",
    ]
    return "\n".join(lines)
