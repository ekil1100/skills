#!/usr/bin/env python3
"""Fixed remote worker; also imported locally for identical safety checks."""
import base64
from contextlib import contextmanager
from datetime import datetime, timezone
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid

PROTECTED = {'.git', '.agent', '.agents', '.pi', '.claude', 'CLAUDE.local.md'}


def timestamp():
    return datetime.now(timezone.utc).isoformat()


def history_root():
    value = os.environ.get('XDG_STATE_HOME')
    root = Path(value) if value else Path.home() / '.local' / 'state'
    if not root.is_absolute():
        raise RuntimeError('XDG_STATE_HOME must be an absolute persistent path.')
    return root / 'ark-runtime' / 'runs'


def checkout_id(relative):
    label = re.sub(r'[^A-Za-z0-9_-]', '-', Path(relative).name)[:32] or 'checkout'
    return label + '-' + hashlib.sha256(os.fsencode(relative)).hexdigest()[:12]


def create_history(relative, head):
    name = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    run_id = f'{name}-{head[:12]}-{uuid.uuid4().hex[:8]}'
    directory = history_root() / checkout_id(relative) / run_id
    directory.mkdir(parents=True, mode=0o700)
    (directory / 'logs').mkdir()
    (directory / 'results').mkdir()
    return directory


def save_run(directory, state):
    state['updated_at'] = timestamp()
    temporary = directory / 'run.json.tmp'
    temporary.write_text(json.dumps(state, ensure_ascii=True, indent=2) + '\n')
    temporary.replace(directory / 'run.json')
    # This index is derived from run.json; raw logs and older commands are never replaced.
    lines = ['# 运行记录', '', f'- 状态：{state.get("phase", "unknown")}',
             f'- 运行 ID：`{state.get("run_id", directory.name)}`',
             f'- 主机：`{state.get("host", socket.gethostname())}`',
             f'- 源码目录：`{state.get("root", "unknown")}`',
             f'- 开始时间：{state.get("started_at", "unknown")}',
             f'- 结束时间：{state.get("ended_at") or "尚未记录"}',
             '- 元数据：[run.json](run.json)', '- 日志目录：[logs/](logs/)',
             '- 原始结果：[results/](results/)', '']
    if 'command' in state:
        lines += ['## 命令', '', '```sh', state['command'], '```',
                  f'退出码：{state.get("exit_code")}', '']
    if state.get('error'):
        lines += ['## 错误', '', state['error'], '']
    if state.get('remote_history'):
        lines += ['## 远端记录', '', '`work:' + state['remote_history'] + '`', '']
    if state.get('commands'):
        lines += ['## 命令历史', '']
        for entry in state['commands']:
            number = entry['number']
            lines.append(f'- [{number:04d}](commands/{number:04d}/summary.md)：'
                         f'{entry.get("phase", "见命令记录")}，退出码 {entry.get("exit_code")}')
    if state.get('legacy_source'):
        lines += ['## 历史归档', '', '原记录：`' + state['legacy_source'] + '`；原文件保存在 `legacy/`，未删除源记录。']
    summary = directory / 'summary.md.tmp'
    summary.write_text('\n'.join(lines) + '\n')
    summary.replace(directory / 'summary.md')


class HistoryWriteError(RuntimeError):
    pass


def write_all(stream, data):
    offset = 0
    while offset < len(data):
        count = stream.write(data[offset:])
        if not count:
            raise OSError('No progress writing durable log.')
        offset += count
    stream.flush()


def display_output(stream, data):
    # Console forwarding is best-effort; the durable log is written separately.
    try:
        descriptor = stream.fileno()
    except (AttributeError, OSError, ValueError):
        descriptor = None
    if not isinstance(descriptor, int):
        try:
            stream.write(data)
            stream.flush()
        except (BrokenPipeError, OSError):
            pass
        return
    blocking = None
    try:
        blocking = os.get_blocking(descriptor)
        os.set_blocking(descriptor, False)
        offset = 0
        while offset < len(data):
            count = os.write(descriptor, data[offset:])
            if not count:
                break
            offset += count
    except OSError:
        pass
    finally:
        if blocking is not None:
            try:
                os.set_blocking(descriptor, blocking)
            except OSError:
                pass


