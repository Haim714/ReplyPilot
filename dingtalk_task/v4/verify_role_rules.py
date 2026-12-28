"""Synthetic contacts only. No live model or real send adapter."""
import unittest
from unittest.mock import patch

import role_rules as rr
import verify_scoped_reply as fixture


class Roles(unittest.TestCase):
    def setUp(self):
        fixture.Scoped.setUp(self)
        rr.sr.configure(self.db,1,2)
        self.edit=dict(person=2,name='测试联系人甲',role='同事')

    def review(self,roles=rr.ROLES,edit=None):
        q=dict(roles=list(roles),edit=edit,confirm=True)
        return dict(q,token=rr.preview(self.db,q)['token'])

    def apply(self,*args,**kwargs):
        return rr.apply(self.db,self.review(*args,**kwargs))

    def test_enable_once(self):
        self.apply(edit=self.edit)
        scope=rr.ds.binding(self.db)
        self.assertEqual(scope[:2],(1,2))
        identity=rr.ds._identity(self.db,scope)
        self.assertTrue(rr.ds._remember(self.db,scope,identity))
        self.apply()
        self.assertEqual(scope,rr.ds.binding(self.db))
        self.assertTrue(rr.ds._saved(self.db,identity))
        self.assertEqual(rr.status(self.db,{})['count'],1)
        self.apply(roles=['普通联系人'])
        self.assertIsNone(rr.ds.binding(self.db))
        self.assertFalse(rr.ds._saved(self.db,identity))
        self.apply()
        self.assertNotEqual(rr.ds.binding(self.db)[2],scope[2])

    def test_unclassified(self):
        rr.sr.executor.save_real_send_policy(self.db,dict(real_send_authorized_rooms=[1,2],real_send_authorized_contacts=[2,3]))
        self.apply()
        self.assertIsNone(rr.dm.get(self.db,2))
        self.assertEqual(rr.status(self.db,{})['labels']['3'],'未分类')

    def test_denied(self):
        rr.rp.set_contact_execution_policy(self.db,2,role='普通联系人',forbid_auto_reply=True)
        self.apply(edit=dict(self.edit,role='普通联系人'))
        self.assertTrue(rr.rp.get_contact_execution_policy(self.db,2)['forbid_auto_reply'])
        self.assertFalse(rr.sr.active(self.db))

    def test_room_blocked(self):
        rr.rp.set_room_execution_policy(self.db,1,room_kind='direct',mode='never_auto_reply')
        self.apply(edit=self.edit)
        self.assertFalse(rr.sr.active(self.db))

    def test_reclassified(self):
        self.apply()
        self.apply(edit=dict(self.edit,role='仅人工处理'))
        self.assertFalse(rr.sr.active(self.db))
        self.apply()
        self.assertFalse(rr.sr.active(self.db))

    def test_stale(self):
        stale=self.review(edit=self.edit)
        rr.rp.set_room_execution_policy(self.db,1,room_kind='direct',mode='never_auto_reply')
        with self.assertRaises(ValueError):rr.apply(self.db,stale)
        self.assertFalse(rr.installed(self.db))

    def test_atomic(self):
        with patch.object(rr.sr,'configure',return_value='failure'),self.assertRaises(ValueError):self.apply(edit=self.edit)
        self.assertFalse(rr.installed(self.db))
        self.assertEqual(rr.rp.get_contact_execution_policy(self.db,2)['role'],'普通联系人')

    def test_missing_real_permission(self):
        rr.sr.executor.save_real_send_policy(self.db,dict(real_send_authorized_contacts=[]))
        self.apply(edit=self.edit)
        self.assertFalse(rr.sr.active(self.db))
        self.assertEqual(rr.status(self.db,{})['labels']['2'],'无发送权限')

    def test_manual_revoke_not_undone(self):
        self.apply()
        rr.sr.configure(self.db,1,2)
        self.apply()
        self.assertFalse(rr.sr.active(self.db))

    def test_hours_retained(self):
        rr.sr.configure(self.db,1,2,minutes=60,confirmed=True,natural_author=11,confirm_natural=True,
                        persistent=True,hours=('09:00','12:00'))
        self.apply();self.apply([]);self.apply()
        self.assertEqual(tuple(rr.dm.plan(self.db,1)[2:]),('09:00','12:00'))

    def test_shared_only_when_both_enabled(self):
        rr.sr.executor.save_real_send_policy(self.db,dict(real_send_authorized_rooms=[1,2],real_send_authorized_contacts=[2,3]))
        rr.rp.set_contact_execution_policy(self.db,3,role='同事')
        self.apply()
        source=rr.ds.binding(self.db)
        self.assertEqual(source[:2],(1,2))
        self.assertTrue(rr.shared_scope(self.db,source,2,3))
        self.assertFalse(rr.shared_scope(self.db,source,2,2))
        rr.rp.set_contact_execution_policy(self.db,3,role='禁止自动回复')
        self.assertFalse(rr.shared_scope(self.db,source,2,3))


if __name__=='__main__':unittest.main()
