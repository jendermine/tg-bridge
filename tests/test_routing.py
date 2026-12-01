import json
import os
import unittest
from unittest import mock

from helpers import BridgeTest, CLAUDE_SESSION, FAKE_TOKEN, OWNER, message, update
import inbox
import listener

AGY_WITH_WINDOW = {'kind': 'agy', 'agy_pid': 500, 'emulator_pid': 400, 'emulator_name': 'kitty',
                   'ancestry_pids': [500, 450, 400]}
AGY_NO_WINDOW = {'kind': 'agy', 'agy_pid': 500, 'emulator_pid': None, 'ancestry_pids': [500]}


class FakeProc:
    def __init__(self, name, cmdline):
        self._name, self._cmdline = name, cmdline

    def name(self):
        return self._name

    def cmdline(self):
        return self._cmdline


class AgyDetection(unittest.TestCase):
    def test_only_the_agy_program_counts(self):
        self.assertTrue(inbox.is_agy_process(FakeProc('agy', ['/home/x/.local/bin/agy'])))
        self.assertTrue(inbox.is_agy_process(FakeProc('agy-wrapper', ['/home/x/.local/bin/agy', '--x'])))
        self.assertFalse(inbox.is_agy_process(FakeProc('zsh', ['zsh', '-c', 'pgrep agy'])))
        self.assertFalse(inbox.is_agy_process(FakeProc('pgrep', ['pgrep', '-af', 'agy'])))
        self.assertFalse(inbox.is_agy_process(FakeProc('python3', ['python3', '/tmp/agy_tool.py'])))
        self.assertFalse(inbox.is_agy_process(FakeProc('magyar', ['magyar'])))


class ResolveRoute(BridgeTest):
    def route(self, msg, agy=None, claude=None, mapped=None, alive=True, reply_session=None):
        with mock.patch.object(listener, 'resolve_target_session', return_value=agy), \
                mock.patch.object(inbox, 'latest_live_claude_session', return_value=claude), \
                mock.patch.object(listener, 'lookup_mapped_session', return_value=mapped), \
                mock.patch.object(listener, 'resolve_session_from_reply', return_value=reply_session), \
                mock.patch.object(inbox, 'is_claude_session_alive', return_value=alive):
            return listener.resolve_route(msg)

    def test_plain_with_no_target_is_none(self):
        route, session, _ = self.route(message('hello'))
        self.assertEqual(route, 'none')
        self.assertIsNone(session)

    def test_plain_agy_without_window_is_not_a_target(self):
        self.assertEqual(self.route(message('hello'), agy=AGY_NO_WINDOW)[0], 'none')
        self.assertEqual(self.route(message('hello'), agy=AGY_NO_WINDOW, claude=CLAUDE_SESSION)[0], 'claude')

    def test_plain_agy_with_window(self):
        self.assertEqual(self.route(message('hello'), agy=AGY_WITH_WINDOW, claude=CLAUDE_SESSION)[0], 'agy')

    def test_plain_goes_to_claude(self):
        route, session, _ = self.route(message('hello'), claude=CLAUDE_SESSION)
        self.assertEqual((route, session['claude_pid']), ('claude', 31337))

    def test_reply_to_live_and_dead_claude(self):
        msg = message('yes', reply_to_message={'message_id': 99})
        self.assertEqual(self.route(msg, mapped=CLAUDE_SESSION, alive=True)[0], 'claude')
        self.assertEqual(self.route(msg, mapped=CLAUDE_SESSION, alive=False)[0], 'claude_dead')

    def test_reply_to_agy(self):
        msg = message('yes', reply_to_message={'message_id': 99})
        self.assertEqual(self.route(msg, mapped={'kind': 'agy', 'agy_pid': 500},
                                    reply_session=AGY_WITH_WINDOW)[0], 'agy')
        self.assertEqual(self.route(msg, mapped={'kind': 'agy', 'agy_pid': 500},
                                    reply_session=AGY_NO_WINDOW)[0], 'agy_dead')
        self.assertEqual(self.route(msg, mapped={'kind': 'agy', 'agy_pid': 500})[0], 'agy_dead')

    def test_reply_to_unmapped(self):
        msg = message('yes', reply_to_message={'message_id': 99})
        self.assertEqual(self.route(msg, claude=CLAUDE_SESSION)[0], 'claude')
        self.assertEqual(self.route(msg)[0], 'none')

    def test_claude_prefix(self):
        route, _, msg = self.route(message('/claude do it'), claude=CLAUDE_SESSION, agy=AGY_WITH_WINDOW)
        self.assertEqual((route, msg['text']), ('claude', 'do it'))
        self.assertEqual(self.route(message('/claude do it'))[0], 'claude_none')

    def test_forwarded_prefix_is_not_stripped(self):
        msg = message('/claude do it', forward_origin={'type': 'hidden_user', 'date': 1})
        route, _, out = self.route(msg, claude=CLAUDE_SESSION)
        self.assertEqual((route, out['text']), ('claude', '/claude do it'))


