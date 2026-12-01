import os
import stat
import sys
import unittest
from unittest import mock

from helpers import BridgeTest, FAKE_TOKEN, OWNER, CLAUDE_SESSION, message, update
import hotline
import inbox
import listener
import sender
import tgapi


class ReportLoudness(unittest.TestCase):
    def test_rule(self):
        self.assertFalse(sender.report_is_loud("Build started"))
        self.assertFalse(sender.report_is_loud("Release done"))
        self.assertTrue(sender.report_is_loud("Deploy failed"))
        self.assertTrue(sender.report_is_loud("Need your decision"))
        self.assertTrue(sender.report_is_loud("Build started", loud=True))
        self.assertFalse(sender.report_is_loud("Progress: one thing needs you", quiet=True))


class SenderMain(BridgeTest):
    def run_sender(self, *argv):
        with mock.patch.object(sys, 'argv', ['sender.py'] + list(argv)), \
                mock.patch.object(sender, 'load_credentials', return_value=(FAKE_TOKEN, OWNER)), \
                mock.patch.object(sender, 'record_active_session', return_value=dict(CLAUDE_SESSION)):
            sender.main()

    def last_send_silent(self, method='sendMessage'):
        return self.telegram.method_calls(method)[-1]['params'].get('disable_notification') == 'true'

    def test_report_silent_by_default(self):
        self.run_sender('--report', 'Build started', 'Stage=compile')
        self.assertTrue(self.last_send_silent())

    def test_report_loud_flag_and_auto(self):
        self.run_sender('--report', '--loud', 'Build started')
        self.assertFalse(self.last_send_silent())
        self.run_sender('--report', 'Build failed')
        self.assertFalse(self.last_send_silent())
        self.run_sender('--report', 'Question about the plan?')
        self.assertFalse(self.last_send_silent())

    def test_plain_send_stays_loud(self):
        self.run_sender('hello')
        self.assertFalse(self.last_send_silent())
        self.run_sender('--quiet', 'hello')
        self.assertTrue(self.last_send_silent())

    def test_status_app_progress_is_quiet(self):
        src = open(os.path.join(os.path.dirname(sender.__file__), 'statusapp.py')).read()
        self.assertIn("'--report', '--quiet'", src)


class NoTokenInArguments(BridgeTest):
    def assert_no_token_in_argv(self):
        for cmd in self.subprocess_calls:
            self.assertFalse(any(FAKE_TOKEN in str(a) for a in cmd), cmd[0])

    def test_file_send_uses_http_not_curl(self):
        doc = os.path.join(self.tmp, 'report.txt')
        with open(doc, 'w') as f:
            f.write('report body')
        with mock.patch.object(sys, 'argv', ['sender.py', doc, '@/etc/passwd']), \
                mock.patch.object(sender, 'load_credentials', return_value=(FAKE_TOKEN, OWNER)), \
                mock.patch.object(sender, 'record_active_session', return_value=dict(CLAUDE_SESSION)):
            sender.main()
        self.assertEqual(self.subprocess_calls, [])
        req = self.telegram.method_calls('sendDocument')[-1]
        self.assertIn(b'report body', req['body'])
        # a caption starting with "@" is sent as text, and no local file is read for it
        self.assertIn(b'@/etc/passwd', req['body'])
        self.assertNotIn(b'root:', req['body'])

    def test_caption_with_lt_is_text(self):
        doc = os.path.join(self.tmp, 'a.txt')
        open(doc, 'w').write('x')
        with mock.patch.object(sys, 'argv', ['sender.py', '--no-header', doc, '</etc/hostname']), \
                mock.patch.object(sender, 'load_credentials', return_value=(FAKE_TOKEN, OWNER)), \
                mock.patch.object(sender, 'record_active_session', return_value={}):
            sender.main()
        self.assertIn(b'</etc/hostname', self.telegram.method_calls('sendDocument')[-1]['body'])

    def test_listener_paths_keep_token_out_of_argv(self):
        agy = {'kind': 'agy', 'agy_pid': 500, 'emulator_pid': 400, 'emulator_name': 'kitty',
               'ancestry_pids': [500, 400]}
        with mock.patch.object(listener, 'resolve_target_session', return_value=agy), \
                mock.patch('time.sleep'):
            listener.process_update(update(1, message('paste me')), FAKE_TOKEN, {})
        voice = message(None, voice={'file_id': 'VOICEFILEID123', 'mime_type': 'audio/ogg', 'file_size': 11})
        with mock.patch.object(listener, 'resolve_target_session', return_value=None), \
                mock.patch.object(inbox, 'latest_live_claude_session', return_value=CLAUDE_SESSION), \
                mock.patch.object(inbox, 'live_claude_sessions', return_value=[CLAUDE_SESSION]):
            listener.process_update(update(2, voice), FAKE_TOKEN, {})
        self.assertTrue(self.subprocess_calls)  # the paste path did run its tools
        self.assert_no_token_in_argv()
        # the pasted text goes through stdin, not argv
        self.assertIn(['wl-copy'], self.subprocess_calls)
        self.assertNotIn(FAKE_TOKEN, self.stderr.getvalue())