def stop_command(process, thread, finished):
    # The command owns a separate session. Never signal the recorder's group.
    previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        deadline = time.monotonic() + 5
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            pass
        if thread and thread.ident is not None:
            finished.wait(timeout=max(0, deadline - time.monotonic()))
        # The leader may already be gone while descendants still own the pipe.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()
        if thread and thread.ident is not None:
            finished.wait()
            thread.join()
    finally:
        signal.signal(signal.SIGINT, previous)


def execute_recorded(root, directory, text, metadata, qemu=False):
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    (directory / 'logs').mkdir(exist_ok=True)
    (directory / 'results' / 'tmp').mkdir(parents=True, exist_ok=True)
    logfile = directory / 'logs' / 'command.log'
    # Exclusive creation prevents accidentally replaying a command into an old record.
    with logfile.open('xb', buffering=0) as output:
        record = {**metadata, 'root': str(root), 'host': socket.gethostname(),
                  'command': text, 'qemu': qemu, 'started_at': timestamp(),
                  'ended_at': None, 'phase': 'running', 'exit_code': None,
                  'log_path': str(logfile), 'results_dir': str(directory / 'results')}
        save_run(directory, record)
        setup = ('cd -- "$1" || exit;\n'
                 'export ARK_RUN_DIR="$2" ARK_RESULTS_DIR="$2/results" TMPDIR="$2/results/tmp"\n')
        if qemu:
            setup += (
                'ark_qemu_binary=$(command -v qemu-aarch64-static || command -v qemu-aarch64) || {\n'
                '  printf "%s\\n" "Error: qemu-aarch64-static or qemu-aarch64 is required." >&2\n'
                '  exit 127\n'
                '}\n'
                'printf "QEMU preflight: %s\\n" "$ark_qemu_binary"\n'
                '"$ark_qemu_binary" --version || exit $?\n')
        errors = []
        finished = threading.Event()
        def stream():
            sink_failed = False
            try:
                while True:
                    chunk = process.stdout.read1(8192)
                    if not chunk:
                        break
                    if not sink_failed:
                        try:
                            write_all(output, chunk)
                        except OSError as exc:
                            sink_failed = True
                            errors.append('Command log write failed: ' + str(exc))
                    try:
                        display_output(sys.stderr.buffer, chunk)
                    except HistoryWriteError as exc:
                        if not errors:
                            errors.append(str(exc))
                    except (BrokenPipeError, OSError):
                        # Display/SSH failure is distinct from the durable sink above.
                        pass
            except Exception as exc:
                errors.append('Command output capture failed: ' + str(exc))
            finally:
                try:
                    process.stdout.close()
                finally:
                    finished.set()
        process = None
        thread = None
        try:
            process = subprocess.Popen(['bash', '-lc', setup + text, 'ark-run',
                                        str(root), str(directory)], stdout=subprocess.PIPE,
                                       stderr=subprocess.STDOUT, start_new_session=True)
            thread = threading.Thread(target=stream, daemon=True)
            thread.start()
            record['pid'] = process.pid
            save_run(directory, record)
            code = process.wait()
            # Interrupted Thread.join() can misreport a live capture thread as stopped.
            finished.wait()
            thread.join()
            record.update(exit_code=code, phase='passed' if code == 0 else 'failed')
        except BaseException as exc:
            if process is not None:
                stop_command(process, thread, finished)
                record['exit_code'] = process.returncode
            record.update(phase='interrupted' if isinstance(exc, KeyboardInterrupt) else 'failed',
                          error=str(exc) or 'Interrupted; task state requires inspection.')
            raise
        finally:
            if process and process.stdout:
                process.stdout.close()
            if errors:
                record.update(phase='recording-failed', recording_error='; '.join(errors),
                              error='; '.join(errors))
            record['ended_at'] = timestamp()
            save_run(directory, record)
    return record


def command(argv, cwd=None, data=None, allowed=(0,), env=None):
    result = subprocess.run(argv, cwd=cwd, env=env, input=data, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE)
    if result.returncode not in allowed:
        raise RuntimeError(f"Command failed ({result.returncode}): {argv!r}\n"
                           + os.fsdecode(result.stderr))
    return result.stdout


def git(root, *args, data=None, allowed=(0,), env=None):
    return command(['git', *args], root, data, allowed, env)


def decode(data):
    return os.fsdecode(data)


