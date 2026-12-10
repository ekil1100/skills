#!/usr/bin/env python3
"""Prepare, review, apply and run against the fixed SSH host work."""
import argparse
import base64
import hashlib
from contextlib import contextmanager
import fcntl
from itertools import islice
import json
import os
from pathlib import Path
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import uuid

import remote_ops as ops

HOST = 'work'
WORKER = Path(__file__).with_name('remote_ops.py')


def save(directory, state):
    ops.save_run(directory, state)


def patch_base(root, local, original, remote):
    tip = original['branch_tip']
    head = local['head']
    if tip:
        if tip != head and subprocess.run(['git', 'cat-file', '-e', tip + '^{commit}'], cwd=root,
                                          stderr=subprocess.DEVNULL).returncode:
            raise RuntimeError('Remote branch tip is unavailable in the local repository.')
        return tip
    current = original['info']['head']
    if current == head:
        return head
    if not subprocess.run(['git', 'merge-base', '--is-ancestor', current, head], cwd=root,
                          stderr=subprocess.DEVNULL).returncode:
        return remote.request('shared_base', candidates=[head, current])['base']
    # The remote can be on an unpublished sibling branch. Discover a common
    # ancestor by object ID without publishing commits or moving either ref.
    with subprocess.Popen(['git', 'rev-list', head], cwd=root, stdout=subprocess.PIPE) as walk:
        try:
            while batch := list(islice(walk.stdout, 1024)):
                result = remote.request('shared_base', candidates=[line.decode().strip() for line in batch])
                if result['base']:
                    return result['base']
        finally:
            walk.stdout.close()
        if walk.wait():
            raise RuntimeError('Failed to read the local commit history.')
    raise RuntimeError('No shared commit for the named branch.')


def repository_root(value):
    root = Path(ops.decode(ops.git(Path(value), 'rev-parse', '--show-toplevel')).strip())
    home = Path.home().resolve()
    relative = root.relative_to(home).as_posix()
    ops.safe_path(home, relative)
    return root, relative


def local_root(value):
    root, relative = repository_root(value)
    if root.name != 'ets_runtime' or root.resolve() != root:
        raise RuntimeError('Expected a non-symlink ets_runtime repository under HOME.')
    return root, relative


class Remote:
    def __init__(self, directory, state):
        self.directory = directory
        self.state = state
        self.token = None

    @contextmanager
    def _connection(self, action, kwargs, target):
        request = {'action': action,
                   'relative': self.state.get('remote_relative', self.state['relative']),
                   'token': self.token, 'run_id': self.state['run_id'],
                   'baseline': self.state['local']['head'], **kwargs}
        # One JSON line leaves the owner channel open as a lifetime pipe.
        data = (json.dumps(request, ensure_ascii=True) + '\n').encode()
        inner = 'exec python3 -c ' + shlex.quote(WORKER.read_text())
        argv = ['ssh', HOST, 'bash -lc ' + shlex.quote(inner)]
        errors = []
        with target.open('ab', buffering=0) as log:
            process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE)

            def drain():
                try:
                    while chunk := process.stderr.read1(8192):
                        if not errors:
                            try:
                                ops.write_all(log, chunk)
                            except OSError as exc:
                                errors.append('Local remote-output log write failed: ' + str(exc))
                        ops.display_output(sys.stderr.buffer, chunk)
                except Exception as exc:
                    errors.append('Remote output capture failed: ' + str(exc))

            thread = threading.Thread(target=drain, daemon=True)
            thread.start()
            try:
                process.stdin.write(data)
                process.stdin.flush()
                yield process, errors
            except BaseException:
                if process.poll() is None:
                    process.terminate()
                raise
            finally:
                try:
                    process.stdin.close()
                except BrokenPipeError:
                    pass
                process.wait()
                thread.join()
                process.stdout.close()
                process.stderr.close()

    @staticmethod
    def _response(action, output, code, target):
        if code:
            raise RuntimeError(f'Remote {action} failed ({code}); see {target}')
        try:
            return json.loads(output)
        except (ValueError, UnicodeError):
            raise RuntimeError('Invalid remote response; inspect the remote task before retrying.')

    def request(self, action, **kwargs):
        target = self.directory / 'logs' / 'remote.log'
        if action == 'run':
            target = self.directory / 'commands' / f'{kwargs["number"]:04d}' / 'logs' / 'command.log'
        with self._connection(action, kwargs, target) as (process, errors):
            process.stdin.close()
            output = process.stdout.read()
            code = process.wait()
        response = self._response(action, output, code, target)
        if errors:
            if action != 'run':
                raise RuntimeError('; '.join(errors))
            if response.get('recording_error'):
                errors.insert(0, response['recording_error'])
            response['recording_error'] = '; '.join(errors)
        return response

    @contextmanager
    def locked(self):
        self.token = uuid.uuid4().hex
        target = self.directory / 'logs' / 'remote.log'
        with self._connection('lock', {}, target) as (owner, errors):
            line = owner.stdout.readline()
            location = self._response('lock', line, 0 if line else owner.wait(), target)
            self.state.update(remote_root=location['root'], remote_lock=location['lock'],
                              remote_history=location['remote_history'], lock_token=self.token)
            save(self.directory, self.state)
            yield self
        if owner.returncode:
            raise RuntimeError(f'Remote lock owner exited with status {owner.returncode}; see {target}')
        if errors:
            raise RuntimeError('; '.join(errors))