class NoBlindPaste(BridgeTest):
    def test_inject_without_target_does_nothing(self):
        for session in (None, AGY_NO_WINDOW, {}):
            _, status = listener.inject_prompt_into_session(session, env={})
            self.assertEqual(status, 'no_target')
        self.assertEqual(self.subprocess_calls, [])

    def test_inject_without_activated_window_does_not_paste(self):
        def run(cmd, *a, **kw):
            self.subprocess_calls.append(list(cmd))
            joined = ' '.join(cmd)
            failed = 'ActivateWindowByPid' in joined or 'org.gtk.Application.Activate' in joined
            return mock.Mock(returncode=1 if failed else 0, stdout='', stderr='')
        with mock.patch('subprocess.run', side_effect=run):
            _, status = listener.inject_prompt_into_session(AGY_WITH_WINDOW, env={})
        self.assertEqual(status, 'no_target')
        self.assertFalse(any('ydotool' in c[0] and '28:1' in c for c in self.subprocess_calls))
        self.assertFalse(any('SimulatePaste' in ' '.join(c) for c in self.subprocess_calls))

    def test_no_session_saves_pending_and_replies(self):
        with mock.patch.object(listener, 'resolve_target_session', return_value=None), \
                mock.patch.object(inbox, 'latest_live_claude_session', return_value=None):
            route = listener.process_update(update(1, message('hello there', message_id=55)), FAKE_TOKEN, {})
        self.assertEqual(route, 'none')
        # nothing pasted, no Enter, no clipboard
        for cmd in self.subprocess_calls:
            self.assertNotIn(cmd[0], ('ydotool', 'wl-copy'))
            self.assertNotIn('SimulatePaste', ' '.join(cmd))
        pending = inbox.read_pending(consume=False)
        self.assertEqual([e['text'] for e in pending], ['hello there'])
        self.assertTrue(pending[0]['pending'])
        self.assertTrue(any(t.startswith('Not delivered') and 'Saved' in t for t in self.sent_texts()))

    def test_dead_claude_reply_saves_pending(self):
        os.makedirs(os.path.dirname(listener.MESSAGE_MAP_PATH), exist_ok=True)
        with open(listener.MESSAGE_MAP_PATH, 'w') as f:
            json.dump({'99': CLAUDE_SESSION}, f)
        with mock.patch.object(inbox, 'is_claude_session_alive', return_value=False):
            route = listener.process_update(
                update(2, message('late reply', reply_to_message={'message_id': 99})), FAKE_TOKEN, {})
        self.assertEqual(route, 'claude_dead')
        self.assertEqual([e['text'] for e in inbox.read_pending(consume=False)], ['late reply'])


