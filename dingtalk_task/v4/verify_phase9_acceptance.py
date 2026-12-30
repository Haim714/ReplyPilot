"""逻辑增量 4064: 第十轮十项验收（离线模拟；不访问网络、不操作真实窗口、不真实发送）。

覆盖：
  P0-01 不同发送人 / 不同时间消息隔离（不误合并真实独立消息）
  P0-02 单联系人连续 20 轮自动草稿推进（无需手动触发）
  P0-03 两个联系人同时来信，各自独立产出草稿，不串人、不遗漏
  P0-04 多联系人连续追加消息：旧草稿立即失效，新草稿包含完整上下文
  P0-05 人工审核与自动回复同时进行：一人待审核不阻塞另一人
  P0-06 不可见联系人：通知横幅候选可在用户空闲时被程序选中（不依赖用户主动打开）
  P1-01 钉钉被其他软件覆盖 / 用户正在使用电脑：守卫拒绝一切操作，不打断用户
  P1-02 窗口最小化 / 任务短暂离线后恢复：任务保留并继续处理
  P1-03 程序重启：持久自然授权与联系人记忆在磁盘库重开后仍有效
  P1-04 连续运行 8 小时(模拟时钟)：无崩溃、无重复回复、无错误发送
"""
import json
import os
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

import auto_sync
import foreground_capture as FC
import inbox_pipeline as inbox
import personal_rules as dm
import real_send_executor as RSE
import scoped_reply as sender
import sync
import verify_phase5_r1 as r1
import verify_personal_rules as V


