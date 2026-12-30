import io
import json
import os
from types import SimpleNamespace

import pytest

from loop_guard import cli, detect, ledger


@pytest.fixture(autouse=True)
def directory(tmp_path, monkeypatch):
    monkeypatch.setenv('LOOP_GUARD_DIR', str(tmp_path))
    monkeypatch.delenv('LOOP_GUARD_YOLO', raising=False)


def hook(monkeypatch, payload, event='pre'):
    monkeypatch.setattr('sys.stdin', io.StringIO(json.dumps(payload)))
    return cli.main(['hook', '--event', event])


def test_post_and_bypass(monkeypatch):
    monkeypatch.setenv('LOOP_GUARD_YOLO', '1')
    payload = {'session_id': 's', 'tool_name': 'Bash', 'tool_input': {'command': ' pytest  -q '}, 'tool_response': {'error': 'bad'}}
    assert hook(monkeypatch, payload) == 0
    ledger.save_state('s', {'breaker_tripped': True})
    assert hook(monkeypatch, payload, 'post') == 0
    events = ledger.read('s')
    assert [e['kind'] for e in events] == ['bypass', 'post']
    assert events[-1]['command'] == 'pytest -q' and events[-1]['is_test'] and events[-1]['is_error']
    assert detect.detect(events, {'max_tool_calls': 1, 'max_test_runs': 1}) == []


def test_reset_epoch_and_status(monkeypatch, capsys):
    ledger.append('s', {'kind': 'bash', 'command': 'pytest', 'is_test': True})
    ledger.save_state('s', {'breaker_tripped': True})
    cli.main(['reset', '--session', 's'])
    ledger.append('s', {'kind': 'edit', 'file': 'x'})
    cli.main(['status', '--session', 's', '--json'])
    result = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert (result['events'], result['edits'], result['bash'], result['test_runs'], result['resets']) == (3, 1, 0, 0, 1)
    assert not result['breaker_tripped'] and not result['findings']
    assert not detect.detect(ledger.read('s'), {'max_test_runs': 1})
    ledger.append('s', {'kind': 'bash', 'command': 'pytest'})
    assert detect.detect(ledger.read('s'), {'max_test_runs': 1})
    cli.main(['status', '--session', 's'])
    assert 'resets: 1' in capsys.readouterr().out


@pytest.mark.parametrize('value', [True, False, 0, -1, 'bad', 'nan', float('inf'), 1.5])
def test_invalid_thresholds(value):
    assert not detect.detect([{'kind': 'other'}], {'max_tool_calls': value})


def test_thresholds_and_bom_config(monkeypatch, tmp_path):
    (tmp_path / 'config.json').write_text('\ufeff{"max_tool_calls": "2"}', encoding='utf-8')
    assert cli.load_config()['max_tool_calls'] == 2
    monkeypatch.setenv('LOOP_GUARD_MAX_TOOL_CALLS', '0')
    assert cli.load_config()['max_tool_calls'] == 200
    monkeypatch.setenv('LOOP_GUARD_MAX_TOOL_CALLS', '2.0')
    assert cli.load_config()['max_tool_calls'] == 2
    assert detect.detect([{'kind': 'other'}], {'max_tool_calls': '1'})


@pytest.mark.parametrize('command', ['echo hi && FOO=bar uv run python3 -m pytest -q', 'poetry run pytest', 'pipenv run py.test', 'npx jest', 'bunx vitest', 'pnpm dlx mocha', 'pnpm exec jest', 'bundle exec rspec', 'python -m unittest', 'py -m pytest', 'npm run test', 'yarn run test', 'pnpm run test', 'bun test', 'go test', 'cargo test', 'deno test', 'dotnet test', 'swift test', 'flutter test', 'mix test', 'make test', 'tox', 'nox', 'ctest', 'bazel test', 'gradle test', 'gradlew test', './gradlew test', 'mvn test', 'rake test', 'rake spec', 'phpunit'])
def test_runners(command):
    assert detect.is_test_command(command)


@pytest.mark.parametrize('command', ['echo pytest', 'grep pytest file', 'cat pytest.ini', 'npm run build', 'ls'])
def test_non_runners(command):
    assert not detect.is_test_command(command)


def test_churn_paths_and_audit_events():
    edit = lambda path: {'kind': 'edit', 'file': path}
    test = {'kind': 'bash', 'command': 'pytest'}
    assert not detect.detect([edit('a'), test] + [edit('a')] * 5)
    events = [edit('./src/a'), test, edit('src//a'), test, edit('src\\a')]
    assert any(f['signal'] == 'churn_loop' for f in detect.detect(events, {'max_file_edits': 3}))
    assert not detect.detect([None, 1, {'kind': 'post'}, {'kind': 'bypass'}, {'kind': 'reset'}], {'max_tool_calls': 1})
    assert not detect.detect([edit('A'), test, edit('a'), test, edit('a')], {'max_file_edits': 3})


def test_hook_inputs_and_paths(monkeypatch):
    for tool, key in [('MultiEdit', 'file_path'), ('NotebookEdit', 'notebook_path')]:
        assert cli.event_from_hook({'tool_name': tool, 'cwd': '/tmp', 'tool_input': {key: 'a'}})['file'] == '/tmp/a'
    assert cli.event_from_hook({'tool_name': 'Edit', 'tool_input': {'file_path': 'a'}})['file'] == 'a'
    for payload in [{'tool_name': []}, {'tool_name': 'Edit', 'tool_input': []}, {'tool_name': 'Bash', 'tool_input': {'command': 4}}, {'session_id': [], 'tool_name': 'Edit', 'tool_input': {'file_path': 2}}]:
        assert hook(monkeypatch, payload) == 0


def test_ledger_robustness(tmp_path, monkeypatch):
    path = ledger.ledger_path('s')
    with open(path, 'wb') as f:
        f.write(b'\xef\xbb\xbf{"kind":"edit"}\n\xff\n{"kind":"bash"}\n')
    assert len(ledger.read('s')) == 2
    assert ledger.read('s', 0) == [] and ledger.read('s', -1) == []
    assert len(ledger.read('s', 'bad')) == 2
    with open(ledger.state_path('s'), 'w', encoding='utf-8') as f:
        f.write('\ufeff{"x":1}')
    assert ledger.load_state('s') == {'x': 1}
    ledger.save_state('s', {'x': 2})
    assert ledger.load_state('s') == {'x': 2}
    assert ledger.safe_session('a/b') != ledger.safe_session('a-b')
    assert ledger.safe_session('CON') != 'CON'
    assert len(ledger.safe_session('x' * 200)) <= 128
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('LOOP_GUARD_DIR', '~/lg')
    assert ledger.data_dir() == str(tmp_path / 'lg')


def test_format_and_fail_open(monkeypatch, capsys):
    assert 'unknown' in detect.format_finding({})
    assert 'x' in detect.format_finding({'signal': 'x'})
    monkeypatch.setattr(cli, 'read_stdin_json', lambda: 1 / 0)
    assert cli.main(['hook', '--event', 'post']) == 0
    assert 'failed open' in capsys.readouterr().err


def test_coordinator_hardening():
    assert detect.detect(None) == []
    assert detect.detect("abc") == []
    assert "unknown" in detect.format_finding(None)
    out = detect.format_finding({"signal": "s", "summary": "x", "questions": "abc"})
    assert "  1. a" not in out
    assert detect.is_test_command("sudo pytest -q")
    assert detect.is_test_command("env FOO=bar pytest -q")
    assert detect.is_test_command("time ./node_modules/.bin/jest")
    assert not detect.is_test_command("echo pytest")
