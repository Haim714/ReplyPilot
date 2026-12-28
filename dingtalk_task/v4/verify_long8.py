"""Regression for a long flat-table preview arriving behind a deferred inbox item."""
import json
import unittest
import background_ops as ops
import discover_sessions as discovery
import inbox_pipeline as pipeline
import verify_inbox_pipeline as fixture


class Burst(fixture.Inbox):
    def test_deferred_burst(self):
        self.discover(1)
        self.h['_highlight_only_window']=(54190,111)
        self.tick()
        prior=self.db.execute('SELECT task_id,payload_json FROM background_task_queue').fetchone()
        self.text='前段'+('测试'*210)+'末尾'
        def node(x,y,v):
            return dict(r='text',x=x,y=y,w=20,h=20,v=v)
        payload={'ok':True,'containers':[dict(role='AXTable',x=0,y=0,w=580,h=90,items=[
            node(58,8,self.target),node(58,30,self.text),node(550,30,'3')])]}
        for _ in range(2):
            discovery.discover(self.db,payload,current_room=self.origin)
            self.tick()
        (tid,raw,reason),=self.db.execute('SELECT task_id,payload_json,reason FROM background_task_queue')
        self.assertEqual((tid,reason),(prior[0],'waiting_full_body_on_open'))
        data=json.loads(raw)
        self.assertEqual(data['unread_before'],3)
        self.assertEqual(data['prior_sources'],[dict(key=json.loads(prior[1])['source_key'],unread=1)])
        self.assertEqual(self.sequence,[self.origin]);self.assertFalse(self.jobs())
        self.rows += [['k12','other','李华','第二条内容',None],['k13','other','李华',self.text,None]]
        self.store.put(self.target,self.rows,expected_room_id=2)
        with self.db:
            discovery.reconcile_discovery(self.db,new_event_ids=[11,12,13],current_room=self.target)
        payload['containers'][0]['items'].pop()
        discovery.discover(self.db,payload,current_room=self.target)
        self.assertFalse(pipeline.reconcile_natural_open(self.db,2,[12,13],self.rows))
        self.assertTrue(pipeline.reconcile_natural_open(self.db,2,[11,12,13],self.rows))
        self.assertFalse(pipeline.reconcile_natural_open(self.db,2,[11,12,13],self.rows))
        self.assertEqual(len(self.jobs()),1)
        self.assertEqual(json.loads(self.jobs()[0][2]),[11,12,13])
        self.assertEqual(self.jobs()[0][-1],0)


if __name__=='__main__':
    unittest.main()