def safe_path(root, name):
    parts = name.split('/')
    if not name or any(p in ('', '.', '..') for p in parts) or name.startswith('/'):
        raise RuntimeError(f"Unsafe relative path: {name!r}")
    current = root
    for part in parts[:-1]:
        current = current / part
        if current.is_symlink() or (current.exists() and not current.is_dir()):
            raise RuntimeError(f"Unsafe path parent: {str(current)!r}")
    return root / name


def protected(name):
    return name.split('/')[0] in PROTECTED


def validate_index(root):
    for row in git(root, 'ls-files', '-v', '--stage', '-z').split(b'\0'):
        if not row:
            continue
        flag, mode, _, stage = row.split(b'\t', 1)[0].split()
        if flag == b'S' or flag.islower():
            raise RuntimeError('Sparse checkout and assume-unchanged entries are not supported.')
        if stage != b'0':
            raise RuntimeError('Unmerged index entries are not supported.')
        if mode == b'160000':
            raise RuntimeError('Submodules are not supported.')


# Let Git scan index metadata, and read file contents only for source deltas.
SOURCE = ['--', '.', *(':(top,exclude,literal)' + name for name in sorted(PROTECTED))]
STAT_OPTIONS = ['-c', 'core.trustctime=true', '-c', 'core.checkStat=default',
                '-c', 'core.fsmonitor=false', '-c', 'core.fileMode=true', '-c', 'core.ignoreStat=false']


def split_paths(data):
    return [decode(path) for path in data.split(b'\0') if path]


def validate_tree(root, head):
    # Index validation covers gitlinks still present. Look for gitlinks removed
    # or replaced since this base without enumerating the entire commit tree.
    delta = git(root, 'diff', '--cached', '--raw', '--no-renames', '--ignore-submodules=none', '-z', head)
    if any(row.startswith(b':160000 ') for row in delta.split(b'\0')[::2]):
        raise RuntimeError('Submodules are not supported.')


def index_digest(root, base='HEAD', env=None):
    delta = git(root, 'diff', '--cached', '--raw', '--no-abbrev', '--no-renames',
                '-O/dev/null', '-z', base, *SOURCE, env=env)
    return hashlib.sha256(delta).hexdigest()


def changed_paths(root):
    staged = git(root, 'diff', '--cached', '--name-only', '--no-renames', '-z', 'HEAD', *SOURCE)
    unstaged = git(root, *STAT_OPTIONS, 'diff', '--name-only', '--no-renames', '-z', *SOURCE)
    untracked = git(root, 'ls-files', '--others', '--exclude-standard', '-z', *SOURCE)
    return split_paths(staged), split_paths(unstaged), split_paths(untracked)


def check_relaxed_stat_cache(root):
    trust_ctime = git(root, 'config', '--bool', '--get', 'core.trustctime', allowed=(0, 1)).strip()
    check_stat = git(root, 'config', '--get', 'core.checkStat', allowed=(0, 1)).strip().lower()
    if trust_ctime != b'false' and check_stat != b'minimal':
        return
    # A checkout explicitly configured to ignore stat changes needs an uncached
    # comparison. Reuse its blob IDs in a private index with no cached stats.
    with tempfile.TemporaryDirectory() as scratch:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(scratch) / 'index'))
        entries = git(root, 'ls-files', '--stage', '-z')
        git(root, 'update-index', '-z', '--index-info', data=entries, env=env)
        actual = git(root, *STAT_OPTIONS, 'diff', '--name-only', '--no-renames', '-z', *SOURCE, env=env)
    ordinary = git(root, 'diff', '--name-only', '--no-renames', '-z', *SOURCE)
    hidden = set(split_paths(actual)) - set(split_paths(ordinary))
    if hidden:
        raise RuntimeError(f'Git did not report changed tracked content: {sorted(hidden)!r}')


def fingerprint(root, names):
    records = []
    for name in names:
        path = safe_path(root, name)
        try:
            info = path.lstat()
        except FileNotFoundError:
            records.append([name, 'missing'])
            continue
        if stat.S_ISLNK(info.st_mode):
            records.append([name, 'link', os.readlink(path)])
        elif stat.S_ISREG(info.st_mode):
            digest = hashlib.sha256()
            with path.open('rb') as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                    digest.update(chunk)
            records.append([name, 'file', stat.S_IMODE(info.st_mode), digest.hexdigest()])
        else:
            raise RuntimeError(f"Directories and special files are not supported: {name!r}")
    return records