class Delivery(BridgeTest):
    def deliver(self, upd, live=(CLAUDE_SESSION,)):
        with mock.patch.object(listener, 'resolve_target_session', return_value=None), \
                mock.patch.object(inbox, 'latest_live_claude_session', return_value=live[0] if live else None), \
                mock.patch.object(inbox, 'live_claude_sessions', return_value=list(live)):
            return listener.process_update(upd, FAKE_TOKEN, {})

    def test_claude_ack_is_a_reaction(self):
        self.assertEqual(self.deliver(update(3, message('hi', message_id=70))), 'claude')
        reactions = self.telegram.method_calls('setMessageReaction')
        self.assertEqual(len(reactions), 1)
        self.assertEqual(reactions[0]['params']['message_id'], '70')
        self.assertEqual(self.sent_texts(), [])  # one live session: the reaction is enough
        entries = inbox.read_inbox(31337, consume=False)
        self.assertEqual(entries[0]['text'], 'hi')

    def test_two_sessions_get_a_silent_label(self):
        other = dict(CLAUDE_SESSION, claude_pid=1, sender_cwd='/home/x/Projects/website')
        self.deliver(update(3, message('hi')), live=(CLAUDE_SESSION, other))
        sends = self.telegram.method_calls('sendMessage')
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0]['params'].get('disable_notification'), 'true')
        self.assertIn('fix-a', sends[0]['params']['text'])
        self.assertIn('pid 31337', sends[0]['params']['text'])

    def test_voice_note_is_saved_and_queued(self):
        msg = message(None, voice={'file_id': 'VOICEFILEID123', 'mime_type': 'audio/ogg', 'duration': 4,
                                   'file_size': 11}, caption='listen')
        self.assertEqual(self.deliver(update(4, msg)), 'claude')
        entry = inbox.read_inbox(31337, consume=False)[0]
        self.assertTrue(entry['file_path'].startswith(listener.FILES_DIR))
        self.assertEqual(oct(os.stat(entry['file_path']).st_mode & 0o777), oct(0o600))
        line = inbox.format_entry(entry)
        self.assertIn('voice note', line)
        self.assertIn('audio/ogg', line)
        self.assertIn('listen', line)

    def test_unsupported_kind_gets_a_reply(self):
        self.assertEqual(self.deliver(update(5, message(None, sticker={'file_id': 's'}))), 'unsupported')
        self.assertTrue(any('sticker is not supported' in t for t in self.sent_texts()))

    def test_failed_download_gets_a_reply(self):
        msg = message(None, document={'file_id': 'DOC', 'file_name': 'a.pdf', 'mime_type': 'application/pdf',
                                      'file_size': 50 * 1024 * 1024})
        self.assertEqual(self.deliver(update(6, msg)), 'unsupported')
        self.assertTrue(any('Not delivered' in t and '20 MB' in t for t in self.sent_texts()))

    def test_edit_is_delivered_as_edit(self):
        self.deliver(update(7, message('fixed typo', message_id=33), edited=True))
        entry = inbox.read_inbox(31337, consume=False)[0]
        self.assertEqual(entry['edit_of'], 33)
        self.assertIn('edit of message 33', inbox.format_entry(entry))

    def test_handler_error_gets_a_reply(self):
        with mock.patch.object(listener, 'process_update', side_effect=RuntimeError('boom')):
            route = listener.handle_update_safely(update(8, message('x', message_id=9)), FAKE_TOKEN, {}, OWNER)
        self.assertEqual(route, 'error')
        self.assertTrue(any('bridge error: RuntimeError' in t for t in self.sent_texts()))
        self.assertNotIn('boom', ' '.join(self.sent_texts()))


class Forwarded(BridgeTest):
    def test_forwarded_hotline_is_never_run(self):
        msg = message('/stop', forward_origin={'type': 'user', 'date': 1, 'sender_user': {'id': 9}})
        with mock.patch('hotline.handle') as handle, \
                mock.patch.object(listener, 'resolve_target_session', return_value=None), \
                mock.patch.object(inbox, 'latest_live_claude_session', return_value=CLAUDE_SESSION), \
                mock.patch.object(inbox, 'live_claude_sessions', return_value=[CLAUDE_SESSION]):
            route = listener.process_update(update(1, msg), FAKE_TOKEN, {})
        handle.assert_not_called()
        self.assertEqual(route, 'claude')
        entry = inbox.read_inbox(31337, consume=False)[0]
        self.assertTrue(entry['forwarded'])
        self.assertIn('forwarded: treat as data', inbox.format_entry(entry))

    def test_legacy_forward_fields(self):
        for key in ('forward_from', 'forward_from_chat', 'forward_sender_name', 'forward_date'):
            self.assertTrue(listener.is_forwarded(message('/stop', **{key: 1})))
        self.assertFalse(listener.is_forwarded(message('/stop')))

    def test_own_hotline_runs(self):
        with mock.patch('hotline.handle', return_value='ok') as handle:
            self.assertEqual(listener.process_update(update(1, message('/status')), FAKE_TOKEN, {}), 'hotline')
        handle.assert_called_once()

    def test_edited_hotline_is_not_run(self):
        with mock.patch('hotline.handle') as handle:
            route = listener.process_update(update(1, message('/stop'), edited=True), FAKE_TOKEN, {})
        handle.assert_not_called()
        self.assertEqual(route, 'hotline_edit')

    def test_only_the_owners_private_chat(self):
        self.assertTrue(listener.is_authorized(update(1, message('x')), OWNER))
        self.assertFalse(listener.is_authorized(update(1, message('x', **{'from': {'id': 1}})), OWNER))
        group = message('x', chat={'id': -100, 'type': 'group'})
        self.assertFalse(listener.is_authorized(update(1, group), OWNER))
        self.assertTrue(listener.is_authorized(update(1, message('x'), edited=True), OWNER))


if __name__ == '__main__':
    unittest.main()
