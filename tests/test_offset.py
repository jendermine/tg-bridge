import time
import unittest
from unittest import mock

from helpers import BridgeTest, FAKE_TOKEN, OWNER, message, update
import inbox
import listener


class OffsetPersistence(BridgeTest):
    def make(self):
        return listener.Listener(FAKE_TOKEN, OWNER, {})

    def test_backlog_is_processed_once_and_announced_silently(self):
        old = int(time.time()) - 3600
        self.telegram.updates = [update(10, message('while down 1', message_id=1, date=old)),
                                 update(11, message('while down 2', message_id=2, date=old))]
        handled = []

        def fake_handle(upd, token, env, owner, backlog=False):
            handled.append((upd['update_id'], backlog))

        with mock.patch.object(listener, 'handle_update_safely', side_effect=fake_handle):
            first = self.make()
            self.assertIsNone(first.offset)
            self.assertEqual(first.start(), 2)
            self.assertEqual(handled, [(10, True), (11, True)])
            self.assertEqual(listener.load_offset(), 12)

            up = [r for r in self.telegram.method_calls('sendMessage') if r['params']['text'].startswith('Bridge up')]
            self.assertEqual(len(up), 1)
            self.assertIn('2 messages', up[0]['params']['text'])
            self.assertEqual(up[0]['params'].get('disable_notification'), 'true')

            # restart: the saved offset is sent to Telegram, so nothing is handled twice
            second = self.make()
            self.assertEqual(second.offset, 12)
            self.assertEqual(second.start(), 0)
            self.assertEqual(handled, [(10, True), (11, True)])
            last_get = self.telegram.method_calls('getUpdates')[-1]
            self.assertEqual(last_get['params']['offset'], '12')

    def test_offset_advances_even_when_handling_fails(self):
        self.telegram.updates = [update(20, message('x'))]
        with mock.patch.object(listener, 'process_update', side_effect=RuntimeError('boom')):
            self.make().start()
        self.assertEqual(listener.load_offset(), 21)
        self.assertTrue(any('bridge error' in t for t in self.sent_texts()))

    def test_stale_hotline_from_backlog_is_not_run(self):
        old = int(time.time()) - 3600
        self.telegram.updates = [update(30, message('/killapp', date=old))]
        with mock.patch('hotline.handle') as handle:
            self.make().start()
        handle.assert_not_called()
        self.assertTrue(any(t.startswith('Not run: /killapp') for t in self.sent_texts()))

    def test_other_users_are_skipped_but_offset_moves(self):
        self.telegram.updates = [update(40, message('spam', **{'from': {'id': 1}}))]
        self.assertEqual(self.make().start(), 0)
        self.assertEqual(listener.load_offset(), 41)
        self.assertEqual(inbox.read_pending(consume=False), [])

    def test_clean_stop_sends_silent_notice(self):
        lst = self.make()
        with mock.patch.object(listener, 'load_credentials', return_value=(FAKE_TOKEN, OWNER)), \
                mock.patch.object(listener, 'Listener', return_value=lst), \
                mock.patch.object(lst, 'start'), \
                mock.patch.object(lst, 'poll_forever', side_effect=listener.Stop()), \
                mock.patch('signal.signal'), mock.patch('builtins.print'):
            listener.main()
        stop = [r for r in self.telegram.method_calls('sendMessage') if r['params']['text'] == 'Bridge stopping.']
        self.assertEqual(len(stop), 1)
        self.assertEqual(stop[0]['params'].get('disable_notification'), 'true')

    def test_signal_while_busy_finishes_the_update(self):
        lst = self.make()
        lst.busy = True
        lst.on_signal()  # does not raise in the middle of an update
        self.assertTrue(lst.stopping)
        lst.busy = False
        with self.assertRaises(listener.Stop):
            lst.on_signal()


if __name__ == '__main__':
    unittest.main()
