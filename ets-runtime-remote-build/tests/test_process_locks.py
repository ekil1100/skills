"""Exercise the remote lock protocol with real processes and disposable checkouts."""
import hashlib
import json
import os
from pathlib import Path
import select
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest


SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
WORKER = SCRIPTS / 'remote_ops.py'


class ProcessLockTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory(prefix='remote-lock-test-')
        self.addCleanup(fixture.cleanup)
        self.home = Path(fixture.name)
        self.root = self.home / 'ets_runtime'
        self.root.mkdir()
        self.env = dict(os.environ, HOME=str(self.home), PATH=os.defpath, XDG_STATE_HOME=str(self.home / 'state'),
                        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
        for args in (['init', '-q'], ['-c', 'user.name=Test', '-c', 'user.email=test@invalid',
                                      'commit', '-q', '--allow-empty', '-m', 'Fixture']):
            subprocess.run(['git', *args], cwd=self.root, env=self.env, check=True)

    def message(self, action, token, **options):
        return json.dumps(dict(relative='ets_runtime', run_id=token, token=token,
                               action=action, **options)) + '\n'

    def invoke(self, action, token, **options):
        return subprocess.run([sys.executable, '-B', WORKER], env=self.env, cwd=self.home,
                              input=self.message(action, token, **options), text=True,
                              capture_output=True, timeout=5)

    def start(self, argv, env=None):
        process = subprocess.Popen(argv, cwd=self.home, env=env or self.env, text=True,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        def cleanup():
            process.stdin.close()
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
            process.stdout.close()
            process.stderr.close()

        self.addCleanup(cleanup)
        return process

    def owner(self, token):
        owner = self.start([sys.executable, '-B', WORKER])
        owner.stdin.write(self.message('lock', token))
        owner.stdin.flush()
        self.assertTrue(select.select([owner.stdout], [], [], 5)[0], 'Owner handshake timed out')
        line = owner.stdout.readline()
        if not line:
            self.fail(owner.stderr.read())
        return owner, Path(json.loads(line)['lock'])

    def wait_for(self, predicate, message):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.02)
        self.fail(message)

    def test_simultaneous_owners_admit_one_transaction(self):
        candidates = []
        for index in range(5):
            candidate = self.start([sys.executable, '-B', WORKER])
            candidate.stdin.write(self.message('lock', f'owner-{index}'))
            candidate.stdin.flush()
            candidates.append(candidate)
        winners = []
        for candidate in candidates:
            self.assertTrue(select.select([candidate.stdout], [], [], 5)[0])
            if candidate.stdout.readline():
                winners.append(candidate)
            else:
                self.assertNotEqual(candidate.wait(timeout=5), 0)
                self.assertIn('Remote operation locked', candidate.stderr.read())
        self.assertEqual(len(winners), 1)
        winners[0].stdin.close()
        self.assertEqual(winners[0].wait(timeout=5), 0)

    def test_stale_requests_rejected_before_and_after_new_owner(self):
        owner, _ = self.owner('first')
        busy = self.invoke('lock', 'contender')
        self.assertNotEqual(busy.returncode, 0)
        self.assertIn('Remote operation locked', busy.stderr)
        owner.kill()
        owner.wait(timeout=5)
        stale = self.invoke('inspect', 'first')
        self.assertNotEqual(stale.returncode, 0)
        self.assertIn('owner disconnected', stale.stderr)
        current, _ = self.owner('second')
        stale = self.invoke('inspect', 'first')
        self.assertNotEqual(stale.returncode, 0)
        self.assertIn('not owned', stale.stderr)
        valid = self.invoke('inspect', 'second')
        self.assertEqual(valid.returncode, 0, valid.stderr)
        current.stdin.close()
        self.assertEqual(current.wait(timeout=5), 0)

    def test_controller_killed_between_ssh_requests_releases_owner(self):
        fake_ssh = self.home / 'ssh'
        fake_ssh.write_text('#!/bin/sh\nexec ' + shlex.join([sys.executable, '-B', str(WORKER)]) + '\n')
        fake_ssh.chmod(0o755)
        session = self.home / 'local-session'
        (session / 'logs').mkdir(parents=True)
        program = ('import signal, sys\nfrom pathlib import Path\n'
                   'from remote_build import Remote\n'
                   'state = dict(relative="ets_runtime", run_id="cli", local={"head": "abc"})\n'
                   'with Remote(Path(sys.argv[1]), state).locked() as remote:\n'
                   '    remote.request("inspect")\n    print("ready", flush=True)\n    signal.pause()\n')
        env = dict(self.env, PATH=str(self.home) + os.pathsep + self.env['PATH'], PYTHONPATH=str(SCRIPTS))
        client = self.start([sys.executable, '-B', '-c', program, str(session)], env=env)
        self.assertTrue(select.select([client.stdout], [], [], 5)[0])
        self.assertEqual(client.stdout.readline(), 'ready\n')
        self.assertIn('Remote operation locked', self.invoke('lock', 'contender').stderr)
        client.kill()
        client.wait(timeout=5)
        self.wait_for(lambda: self.invoke('lock', 'new').returncode == 0, 'Dead controller retained the lock')

    def test_legacy_owner_migrates_only_after_visible_task_exits(self):
        digest = hashlib.sha256(os.fsencode(self.root)).hexdigest()
        directory = self.home / '.cache/ets-runtime-remote-build' / (digest + '.lock')
        directory.mkdir(parents=True)
        marker = directory / 'owner'
        marker.write_text('old-token')
        with subprocess.Popen(['sleep', '15'], cwd=self.root) as legacy:
            try:
                busy = self.invoke('lock', 'new')
                self.assertNotEqual(busy.returncode, 0)
                self.assertIn('legacy task', busy.stderr)
                self.assertEqual(marker.read_text(), 'old-token')
                self.assertEqual(list(directory.iterdir()), [marker])
            finally:
                legacy.terminate()
        # A legacy build can chdir to a separate output tree and use a
        # different XDG_STATE_HOME from the new controller.
        key = 'ets_runtime-' + hashlib.sha256(b'ets_runtime').hexdigest()[:12]
        env = dict(self.env, ARK_RUN_DIR=f'/other/state/ark-runtime/runs/{key}/old/commands/0001')
        with subprocess.Popen(['sleep', '15'], cwd=self.home, env=env) as legacy:
            try:
                busy = self.invoke('lock', 'new')
                self.assertIn('legacy task', busy.stderr)
                self.assertEqual(marker.read_text(), 'old-token')
            finally:
                legacy.terminate()
        marker.unlink()
        directory.rmdir()  # A live legacy client can still complete its unlock.
        directory.mkdir()
        marker.write_text('abandoned-token')
        owner, lock = self.owner('new')
        self.assertNotEqual(lock, directory)
        self.assertFalse(marker.is_file())
        owner.stdin.close()
        self.assertEqual(owner.wait(timeout=5), 0)
        # Old clients use mkdir to acquire. Keep them fenced after migration.
        with self.assertRaises(FileExistsError):
            directory.mkdir()

    def test_orphaned_build_descendant_holds_lock_after_transport_and_recorder_die(self):
        owner, _ = self.owner('build')
        snapshot = self.invoke('snapshot', 'build', paths=[])
        self.assertEqual(snapshot.returncode, 0, snapshot.stderr)
        running = self.home / 'running'
        finish = self.home / 'finish'
        self.addCleanup(finish.touch)
        child = ("import pathlib, sys, time\n"
                 "started, finish = map(pathlib.Path, sys.argv[1:])\n"
                 "started.touch()\n"
                 "deadline = time.monotonic() + 20\n"
                 "while not finish.exists() and time.monotonic() < deadline: time.sleep(.02)\n")
        spawn = ('import subprocess, sys\n'
                 'subprocess.Popen(sys.argv[1:], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, '
                 'stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)')
        recorder = self.home / 'recorder'
        command = (f'echo "$PPID $$" > {shlex.quote(str(recorder))}\n' + shlex.join(
            [sys.executable, '-c', spawn, sys.executable, '-c', child, str(running), str(finish)]))
        command += f'\nwhile test ! -e {shlex.quote(str(finish))}; do sleep .05; done'
        transport = self.start([sys.executable, '-B', WORKER])
        transport.stdin.write(self.message('run', 'build', number=1, command=command,
                                           expected=json.loads(snapshot.stdout)))
        transport.stdin.close()
        self.wait_for(running.exists, 'Build descendant did not start')
        owner.kill()
        owner.wait(timeout=5)
        transport.kill()
        transport.wait(timeout=5)
        for pid in map(int, recorder.read_text().split()):
            os.kill(pid, signal.SIGKILL)
        busy = self.invoke('lock', 'contender')
        self.assertNotEqual(busy.returncode, 0)
        self.assertIn('Remote operation locked', busy.stderr)
        finish.touch()
        self.wait_for(lambda: self.invoke('lock', 'next').returncode == 0, 'Finished child retained the lock')


if __name__ == '__main__':
    unittest.main()