def build_patch(root, directory, base):
    # Copy the real index so staged changes, stat cache and forced additions
    # carry over. Stage only changed worktree paths in this private index.
    index = Path(ops.decode(ops.git(root, 'rev-parse', '--git-path', 'index')).strip())
    with tempfile.TemporaryDirectory(dir=directory) as scratch:
        temporary = Path(scratch) / 'index'
        shutil.copyfile(root / index, temporary)
        env = dict(os.environ, GIT_INDEX_FILE=str(temporary))

        def git(*args, data=None):
            return ops.git(root, *ops.STAT_OPTIONS, *args, data=data, env=env)

        _, unstaged, untracked = ops.changed_paths(root)
        names = sorted(set(unstaged + untracked))
        if names:
            git('--literal-pathspecs', 'add', '-A', '--pathspec-from-file=-', '--pathspec-file-nul',
                data=b''.join(os.fsencode(n) + b'\0' for n in names))
        diff = ['diff', '--cached', '--no-renames', '--no-ext-diff', '--no-textconv']
        patch = git(*diff, '--binary', '--full-index', '--no-color', '--src-prefix=a/',
                    '--dst-prefix=b/', base, *ops.SOURCE)
        records = ops.split_paths(git(*diff, '--name-status', '-z', base, *ops.SOURCE))
        changes = list(zip(records[::2], records[1::2]))
        target_index = ops.index_digest(root, base, env)
    (directory / 'source.patch').write_bytes(patch)
    metadata = {'paths': [name for _, name in changes], 'sha256': hashlib.sha256(patch).hexdigest(),
                'target_index': target_index}
    preview = ''.join(kind + '\t' + json.dumps(name) + '\n' for kind, name in changes)
    return metadata, preview


def unchanged(root, expected):
    if ops.snapshot(root) != expected:
        raise RuntimeError('Local source or index changed; prepare and review again.')


def remote_snapshot(remote, state, check_ignored=True):
    result = remote.request('snapshot', paths=state['patch']['paths'], check_ignored=check_ignored)
    if any(result[key] != state['aligned'][key] for key in ('head', 'branch')):
        raise RuntimeError('Remote HEAD no longer matches the reviewed branch and commit.')
    return result