def source_status(root):
    return git(root, *STAT_OPTIONS, 'status', '--porcelain=v1', '-z', '--untracked-files=all', *SOURCE)


def snapshot(root, names=()):
    validate_index(root)
    staged, unstaged, untracked = changed_paths(root)
    check_relaxed_stat_cache(root)
    names = sorted(set(names).union(staged, unstaged, untracked))
    return {'head': decode(git(root, 'rev-parse', 'HEAD')).strip(),
            'branch': decode(git(root, 'branch', '--show-current')).strip(),
            'paths': names, 'files': fingerprint(root, names),
            'status': decode(source_status(root)), 'index': index_digest(root)}


def info(root):
    return {'branch': decode(git(root, 'branch', '--show-current')).strip() or '(detached)',
            'head': decode(git(root, 'rev-parse', 'HEAD')).strip(),
            'status': decode(git(root, 'status', '--short', '--untracked-files=all'))}


def discard(root):
    validate_tree(root, 'HEAD')
    expected = snapshot(root)
    before = info(root)
    staged, unstaged, untracked = changed_paths(root)
    restore = sorted(set(staged + unstaged))
    check_ignored(root, restore)
    result = {'before': before, 'phase': 'started',
              'tracked': restore, 'untracked': untracked,
              'changed': bool(restore or untracked)}
    print('Discard remote changes: ' + json.dumps(result), file=sys.stderr, flush=True)
    try:
        if snapshot(root) != expected or info(root) != before:
            raise RuntimeError('Remote changed before discard; prepare again.')
        if result['changed']:
            # Only listed non-ignored files are removed; never recurse into a
            # directory or use clean -x/reset --hard, which can erase artifacts.
            for name in untracked:
                path = safe_path(root, name)
                path.unlink()
                parent = path.parent
                while parent != root and not protected(parent.relative_to(root).as_posix()):
                    try:
                        parent.rmdir()
                    except OSError as exc:
                        if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                            raise
                        break
                    parent = parent.parent
            if restore:
                git(root, '--literal-pathspecs', 'restore', '--source=HEAD',
                    '--staged', '--worktree', '--pathspec-from-file=-',
                    '--pathspec-file-nul',
                    data=b''.join(os.fsencode(n) + b'\0' for n in restore))
        if source_status(root):
            raise RuntimeError('Remote worktree is not clean after discard.')
        result['phase'] = 'completed'
    except BaseException as exc:
        result.update(phase='failed', error=str(exc))
        exc.discard_record = result
        raise
    finally:
        print('Discard result: ' + json.dumps(result), file=sys.stderr, flush=True)
    return result


def check_ignored(root, names):
    # Check all listed existing destinations, including unchanged ones, conservatively.
    existing = [name for name in names if os.path.lexists(safe_path(root, name))]
    if existing:
        ignored = git(root, 'check-ignore', '--stdin', '-z',
                      data=b''.join(b'./' + os.fsencode(n) + b'\0' for n in existing), allowed=(0, 1))
        if ignored:
            raise RuntimeError('Remote ignored destination conflict: ' + repr(decode(ignored)))


def dependencies(root):
    base = root.parent.parent
    candidates = [base / 'build']
    for folder in ('arkcompiler', 'third_party'):
        parent = base / folder
        if parent.is_dir():
            candidates.extend(p for p in parent.iterdir() if p.is_dir() and not p.is_symlink())
    result = {}
    for path in sorted(set(candidates)):
        if path == root or not path.is_dir():
            continue
        top = git(path, 'rev-parse', '--show-toplevel', allowed=(0, 128)).strip()
        if top and Path(decode(top)).resolve() == path.resolve():
            result[str(path)] = info(path)
    return result


def mapped_root(relative):
    home = Path.home().resolve()
    path = safe_path(home, relative)
    if path.is_symlink() or not path.is_dir():
        raise RuntimeError('Remote repository path is missing or is a symlink.')
    if path.name != 'ets_runtime' or path.resolve() != path:
        raise RuntimeError('Expected a non-symlink ets_runtime repository under HOME.')
    if Path(decode(git(path, 'rev-parse', '--show-toplevel')).strip()).resolve() != path:
        raise RuntimeError('Remote path is not a repository root.')
    return path