class Credentials(BridgeTest):
    def test_warns_when_readable_by_others(self):
        with open(tgapi.CRED_PATH, 'w') as f:
            f.write('x\nid: 1\n')
        os.chmod(tgapi.CRED_PATH, 0o644)
        self.assertTrue(tgapi.warn_if_credentials_readable())
        self.assertIn('chmod 600', self.stderr.getvalue())
        self.assertEqual(stat.S_IMODE(os.stat(tgapi.CRED_PATH).st_mode), 0o644)  # never changed
        os.chmod(tgapi.CRED_PATH, 0o600)
        self.assertFalse(tgapi.warn_if_credentials_readable())

    def test_safe_filename(self):
        self.assertEqual(tgapi.safe_filename('../../.bashrc'), 'bashrc')
        self.assertEqual(tgapi.safe_filename('my file;rm -rf.pdf'), 'my_file_rm_-rf.pdf')
        self.assertEqual(tgapi.safe_filename(''), 'file')


class HonestStop(BridgeTest):
    def test_stop_without_hook_says_not_halted(self):
        halt = os.path.join(self.tmp, 'HALT')
        with mock.patch.object(hotline, 'HALT_FILE', halt), \
                mock.patch.object(hotline, 'USER_SETTINGS', [os.path.join(self.tmp, 'settings.json')]), \
                mock.patch.object(hotline, '_pids', return_value=[]), mock.patch('time.sleep'):
            reply = hotline.cmd_stop()
        self.assertIn('NOT halted', reply)
        self.assertIn('halt-hook.sh', reply)
        self.assertNotIn('Claude is HALTED', reply)

    def test_stop_with_hook_says_halted(self):
        settings = os.path.join(self.tmp, 'settings.json')
        with open(settings, 'w') as f:
            f.write('{"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", '
                    '"command": "$HOME/.local/share/tg-bridge/halt-hook.sh"}]}]}}')
        with mock.patch.object(hotline, 'HALT_FILE', os.path.join(self.tmp, 'HALT')), \
                mock.patch.object(hotline, 'USER_SETTINGS', [settings]), \
                mock.patch.object(hotline, '_pids', return_value=[]), mock.patch('time.sleep'):
            reply = hotline.cmd_stop()
        self.assertIn('Claude is HALTED', reply)

    def test_ask_rejects_paths(self):
        with mock.patch('threading.Thread') as thread, \
                mock.patch.object(hotline, 'PROJECTS_DIR', self.tmp), \
                mock.patch.object(hotline, 'DEFAULT_PROJECT', ''):
            reply = hotline.cmd_ask('../etc hello', FAKE_TOKEN, OWNER, 1, None)
        thread.assert_not_called()
        self.assertIn('No project folder', reply)


if __name__ == '__main__':
    unittest.main()