def prepare(args):
    root, relative = repository_root(args.repo)
    baseline = ops.info(root)
    directory = ops.create_history(relative, baseline['head'])
    print('Session: ' + str(directory), flush=True)
    state = {'version': 2, 'kind': 'remote-session', 'run_id': directory.name,
             'phase': 'preparing', 'root': str(root), 'relative': relative,
             'remote_relative': args.remote_relative if args.remote_relative is not None else relative,
             'host': socket.gethostname(), 'started_at': ops.timestamp(),
             'source': baseline, 'discards': [], 'commands': [], 'ark_sync': 'skipped'}
    save(directory, state)
    try:
        local_root(root)
        ops.validate_tree(root, baseline['head'])
        state['local'] = ops.snapshot(root)
        if not state['local']['branch']:
            raise RuntimeError('Prepare requires a named local branch.')
        save(directory, state)
        with Remote(directory, state).locked() as remote:
            branch = state['local']['branch']
            original = remote.request('inspect', branch=branch)
            state['original'] = original
            save(directory, state)
            base = patch_base(root, state['local'], original, remote)
            state['discards'].append(remote.request('discard'))
            save(directory, state)
            state['aligned'] = remote.request('align', branch=branch, base=base,
                                              existing_tip=original['branch_tip'])
            state['patch'], state['preview'] = build_patch(root, directory, state['aligned']['head'])
            unchanged(root, state['local'])
            state['remote_before'] = remote_snapshot(remote, state)
            if state['remote_before']['status']:
                raise RuntimeError('Remote worktree changed after alignment; prepare again.')
            (directory / 'preview.txt').write_text(state['preview'], errors='surrogateescape')
            state['phase'] = 'prepared'
            save(directory, state)
        print(state['preview'] or 'No source differences.')
        print('Review preview.txt and run.json, then invoke apply with this session.')
    except BaseException as exc:
        state.update(phase='failed', error=str(exc) or 'Interrupted', ended_at=ops.timestamp())
        save(directory, state)
        (directory / 'source.patch').unlink(missing_ok=True)
        raise


def apply(directory, state, remote):
    if state['phase'] != 'prepared':
        raise RuntimeError('Apply requires a prepared, reviewed session.')
    root, _ = local_root(state['root'])
    unchanged(root, state['local'])
    patch = (directory / 'source.patch').read_bytes()
    if (hashlib.sha256(patch).hexdigest() != state['patch']['sha256'] or
            (directory / 'preview.txt').read_bytes() != state['preview'].encode()):
        raise RuntimeError('Reviewed patch or preview changed; prepare and review again.')
    if remote_snapshot(remote, state) != state['remote_before']:
        raise RuntimeError('Remote source changed after review; prepare and review again.')
    state['phase'] = 'applying'
    save(directory, state)
    state['remote_applied'] = remote.request('patch', paths=state['patch']['paths'],
                                            expected=state['remote_before'],
                                            target_index=state['patch']['target_index'],
                                            patch=base64.b64encode(patch).decode('ascii'))
    unchanged(root, state['local'])
    state['phase'] = 'applied'
    save(directory, state)
    (directory / 'source.patch').unlink(missing_ok=True)
    print('Git patch verified. Build/test commands may now run.')


def run(directory, state, remote, args):
    if state['phase'] != 'applied':
        raise RuntimeError('Run requires a successfully applied session.')
    root, _ = local_root(state['root'])
    unchanged(root, state['local'])
    if remote_snapshot(remote, state, check_ignored=False) != state['remote_applied']:
        raise RuntimeError('Remote source changed after apply; prepare and review again.')
    number = len(state['commands']) + 1
    command_dir = directory / 'commands' / f'{number:04d}'
    command_dir.mkdir(parents=True, mode=0o700)
    (command_dir / 'logs').mkdir()
    (command_dir / 'results').mkdir()
    record = {'version': 2, 'number': number, 'run_id': state['run_id'],
              'command': args.command, 'qemu': args.qemu, 'exit_code': None,
              'phase': 'dispatching', 'started_at': ops.timestamp(),
              'root': state['remote_root'], 'host': HOST,
              'remote_history': state['remote_history'] + f'/commands/{number:04d}'}
    state['commands'].append(record)
    state['phase'] = 'running'
    save(directory, state)
    save(command_dir, record)
    try:
        result = remote.request('run', command=args.command, qemu=args.qemu,
                                number=number, expected=state['remote_applied'])
        phase = 'passed' if result['exit_code'] == 0 else 'failed'
        record.update(result, phase='recording-failed' if result.get('recording_error') else phase)
        if result.get('recording_error'):
            record['error'] = result['recording_error']
    except BaseException as exc:
        record.update(phase='unknown', error=str(exc) or 'Interrupted; inspect remote task state.')
        raise
    finally:
        save(command_dir, record)
        save(directory, state)
    state['phase'] = 'applied'
    state['ended_at'] = ops.timestamp()
    save(directory, state)
    print('Remote command history: ' + record['remote_history'])
    print('Command exit code: ' + str(result['exit_code']))
    if result.get('recording_error'):
        print('History recording failed: ' + result['recording_error'], file=sys.stderr)
    return shell_code(result['exit_code']) or (1 if result.get('recording_error') else 0)


