import sqlite3
import unittest

from check_passive_burst import coverage


class Check(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.executescript('''CREATE TABLE context_events(room,id,position,direction,message_key,captured_at,body);
            CREATE TABLE discovery_messages(room_id,linked_event_id,source,reason,first_seen,preview_hint);
            CREATE TABLE multichannel_candidates(room_id,matched_event_id,channel,status,detected_at,platform);''')

    def add(self, room, eid, direction='other', channels=('notification_banner','session_list','chat_window')):
        self.db.execute("INSERT INTO context_events VALUES(?,?,?,?,?,datetime(120,'unixepoch'),'sample')",(room,eid,eid,direction,str(eid)))
        for ch in channels:
            self.db.execute("INSERT INTO multichannel_candidates VALUES(?,?,?,'MERGED',120,'dingtalk')",(room,eid,ch))

    def test_all_paths_dedup_and_time_range(self):
        for n in (1,2,3):
            self.add(1,n,channels=('notification_banner','session_list','independent_chat_window','notification_banner'))
        self.db.execute('PRAGMA query_only=ON')
        self.assertEqual(coverage(self.db,100)['longest_run'],3)
        self.assertEqual(coverage(self.db,121)['longest_run'],0)

    def test_different_rooms_self_and_missing_channel(self):
        self.add(1,1)
        self.add(2,2)
        self.add(2,3,'self')
        self.add(2,4)
        self.add(2,5,channels=('notification_banner','session_list'))
        self.add(2,6)
        self.assertEqual(coverage(self.db,100)['consecutive_runs'],0)
        self.assertEqual(coverage(self.db,100)['matched_on_both_hints_and_window'],4)

    def test_raw_sidebar_check_does_not_invent_channel_hits(self):
        for n in (1,2,3):
            self.add(1,n,channels=('chat_window','chat_window'))
        for eid,stamp in ((1,160),(2,120),(3,124),(3,125)):
            self.db.execute("INSERT INTO discovery_messages VALUES(1,?,'session_list','unique_tail_body_match',datetime(?,'unixepoch'),'sample')",(eid,stamp))
        self.db.execute('PRAGMA query_only=ON')
        report=coverage(self.db,100)
        self.assertEqual(report['longest_window_run'],3)
        self.assertEqual(report['matched_incoming']['chat_window'],3)
        self.assertEqual(report['sidebar_exact_snapshots_near_capture'],2)
        self.assertEqual(report['matched_incoming']['session_list'],0)
        self.assertEqual(report['longest_run'],0)

    def test_normalized_equal_is_not_raw_equal(self):
        self.add(1,1,channels=('chat_window',))
        self.db.execute('ALTER TABLE discovery_messages ADD COLUMN preview_norm')
        self.db.execute("INSERT INTO discovery_messages VALUES(1,1,'session_list','unique_tail_body_match',datetime(120,'unixepoch'),'sam ple','sample')")
        self.db.execute('PRAGMA query_only=ON')
        report=coverage(self.db,100)
        self.assertEqual(report['sidebar_exact_snapshots_near_capture'],0)
        self.assertEqual(report['sidebar_exact_before_natural_open']['messages'],0)


if __name__=='__main__':
    unittest.main()