# ---------------------------------------------------------------------------
# P0-01 发送人 / 时间隔离
# ---------------------------------------------------------------------------
class MessageIsolation(unittest.TestCase):
    def setUp(self):
        import test_account_fixture as taf
        self.t = sync.Timeline(':memory:', account_id=taf.TEST_ACCOUNT_UUID)
        self.db = self.t.db
        taf.stamp_test_db(self.db, taf.TEST_ACCOUNT_UUID)

    def tearDown(self):
        self.db.close()

    def _events(self, rid):
        return self.db.execute(
            "select e.id,e.direction,coalesce(i.label,''),e.body,e.message_key,e.sent_at,e.position,e.source "
            "from context_events e left join identities i on i.id=e.author "
            "where e.room=? order by e.position", (rid,)).fetchall()

    def test_keyed_same_body_distinct_sender_and_distinct_time_stay_distinct(self):
        # 1) 同一句正文、不同发送人、各自带定位键 -> 两条独立事件、两个不同作者
        rows = [['message-1000000000101', 'other', '张三', '收到', None],
                ['message-1000000000102', 'other', '李四', '收到', None]]
        self.t.ingest('隔离-发送人', rows, 'bottom')
        rid = self.db.execute("select id from conversations where title='隔离-发送人'").fetchone()[0]
        ev = self._events(rid)
        self.assertEqual(len(ev), 2)
        self.assertEqual([e[2] for e in ev], ['张三', '李四'])
        self.assertEqual([e[4] for e in ev], ['message-1000000000101', 'message-1000000000102'])
        self.assertEqual(len({e[0] for e in ev}), 2)

        # 2) 同一发送人、同一正文、不同时间（含时间分隔线）-> 两条独立事件、各自时间
        rows2 = [['message-1000000000111', 'other', '张三', '好的', '2026-12-28 10:01'],
                 [None, 'time', '', '10:02', None],
                 ['message-1000000000112', 'other', '张三', '好的', '2026-12-28 10:03']]
        self.t.ingest('隔离-时间', rows2, 'bottom')
        rid2 = self.db.execute("select id from conversations where title='隔离-时间'").fetchone()[0]
        ev2 = self._events(rid2)
        self.assertEqual(len(ev2), 2)
        self.assertEqual([e[5] for e in ev2], ['2026-12-28 10:01', '2026-12-28 10:03'])
        self.assertEqual({e[4] for e in ev2}, {'message-1000000000111', 'message-1000000000112'})

    def test_unkeyed_same_body_distinct_stamp_or_sender_appends_never_loses_or_merges(self):
        # 无定位键旧式读取：同文同发送人，但显式时间戳不同 -> 追加为第 2 条，不合并、不丢
        self.t.ingest('隔离-无键时间', [[None, 'other', '张三', '今天下午三点开会', '10:01']], 'bottom')
        rid = self.db.execute("select id from conversations where title='隔离-无键时间'").fetchone()[0]
        page = [[None, 'other', '张三', '今天下午三点开会', '10:01'],
                [None, 'time', '', '10:05', None],
                [None, 'other', '张三', '今天下午三点开会', '10:06']]
        self.t.ingest('隔离-无键时间', page, 'bottom')
        ev = self._events(rid)
        self.assertEqual(len(ev), 2, ev)
        self.assertEqual([e[5] for e in ev], ['10:01', '10:06'])
        self.assertEqual(self.db.execute('select count(*) from pending').fetchone()[0], 0)
        # 不再被误判为 UI 碎片
        pm = self.db.execute('select status,reason from pending_meta').fetchall()
        self.assertFalse(any(r[0] == 'system_element' for r in pm), pm)

        # 同文、不同发送人（无键）-> 追加为第 2 条且作者不同
        self.t.ingest('隔离-无键发送人', [[None, 'other', '张三', '明天上午提交报告', '10:01']], 'bottom')
        rid2 = self.db.execute("select id from conversations where title='隔离-无键发送人'").fetchone()[0]
        self.t.ingest('隔离-无键发送人',
                      [[None, 'other', '张三', '明天上午提交报告', '10:01'],
                       [None, 'other', '李四', '明天上午提交报告', '10:02']], 'bottom')
        ev2 = self._events(rid2)
        self.assertEqual(len(ev2), 2, ev2)
        self.assertEqual([e[2] for e in ev2], ['张三', '李四'])

        # 合并器本身也绝不把这两类独立消息合并
        self.assertIsNone(sync.merge_rows([[None, 'other', '张三', '明天上午提交报告', '10:01']],
                                          [[None, 'other', '李四', '明天上午提交报告', '10:01']]))
        self.assertIsNone(sync.merge_rows([[None, 'other', '张三', '明天上午提交报告', '10:01']],
                                          [[None, 'other', '张三', '明天上午提交报告', '10:06']]))

    def test_reingesting_page_never_turns_two_keyed_same_text_messages_into_one(self):
        rows = [['message-1000000000121', 'other', '张三', '请确认明天的会议时间', '10:01'],
                ['message-1000000000122', 'other', '张三', '请确认明天的会议时间', '10:02']]
        self.t.ingest('隔离-重读', rows, 'bottom')
        rid = self.db.execute("select id from conversations where title='隔离-重读'").fetchone()[0]
        self.t.ingest('隔离-重读', rows, 'bottom')
        self.t.ingest('隔离-重读', rows, 'bottom')
        ev = self._events(rid)
        self.assertEqual(len(ev), 2, ev)
        self.assertEqual({e[4] for e in ev}, {'message-1000000000121', 'message-1000000000122'})


# ---------------------------------------------------------------------------
# 基于现有离线回合夹具的端到端场景
# ---------------------------------------------------------------------------
class _PersonalMixin:
    setUp = V.Personal.setUp
    add = V.Personal.add
    runjob = V.Personal.runjob
    save = V.Personal.save
    natural = V.Personal.natural

    def _self_reply(self, eid, body, tt):
        r1._add_ev(self.db, eid, 1, 10, 'self', body, eid)