def switch_branch(root, request):
    branch = request['branch']
    git(root, 'check-ref-format', '--branch', branch)
    ref = 'refs/heads/' + branch
    tip = decode(git(root, 'show-ref', '--verify', '--hash', ref, allowed=(0, 128))).strip()
    if tip != request['existing_tip']:
        raise RuntimeError('Remote branch changed during preparation.')
    base = request['base']
    validate_tree(root, base)
    if source_status(root):
        raise RuntimeError('Remote changed during alignment; prepare again.')
    if git(root, 'diff-tree', '--no-commit-id', '--name-only', '-r', '--no-renames', '-z',
           'HEAD', base, '--', *(':(top,literal)' + name for name in sorted(PROTECTED))):
        raise RuntimeError('Target commit changes protected metadata; alignment stopped.')
    if not tip:
        git(root, 'switch', '--no-overwrite-ignore', '--no-track', '-c', branch, base)
    elif decode(git(root, 'branch', '--show-current')).strip() != branch:
        git(root, 'switch', '--no-overwrite-ignore', '--no-guess', '--', branch)
    aligned = info(root)
    if aligned['head'] != base or aligned['branch'] != branch:
        raise RuntimeError('Remote branch alignment failed.')
    return aligned


def lock_path(root):
    return Path.home() / '.cache' / 'ets-runtime-remote-build' / (
        hashlib.sha256(os.fsencode(str(root))).hexdigest() + '.flock')


def check_legacy_idle(root):
    # The old marker contains only a random token. A legacy worker can spend
    # most of its time outside the checkout, including while waiting for Git.
    checkout = os.fsencode(root)
    checkout_key = checkout_id(root.relative_to(Path.home().resolve()).as_posix())
    history = os.fsencode(f'/ark-runtime/runs/{checkout_key}/')
    for process in Path('/proc').iterdir():
        if not process.name.isdecimal() or int(process.name) == os.getpid():
            continue
        try:
            if process.stat().st_uid != os.geteuid():
                continue
            cwd = os.readlink(process / 'cwd')
            args = (process / 'cmdline').read_bytes().split(b'\0')
            env = (process / 'environ').read_bytes().split(b'\0')
        except (FileNotFoundError, ProcessLookupError):
            continue
        except PermissionError as exc:
            raise RuntimeError(f'Cannot establish idle legacy lock: {process}') from exc
        # Old rsync --protect-args sends its destination over stdin. A
        # receiver outside the checkout can still be about to write there.
        rsync_server = os.path.basename(args[0]) == b'rsync' and b'--server' in args
        legacy_worker = (len(args) > 2 and os.path.basename(args[0]).startswith(b'python')
                         and args[1] == b'-c' and b'\n            lock.mkdir(mode=0o700)\n' in args[2])
        if (Path(cwd).is_relative_to(root) or legacy_worker or rsync_server
                or any(arg == checkout or arg.startswith(checkout + b'/') for arg in args)
                or any(item.startswith(b'ARK_RUN_DIR=') and history in item for item in env)):
            raise RuntimeError(f'Remote operation locked by a possible legacy task (PID {process.name}).')


def migrate_legacy_lock(directory, root):
    # Retire the old token before the final process check. A worker which
    # already read it can finish, but subsequent legacy workers cannot enter.
    directory.mkdir(mode=0o700, exist_ok=True)
    if not stat.S_ISDIR(directory.lstat().st_mode):
        raise RuntimeError(f'Unexpected legacy lock path: {directory}')
    owner = directory / 'owner'
    retiring = directory / 'legacy-owner'
    try:
        # Fence a legacy client interrupted between mkdir and write_text.
        owner.mkdir(mode=0o700)
    except FileExistsError:
        kind = owner.lstat().st_mode
        if stat.S_ISREG(kind):
            check_legacy_idle(root)
            owner.rename(retiring)
            owner.mkdir(mode=0o700)
        elif not stat.S_ISDIR(kind):
            raise RuntimeError(f'Unexpected legacy lock marker: {owner}')
    if retiring.exists():
        check_legacy_idle(root)
        retiring.unlink()


def take_lock(fd, path):
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise RuntimeError(f'Remote operation locked: {path}') from None