def existing(args):
    directory = Path(args.session).resolve()
    with (directory / 'session.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = json.loads((directory / 'run.json').read_text())
        if state.get('version') != 2 or state.get('kind') != 'remote-session':
            raise RuntimeError('Unsupported session format; archive old sessions and prepare a new run.')
        if state['phase'] in ('prepared', 'applied') and 'patch' not in state:
            raise RuntimeError('This session predates patch synchronization; prepare a new run.')
        try:
            expected_phase = 'prepared' if args.action == 'apply' else 'applied'
            if state['phase'] != expected_phase:
                message = ('Apply requires a prepared, reviewed session.' if args.action == 'apply'
                           else 'Run requires a successfully applied session.')
                raise RuntimeError(message)
            with Remote(directory, state).locked() as remote:
                if args.action == 'apply':
                    apply(directory, state, remote)
                    return 0
                return run(directory, state, remote, args)
        except BaseException as exc:
            state.update(phase='failed', error=str(exc) or 'Interrupted', ended_at=ops.timestamp())
            save(directory, state)
            (directory / 'source.patch').unlink(missing_ok=True)
            raise


def shell_code(code):
    return code if code >= 0 else 128 - code


def archive_history():
    base = Path.home() / '.cache' / 'ets-runtime-remote-build'
    archived = set()
    for manifest in ops.history_root().glob('*/*/run.json'):
        state = json.loads(manifest.read_text())
        if state.get('legacy_source'):
            archived.add(state['legacy_source'])
    for source in sorted(base.glob('session-*')):
        if str(source) in archived or source.is_symlink() or not (source / 'state.json').is_file():
            continue
        with (source / 'session.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print('Skipped active legacy session: ' + str(source))
                continue
            old = json.loads((source / 'state.json').read_text())
            if old.get('phase') not in ('applied', 'failed'):
                print('Skipped unfinished legacy session: ' + str(source))
                continue
            if any(path.is_symlink() for path in source.rglob('*')):
                raise RuntimeError('Refusing legacy session containing symlinks: ' + str(source))
            directory = ops.create_history(old['relative'], old['local']['head'])
            shutil.copytree(source, directory / 'legacy')
            for original in source.rglob('*'):
                if original.is_file():
                    copy = directory / 'legacy' / original.relative_to(source)
                    if ops.hashlib.sha256(original.read_bytes()).digest() != ops.hashlib.sha256(copy.read_bytes()).digest():
                        raise RuntimeError('Legacy copy verification failed; source is preserved.')
            state = {'version': 2, 'kind': 'legacy-archive', 'run_id': directory.name,
                     'phase': old['phase'], 'root': old['root'], 'source': old['local'],
                     'started_at': ops.timestamp(), 'ended_at': ops.timestamp(),
                     'legacy_source': str(source), 'host': socket.gethostname()}
            save(directory, state)
            print('Archived: ' + str(source) + ' -> ' + str(directory))
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest='action', required=True)
    prepare_help = ('Directly discard remote source changes (no stash), switch branches, '
                    'and produce a reviewable preview')
    prep = subs.add_parser('prepare', help=prepare_help, description=prepare_help)
    prep.add_argument('--repo', required=True)
    prep.add_argument('--remote-relative', help='Destination repository relative to remote HOME; validated on work')
    subs.add_parser('archive-history', help='Copy completed legacy cache sessions into verified persistent archives')
    for action in ('apply', 'run'):
        sub = subs.add_parser(action)
        sub.add_argument('--session', required=True)
        if action == 'run':
            sub.add_argument('--command', required=True, help='Explicit build/test shell command selected for this task')
            sub.add_argument('--qemu', action='store_true')
    args = parser.parse_args()
    try:
        if args.action == 'prepare':
            prepare(args)
            return 0
        if args.action == 'archive-history':
            return archive_history()
        return existing(args)
    except (Exception, KeyboardInterrupt) as exc:
        print('Stopped: ' + (str(exc) or 'interrupted'), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