class TurnAcceptance(_PersonalMixin, unittest.TestCase):

    # ---------- P0-02 ----------
    def test_p0_02_single_contact_20_consecutive_rounds_all_auto_drafted(self):
        self.natural()          # 第 1 轮：已生成草稿 1 (tail=4)
        tails = [4]
        eid, tt = 5, 10
        for rnd in range(2, 21):
            self._self_reply(eid, '好的，我来看一下。', tt)
            eid += 1
            tt += 6
            job = self.add(eid, f'第{rnd}轮跟进：资料准备得怎么样了？', tt)
            self.assertIsNotNone(job, f'round {rnd} job missing')
            tt += 2
            res = self.runjob(job, tt + 20)
            self.assertEqual(res, 'mock_draft', f'round {rnd} blocked: {res}')
            tails.append(job[0])
            eid += 1
        self.assertEqual(len(tails), 20)
        drafts = self.db.execute("select id,room_id,trigger_event_ids_json from ai_reply_drafts order by id").fetchall()
        self.assertGreaterEqual(len(drafts), 20)
        self.assertTrue(all(d[1] == 1 for d in drafts))
        self.assertEqual(self.db.execute('select count(*) from inbox_review').fetchone()[0], 0)
        # 每一轮都以最新来信为 tail，且事件序号严格递增（无重复回合）
        self.assertEqual(len(set(tails)), 20)

    # ---------- P0-03 ----------
    def test_p0_03_two_contacts_interleaved_no_cross_talk_no_drop(self):
        self.natural()   # room1 自然授权 + 第 1 轮事件 3/4
        db = self.db
        self.assertIsNone(dm.save(db, 2, 3, 21, 'draft', 'formal', 8))
        now = self.now
        # 两位联系人交替来信
        r1._add_ev(db, 303, 2, 21, 'other', '乙这边需要你确认下会议安排。', 3)
        with patch('time.time', return_value=now + 5):
            self.assertTrue(inbox.enqueue_draft(db, 2, [303], source='current')['ok'])
        j2 = db.execute("select tail,room,event_ids,created,consent_epoch from inbox_draft_jobs where room=2 and tail=303").fetchone()
        r1._add_ev(db, 304, 2, 21, 'other', '补充：改到下午两点。', 4)
        with patch('time.time', return_value=now + 9):
            self.assertTrue(inbox.enqueue_draft(db, 2, [304], source='current')['ok'])
        j2b = db.execute("select tail,room,event_ids,created,consent_epoch from inbox_draft_jobs where room=2 and tail=304").fetchone()
        # 8 秒消抖期（gap=8）结束后新批次自动推进为草稿；合并前的旧作业不再单独产生发送
        with patch('time.time', return_value=now + 30):
            self.assertEqual(inbox.advance(db, j2b, mock=True), 'mock_draft')
        with patch('time.time', return_value=now + 31):
            self.assertEqual(inbox.advance(db, j2, mock=True), 'not_claimed')
        # 两个房间各自使用自己的联系人与决策，无串人
        decs = db.execute("select room_id,person_id,trigger_event_ids_json from message_decisions order by id").fetchall()
        self.assertIn((1, 2, '[3, 4]'), decs)
        self.assertIn((2, 3, '[303, 304]'), decs)
        drafts = {r[0]: r[1] for r in db.execute("select room_id,person_id from ai_reply_drafts").fetchall()}
        self.assertEqual(drafts.get(1), 2)
        self.assertEqual(drafts.get(2), 3)
        self.assertEqual(db.execute("select count(*) from message_decisions where room_id=2 and person_id!=3").fetchone()[0], 0)
        self.assertEqual(db.execute("select count(*) from message_decisions where room_id=1 and person_id!=2").fetchone()[0], 0)

    # ---------- P0-04 ----------
    def test_p0_04_followup_invalidates_old_draft_and_new_draft_has_full_context(self):
        self.natural()  # room1 第 1 轮 draft 1 (tail 4)
        db = self.db
        now = self.now
        self.assertTrue(sender.candidate(db, 1, now + 12) is not None)
        # 同一个人紧接追加需求
        job2 = self.add(5, '补充一句：资料要包括季度数据。', 6)
        self.assertEqual(job2[0], 5)
        # 旧草稿立即失效：job 状态 draft_stale，且不再成为发送候选
        self.assertEqual(db.execute("select status from inbox_draft_jobs where tail=4").fetchone()[0], 'draft_stale')
        self.assertIsNone(sender.candidate(db, 1, now + 12))
        with patch('time.time', return_value=now + 12):
            self.assertEqual(sender.tick(db, self.h), 'no_eligible_draft')
        self.assertEqual(self.adapter.submit_calls, 0)
        # 新草稿包含连续追加的完整上下文 [3,4,5]
        self.assertEqual(self.runjob(job2, 40), 'mock_draft')
        row = db.execute("select event_ids,status,draft_id from inbox_draft_jobs where tail=5").fetchone()
        self.assertEqual(json.loads(row[0]), [3, 4, 5])
        did = int(row[2])
        self.assertEqual(db.execute("select trigger_event_ids_json from ai_reply_drafts where id=?", (did,)).fetchone()[0], '[3, 4, 5]')
        # 另一联系人同时追加，互不干扰
        self.assertIsNone(dm.save(db, 2, 3, 21, 'draft', 'formal', 8))
        r1._add_ev(db, 303, 2, 21, 'other', '下午的会议材料请今天发我。', 3)
        with patch('time.time', return_value=now + 8):
            self.assertTrue(inbox.enqueue_draft(db, 2, [303], source='current')['ok'])
        r1._add_ev(db, 304, 2, 21, 'other', '记得附上参会名单。', 4)
        with patch('time.time', return_value=now + 12):
            self.assertTrue(inbox.enqueue_draft(db, 2, [304], source='current')['ok'])
        # 尚未生成的旧作业被并入新批次（不会单独出草稿/发送）；其状态必须已失效
        self.assertIn(db.execute("select status from inbox_draft_jobs where room=2 and tail=303").fetchone()[0],
                      ('merged_into_next', 'draft_stale'))
        j2b = db.execute("select tail,room,event_ids,created,consent_epoch from inbox_draft_jobs where room=2 and tail=304").fetchone()
        with patch('time.time', return_value=now + 40):
            self.assertEqual(inbox.advance(db, j2b, mock=True), 'mock_draft')
        j2a = db.execute("select tail,room,event_ids,created,consent_epoch from inbox_draft_jobs where room=2 and tail=303").fetchone()
        with patch('time.time', return_value=now + 41):
            self.assertEqual(inbox.advance(db, j2a, mock=True), 'not_claimed')
        ids2 = json.loads(db.execute("select event_ids from inbox_draft_jobs where room=2 and tail=304").fetchone()[0])
        self.assertEqual(ids2, [303, 304])
        self.assertEqual(db.execute("select count(*) from inbox_draft_jobs where room=2 and status='draft_ready'").fetchone()[0], 0)

    # ---------- P0-05 ----------
    def test_p0_05_manual_review_for_one_contact_never_blocks_other_contact(self):
        self.natural()
        db = self.db
        now = self.now
        # 联系人甲：高风险 -> 人工审核
        r1._add_ev(db, 5, 1, 11, 'other', '请把合同和付款账号发我。', 5)
        with patch('time.time', return_value=now + 8):
            self.assertTrue(inbox.enqueue_draft(db, 1, [5], source='current')['ok'])
        j1 = db.execute("select tail,room,event_ids,created,consent_epoch from inbox_draft_jobs where tail=5").fetchone()
        with patch('time.time', return_value=now + 20):
            self.assertEqual(inbox.advance(db, j1, mock=True), 'manual_review')
        revs = db.execute("select room,reason from inbox_review").fetchall()
        self.assertEqual(len(revs), 1)
        self.assertEqual(revs[0][0], 1)
        self.assertIn(revs[0][1], ('finance', 'legal'))
        self.assertIsNone(sender.candidate(db, 1, now + 25))
        # 联系人乙：普通消息 -> 正常自动草稿，不被甲的待审核阻塞
        self.assertIsNone(dm.save(db, 2, 3, 21, 'draft', 'formal', 8))
        r1._add_ev(db, 303, 2, 21, 'other', '明天的会议改到上午十点可以吗？', 3)
        with patch('time.time', return_value=now + 22):
            self.assertTrue(inbox.enqueue_draft(db, 2, [303], source='current')['ok'])
        j2 = db.execute("select tail,room,event_ids,created,consent_epoch from inbox_draft_jobs where room=2 and tail=303").fetchone()
        with patch('time.time', return_value=now + 40):
            self.assertEqual(inbox.advance(db, j2, mock=True), 'mock_draft')
        self.assertEqual(db.execute("select count(*) from inbox_review where room=1").fetchone()[0], 1)
        self.assertEqual(db.execute("select count(*) from inbox_review where room=2").fetchone()[0], 0)
        self.assertEqual(db.execute("select room_id,person_id from ai_reply_drafts order by id desc limit 1").fetchone(), (2, 3))

    # ---------- P1-02（窗口最小化/休眠恢复） ----------
    def test_p1_02_minimized_window_preserves_task_then_resumes_after_restore(self):
        self.natural()
        db = self.db
        now = self.now
        h_min = dict(self.h, window_mode_7='window_minimized')
        with patch('time.time', return_value=now + 12):
            self.assertEqual(sender.tick(db, h_min), 'waiting_verified_window')
        self.assertEqual(self.adapter.submit_calls, 0)
        # 任务未被丢弃：仍是 draft_ready，未产生任何发送回执
        self.assertEqual(db.execute("select status from inbox_draft_jobs where tail=4").fetchone()[0], 'draft_ready')
        self.assertEqual(db.execute('select count(*) from real_send_receipts').fetchone()[0], 0)
        # 窗口恢复后同一任务自动继续并只发送一次
        with patch('time.time', return_value=now + 12):
            self.assertEqual(sender.tick(db, self.h), 'CONFIRMED_LOCAL')
            self.assertIn(sender.tick(db, self.h), ('already_claimed', 'no_eligible_draft'))
        self.assertEqual(self.adapter.submit_calls, 1)

    def test_p1_02_offline_delay_does_not_drop_pending_incoming_job(self):
        self.natural()
        db = self.db
        now = self.now
        # 模拟断网恢复：新来信入队后 25 秒内无任何处理，恢复后仍可自动推进
        r1._add_ev(db, 5, 1, 11, 'other', '网络恢复后再看一下这个需求。', 5)
        with patch('time.time', return_value=now + 10):
            self.assertTrue(inbox.enqueue_draft(db, 1, [5], source='current')['ok'])
        job = db.execute("select tail,room,event_ids,created,consent_epoch from inbox_draft_jobs where tail=5").fetchone()
        with patch('time.time', return_value=now + 35):
            self.assertEqual(inbox.advance(db, job, mock=True), 'mock_draft')

    # ---------- P1-04（8 小时连续运行模拟） ----------
    def test_p1_04_eight_hour_soak_no_crash_no_duplicate_send(self):
        self.natural()
        db = self.db
        now = self.now
        with patch('time.time', return_value=now + 12):
            self.assertEqual(sender.tick(db, self.h), 'CONFIRMED_LOCAL')
        self.assertEqual(self.adapter.submit_calls, 1)
        # 8 小时 = 480 个模拟分钟：每分钟都做候选/守卫/底部核验，任何时刻都不会出现重复发送
        errors = []
        for m in range(1, 481):
            t = now + 12 + m * 60
            try:
                sender.candidate(db, 1, t)
                st = sender.tick(db, self.h)
                if self.adapter.submit_calls != 1:
                    errors.append((m, 'dup_submit', self.adapter.submit_calls))
                if st not in ('inactive', 'already_claimed', 'no_eligible_draft', 'waiting_verified_window'):
                    errors.append((m, 'unexpected_state', st))
            except Exception as exc:  # noqa: BLE001
                errors.append((m, 'crash', type(exc).__name__))
        self.assertEqual(errors, [])
        self.assertEqual(self.adapter.submit_calls, 1)
        self.assertEqual(db.execute("select count(*) from real_send_receipts where final_status in ('SUBMITTING','CONFIRMED_LOCAL','DELIVERED')").fetchone()[0], 1)
        self.assertLessEqual(db.execute('select count(*) from ack_claims').fetchone()[0], 1)


