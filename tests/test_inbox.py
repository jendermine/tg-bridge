import io
import os
import subprocess as real_subprocess
import sys
import unittest
from contextlib import redirect_stdout
from unittest import mock

from helpers import BridgeTest
import inbox

REAL_POPEN = real_subprocess.Popen


class FakeClaude:
    pid = 31337


class PendingInbox(BridgeTest):
    def run_inbox(self, *argv):
        out = io.StringIO()
        with mock.patch.object(inbox, 'find_claude_ancestor', return_value=FakeClaude()), redirect_stdout(out):
            code = inbox.main(list(argv))
        return code, out.getvalue().splitlines()

    def test_pending_comes_first_marked_with_time(self):
        inbox.append_inbox(31337, {'message_id': 2, 'text': 'own message', 'date': 1700000100})
        inbox.append_pending({'message_id': 1, 'text': 'saved earlier', 'date': 1700000000})
        code, lines = self.run_inbox()
        self.assertEqual(code, 0)
        self.assertEqual(len(lines), 2)
        self.assertIn('PENDING', lines[0])
        self.assertIn('saved earlier', lines[0])
        self.assertIn('not delivered at the time', lines[0])
        self.assertNotIn('PENDING', lines[1])
        # consumed: a second read is empty, and the pending file was moved to its done file
        self.assertEqual(self.run_inbox()[1], [])
        self.assertTrue(os.path.exists(inbox.pending_paths()[1]))

    def test_peek_keeps_pending(self):
        inbox.append_pending({'message_id': 1, 'text': 'saved'})
        self.run_inbox('--peek')
        self.assertEqual(len(inbox.read_pending(consume=False)), 1)

    def test_wait_returns_pending_at_once(self):
        inbox.append_pending({'message_id': 1, 'text': 'saved'})
        code, lines = self.run_inbox('--wait', '5')
        self.assertEqual(code, 0)
        self.assertEqual(len(lines), 1)

    def test_backlog_tag(self):
        line = inbox.format_entry({'message_id': 5, 'text': 'x', 'backlog': True, 'date': 1700000000})
        self.assertIn('while the bridge was down', line)

    def test_not_in_claude(self):
        with mock.patch.object(inbox, 'find_claude_ancestor', return_value=None):
            self.assertEqual(inbox.main([]), 2)


class OneWaiter(BridgeTest):
    def run_wait(self):
        with mock.patch.object(inbox, 'find_claude_ancestor', return_value=FakeClaude()), \
                redirect_stdout(io.StringIO()):
            return inbox.main(['--wait', '0.1'])

    def test_second_waiter_exits_with_4(self):
        held = inbox.WaitLock(31337)
        ok, _ = held.acquire()
        self.assertTrue(ok)
        try:
            self.assertEqual(self.run_wait(), inbox.EXIT_OTHER_WAITER)
            self.assertIn('another `inbox --wait` is already running', self.stderr.getvalue())
        finally:
            held.release()
        # once released, a waiter runs normally (and times out with 3: nothing queued)
        self.assertEqual(self.run_wait(), inbox.EXIT_TIMEOUT)

    def test_stale_lock_from_dead_process_is_cleared(self):
        os.makedirs(inbox.INBOX_DIR, exist_ok=True)
        lock_path = os.path.join(inbox.INBOX_DIR, 'claude-31337.wait.lock')
        code = ("import fcntl,os,sys; f=open(sys.argv[1],'a+'); fcntl.flock(f, fcntl.LOCK_EX); "
                "f.write(str(os.getpid())); f.flush(); print('locked', flush=True); sys.stdin.read()")
        proc = REAL_POPEN([sys.executable, '-c', code, lock_path], stdin=real_subprocess.PIPE,
                          stdout=real_subprocess.PIPE, text=True)
        try:
            self.assertEqual(proc.stdout.readline().strip(), 'locked')
            self.assertEqual(self.run_wait(), inbox.EXIT_OTHER_WAITER)
        finally:
            proc.kill()
            proc.wait()
            proc.stdout.close()
            proc.stdin.close()
        # the holder died with its pid still written in the file: the lock is free again
        self.assertTrue(open(lock_path).read().strip())
        self.assertEqual(self.run_wait(), inbox.EXIT_TIMEOUT)


if __name__ == '__main__':
    unittest.main()
