#!/usr/bin/env python3
"""Opt-in real-SSH smoke test. Creates isolated fixtures, never uses real runtime trees."""
import argparse
import json
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile

PREFIX = '.local/state/ark-runtime/smoke-fixtures'


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


def git(root, *args):
    result = subprocess.run(['git', '-C', str(root), *args], check=True,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return result.stdout.decode().strip()


def put(root, name, content):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


def setup(root, remote=False):
    root.mkdir(parents=True, exist_ok=False)
    git(root, '-c', 'init.templateDir=', 'init', '--object-format=sha1', '-b', 'master')
    for key, value in [('user.name', 'Remote Build Smoke'), ('user.email', 'smoke@example.invalid'),
                       ('core.hooksPath', '/dev/null'), ('commit.gpgsign', 'false'),
                       ('core.autocrlf', 'false')]:
        git(root, 'config', key, value)
    put(root, '.gitignore', '/out/\n/.pi/\n')
    for name in ('source.txt', 'staged-delete.txt', 'unstaged-delete.txt'):
        put(root, name, 'baseline\n')
    git(root, 'add', '--', '.gitignore', 'source.txt', 'staged-delete.txt', 'unstaged-delete.txt')
    # Construct a deterministic fixture object: host commit wrappers may rewrite
    # dates/messages even with commit hooks disabled. This only seeds a new repo.
    tree = git(root, 'write-tree')
    identity = 'Remote Build Smoke <smoke@example.invalid> 946684800 +0000'
    commit = f'tree {tree}\nauthor {identity}\ncommitter {identity}\n\nSmoke fixture baseline\n'
    result = subprocess.run(['git', '-C', str(root), 'hash-object', '-t', 'commit', '-w', '--stdin'],
                            input=commit, text=True, check=True, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE)
    git(root, 'update-ref', 'refs/heads/master', result.stdout.strip(), '0' * 40)
    if remote:
        put(root, 'source.txt', 'existing saved work\n')
        git(root, 'stash', 'push', '-m', 'Existing smoke stash')
        put(root, 'source.txt', 'remote staged work\n')
        git(root, 'add', 'source.txt')
        put(root, 'source.txt', 'remote work to discard\n')
        put(root, 'remote notes.txt', 'remote untracked work\n')
        put(root, 'out/preserved.bin', 'remote artifact\n')
        put(root, '.pi/settings.json', 'remote metadata\n')
        put(root, '.git/smoke-marker', 'remote git metadata\n')
    return {'root': str(root), 'head': git(root, 'rev-parse', 'HEAD'),
            'existing_stashes': git(root, 'stash', 'list', '--format=%H')}


def remote_action(request):
    relative = Path(request['relative'])
    check(not relative.is_absolute() and '..' not in relative.parts, 'Unsafe fixture path.')
    check(relative.parts[:4] == ('.local', 'state', 'ark-runtime', 'smoke-fixtures')
          and len(relative.parts) == 6 and relative.name == 'ets_runtime'
          and relative.parts[4].startswith('smoke-'), 'Unexpected fixture path.')
    root = Path.home() / relative
    check(root.resolve() == root, 'Symlink fixture paths are not supported.')
    if request['action'] == 'setup':
        return setup(root, remote=True)
    check(request['action'] == 'verify', 'Unknown smoke action.')
    check(git(root, 'rev-parse', 'HEAD') == request['head'], 'Remote baseline changed.')
    check(git(root, 'branch', '--show-current') == 'smoke/patch', 'Unexpected branch.')
    binary = root / 'tool.bin'
    check(binary.read_bytes() == bytes(range(256)) and binary.stat().st_mode & 0o100,
          'Unexpected executable patch contents or mode.')
    for name, content in {
        'local-commit.txt': 'unpublished\n',
        'source.txt': 'local updated source\n',
        'space and\nnewline.txt': 'new source\n',
        'staged-new.txt': 'staged source\n',
        'out/preserved.bin': 'remote artifact\n',
        '.pi/settings.json': 'remote metadata\n',
        '.git/smoke-marker': 'remote git metadata\n',
    }.items():
        check((root / name).read_text() == content, f'Unexpected remote contents: {name!r}')
    for name in ('staged-delete.txt', 'unstaged-delete.txt', 'remote notes.txt', 'out/local.bin'):
        check(not (root / name).exists(), f'Unexpected remote path: {name!r}')
    saved = request['existing_stashes']
    check(git(root, 'stash', 'list', '--format=%H') == saved, 'Existing stashes changed.')
    check(git(root, 'show', saved + ':source.txt') == 'existing saved work',
          'Existing stash content changed.')
    directory = Path(request['command_dir'])
    check((directory / 'results/smoke-result.txt').read_text() == 'smoke-ok\n', 'Missing durable result.')
    record = json.loads((directory / 'run.json').read_text())
    check(record['exit_code'] == 0, 'Missing durable command status.')
    check('Remote smoke command succeeded.' in (directory / 'logs/command.log').read_text(),
          'Missing durable command log.')
    check((directory / 'summary.md').is_file(), 'Missing durable summary.')
    return {'root': str(root), 'head': git(root, 'rev-parse', 'HEAD'),
            'existing_stashes': saved, 'status': git(root, 'status', '--short'),
            'artifact': str(directory / 'results/smoke-result.txt')}


def remote(action, relative, **fields):
    source = Path(__file__).read_text()
    command = 'exec python3 -c ' + shlex.quote(source) + ' --remote'
    completed = subprocess.run(['ssh', '-o', 'BatchMode=yes', 'work',
                                'bash -lc ' + shlex.quote(command)],
                               input=json.dumps(dict(action=action, relative=relative, **fields)),
                               text=True, stdout=subprocess.PIPE, check=True)
    return json.loads(completed.stdout)


def invoke(runner, *args, expected=0):
    result = subprocess.run([sys.executable, '-B', str(runner), *args],
                            stdout=subprocess.PIPE, text=True)
    print(result.stdout, end='', flush=True)
    check(result.returncode == expected,
          f'Unexpected {args[0]} exit code: {result.returncode}, expected {expected}')
    return result.stdout


def smoke():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--confirm-work', action='store_true', required=True,
                        help='Explicitly allow real SSH and isolated fixture creation on work')
    parser.parse_args()
    base = Path.home() / PREFIX
    base.mkdir(parents=True, exist_ok=True)
    fixture = Path(tempfile.mkdtemp(prefix='smoke-', dir=base))
    root = fixture / 'ets_runtime'
    relative = root.relative_to(Path.home()).as_posix()
    print('Local fixture: ' + str(root), flush=True)
    local = setup(root)
    distant = remote('setup', relative)
    print('Remote fixture: ' + distant['root'], flush=True)
    check(local['head'] == distant['head'], 'Fixture commit IDs differ; no source will be synced.')
    git(root, 'switch', '-c', 'smoke/patch')
    put(root, 'local-commit.txt', 'unpublished\n')
    git(root, 'add', 'local-commit.txt')
    git(root, 'commit', '-m', 'Local smoke commit')
    binary = root / 'tool.bin'
    binary.write_bytes(bytes(range(256)))
    binary.chmod(0o755)
    put(root, 'source.txt', 'local updated source\n')
    put(root, 'space and\nnewline.txt', 'new source\n')
    put(root, 'staged-new.txt', 'staged source\n')
    git(root, 'add', '--', 'staged-new.txt')
    git(root, 'rm', '--', 'staged-delete.txt')
    (root / 'unstaged-delete.txt').unlink()
    put(root, 'out/local.bin', 'ignored local artifact\n')
    put(root, '.pi/settings.json', 'local metadata\n')
    runner = Path(__file__).resolve().parents[1] / 'scripts/remote_build.py'
    output = invoke(runner, 'prepare', '--repo', str(root))
    sessions = [line.removeprefix('Session: ') for line in output.splitlines()
                if line.startswith('Session: ')]
    check(len(sessions) == 1, 'Missing session path.')
    session = Path(sessions[0])
    state = json.loads((session / 'run.json').read_text())
    reviewed = {json.loads(name): kind for kind, name in
                (row.split('\t', 1) for row in state['preview'].splitlines())}
    check(reviewed == {'source.txt': 'M', 'space and\nnewline.txt': 'A', 'staged-new.txt': 'A',
                       'local-commit.txt': 'A', 'tool.bin': 'A', 'staged-delete.txt': 'D',
                       'unstaged-delete.txt': 'D'}, 'Unexpected fixture preview: ' + repr(reviewed))
    check(state['discards'][0]['phase'] == 'completed', 'Discard was not recorded.')
    print('Reviewed expected source changes and two deletions.', flush=True)
    invoke(runner, 'apply', '--session', str(session))
    invoke(runner, 'run', '--session', str(session), '--command',
           'test "$(cat source.txt)" = "local updated source" && '
           'printf "smoke-ok\\n" > "$ARK_RESULTS_DIR/smoke-result.txt" && '
           'printf "Remote smoke command succeeded.\\n"')
    invoke(runner, 'run', '--session', str(session), '--command', 'exit 7', expected=7)
    final = json.loads((session / 'run.json').read_text())
    check(final['phase'] == 'applied', 'Command failure invalidated the applied patch.')
    check([entry['exit_code'] for entry in final['commands']] == [0, 7], 'Wrong command results.')
    check(final['ark_sync'] == 'skipped', 'Unexpected automatic dependency sync.')
    verification = remote('verify', relative, head=local['head'], existing_stashes=distant['existing_stashes'],
                          command_dir=final['commands'][0]['remote_command_dir'])
    report = {'result': 'passed', 'local_fixture': str(root), 'session': str(session),
              **verification, 'command_exit_codes': [0, 7], 'ark_sync': 'skipped'}
    (session / 'results/smoke-report.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, indent=2), flush=True)
    print('Smoke passed. Isolated fixtures, existing stashes and logs are retained for inspection.', flush=True)


if __name__ == '__main__':
    try:
        if sys.argv[1:] == ['--remote']:
            print(json.dumps(remote_action(json.load(sys.stdin))), flush=True)
        else:
            smoke()
    except Exception as exc:
        print('Smoke failed: ' + str(exc), file=sys.stderr, flush=True)
        sys.exit(1)