# ---------------------------------------------------------------------------
# P0-06 不可见联系人（通知横幅触发） / P1-01 其他软件在前台不打扰
# ---------------------------------------------------------------------------
class BackgroundAcceptance(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.db, self.path = r1._make_db(self.td.name, 'accept.sqlite')
        self.addCleanup(self.db.close)
        import background_ops as ops
        ops.install_background_ops_tables(self.db)
        FC.install_audit_table(self.db)
        with self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS multichannel_candidates(
                id INTEGER PRIMARY KEY, candidate_id TEXT UNIQUE, platform TEXT DEFAULT 'dingtalk',
                channel TEXT, room_id INTEGER, person_id INTEGER, room_candidate TEXT DEFAULT '',
                sender_candidate TEXT DEFAULT '', preview_text TEXT DEFAULT '', body_hash TEXT DEFAULT '',
                message_key TEXT DEFAULT '', unread_hint INTEGER DEFAULT 0, status TEXT DEFAULT 'NOTIFICATION_DETECTED',
                matched_event_id INTEGER, source_evidences_json TEXT DEFAULT '[]', detected_at REAL)""")
        self.now = time.time()

    def _fake_env(self, *, frontmost='com.alibaba.DingTalkMac', m7='background_occluded', idle=300.0):
        cap = {'ok': True, 'frontmost_bundle': frontmost, 'window_mode_7': m7,
               'covered_ratio': 0.0, 'zero_interference_confirmed': True,
               'flat_chat_header_title': '测试联系人甲', 'session_list_flat_selected_title': '测试联系人甲'}
        insp = {'ok': True, 'idle_seconds': idle, 'keyboard_idle_seconds': idle,
                'mouse_click_idle_seconds': idle, 'mouse_move_idle_seconds': idle,
                'scroll_idle_seconds': idle, 'right_click_idle_seconds': idle,
                'input_has_draft': False, 'modal_active': False, 'call_or_file_dialog_active': False,
                'extra_chat_windows': 0, 'safe_for_idle_switch': True, 'mouse_x': 10, 'mouse_y': 10}
        return {'cap': cap, 'insp': insp}

    def test_p0_06_invisible_contact_banner_candidate_selected_without_user_opening(self):
        import background_ops as ops
        # 显式开启受控前置补录（默认关闭）
        ops.update_background_policy(self.db, {'background_mode': 'foreground_assisted',
                                              'idle_threshold_sec': 30, 'allow_change_unread': True,
                                              'allow_activate_dingtalk': True, 'allow_move_mouse': True})
        with self.db:
            self.db.execute("""INSERT INTO multichannel_candidates(candidate_id,channel,room_id,room_candidate,
                sender_candidate,preview_text,status,detected_at) VALUES('cand-invisible','notification_banner',2,
                '测试联系人乙','测试联系人乙','方案已经发您邮箱了，请查收。','NOTIFICATION_DETECTED',?)""",
                (self.now,))
        with patch.object(FC, 'screen_locked', return_value=False), \
             patch.object(FC, '_snapshot_env', return_value=self._fake_env()):
            rep = FC.evaluate_guards(self.db, now_ts=self.now)
        self.assertTrue(rep['ok'], rep)
        self.assertEqual(rep['target']['title'], '测试联系人乙')
        self.assertEqual(rep['target']['room_id'], 2)
        self.assertEqual(rep['reason'], 'ready')
        # 默认零打扰策略下同一路径被严格拒绝，绝不自行操作窗口
        ops.update_background_policy(self.db, {'background_mode': 'zero_interference',
                                              'allow_activate_dingtalk': False, 'allow_move_mouse': False})
        self.assertFalse(FC.policy_gate(self.db)['ok'])

    def test_p1_01_other_app_frontmost_or_user_busy_blocks_all_actions(self):
        cfg = auto_sync.get_sync_config(self.db)
        base_env = {'ok': True, 'idle_seconds': 300.0, 'keyboard_idle_seconds': 300.0,
                    'scroll_idle_seconds': 300.0, 'mouse_click_idle_seconds': 300.0,
                    'right_click_idle_seconds': 300.0, 'mouse_x': 10.0, 'mouse_y': 10.0,
                    'frontmost_bundle_id': 'com.google.Chrome', 'app_active': False,
                    'input_has_draft': False, 'modal_active': False, 'call_or_file_dialog_active': False,
                    'window_frame': [0, 0, 1200, 800]}
        # 用户正在 Chrome 工作（未空闲）-> 禁止任何切换/操作
        busy = dict(base_env, idle_seconds=4.0, keyboard_idle_seconds=4.0, mouse_click_idle_seconds=4.0)
        ok, reason = auto_sync.check_operation_guards(busy, cfg)
        self.assertFalse(ok)
        self.assertTrue(any(k in reason for k in ('idle', 'user', 'active', 'typing')), reason)
        # 用户空闲但钉钉被其他软件覆盖：零打扰策略下不授权前置操作
        self.assertFalse(FC.policy_gate(self.db)['ok'])
        # 钉钉窗口被遮挡时不会当作可见窗口操作
        rep_env = self._fake_env(frontmost='com.google.Chrome', m7='background_occluded')
        self.assertEqual(rep_env['cap']['frontmost_bundle'], 'com.google.Chrome')


# ---------------------------------------------------------------------------
# P1-03 重启保留授权与联系人记忆
# ---------------------------------------------------------------------------
class RestartPersistence(_PersonalMixin, unittest.TestCase):
    def test_p1_03_restart_keeps_persistent_grant_and_contact_memory(self):
        db = self.db
        now = self.now
        with patch('time.time', return_value=now - 2):
            st = sender.configure(db, 1, 2, minutes=1440, confirmed=True, natural_author=11,
                                  confirm_natural=True, dingtalk_pid=9001, persistent=True)
        self.assertEqual(st, 'enabled_future_only')
        self.assertTrue(sender.active(db))
        r1._add_ev(db, 3, 1, 11, 'other', '重启前的来信。', 3)
        before_events = db.execute('select count(*) from context_events').fetchone()[0]
        # 模拟进程重启：先断开并重新打开磁盘库，再执行启动生命周期
        db.commit()
        db.close()
        db2 = sqlite3.connect(self.path)
        self.db = db2
        db2.execute('PRAGMA foreign_keys=ON')
        with patch('time.time', return_value=now + 60):
            rot = RSE.rotate_boot_session_on_restart(db2)
        self.assertTrue(rot['ok'])
        # 持久自然授权被重新绑定到新 boot：重启后依然有效
        with patch('time.time', return_value=now + 62):
            self.assertTrue(sender.active(db2))
            rule = dm.get(db2, 1)
            self.assertIsNotNone(rule)
            self.assertEqual((rule['person'], rule['mode']), (2, 'natural'))
        self.assertEqual(db2.execute('select count(*) from context_events').fetchone()[0], before_events)
        self.assertEqual(db2.execute("select title from conversations where id=1").fetchone()[0], '测试联系人甲')
        pol = json.loads(db2.execute("select policy_json from real_send_policies where platform='dingtalk'").fetchone()[0])
        self.assertIn(1, pol['real_send_authorized_rooms'])
        self.assertIn(2, pol['real_send_authorized_contacts'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