@contextmanager
def repository_lock(root, action, token):
    directory = lock_path(root)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Keep both inodes permanently. Removing a flocked inode can admit two
    # owners through different file descriptions under the same pathname.
    transaction = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open('operation', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=transaction)
        with os.fdopen(fd, 'r+b', buffering=0) as operation:
            if action == 'lock':
                take_lock(operation, directory)
                take_lock(transaction, directory)
                migrate_legacy_lock(directory.with_suffix('.lock'), root)
                operation.truncate(0)
                write_all(operation, token.encode())
                operation.close()  # Admit requests while retaining the transaction flock.
            else:
                fcntl.flock(operation, fcntl.LOCK_EX)
                if operation.read() != token.encode():
                    raise RuntimeError('Remote operation lock is not owned by this invocation.')
                # Admission is serialized with owner replacement by the operation
                # flock. A matching token alone could belong to a dead owner.
                try:
                    fcntl.flock(transaction, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    pass
                else:
                    raise RuntimeError('Remote lock owner disconnected.')
            yield
    finally:
        os.close(transaction)


def worker(request, root):
    action = request['action']
    if action == 'lock':
        return {'root': str(root), 'lock': str(lock_path(root))}
    if action == 'inspect':
        branch = request.get('branch')
        tip = decode(git(root, 'show-ref', '--verify', '--hash', 'refs/heads/' + branch,
                         allowed=(0, 128))).strip() if branch else ''
        return {'info': info(root), 'dependencies': dependencies(root), 'branch_tip': tip}
    if action == 'discard':
        return discard(root)
    if action == 'shared_base':
        candidates = request['candidates']
        objects = git(root, 'cat-file', '--batch-check=%(objectname) %(objecttype)',
                      data=''.join(oid + '\n' for oid in candidates).encode()).splitlines()
        return {'base': next((oid for oid, result in zip(candidates, objects)
                              if result == (oid + ' commit').encode()), None)}
    if action == 'align':
        return switch_branch(root, request)
    if action == 'snapshot':
        if request.get('check_ignored', True):
            check_ignored(root, request['paths'])
        return snapshot(root, request['paths'])
    if action == 'patch':
        names = request['paths']
        check_ignored(root, names)
        if snapshot(root, names) != request['expected']:
            raise RuntimeError('Remote source changed after review.')
        patch = base64.b64decode(request['patch'], validate=True)
        if patch:
            stats = git(root, 'apply', '--numstat', '-z', '-', data=patch)
            touched = [row.split('\t', 2)[2] for row in split_paths(stats)]
            if set(touched) != set(names) or any(protected(name) for name in touched):
                raise RuntimeError('Patch paths differ from the reviewed source paths.')
            git(root, *STAT_OPTIONS, 'apply', '--index', '--whitespace=nowarn', '-', data=patch)
        after = snapshot(root, names)
        _, unstaged, untracked = changed_paths(root)
        if (after['index'] != request['target_index'] or unstaged or untracked
                or after['head'] != request['expected']['head']
                or after['branch'] != request['expected']['branch']):
            raise RuntimeError('Remote source differs from the reviewed patch after apply.')
        return after
    if action == 'run':
        if snapshot(root, request['expected']['paths']) != request['expected']:
            raise RuntimeError('Remote source changed before command execution.')
        number = request['number']
        if type(number) is not int or number < 1:
            raise RuntimeError('Invalid command number.')
        directory = remote_history(request) / 'commands' / f'{number:04d}'
        directory.mkdir(parents=True, mode=0o700, exist_ok=False)
        # The command is explicitly supplied by the caller, never loaded as executable state.
        result = execute_recorded(root, directory, request['command'],
                                  {'version': 2, 'run_id': request['run_id'], 'number': number,
                                   'source': request['expected'], 'dependencies': dependencies(root)},
                                  qemu=request.get('qemu', False))
        return {'exit_code': result['exit_code'], 'info': info(root),
                'dependencies': result['dependencies'], 'remote_command_dir': str(directory),
                'started_at': result['started_at'], 'ended_at': result['ended_at'],
                'recording_error': result.get('recording_error')}
    raise RuntimeError(f'Unknown remote action: {action}')


def remote_history(request):
    run_id = request['run_id']
    if not isinstance(run_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', run_id):
        raise RuntimeError('Invalid run ID.')
    return history_root() / checkout_id(request['relative']) / run_id


class LoggedStderr:
    def __init__(self, original, log):
        self.original, self.log = original, log
        self.buffer = self

    def write(self, value):
        data = value.encode(errors='backslashreplace') if isinstance(value, str) else value
        try:
            write_all(self.log, data)
        except OSError as exc:
            raise HistoryWriteError('Remote operation log write failed: ' + str(exc)) from exc
        display_output(self.original.buffer, data)
        return len(value)

    def flush(self):
        self.log.flush()


def dispatch(request, root):
    directory = remote_history(request)
    directory.parent.mkdir(parents=True, exist_ok=True)
    created = False
    try:
        directory.mkdir(mode=0o700)
        created = True
    except FileExistsError:
        details = directory.lstat()
        if (not stat.S_ISDIR(details.st_mode) or stat.S_IMODE(details.st_mode) & 0o077
                or details.st_uid != os.geteuid()):
            raise RuntimeError('Remote history directory must be a private owned directory, not a symlink.')
    manifest = directory / 'run.json'
    expected = {'version': 2, 'kind': 'remote-session', 'run_id': request['run_id'],
                'relative': request['relative'], 'root': str(Path.home() / request['relative']),
                'head': request.get('baseline')}
    if created:
        state = {**expected, 'host': socket.gethostname(), 'started_at': timestamp(), 'commands': []}
    else:
        if manifest.is_symlink() or not manifest.is_file():
            raise RuntimeError('Remote history manifest is missing or unsafe.')
        state = json.loads(manifest.read_text())
        if any(state.get(key) != value for key, value in expected.items()):
            raise RuntimeError('Remote history identity does not match this session.')
    for name in ('logs', 'results'):
        child = directory / name
        child.mkdir(mode=0o700, exist_ok=True)
        if child.is_symlink() or not child.is_dir():
            raise RuntimeError('Unsafe remote history subdirectory.')
    if (directory / 'logs' / 'operations.log').is_symlink():
        raise RuntimeError('Unsafe remote operation log.')
    state.update(last_action=request['action'], phase='running')
    save_run(directory, state)
    previous = sys.stderr
    with (directory / 'logs' / 'operations.log').open('ab', buffering=0) as log:
        sys.stderr = LoggedStderr(previous, log)
        try:
            print(f'{timestamp()} {request["action"]}', file=sys.stderr)
            response = worker(request, root)
            state['phase'] = 'failed' if state.get('error') else 'completed'
            if request['action'] == 'lock':
                response['remote_history'] = str(directory)
            elif request['action'] == 'inspect':
                state['environment'] = response
            elif request['action'] == 'discard':
                state.setdefault('discards', []).append(response)
            elif request['action'] == 'run':
                state['commands'].append({'number': request['number'], **response})
            state['ended_at'] = timestamp()
            save_run(directory, state)
            return response
        except BaseException as exc:
            if hasattr(exc, 'discard_record'):
                state.setdefault('discards', []).append(exc.discard_record)
            state.update(phase='failed', error=str(exc), ended_at=timestamp())
            print('Remote operation failed: ' + str(exc), file=sys.stderr)
            save_run(directory, state)
            raise
        finally:
            sys.stderr = previous


def reply(request, root):
    response = dispatch(request, root)
    print(json.dumps(response, ensure_ascii=True), flush=True)


def wait_child(pid):
    _, status = os.waitpid(pid, 0)
    code = os.waitstatus_to_exitcode(status)
    return code if code >= 0 else 128 - code


def supervise_operation(request, root):
    # SSH can terminate the session leader while a build in its own session
    # continues. The detached supervisor owns a copy of the operation flock.
    # A Linux subreaper also covers grandchildren that close inherited fds,
    # redirect all streams, or survive the death of the recording worker.
    supervisor = os.fork()
    if supervisor:
        return wait_child(supervisor)
    os.setsid()
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    PR_SET_CHILD_SUBREAPER = 36
    if libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    child = os.fork()
    if not child:
        reply(request, root)
        return 0
    code = wait_child(child)
    while True:
        try:
            os.wait()
        except ChildProcessError:
            return code


def main():
    request = json.loads(sys.stdin.buffer.readline())
    root = mapped_root(request['relative'])
    with repository_lock(root, request['action'], request['token']):
        if request['action'] == 'lock':
            reply(request, root)
            sys.stdin.buffer.read()  # EOF when this invocation exits or disconnects.
            return 0
        return supervise_operation(request, root)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (Exception, KeyboardInterrupt) as exc:
        display_output(sys.stderr.buffer,
                       ('Remote operation failed: ' + (str(exc) or 'interrupted') + '\n').encode(errors='backslashreplace'))
        sys.exit(1)
