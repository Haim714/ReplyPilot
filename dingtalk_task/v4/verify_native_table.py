import json
import sqlite3
import subprocess
import unittest
from unittest.mock import patch
import background_sync as bg

class NativeTable(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.executescript("create table conversations(id,title);insert into conversations values(7,'test');create table context_events(id integer primary key,room,position,direction,body);")
        self.rows=[[None,'other','','aaa',None],[None,'self','','bbb',None],[None,'other','','ccc',None]]
        self.db.executemany('insert into context_events(room,position,direction,body) values(7,?,?,?)',[(i,r[1],r[3]) for i,r in enumerate(self.rows)])
    def test_duplicate_bubble_preserved(self):
        rows=self.rows+self.rows[-1:]
        changes=self.db.total_changes
        self.assertEqual(bg.native_overlap_info(self.db,('test',rows)),{'native_overlap':3,'native_matched_room_id':7})
        self.assertEqual(len(rows),4)
        self.assertEqual(changes,self.db.total_changes)
    def test_wrong_direction(self):
        self.rows[1][1]='other'
        self.assertNotIn('native_matched_room_id',bg.native_overlap_info(self.db,('test',self.rows)))
    def test_ambiguous_title(self):
        self.db.execute("insert into conversations values(8,'test')")
        self.assertNotIn('native_matched_room_id',bg.native_overlap_info(self.db,('test',self.rows)))
    def test_readonly_flag_opt_in(self):
        with patch.object(bg.subprocess,'run',return_value=subprocess.CompletedProcess([],0,json.dumps(['test',self.rows,[],None,{}]).encode(),b'')) as mock:
            bg.read({})
            self.assertNotIn('--native-readonly',mock.call_args.args[0])
            bg.read({},allow_native=True)
            self.assertIn('--native-readonly',mock.call_args.args[0])

    def test_native_account_and_room_guard(self):
        self.db.executescript("create table sync_state(key text primary key,value);alter table conversations add column kind;alter table conversations add column platform;alter table conversations add column account_id;update conversations set kind='direct',platform='dingtalk',account_id='default';")
        page=('test',self.rows)
        self.assertIsNone(bg.native_history_guard(self.db,page,12))
        bg.confirm_account_binding(self.db,dingtalk_pid=12)
        self.assertEqual(bg.native_history_guard(self.db,page,12),(7,3))
        self.assertIsNone(bg.native_history_guard(self.db,page,13))
        self.assertIsNone(bg.native_history_guard(self.db,page,None))
        self.db.execute("update conversations set kind='group'")
        self.assertIsNone(bg.native_history_guard(self.db,page,12))
    def test_changed_page_no_write(self):
        with patch.object(bg,'window_state',return_value={'dingtalk_pid':12}),patch.object(bg,'read',return_value=('other',self.rows)),patch.object(bg,'Store') as store:
            self.assertEqual(bg.save_native_history(None,('test',self.rows),{'reader_path':'native_table','read_only':True},12),'page_changed')
            store.assert_not_called()
