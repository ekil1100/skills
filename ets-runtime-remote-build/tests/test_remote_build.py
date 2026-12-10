"""Offline CLI integration tests using disposable Git repositories and fake SSH.

Run: python3 -B -m unittest discover -s ets-runtime-remote-build/tests -v
"""
import fcntl
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest


RUNNER = Path(__file__).resolve().parents[1] / "scripts" / "remote_build.py"
WORKER = RUNNER.with_name("remote_ops.py")
TOOLS = {name: shutil.which(name) for name in ("git", "bash", "python3")}
PROTECTED = (".agent", ".agents", ".pi", ".claude", "CLAUDE.local.md")


@unittest.skipUnless(all(TOOLS.values()), "git, bash and python3 are required")
class RemoteBuildIntegrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="remote-build-test-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.home = self.base / "local home"
        self.remote_home = self.base / "remote home"
        self.bin = self.base / "bin"
        for path in (self.home, self.remote_home, self.bin):
            path.mkdir()
        self.relative = Path("ohos/tree/arkcompiler/ets_runtime")
        self.local = self.home / self.relative
        self.remote = self.remote_home / self.relative
        self.ssh_log = self.base / "ssh.jsonl"
        self.ark_log = self.base / "ark.jsonl"
        # Ignore host Git configuration, alternate worktrees, SSH overrides,
        # shell startup files and user hooks. Git transport is restricted to files.
        self.env = {
            key: value for key, value in os.environ.items()
            if not key.startswith(("GIT_", "SSH_"))
            and key not in ("BASH_ENV", "ENV", "CDPATH", "SHELLOPTS", "BASHOPTS")
            and not key.startswith("BASH_FUNC_")
        }
        self.env.update({
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.home / ".config"),
            "XDG_CACHE_HOME": str(self.home / ".cache"),
            "XDG_STATE_HOME": str(self.home / ".local" / "state"),
            "PATH": str(self.bin) + os.pathsep + os.environ.get("PATH", os.defpath),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "core.hooksPath",
            "GIT_CONFIG_VALUE_0": os.devnull,
            "GIT_CONFIG_KEY_1": "init.templateDir",
            "GIT_CONFIG_VALUE_1": "",
            "GIT_ALLOW_PROTOCOL": "file",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "Integration Test",
            "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "Integration Test",
            "GIT_COMMITTER_EMAIL": "test@example.invalid",
            "LC_ALL": "C",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONNOUSERSITE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "FAKE_REMOTE_HOME": str(self.remote_home),
            "FAKE_SSH_LOG": str(self.ssh_log),
            "FAKE_ARK_LOG": str(self.ark_log),
        })
        self.make_executable("ssh", """
            import json
            import os
            import shlex
            import subprocess
            import sys

            args = sys.argv[1:]
            if not args or args.pop(0) != 'work':
                sys.exit('Fake SSH only accepts work; real SSH is never invoked.')
            command = shlex.split(args[0]) if len(args) == 1 else args
            if command[:2] != ['bash', '-lc']:
                sys.exit('Unexpected fake SSH command: ' + repr(command))
            with open(os.environ['FAKE_SSH_LOG'], 'a') as log:
                log.write(json.dumps(command) + '\\n')
            os.environ['HOME'] = os.environ['FAKE_REMOTE_HOME']
            os.environ['XDG_CONFIG_HOME'] = os.environ['HOME'] + '/.config'
            os.environ['XDG_CACHE_HOME'] = os.environ['HOME'] + '/.cache'
            os.environ['XDG_STATE_HOME'] = os.environ['HOME'] + '/.local/state'
            os.chdir(os.environ['HOME'])
            if command[:2] == ['bash', '-lc'] and (
                    os.environ.get('FAKE_SSH_BREAK_RUN') or os.environ.get('FAKE_SSH_DROP_RESPONSE')):
                data = sys.stdin.buffer.readline()
                if json.loads(data)['action'] == 'lock':
                    import threading
                    owner = subprocess.Popen(command, stdin=subprocess.PIPE)
                    owner.stdin.write(data)
                    owner.stdin.flush()
                    def close_on_eof():
                        os.read(0, 1)
                        owner.stdin.close()
                    threading.Thread(target=close_on_eof, daemon=True).start()
                    sys.exit(owner.wait())
                if json.loads(data)['action'] == 'run':
                    if os.environ.get('FAKE_SSH_DROP_RESPONSE'):
                        subprocess.run(command, input=data, stdout=subprocess.DEVNULL)
                    sys.exit(255)
                sys.exit(subprocess.run(command, input=data).returncode)
            os.execvpe(command[0], command, os.environ)
        """)
        # The worker starts another bash -lc for run. Strip login mode there as
        # well as in the outer SSH command, otherwise Bash resets temporary HOME.
        self.make_executable("bash", f"""
            import os
            import sys

            args = [('-c' if arg == '-lc' else arg)
                    for arg in sys.argv[1:] if arg != '-l']
            os.execv({TOOLS['bash']!r}, ['bash', *args])
        """)
        self.make_executable("ark", """
            import json
            import os
            import sys

            with open(os.environ['FAKE_ARK_LOG'], 'a') as log:
                log.write(json.dumps({'args': sys.argv[1:], 'cwd': os.getcwd(),
                                      'home': os.environ['HOME']}) + '\\n')
            print('Fake ark: ' + ' '.join(sys.argv[1:]), flush=True)
            sys.exit(23 if sys.argv[1:] == ['build', 'fail'] else 0)
        """)
        self.local.mkdir(parents=True)
        self.git(self.local, "init", "-b", "master")
        self.put(self.local, ".gitignore", "/out/\n" + "".join(
            "/" + name + "\n" for name in PROTECTED))
        for name in ("source.txt", "staged-delete.txt", "unstaged-delete.txt",
                     "delete space\nline.txt", "src/nested.txt", "mode.sh"):
            self.put(self.local, name, "baseline\n")
        self.git(self.local, "add", ".")
        self.git(self.local, "commit", "-m", "Initial fixture")
        self.remote.parent.mkdir(parents=True)
        self.checked([TOOLS["git"], "clone", "--no-local", str(self.local), str(self.remote)])
        self.head = self.git(self.local, "rev-parse", "HEAD").strip()

    def make_executable(self, name, body):
        path = self.bin / name
        path.write_text("#!" + sys.executable + "\n" + textwrap.dedent(body).lstrip())
        path.chmod(0o755)

    def invoke(self, argv, *, data=None, env=None):
        return subprocess.run(
            [str(arg) for arg in argv], cwd=self.home, env=env or self.env,
            input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, timeout=30,
        )

    def checked(self, argv):
        result = self.invoke(argv)
        self.assertEqual(result.returncode, 0, self.diagnostic(result))
        return result.stdout

    def git(self, root, *args):
        self.assertTrue(root.is_relative_to(self.base), "Git must stay in the fixture")
        return self.checked([TOOLS["git"], "-C", root, *args])

    @staticmethod
    def put(root, name, content):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        return path

    @staticmethod
    def diagnostic(result):
        return f"exit={result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"

    def cli(self, action, *, session=None, command=None):
        args = [sys.executable, RUNNER, action]
        args += ["--repo", self.local] if action == "prepare" else ["--session", session]
        if command is not None:
            args += ["--command", command]
        return self.invoke(args)

    def prepare(self, *, succeeds=True, error=None):
        result = self.cli("prepare")
        if succeeds:
            self.assertEqual(result.returncode, 0, self.diagnostic(result))
        else:
            self.assertNotEqual(result.returncode, 0, self.diagnostic(result))
        if error is not None:
            self.assertIn(error, result.stderr, self.diagnostic(result))
        sessions = [line.removeprefix("Session: ") for line in result.stdout.splitlines()
                    if line.startswith("Session: ")]
        session = Path(sessions[0]) if sessions else None
        if succeeds:
            self.assertIsNotNone(session, self.diagnostic(result))
            self.assertEqual(self.state(session)["phase"], "prepared")
            self.assertTrue((session / "preview.txt").is_file())
            self.assertTrue((session / "source.patch").is_file())
        return session

    @staticmethod
    def state(session):
        return json.loads((session / "run.json").read_text())

    @staticmethod
    def records(path):
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def assert_lock_idle(self, state):
        directory = Path(state['remote_lock'])
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with (directory / 'operation').open('rb') as operation:
                fcntl.flock(operation, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)

    def apply(self, session):
        result = self.cli("apply", session=session)
        self.assertEqual(result.returncode, 0, self.diagnostic(result))
        self.assertEqual(self.state(session)["phase"], "applied")
        self.assertFalse((session / "source.patch").exists())

    def assert_run_blocked(self, session):
        marker = self.remote_home / "must-not-run"
        result = self.cli("run", session=session,
                          command="touch " + shlex.quote(str(marker)))
        self.assertNotEqual(result.returncode, 0, self.diagnostic(result))
        self.assertIn("Run requires a successfully applied session", result.stderr)
        self.assertFalse(marker.exists())
        self.assertEqual(self.state(session)["commands"], [])

    def assert_apply_rejected(self, session, error):
        result = self.cli("apply", session=session)
        self.assertNotEqual(result.returncode, 0, self.diagnostic(result))
        self.assertIn(error, result.stderr, self.diagnostic(result))
        self.assertEqual(self.state(session)["phase"], "failed")
        self.assertFalse((session / "source.patch").exists())
        self.assert_run_blocked(session)

    def test_explicit_remote_relative_persists_through_apply_and_run(self):
        destination = self.remote_home / 'ohos/a2/arkcompiler/ets_runtime'
        destination.parent.mkdir(parents=True)
        self.checked([TOOLS['git'], 'clone', '--no-local', str(self.local), str(destination)])
        self.put(self.local, 'source.txt', 'changed\n')
        result = self.invoke([sys.executable, RUNNER, 'prepare', '--repo', self.local,
                              '--remote-relative', 'ohos/a2/arkcompiler/ets_runtime'])
        self.assertEqual(result.returncode, 0, self.diagnostic(result))
        session = Path(next(line.removeprefix('Session: ') for line in result.stdout.splitlines()
                            if line.startswith('Session: ')))
        self.assertEqual(self.state(session)['relative'], self.relative.as_posix())
        self.assertEqual(self.state(session)['remote_root'], str(destination))
        self.apply(session)
        result = self.cli('run', session=session, command='ark build')
        self.assertEqual(result.returncode, 0, self.diagnostic(result))
        self.assertEqual(self.records(self.ark_log)[0]['cwd'], str(destination))
        self.assertEqual((destination / 'source.txt').read_text(), 'changed\n')
        self.assertEqual((self.remote / 'source.txt').read_text(), 'baseline\n')

    def test_explicit_remote_relative_rejects_unsafe_destinations(self):
        symlink = self.remote_home / 'linked'
        symlink.symlink_to(self.remote.parent, target_is_directory=True)
        for destination in ('/tmp/ets_runtime', '../ets_runtime', 'linked/ets_runtime'):
            with self.subTest(destination=destination):
                result = self.invoke([sys.executable, RUNNER, 'prepare', '--repo', self.local,
                                      '--remote-relative', destination])
                self.assertNotEqual(result.returncode, 0, self.diagnostic(result))
        self.assertEqual(self.git(self.remote, 'status', '--porcelain'), '')

    def test_persistent_layout_and_command_histories_do_not_overwrite(self):
        session = self.prepare()
        self.assertTrue(session.is_relative_to(self.home / '.local/state/ark-runtime/runs'))
        self.assertEqual(self.state(session)['run_id'], session.name)
        self.assertTrue((session / 'summary.md').is_file())
        self.assertTrue((session / 'logs').is_dir())
        self.assertTrue((session / 'results').is_dir())
        remote_dir = Path(self.state(session)['remote_history'])
        self.assertEqual(remote_dir.name, session.name)
        self.assertTrue(remote_dir.is_relative_to(self.remote_home / '.local/state/ark-runtime/runs'))
        self.apply(session)
        for value in ('first', 'second'):
            result = self.cli('run', session=session, command=(
                f'printf "{value}\\n"; printf "{value}" > "$ARK_RESULTS_DIR/value.txt"; '
                'printf "%s" "$TMPDIR" > "$ARK_RESULTS_DIR/tmp-path.txt"'))
            self.assertEqual(result.returncode, 0, self.diagnostic(result))
        state = self.state(session)
        for index, value in enumerate(('first', 'second'), 1):
            local_dir = session / 'commands' / f'{index:04d}'
            saved = Path(state['commands'][index - 1]['remote_command_dir'])
            self.assertEqual((saved / 'results/value.txt').read_text(), value)
            self.assertEqual((saved / 'results/tmp-path.txt').read_text(), str(saved / 'results/tmp'))
            self.assertEqual(json.loads((saved / 'run.json').read_text())['exit_code'], 0)
            self.assertIn(value, (saved / 'logs/command.log').read_text())
            self.assertIn(value, (local_dir / 'logs/command.log').read_text())
            self.assertTrue((saved / 'summary.md').is_file())
        self.assertNotEqual(state['commands'][0]['remote_command_dir'], state['commands'][1]['remote_command_dir'])
        self.assertFalse((self.home / '.cache/ets-runtime-remote-build').exists())

    def test_remote_results_survive_lost_ssh_response(self):
        session = self.prepare()
        self.apply(session)
        self.env['FAKE_SSH_DROP_RESPONSE'] = '1'
        result = self.cli('run', session=session, command=(
            'printf "durable-before-disconnect\\n"; '
            'printf "saved" > "$ARK_RESULTS_DIR/result.txt"; exit 7'))
        self.assertNotEqual(result.returncode, 0, self.diagnostic(result))
        self.assertEqual(self.state(session)['phase'], 'failed')
        self.assertEqual(self.state(session)['commands'][0]['phase'], 'unknown')
        saved = Path(self.state(session)['remote_history']) / 'commands/0001'
        self.assertEqual((saved / 'results/result.txt').read_text(), 'saved')
        self.assertIn('durable-before-disconnect', (saved / 'logs/command.log').read_text())
        self.assertEqual(json.loads((saved / 'run.json').read_text())['exit_code'], 7)
        self.assert_lock_idle(self.state(session))

    def test_prepare_uses_custom_local_state_root(self):
        self.env['XDG_STATE_HOME'] = str(self.home / 'custom state')
        session = self.prepare()
        self.assertTrue(session.is_relative_to(self.home / 'custom state/ark-runtime/runs'))
        remote = Path(self.state(session)['remote_history'])
        self.assertTrue(remote.is_relative_to(self.remote_home / '.local/state/ark-runtime/runs'))
        self.assertEqual(remote.name, session.name)

    def test_local_execution_subcommand_is_not_available(self):
        result = self.invoke([sys.executable, RUNNER, 'record', '--repo', self.local,
                              '--command', 'touch must-not-run'])
        self.assertEqual(result.returncode, 2)
        self.assertIn('invalid choice', result.stderr)
        self.assertFalse((self.local / 'must-not-run').exists())
        self.assertEqual(self.records(self.ssh_log), [])

    def test_remote_command_log_is_durable_before_process_exits(self):
        session = self.prepare()
        self.apply(session)
        directory = Path(self.state(session)['remote_history']) / 'commands/0001'
        release = self.remote_home / 'release-command'
        text = ('printf "written-before-exit\\n"; '
                f'while test ! -f {shlex.quote(str(release))}; do sleep 0.02; done')
        process = subprocess.Popen([sys.executable, '-B', str(RUNNER), 'run',
                                    '--session', str(session), '--command', text],
                                   cwd=self.home, env=self.env, text=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            logfile = directory / 'logs/command.log'
            for _ in range(600):
                if logfile.exists() and 'written-before-exit' in logfile.read_text():
                    break
                time.sleep(0.01)
            self.assertIn('written-before-exit', logfile.read_text())
            self.assertIsNone(process.poll())
            self.assertEqual(self.state(directory)['phase'], 'running')
            release.write_text('finish')
            stdout, stderr = process.communicate(timeout=10)
            self.assertEqual(process.returncode, 0, stdout + stderr)
            self.assertEqual(self.state(directory)['phase'], 'passed')
        finally:
            release.touch()
            if process.poll() is None:
                process.communicate(timeout=10)
            process.stdout.close()
            process.stderr.close()

    def test_checkout_ids_distinguish_same_name_and_commit(self):
        other = self.home / 'other/ets_runtime'
        other_remote = self.remote_home / 'other/ets_runtime'
        for root in (other, other_remote):
            root.parent.mkdir()
            self.checked([TOOLS['git'], 'clone', '--no-local', str(self.local), str(root)])
        first = self.cli('prepare')
        second = self.invoke([sys.executable, RUNNER, 'prepare', '--repo', other])
        self.assertEqual(first.returncode, 0, self.diagnostic(first))
        self.assertEqual(second.returncode, 0, self.diagnostic(second))
        paths = [Path(next(line[9:] for line in result.stdout.splitlines() if line.startswith('Session: ')))
                 for result in (first, second)]
        self.assertNotEqual(paths[0].parent, paths[1].parent)

    def test_legacy_archive_copies_verified_history_without_deleting_source(self):
        old = self.home / '.cache/ets-runtime-remote-build/session-old'
        old.mkdir(parents=True)
        content = {'version': 1, 'phase': 'applied', 'relative': self.relative.as_posix(),
                   'root': str(self.local), 'local': {'head': self.head}}
        (old / 'state.json').write_text(json.dumps(content))
        (old / 'remote.log').write_text('old evidence\n')
        active = old.with_name('session-running')
        active.mkdir()
        (active / 'state.json').write_text(json.dumps(dict(content, phase='running')))
        result = self.invoke([sys.executable, RUNNER, 'archive-history'])
        self.assertEqual(result.returncode, 0, self.diagnostic(result))
        self.assertIn('Skipped unfinished legacy session', result.stdout)
        roots = list((self.home / '.local/state/ark-runtime/runs').glob('*/*/run.json'))
        self.assertEqual(len(roots), 1)
        archived = roots[0].parent
        self.assertEqual(self.state(archived)['legacy_source'], str(old))
        self.assertEqual((archived / 'legacy/remote.log').read_text(), 'old evidence\n')
        self.assertEqual((old / 'remote.log').read_text(), 'old evidence\n')
        again = self.invoke([sys.executable, RUNNER, 'archive-history'])
        self.assertEqual(again.returncode, 0, self.diagnostic(again))
        self.assertNotIn('Archived:', again.stdout)

    def test_clean_prepare_has_an_empty_patch_and_no_file_hashes(self):
        session = self.prepare()
        self.assertEqual((session / 'source.patch').read_bytes(), b'')
        state = self.state(session)
        for key in ('local', 'remote_before'):
            self.assertEqual(state[key]['files'], [])
        self.assertEqual(state['discards'][0]['tracked'], [])
        self.apply(session)

    def test_prepare_apply_run_patches_source_without_touching_metadata_or_artifacts(self):
        self.put(self.local, "source.txt", "staged content\n")
        self.git(self.local, "add", "source.txt")
        self.put(self.local, "source.txt", "final worktree content\n")
        self.put(self.local, "new space\nline.txt", "new untracked content\n")
        self.put(self.local, "new directory/deep/file.txt", "nested addition\n")
        self.put(self.local, "staged-new.txt", "new indexed content\n")
        self.git(self.local, "add", "staged-new.txt")
        self.git(self.local, "rm", "--", "staged-delete.txt", "delete space\nline.txt")
        (self.local / "unstaged-delete.txt").unlink()
        (self.local / "mode.sh").chmod(0o755)
        (self.local / "source-link").symlink_to("source.txt")
        # A tracked source must not disappear merely because a new rule ignores it.
        with (self.local / ".gitignore").open("a") as stream:
            stream.write("/source.txt\n")
        metadata = [".git/test-sentinel"] + [
            name if name == "CLAUDE.local.md" else name + "/settings.txt"
            for name in PROTECTED
        ]
        for name in metadata:
            self.put(self.local, name, "local metadata\n")
            self.put(self.remote, name, "remote metadata\n")
        self.put(self.local, "out/local-only.bin", "not source\n")
        self.put(self.remote, "out/remote-only.bin", "keep remote artifact\n")
        self.put(self.remote, ".git/info/exclude", "/src/generated.bin\n")
        self.put(self.remote, "src/generated.bin", "keep artifact beside source\n")
        binary = self.local / 'tool.bin'
        binary.write_bytes(bytes(range(256)) * 8)
        binary.chmod(0o755)
        original_index = self.git(self.local, "ls-files", "--stage", "-z")
        original_status = self.git(self.local, "status", "--porcelain=v1", "-z")
        session = self.prepare()
        state = self.state(session)
        self.assertEqual(state["remote_root"], str(self.remote))
        self.assertEqual(state["original"]["info"]["head"], self.head)
        self.assertEqual(state["aligned"]["branch"], "master")
        self.assertFalse(state["discards"][0]["changed"])
        listing = state["patch"]["paths"]
        self.assertNotIn("src/nested.txt", listing)
        for name in ("new space\nline.txt", "delete space\nline.txt", "staged-delete.txt",
                     "unstaged-delete.txt", "source.txt"):
            self.assertIn(name, listing)
        for name in metadata + ["out/local-only.bin"]:
            self.assertNotIn(name, listing)
        self.assertIn('D\t"staged-delete.txt"', (session / "preview.txt").read_text())
        self.assertEqual((self.remote / "source.txt").read_text(), "baseline\n")
        self.assertTrue((self.remote / "staged-delete.txt").exists())
        self.assertFalse((self.remote / "staged-new.txt").exists())
        self.apply(session)
        for name, content in {
            "source.txt": "final worktree content\n",
            "new space\nline.txt": "new untracked content\n",
            "new directory/deep/file.txt": "nested addition\n",
            "staged-new.txt": "new indexed content\n",
        }.items():
            self.assertEqual((self.remote / name).read_text(), content)
        for name in ("staged-delete.txt", "unstaged-delete.txt", "delete space\nline.txt"):
            self.assertFalse((self.remote / name).exists())
        self.assertEqual((self.remote / "mode.sh").stat().st_mode & 0o777, 0o755)
        self.assertEqual(os.readlink(self.remote / "source-link"), "source.txt")
        for name in metadata:
            self.assertEqual((self.remote / name).read_text(), "remote metadata\n")
        self.assertEqual((self.remote / "out/remote-only.bin").read_text(), "keep remote artifact\n")
        self.assertFalse((self.remote / "out/local-only.bin").exists())
        self.assertEqual((self.remote / "src/generated.bin").read_text(),
                         "keep artifact beside source\n")
        self.assertEqual((self.remote / ".git/info/exclude").read_text(), "/src/generated.bin\n")
        self.assertEqual((self.remote / 'tool.bin').read_bytes(), binary.read_bytes())
        self.assertTrue(os.access(self.remote / 'tool.bin', os.X_OK))
        self.assertEqual(self.git(self.remote, 'diff', '--name-only'), '')
        self.assertEqual(self.git(self.local, "ls-files", "--stage", "-z"), original_index)
        self.assertEqual(self.git(self.local, "status", "--porcelain=v1", "-z"), original_status)
        result = self.cli("run", session=session,
                          command="ark build && printf 'built\\n' > \"$ARK_RESULTS_DIR/result.txt\"")
        self.assertEqual(result.returncode, 0, self.diagnostic(result))
        command_dir = Path(self.state(session)['commands'][0]['remote_command_dir'])
        self.assertEqual((command_dir / 'results/result.txt').read_text(), "built\n")
        self.assertEqual(self.records(self.ark_log), [
            {"args": ["build"], "cwd": str(self.remote), "home": str(self.remote_home)}])
        self.assertEqual(self.state(session)["commands"][0]["exit_code"], 0)
        self.assertEqual(self.state(session)["ark_sync"], "skipped")
        self.assertEqual(self.git(self.remote, "rev-parse", "HEAD").strip(), self.head)
        self.assert_lock_idle(self.state(session))

    def test_discard_preserves_existing_stashes_and_ignored_artifacts(self):
        self.put(self.remote, "source.txt", "older saved work\n")
        self.git(self.remote, "stash", "push", "-m", "Pre-existing stash")
        older = self.git(self.remote, "rev-parse", "refs/stash").strip()
        reflog = self.git(self.remote, "reflog", "show", "refs/stash")
        self.put(self.remote, "remote-added.txt", "staged addition\n")
        self.git(self.remote, "add", "remote-added.txt")
        self.put(self.remote, "source.txt", "remote staged work\n")
        self.git(self.remote, "add", "source.txt")
        self.put(self.remote, "source.txt", "remote unstaged work\n")
        self.put(self.remote, "remote new\nfile.txt", "remote untracked work\n")
        self.put(self.remote, "out/keep.bin", "ignored artifact\n")
        self.put(self.local, "source.txt", "local replacement\n")
        session = self.prepare()
        discard = self.state(session)["discards"][0]
        self.assertEqual(discard["phase"], "completed")
        remote_record = json.loads((Path(self.state(session)['remote_history']) / 'run.json').read_text())
        self.assertEqual(remote_record['discards'], [discard])
        self.assertNotIn('stashes', self.state(session))
        self.assertEqual(discard["before"]["branch"], "master")
        self.assertEqual(discard["before"]["head"], self.head)
        self.assertIn("Discard result:", (session / "logs/remote.log").read_text())
        self.assertEqual((self.remote / "source.txt").read_text(), "baseline\n")
        self.assertFalse((self.remote / "remote new\nfile.txt").exists())
        self.assertFalse((self.remote / "remote-added.txt").exists())
        self.assertEqual(self.git(self.remote, "status", "--porcelain"), "")
        self.apply(session)
        result = self.cli("run", session=session, command="ark build")
        self.assertEqual(result.returncode, 0, self.diagnostic(result))
        self.assertEqual(self.git(self.remote, "stash", "list", "--format=%H").splitlines(),
                         [older])
        self.assertEqual(self.git(self.remote, "reflog", "show", "refs/stash"), reflog)
        self.assertEqual((self.remote / "source.txt").read_text(), "local replacement\n")
        self.assertFalse((self.remote / "remote new\nfile.txt").exists())
        self.assertEqual((self.remote / "out/keep.bin").read_text(), "ignored artifact\n")

    def test_discard_is_recorded_when_prepare_later_fails(self):
        self.put(self.remote, "source.txt", "remote work to retain\n")
        self.put(self.remote, "remote-untracked.txt", "untracked work to retain\n")
        self.put(self.remote, ".git/info/exclude", "/collision.txt\n")
        self.put(self.remote, "collision.txt", "ignored destination\n")
        self.put(self.local, "collision.txt", "local source\n")
        session = self.prepare(succeeds=False, error="Remote ignored destination conflict")
        state = self.state(session)
        self.assertEqual(state["phase"], "failed")
        self.assertEqual(state["discards"][0]["phase"], "completed")
        self.assertEqual(self.git(self.remote, "stash", "list"), "")
        self.assertEqual((self.remote / "source.txt").read_text(), "baseline\n")
        self.assertFalse((self.remote / "remote-untracked.txt").exists())
        self.assertEqual((self.remote / "collision.txt").read_text(), "ignored destination\n")
        self.assertIn("Discard result:", (session / "logs/remote.log").read_text())
        self.assert_lock_idle(state)
        self.assert_run_blocked(session)

    def test_existing_ignored_destination_is_rejected_even_when_content_matches(self):
        for content in ("remote artifact\n", "local source\n"):
            with self.subTest(remote_content=content):
                self.put(self.local, "collision.txt", "local source\n")
                self.put(self.remote, "collision.txt", content)
                self.put(self.remote, ".git/info/exclude", "/collision.txt\n")
                session = self.prepare(succeeds=False, error="Remote ignored destination conflict")
                self.assertEqual(self.state(session)["phase"], "failed")
                self.assertFalse((session / "source.patch").exists())
                self.assertEqual((self.remote / "collision.txt").read_text(), content)
                self.assert_run_blocked(session)

    def test_local_content_change_with_same_status_size_and_mtime_invalidates_review(self):
        source = self.put(self.local, "source.txt", "reviewed\n")
        session = self.prepare()
        before = source.stat()
        status = self.git(self.local, "status", "--porcelain=v1", "-z")
        source.write_text("mutated!\n")
        os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertEqual(source.stat().st_size, before.st_size)
        self.assertEqual(self.git(self.local, "status", "--porcelain=v1", "-z"), status)
        self.assert_apply_rejected(session, "Local source or index changed")
        self.assertEqual((self.remote / "source.txt").read_text(), "baseline\n")

    def test_remote_content_change_after_preview_invalidates_review(self):
        self.put(self.local, "source.txt", "local replacement\n")
        session = self.prepare()
        self.put(self.remote, "source.txt", "concurrent remote work\n")
        self.assert_apply_rejected(session, "Remote source changed after review")
        self.assertEqual((self.remote / "source.txt").read_text(), "concurrent remote work\n")
        self.assertEqual(self.git(self.remote, "stash", "list"), "")

    def test_changed_local_head_blocks_apply(self):
        session = self.prepare()
        self.git(self.local, "commit", "--allow-empty", "-m", "Changed local HEAD")
        self.assert_apply_rejected(session, "Local source or index changed")
        self.assertEqual(self.git(self.remote, "rev-parse", "HEAD").strip(), self.head)

    def test_changed_remote_head_blocks_apply(self):
        session = self.prepare()
        self.git(self.remote, "commit", "--allow-empty", "-m", "Changed remote HEAD")
        changed = self.git(self.remote, "rev-parse", "HEAD").strip()
        self.assert_apply_rejected(session, "Remote HEAD no longer matches")
        self.assertEqual(self.git(self.remote, "rev-parse", "HEAD").strip(), changed)

    def test_unpublished_remote_branch_tip_is_preserved(self):
        self.git(self.remote, "commit", "--allow-empty", "-m", "Unshared remote HEAD")
        changed = self.git(self.remote, "rev-parse", "HEAD").strip()
        session = self.prepare(succeeds=False, error="Remote branch tip is unavailable")
        self.assertEqual(self.state(session)["phase"], "failed")
        self.assertEqual(self.git(self.remote, "rev-parse", "HEAD").strip(), changed)
        self.assertEqual(self.git(self.remote, "branch", "--show-current").strip(), "master")

    def test_unpublished_commits_use_existing_named_branch_as_patch_base(self):
        self.git(self.local, 'switch', '-c', 'feature/work')
        self.git(self.remote, 'branch', 'feature/work')
        self.put(self.local, 'committed.txt', 'unpublished commit\n')
        self.git(self.local, 'add', 'committed.txt')
        self.git(self.local, 'commit', '-m', 'Unpublished')
        self.put(self.local, 'source.txt', 'uncommitted change\n')
        session = self.prepare()
        state = self.state(session)
        self.assertEqual(state['aligned']['branch'], 'feature/work')
        self.assertEqual(state['aligned']['head'], self.head)
        self.assertEqual(set(state['patch']['paths']), {'committed.txt', 'source.txt'})
        self.apply(session)
        self.assertEqual((self.remote / 'committed.txt').read_text(), 'unpublished commit\n')
        self.assertEqual(self.git(self.remote, 'rev-parse', 'feature/work').strip(), self.head)
        self.assertEqual(self.git(self.remote, 'rev-parse', 'master').strip(), self.head)

    def test_known_rebased_branch_is_patched_without_moving_remote_tip(self):
        self.put(self.remote, 'old.txt', 'before rebase\n')
        self.git(self.remote, 'add', 'old.txt')
        self.git(self.remote, 'commit', '-m', 'Original branch tip')
        tip = self.git(self.remote, 'rev-parse', 'HEAD').strip()
        self.git(self.local, 'fetch', str(self.remote), 'master')
        self.put(self.local, 'source.txt', 'after rebase\n')
        self.git(self.local, 'commit', '-am', 'Replacement tip')
        session = self.prepare()
        self.apply(session)
        self.assertEqual(self.git(self.remote, 'rev-parse', 'HEAD').strip(), tip)
        self.assertFalse((self.remote / 'old.txt').exists())
        self.assertEqual((self.remote / 'source.txt').read_text(), 'after rebase\n')

    def test_missing_branch_is_created_at_shared_ancestor(self):
        self.git(self.local, 'switch', '-c', 'feature/new')
        self.put(self.local, 'committed.txt', 'unpublished\n')
        self.git(self.local, 'add', 'committed.txt')
        self.git(self.local, 'commit', '-m', 'Unpublished')
        session = self.prepare()
        self.apply(session)
        self.assertEqual(self.git(self.remote, 'branch', '--show-current').strip(), 'feature/new')
        self.assertEqual(self.git(self.remote, 'rev-parse', 'HEAD').strip(), self.head)
        self.assertEqual((self.remote / 'committed.txt').read_text(), 'unpublished\n')

    def test_unpublished_sibling_branches_can_share_an_unreferenced_base(self):
        self.git(self.remote, 'switch', '-c', 'remote-only')
        self.git(self.remote, 'commit', '--allow-empty', '-m', 'Unpublished remote commit')
        sibling = self.git(self.remote, 'rev-parse', 'HEAD')
        self.git(self.local, 'switch', '-c', 'local-only')
        self.git(self.local, 'commit', '--allow-empty', '-m', 'Unpublished local commit')
        self.put(self.local, 'work.txt', 'worktree change\n')
        session = self.prepare()
        self.apply(session)
        self.assertEqual(self.git(self.remote, 'rev-parse', 'remote-only'), sibling)
        self.assertEqual(self.git(self.remote, 'rev-parse', 'local-only').strip(), self.head)
        self.assertEqual((self.remote / 'work.txt').read_text(), 'worktree change\n')

    def test_file_replaced_by_symlink_uses_one_reviewed_path(self):
        path = self.local / 'source.txt'
        path.unlink()
        path.symlink_to('mode.sh')
        session = self.prepare()
        self.assertEqual(self.state(session)['patch']['paths'], ['source.txt'])
        self.apply(session)
        self.assertEqual(os.readlink(self.remote / 'source.txt'), 'mode.sh')

    def test_ignored_destination_created_after_review_survives_apply(self):
        self.put(self.remote, '.git/info/exclude', '/artifact.bin\n')
        self.put(self.local, 'artifact.bin', 'local source\n')
        session = self.prepare()
        self.put(self.remote, 'artifact.bin', 'new build output\n')
        self.assert_apply_rejected(session, 'Remote ignored destination conflict')
        self.assertEqual((self.remote / 'artifact.bin').read_text(), 'new build output\n')

    def test_same_commit_branch_switch_invalidates_review(self):
        for root in (self.local, self.remote):
            with self.subTest(root=root):
                session = self.prepare()
                self.git(root, 'switch', '-c', 'different')
                self.assert_apply_rejected(session, 'Local source or index changed' if root == self.local
                                           else 'Remote HEAD no longer matches')
                self.git(root, 'switch', 'master')

    def test_alignment_rejects_protected_tree_changes(self):
        upstream = self.home / 'upstream.git'
        self.checked([TOOLS['git'], 'clone', '--bare', str(self.local), str(upstream)])
        self.git(self.local, 'remote', 'add', 'origin', str(upstream))
        self.git(self.remote, 'remote', 'set-url', 'origin', str(upstream))
        for change in ('content', 'add', 'delete', 'mode', 'file-to-directory',
                       'directory-to-file'):
            with self.subTest(change=change):
                # Each pair of commits starts with the same protected tree.
                if (self.local / '.pi').is_dir():
                    shutil.rmtree(self.local / '.pi')
                elif (self.local / '.pi').exists():
                    (self.local / '.pi').unlink()
                if change == 'file-to-directory':
                    self.put(self.local, '.pi', 'old metadata\n')
                elif change != 'add':
                    self.put(self.local, '.pi/settings', 'old metadata\n')
                self.git(self.local, 'add', '-f', '-A', '--', '.pi')
                self.git(self.local, 'commit', '--allow-empty', '-m', 'Old protected tree')
                self.git(self.local, 'push', '-u', 'origin', 'master')
                old = self.git(self.local, 'rev-parse', 'HEAD').strip()
                self.git(self.remote, 'fetch', 'origin')
                self.git(self.remote, 'switch', '--detach', old)
                before = self.git(self.remote, 'ls-files', '--stage', '-z')
                path = '.pi' if change == 'file-to-directory' else '.pi/settings'
                old_mode = (self.remote / path).stat().st_mode if change != 'add' else None
                if change in ('content', 'add'):
                    self.put(self.local, '.pi/settings', 'new metadata\n')
                elif change == 'delete':
                    (self.local / '.pi/settings').unlink()
                elif change == 'mode':
                    (self.local / '.pi/settings').chmod(0o755)
                elif change == 'file-to-directory':
                    (self.local / '.pi').unlink()
                    self.put(self.local, '.pi/settings', 'new metadata\n')
                else:
                    shutil.rmtree(self.local / '.pi')
                    self.put(self.local, '.pi', 'new metadata\n')
                self.git(self.local, 'add', '-f', '-A', '--', '.pi')
                self.git(self.local, 'commit', '-m', 'Changed protected tree')
                self.git(self.local, 'push', 'origin', 'master')
                self.git(self.remote, 'fetch', 'origin')
                self.git(self.remote, 'branch', '-f', 'master', 'FETCH_HEAD')
                self.prepare(succeeds=False, error='Target commit changes protected metadata')
                self.assertEqual(self.git(self.remote, 'rev-parse', 'HEAD').strip(), old)
                self.assertEqual(self.git(self.remote, 'ls-files', '--stage', '-z'), before)
                self.assertEqual(self.git(self.remote, 'status', '--porcelain'), '')
                if change == 'add':
                    self.assertFalse((self.remote / '.pi').exists())
                else:
                    self.assertEqual((self.remote / path).read_text(), 'old metadata\n')
                    self.assertEqual((self.remote / path).stat().st_mode, old_mode)

    def test_alignment_preserves_unchanged_protected_tree(self):
        for name in PROTECTED:
            path = name if name == 'CLAUDE.local.md' else name + '/settings'
            self.put(self.local, path, 'protected metadata\n')
        self.git(self.local, 'add', '-f', '--', *PROTECTED)
        self.git(self.local, 'commit', '-m', 'Protected tree')
        self.git(self.remote, 'fetch', 'origin')
        self.git(self.remote, 'switch', '--detach', 'FETCH_HEAD')
        upstream = self.home / 'upstream.git'
        self.checked([TOOLS['git'], 'clone', '--bare', str(self.local), str(upstream)])
        self.git(self.local, 'remote', 'add', 'origin', str(upstream))
        self.git(self.remote, 'remote', 'set-url', 'origin', str(upstream))
        self.put(self.local, 'CLAUDE-local.md', 'ordinary source\n')
        self.git(self.local, 'add', 'CLAUDE-local.md')
        self.git(self.local, 'commit', '-m', 'Ordinary source change')
        self.git(self.local, 'push', '-u', 'origin', 'master')
        self.git(self.remote, 'fetch', 'origin')
        self.git(self.remote, 'branch', '-f', 'master', 'FETCH_HEAD')
        session = self.prepare()
        self.apply(session)
        self.assertEqual((self.remote / 'CLAUDE-local.md').read_text(), 'ordinary source\n')
        for name in PROTECTED:
            path = name if name == 'CLAUDE.local.md' else name + '/settings'
            self.assertEqual((self.remote / path).read_text(), 'protected metadata\n')

    def test_submodule_index_entry_is_rejected_without_remote_access(self):
        self.git(self.local, "update-index", "--add", "--cacheinfo",
                 "160000," + self.head + ",submodule")
        self.prepare(succeeds=False, error="Submodules are not supported")
        self.assertEqual(self.records(self.ssh_log), [])

    def test_submodule_in_baseline_is_rejected_even_if_removed_from_index(self):
        self.git(self.local, "update-index", "--add", "--cacheinfo",
                 "160000," + self.head + ",submodule")
        self.git(self.local, "commit", "-m", "Gitlink fixture")
        self.git(self.local, "rm", "--cached", "submodule")
        self.prepare(succeeds=False, error="Submodules are not supported")
        self.assertEqual(self.records(self.ssh_log), [])

    def test_local_source_parent_symlink_is_rejected(self):
        outside = self.home / "outside-source"
        outside.mkdir()
        self.put(outside, "nested.txt", "outside sentinel\n")
        shutil.rmtree(self.local / "src")
        (self.local / "src").symlink_to(outside, target_is_directory=True)
        self.prepare(succeeds=False, error="Unsafe path parent")
        self.assertEqual(self.records(self.ssh_log), [])
        self.assertEqual((outside / "nested.txt").read_text(), "outside sentinel\n")

    def test_remote_source_parent_symlink_blocks_apply_without_writing_through_it(self):
        session = self.prepare()
        outside = self.remote_home / "outside-source"
        outside.mkdir()
        self.put(outside, "nested.txt", "outside sentinel\n")
        shutil.rmtree(self.remote / "src")
        (self.remote / "src").symlink_to(outside, target_is_directory=True)
        self.assert_apply_rejected(session, "Unsafe path parent")
        self.assertEqual((outside / "nested.txt").read_text(), "outside sentinel\n")
        self.assertTrue((self.remote / "src").is_symlink())

    def test_remote_repository_parent_symlink_is_rejected_before_discard(self):
        parent = self.remote.parent
        moved = self.remote_home / "moved-arkcompiler"
        parent.rename(moved)
        parent.symlink_to(moved, target_is_directory=True)
        actual = moved / "ets_runtime"
        self.put(actual, "source.txt", "must not discard\n")
        self.prepare(succeeds=False, error="Unsafe path parent")
        self.assertEqual(self.git(actual, "stash", "list"), "")
        self.assertEqual((actual / "source.txt").read_text(), "must not discard\n")

    def test_directory_replacing_local_file_is_rejected(self):
        (self.local / "source.txt").unlink()
        self.put(self.local, "source.txt/child", "directory sentinel\n")
        self.prepare(succeeds=False, error="Directories and special files are not supported")
        self.assertEqual(self.records(self.ssh_log), [])
        self.assertEqual((self.remote / "source.txt").read_text(), "baseline\n")

    def test_directory_replacing_remote_file_blocks_apply_without_deleting_children(self):
        session = self.prepare()
        (self.remote / "source.txt").unlink()
        self.put(self.remote, "source.txt/child", "directory sentinel\n")
        self.assert_apply_rejected(session, "Directories and special files are not supported")
        self.assertEqual((self.remote / "source.txt/child").read_text(), "directory sentinel\n")

    def test_changed_reviewed_patch_blocks_apply(self):
        session = self.prepare()
        with (session / "source.patch").open("ab") as stream:
            stream.write(b"unexpected.txt\0")
        self.assert_apply_rejected(session, "Reviewed patch or preview changed")
        self.assertEqual(self.git(self.remote, "status", "--porcelain"), "")

    def test_run_before_apply_is_blocked(self):
        self.assert_run_blocked(self.prepare())

    def test_source_change_after_apply_blocks_command(self):
        session = self.prepare()
        self.apply(session)
        self.put(self.remote, "source.txt", "changed after apply\n")
        result = self.cli("run", session=session, command="ark build")
        self.assertNotEqual(result.returncode, 0, self.diagnostic(result))
        self.assertIn("Remote source changed after apply", result.stderr)
        self.assertEqual(self.records(self.ark_log), [])
        self.assertEqual(self.state(session)["phase"], "failed")

    def test_ssh_disconnect_releases_idle_lock_and_does_not_retry_command(self):
        session = self.prepare()
        self.apply(session)
        self.env['FAKE_SSH_BREAK_RUN'] = '1'
        result = self.cli('run', session=session, command='ark build')
        self.assertNotEqual(result.returncode, 0, self.diagnostic(result))
        self.assertIn('Remote run failed (255)', result.stderr)
        state = self.state(session)
        self.assertEqual(state['phase'], 'failed')
        self.assertIsNone(state['commands'][0]['exit_code'])
        self.assert_lock_idle(state)
        self.assertEqual(self.records(self.ark_log), [])
        again = self.cli('run', session=session, command='ark build')
        self.assertIn('Run requires a successfully applied session', again.stderr)
        self.assertEqual(len(self.state(session)['commands']), 1)

    def test_remote_lock_blocks_prepare_without_discarding(self):
        self.put(self.remote, 'source.txt', 'concurrent work\n')
        env = dict(self.env, HOME=str(self.remote_home))
        request = {'relative': self.relative.as_posix(), 'token': 'other-owner',
                   'action': 'lock', 'run_id': 'lock-probe'}
        with subprocess.Popen([sys.executable, '-B', WORKER], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, env=env, text=True) as owner:
            try:
                owner.stdin.write(json.dumps(request) + '\n')
                owner.stdin.flush()
                self.assertIn('lock', json.loads(owner.stdout.readline()))
                self.prepare(succeeds=False, error='Remote operation locked')
                self.assertEqual((self.remote / 'source.txt').read_text(), 'concurrent work\n')
                self.assertEqual(self.git(self.remote, 'stash', 'list'), '')
            finally:
                owner.stdin.close()
                owner.wait(timeout=10)

    def test_failed_patch_apply_blocks_build(self):
        self.put(self.local, 'source.txt', 'new local source\n')
        session = self.prepare()
        self.make_executable('git', f'''
            import os
            import sys
            if 'apply' in sys.argv and '--index' in sys.argv:
                sys.exit(23)
            os.execv({TOOLS['git']!r}, ['git', *sys.argv[1:]])
        ''')
        self.assert_apply_rejected(session, 'Command failed (23)')
        self.assert_lock_idle(self.state(session))
        self.assertEqual((self.remote / 'source.txt').read_text(), 'baseline\n')
        self.assertEqual(self.records(self.ark_log), [])

    def test_discard_failure_stops_before_patch_without_touching_remote_work(self):
        self.put(self.remote, 'source.txt', 'remote work\n')
        self.make_executable('git', f'''
            import os
            import sys
            if sys.argv[1:3] == ['--literal-pathspecs', 'restore']:
                sys.stderr.write('Injected discard failure\\n')
                sys.exit(1)
            os.execv({TOOLS['git']!r}, ['git', *sys.argv[1:]])
        ''')
        session = self.prepare(succeeds=False, error='Injected discard failure')
        self.assertEqual((self.remote / 'source.txt').read_text(), 'remote work\n')
        self.assertEqual(self.git(self.remote, 'stash', 'list'), '')
        self.assertFalse((session / 'source.patch').exists())
        self.assert_run_blocked(session)

    def test_discard_prunes_only_newly_emptied_source_parents(self):
        self.put(self.local, 'new', 'local regular file\n')
        self.put(self.remote, 'new/deep/leaf.cc', 'discard me\n')
        self.put(self.remote, 'retained/leaf.cc', 'discard me too\n')
        self.put(self.remote, 'retained/artifact.bin', 'ignored artifact\n')
        self.put(self.remote, '.git/info/exclude', '/retained/artifact.bin\n')
        (self.remote / 'empty-before').mkdir()
        self.put(self.remote, '.pi/settings', 'protected metadata\n')
        session = self.prepare()
        self.assertFalse((self.remote / 'new').exists())
        self.assertFalse((self.remote / 'retained/leaf.cc').exists())
        self.assertEqual((self.remote / 'retained/artifact.bin').read_text(), 'ignored artifact\n')
        self.assertTrue((self.remote / 'empty-before').is_dir())
        self.assertEqual((self.remote / '.pi/settings').read_text(), 'protected metadata\n')
        # Repeated prepare must also succeed before the regular file is created.
        session = self.prepare()
        self.apply(session)
        self.assertEqual((self.remote / 'new').read_text(), 'local regular file\n')

    def test_help_explains_direct_discard_without_stash(self):
        for args in (('--help',), ('prepare', '--help')):
            with self.subTest(args=args):
                result = self.invoke([sys.executable, RUNNER, *args])
                self.assertEqual(result.returncode, 0, self.diagnostic(result))
                output = ' '.join(result.stdout.split())
                self.assertIn('Directly discard remote source changes (no stash)', output)
                self.assertNotIn('Stash/align', output)
                self.assertEqual(self.records(self.ssh_log), [])

    def test_discard_preserves_nonignored_protected_metadata(self):
        self.put(self.remote, '.gitignore', '/out/\n')
        for name in PROTECTED:
            path = name if name == 'CLAUDE.local.md' else name + '/settings'
            self.put(self.remote, path, 'protected metadata\n')
        self.put(self.remote, 'notes.txt', 'discard me\n')
        session = self.prepare()
        self.assertFalse((self.remote / 'notes.txt').exists())
        for name in PROTECTED:
            path = name if name == 'CLAUDE.local.md' else name + '/settings'
            self.assertEqual((self.remote / path).read_text(), 'protected metadata\n')
        self.assertEqual(self.state(session)['discards'][0]['phase'], 'completed')

    def test_partial_discard_failure_is_logged_and_blocks_apply(self):
        self.put(self.remote, 'source.txt', 'tracked work\n')
        self.put(self.remote, 'notes.txt', 'untracked work\n')
        self.make_executable('git', f'''
            import os
            import sys
            if sys.argv[1:3] == ['--literal-pathspecs', 'restore']:
                sys.exit(19)
            os.execv({TOOLS['git']!r}, ['git', *sys.argv[1:]])
        ''')
        session = self.prepare(succeeds=False, error='Command failed (19)')
        self.assertFalse((self.remote / 'notes.txt').exists())
        self.assertEqual((self.remote / 'source.txt').read_text(), 'tracked work\n')
        remote_record = json.loads((Path(self.state(session)['remote_history']) / 'run.json').read_text())
        self.assertEqual(remote_record['discards'][0]['phase'], 'failed')
        self.assertIn('Discard result:', (session / 'logs/remote.log').read_text())
        self.assert_run_blocked(session)

    def test_discard_rejects_ignored_replacement_of_staged_deleted_file(self):
        self.git(self.remote, 'rm', '--cached', 'source.txt')
        self.put(self.remote, '.git/info/exclude', '/source.txt\n')
        self.put(self.remote, 'source.txt', 'irreplaceable ignored data\n')
        before = self.git(self.remote, 'status', '--porcelain=v1', '-z')
        self.prepare(succeeds=False, error='Remote ignored destination conflict')
        self.assertEqual((self.remote / 'source.txt').read_text(), 'irreplaceable ignored data\n')
        self.assertEqual(self.git(self.remote, 'status', '--porcelain=v1', '-z'), before)
        self.assertEqual(self.git(self.remote, 'stash', 'list'), '')

    def test_discard_rejects_directory_replacement_with_ignored_child(self):
        (self.remote / 'source.txt').unlink()
        self.put(self.remote, 'source.txt/valuable.bin', 'irreplaceable child\n')
        self.put(self.remote, '.git/info/exclude', '/source.txt/\n')
        self.prepare(succeeds=False)
        self.assertEqual((self.remote / 'source.txt/valuable.bin').read_text(), 'irreplaceable child\n')
        self.assertEqual(self.git(self.remote, 'stash', 'list'), '')

    def test_discard_rejects_remote_hidden_index_changes(self):
        for flag, undo in (('--assume-unchanged', '--no-assume-unchanged'),
                           ('--skip-worktree', '--no-skip-worktree')):
            with self.subTest(flag=flag):
                self.git(self.remote, 'update-index', flag, 'source.txt')
                self.put(self.remote, 'source.txt', 'hidden work\n')
                self.put(self.remote, 'mode.sh', 'visible work\n')
                self.prepare(succeeds=False, error='Sparse checkout and assume-unchanged')
                self.assertEqual((self.remote / 'source.txt').read_text(), 'hidden work\n')
                self.assertEqual((self.remote / 'mode.sh').read_text(), 'visible work\n')
                self.assertEqual(self.git(self.remote, 'stash', 'list'), '')
                self.git(self.remote, 'update-index', undo, 'source.txt')

    def assert_hidden_content_is_protected(self, visible_work):
        self.git(self.remote, 'config', 'core.trustctime', 'false')
        source = self.remote / 'source.txt'
        os.utime(source, ns=(1600000000000000000, 1600000000000000000))
        self.git(self.remote, 'update-index', '--refresh')
        before = source.stat()
        source.write_text('precious\n')
        os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
        if visible_work:
            self.put(self.remote, 'mode.sh', 'visible work\n')
        self.assertNotIn('source.txt', self.git(self.remote, 'status', '--porcelain'))
        self.assertEqual(self.git(self.remote, 'ls-files', '-v', 'source.txt'), 'H source.txt\n')
        self.prepare(succeeds=False, error='Git did not report changed tracked content')
        self.assertEqual(source.read_text(), 'precious\n')
        self.assertEqual(self.git(self.remote, 'stash', 'list'), '')
        if visible_work:
            self.assertEqual((self.remote / 'mode.sh').read_text(), 'visible work\n')

    def test_stat_cache_hidden_modification_blocks_discard(self):
        self.assert_hidden_content_is_protected(visible_work=True)

    def test_stat_cache_hidden_modification_blocks_apparently_clean_remote(self):
        self.assert_hidden_content_is_protected(visible_work=False)

    def test_content_guard_handles_git_eol_filters_and_quoted_paths(self):
        self.put(self.local, '.gitattributes', 'source.txt text eol=crlf\n')
        name = 'quote"back\\slash-中文\nfile.txt'
        self.put(self.local, name, 'quoted path\n')
        self.git(self.local, 'add', '.gitattributes', name)
        self.git(self.local, 'commit', '-m', 'Attributes and special filename')
        target = self.git(self.local, 'rev-parse', 'HEAD').strip()
        self.git(self.remote, 'fetch', 'origin')
        self.git(self.remote, 'merge', '--ff-only', target)
        (self.remote / 'source.txt').write_bytes(b'baseline\r\n')
        self.git(self.remote, 'add', '--', 'source.txt')
        self.assertEqual(self.git(self.remote, 'status', '--porcelain'), '')
        session = self.prepare()
        self.apply(session)
        self.assertEqual((self.remote / name).read_text(), 'quoted path\n')
        self.assertEqual((self.remote / 'source.txt').read_bytes(), b'baseline\r\n')

    def test_forced_indexed_ignored_source_can_apply_and_run(self):
        self.put(self.local, 'out/forced.cc', 'force-added source\n')
        self.git(self.local, 'add', '-f', 'out/forced.cc')
        self.put(self.remote, 'out/existing.bin', 'keep artifact\n')
        session = self.prepare()
        self.apply(session)
        result = self.cli('run', session=session, command='ark build')
        self.assertEqual(result.returncode, 0, self.diagnostic(result))
        self.assertEqual((self.remote / 'out/forced.cc').read_text(), 'force-added source\n')
        self.assertEqual((self.remote / 'out/existing.bin').read_text(), 'keep artifact\n')

    def test_command_failure_returns_exact_exit_code_without_sync_or_retry(self):
        session = self.prepare()
        self.apply(session)
        result = self.cli("run", session=session, command="ark build fail")
        self.assertEqual(result.returncode, 23, self.diagnostic(result))
        self.assertIn("Fake ark: build fail", (session / "commands/0001/logs/command.log").read_text())
        state = self.state(session)
        self.assertEqual(state["phase"], "applied")
        self.assertEqual(state["ark_sync"], "skipped")
        self.assertEqual(len(state["commands"]), 1)
        self.assertEqual(state["commands"][0]["command"], "ark build fail")
        self.assertEqual(state["commands"][0]["exit_code"], 23)
        self.assertEqual(self.records(self.ark_log), [
            {"args": ["build", "fail"], "cwd": str(self.remote), "home": str(self.remote_home)}])
        self.assert_lock_idle(state)
        self.assertEqual(self.git(self.remote, "rev-parse", "HEAD").strip(), self.head)
        self.assertEqual(self.git(self.remote, "stash", "list"), "")
        # An ordinary command failure does not poison the applied source state.
        result = self.cli("run", session=session, command="ark build")
        self.assertEqual(result.returncode, 0, self.diagnostic(result))
        self.assertEqual([record["args"] for record in self.records(self.ark_log)],
                         [["build", "fail"], ["build"]])


if __name__ == "__main__":
    unittest.main()
