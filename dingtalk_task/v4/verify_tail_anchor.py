"""逻辑增量 4060: evidence-gated keyed-tail bootstrap for legacy keyless rooms.

Isolated in-memory SQLite only. Never navigates, never sends, no cloud API.
"""
import json
import sqlite3
import unittest
from unittest.mock import patch

import background_sync as bgs
import sync


K1 = 'message-10000000000001'
K2 = 'message-10000000000002'
K3 = 'message-10000000000003'
B1 = '示例项目第1项进度已更新，请核对'
B2 = '示例项目第2项进度已更新，请核对'
B3 = '示例项目第3项进度已更新，请核对'


def structured_evidence(rows):
    out = []
    for r in rows:
        if r[1] == 'time':
            out.append({'direction': 'time', 'sender_source': 'time_divider', 'path': 'structured'})
        else:
            out.append({
                'key': r[0], 'direction': r[1], 'sender': '我',
                'sender_source': 'self', 'sender_type': 'self',
                'path': 'structured', 'has_avatar': True,
                'avatar_url': 'https://static.dingtalk.com/media/avatar.jpg_150x150q90.webp?bizType=avatar',
            })
    return out


class TailAnchor(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        import test_account_fixture as _taf
        self.t = sync.Timeline(':memory:', account_id='11111111-1111-4111-8111-111111111111')
        _taf.stamp_test_db(self.t.db, '11111111-1111-4111-8111-111111111111')
        self.db = self.t.db
        self.db.execute("insert into conversations(id,title,source_key,platform,account_id) values(6,'我（测试本人）','我（测试本人）','dingtalk','11111111-1111-4111-8111-111111111111')")
        author = self.db.execute("select id from people where stable_id='self'").fetchone()[0]
        self.db.execute("insert into identities(room,label,person,sender_type,confidence,stable_id) values(6,'',?,'self',1,'self')", (author,))
        for pos, body in enumerate(['旧快照一', '旧快照二', '旧快照三']):
            self.db.execute('insert into events(room,author,direction,body,raw_body,position,source,message_key,eligible) values(6,?,\'self\',?,?,?,\'snapshot\',NULL,0)',
                            (author, body, body, pos))
        self.rid = 6
        self.title = '我（测试本人）'
        self.live = [[K2, 'self', '', B2, None],
                     [None, 'time', '', '12月26日 23:36', None],
                     [K3, 'self', '', B3, None]]
        self.ev = structured_evidence(self.live)
        self.independent = {'ok': True, 'independent_bottom_evidence': True,
                            'reason': 'ax_content_bottom_geometry', 'jump_hint': False,
                            'has_content_geometry': True, 'at_bottom_geometry': True,
                            'bottom_gap': 64, 'content_bottom': 685, 'toolbar_y': 749, 'room': '我（测试本人）'}
        self.pending_a = [[K1, 'self', '', B1, None], [K2, 'self', '', B2, None]]
        self.pending_b = [[K2, 'self', '', B2, None], [K3, 'self', '', B3, None]]

    def tearDown(self):
        self.assertEqual(self.db.execute('pragma foreign_key_check').fetchall(), [])
        self.db.close()

    def add_pending(self, rows):
        raw = json.dumps(rows, ensure_ascii=False)
        with self.db:
            self.db.execute('insert or ignore into pending values(?,?)', (self.rid, raw))
            self.db.execute('insert or ignore into pending_meta(room,batch,status,reason,row_classes) values(?,?,\'waiting_anchor\',\'no_unique_historical_overlap\',\'["message","message"]\')',
                            (self.rid, raw))

    def health(self, **kw):
        h = {
            'active_room_id': self.rid, 'session_verified': True, 'live_account_verified': True,
            'account_id': '11111111-1111-4111-8111-111111111111', 'window_bound': True, 'chat_window_count': 1,
            'window_mode_7': 'background_occluded', 'dingtalk_pid': 54190,
            'user_typing': False, 'ime_composing': False,
            'bottom_evidence_trusted': False,
        }
        h.update(kw)
        return h

    def test_room6_scenario_chains_pending_and_truthfully_verifies_bottom(self):
        self.add_pending(self.pending_a)
        self.add_pending(self.pending_b)
        before = bgs.verify_visible_chat_bottom(self.db, self.rid, self.live,
                                                scroll_cursor=None, independent_bottom=self.independent)
        self.assertFalse(before['bottom_evidence_trusted'])
        self.assertEqual(before['bottom_evidence_reason'], 'visible_tail_unmatched')
        self.assertEqual(before['latest_db_event_id'], 3)

        h = self.health()
        with patch.object(bgs, 'window_state', return_value={'ok': True, 'dingtalk_pid': 54190, 'window_bound': True}):
            res = bgs.try_keyed_tail_bootstrap(
                type('S', (), {'db': self.db, 't': self.t})(), h, self.title, self.live,
                {'sender_evidence': self.ev, 'scroll_cursor': None},
                independent_bottom=self.independent,
            )
        self.assertTrue(res['ok'], res)
        self.assertEqual(res['reason'], 'keyed_tail_bootstrap')
        self.assertEqual(res['chain_keys'], [K1, K2, K3])
        self.assertEqual(res['consumed_pending'], 2)

        rows = self.db.execute('select id,position,message_key,body,source,eligible from events where room=6 order by position').fetchall()
        self.assertEqual(len(rows), 6)
        self.assertEqual([r[2] for r in rows[:3]], [None, None, None])
        self.assertEqual([r[2] for r in rows[3:]], [K1, K2, K3])
        self.assertEqual([r[1] for r in rows], [0, 1, 2, 3, 4, 5])
        self.assertTrue(all(r[4] == 'snapshot' and r[5] == 0 for r in rows[3:]))
        self.assertEqual(self.db.execute('select count(*) from pending').fetchone()[0], 0)

        after = bgs.verify_visible_chat_bottom(self.db, self.rid, self.live,
                                               scroll_cursor=None, independent_bottom=self.independent)
        self.assertTrue(after['bottom_evidence_trusted'])
        self.assertTrue(after['matched_by_key'])
        self.assertTrue(after['independent_bottom_evidence'])
        self.assertEqual(after['bottom_evidence_reason'], 'matched_visible_tail_and_db_latest')
        self.assertEqual(after['visible_tail_event_id'], after['latest_db_event_id'])
        self.assertEqual(after['visible_tail_event_id'], 6)
        self.assertEqual(self.db.execute('select count(*) from sender_evidence where event_id in (4,5,6)').fetchone()[0], 2)

        # Same key chain recognized again must be strictly idempotent (3 newly keyed rows stay 3).
        res2 = self.t.bootstrap_keyed_tail(self.rid, self.title, self.live, evidence=self.ev)
        self.assertFalse(res2['ok'])
        self.assertEqual(res2['reason'], 'room_already_has_keyed_events')
        self.assertEqual(self.db.execute('select count(*) from events where room=6').fetchone()[0], 6)

    def test_appending_rows_without_independent_bottom_evidence_never_trusts_bottom(self):
        """P0 #1: no independent bottom evidence -> appended keyed rows MUST NOT create bottom trust."""
        self.add_pending(self.pending_a)
        self.add_pending(self.pending_b)
        no_indep = {'ok': True, 'independent_bottom_evidence': False,
                    'reason': 'no_independent_bottom_evidence', 'jump_hint': False,
                    'has_content_geometry': False, 'at_bottom_geometry': False}
        scrolled_geometry = {'ok': True, 'independent_bottom_evidence': False,
                             'reason': 'ax_content_bottom_geometry_scrolled_up', 'jump_hint': False,
                             'has_content_geometry': True, 'at_bottom_geometry': False, 'bottom_gap': 240}
        jump_hint = {'ok': True, 'independent_bottom_evidence': False,
                     'reason': 'jump_to_bottom_hint_visible', 'jump_hint': True,
                     'has_content_geometry': True, 'at_bottom_geometry': True}
        for ib, expected in ((no_indep, 'no_independent_bottom_evidence'),
                             (scrolled_geometry, 'scrolled_up_history_browse'),
                             (jump_hint, 'jump_to_bottom_hint_visible')):
            bot = bgs.verify_visible_chat_bottom(self.db, self.rid, self.live,
                                                 scroll_cursor=None, independent_bottom=ib)
            self.assertFalse(bot['bottom_evidence_trusted'])
            self.assertEqual(bot['bottom_evidence_reason'], expected)
        store = type('S', (), {'db': self.db, 't': self.t})()
        with patch.object(bgs, 'window_state', return_value={'ok': True, 'dingtalk_pid': 54190, 'window_bound': True}):
            res = bgs.try_keyed_tail_bootstrap(store, self.health(), self.title, self.live,
                                               {'sender_evidence': self.ev}, independent_bottom=no_indep)
        # 4062 P0-02: without independent bottom evidence the bootstrap itself is refused (no append at all).
        self.assertFalse(res['ok'])
        self.assertEqual(res['reason'], 'no_independent_bottom_evidence')
        self.assertEqual(self.db.execute('select count(*) from events where room=6 and message_key is not null').fetchone()[0], 0)
        self.assertEqual(self.db.execute('select count(*) from pending').fetchone()[0], 2)
        # Even once keyed rows are legitimately appended with real evidence, a later probe without
        # independent bottom evidence still can never trust the bottom.
        with patch.object(bgs, 'window_state', return_value={'ok': True, 'dingtalk_pid': 54190, 'window_bound': True}):
            res_ok = bgs.try_keyed_tail_bootstrap(store, self.health(), self.title, self.live,
                                                  {'sender_evidence': self.ev}, independent_bottom=self.independent)
        self.assertTrue(res_ok['ok'], res_ok)
        bot_after = bgs.verify_visible_chat_bottom(self.db, self.rid, self.live,
                                                   scroll_cursor=None, independent_bottom=no_indep)
        self.assertFalse(bot_after['bottom_evidence_trusted'], 'appended rows self-established bottom trust')
        self.assertEqual(bot_after['bottom_evidence_reason'], 'no_independent_bottom_evidence')
        self.assertEqual(self.db.execute('select count(*) from events where room=6 and message_key is not null').fetchone()[0], 3)

    def test_scrolled_up_or_jump_hint_never_bootstraps(self):
        self.add_pending(self.pending_a)
        self.add_pending(self.pending_b)
        store = type('S', (), {'db': self.db, 't': self.t})()
        with patch.object(bgs, 'window_state', return_value={'ok': True, 'dingtalk_pid': 54190, 'window_bound': True}):
            up = bgs.try_keyed_tail_bootstrap(store, self.health(), self.title, self.live,
                                              {'sender_evidence': self.ev, 'scroll_cursor': 0.4}, independent_bottom=self.independent)
            self.assertEqual(up, {'ok': False, 'reason': 'scrolled_up_history_browse'})
            jump = bgs.try_keyed_tail_bootstrap(store, self.health(), self.title,
                                                self.live + [[None, 'other', '', '回到最新消息', None]],
                                                {'sender_evidence': self.ev, 'scroll_cursor': None}, independent_bottom=self.independent)
            self.assertEqual(jump, {'ok': False, 'reason': 'jump_to_bottom_hint_visible'})
            scroll = bgs.try_keyed_tail_bootstrap(store, self.health(), self.title, self.live,
                                                  {'sender_evidence': self.ev, 'scroll_cursor': None}, is_scrolling=True, independent_bottom=self.independent)
            self.assertEqual(scroll, {'ok': False, 'reason': 'user_activity_gate'})
        self.assertEqual(self.db.execute('select count(*) from events').fetchone()[0], 3)
        self.assertEqual(self.db.execute('select count(*) from pending').fetchone()[0], 2)

    def test_ambiguous_or_unstructured_evidence_is_rejected(self):
        self.add_pending(self.pending_a)
        self.add_pending(self.pending_b)
        self.add_pending([[K2, 'self', '', B2 + '改', None], [K3, 'self', '', B3, None]])
        store = type('S', (), {'db': self.db, 't': self.t})()
        with patch.object(bgs, 'window_state', return_value={'ok': True, 'dingtalk_pid': 54190, 'window_bound': True}):
            self.assertEqual(bgs.try_keyed_tail_bootstrap(store, self.health(), self.title, self.live,
                                                           {'sender_evidence': self.ev}, independent_bottom=self.independent)['reason'],
                             'no_unique_keyed_pending_chain')
            self.assertEqual(bgs.try_keyed_tail_bootstrap(store, self.health(), self.title, self.live,
                                                           {'sender_evidence': [{'path': 'legacy'}] * 3}, independent_bottom=self.independent)['reason'],
                             'live_rows_not_structured_keyed')
        self.assertEqual(self.db.execute('select count(*) from events').fetchone()[0], 3)

    def test_existing_keyed_timeline_and_unconfirmed_tail_are_rejected(self):
        self.add_pending(self.pending_b)
        self.db.execute("update events set message_key='message-old-key' where id=3")
        self.assertEqual(self.t.bootstrap_keyed_tail(self.rid, self.title, self.live, evidence=self.ev)['reason'],
                         'room_already_has_keyed_events')
        self.db.execute("update events set message_key=NULL where id=3")
        self.assertEqual(self.t.bootstrap_keyed_tail(self.rid, self.title, self.live, evidence=self.ev,
                                                     at_bottom=False)['reason'], 'guard_rejected')
        self.assertEqual(self.t.bootstrap_keyed_tail(self.rid, self.title,
                                                     [[K3, 'self', '', B3, None]], evidence=structured_evidence([[K3, 'self', '', B3, None]]))['reason'],
                         'no_unique_keyed_pending_chain')
        self.assertEqual(self.db.execute('select count(*) from events').fetchone()[0], 3)


if __name__ == '__main__':
    unittest.main(verbosity=2)
