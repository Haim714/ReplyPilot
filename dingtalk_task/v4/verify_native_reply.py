import unittest
from native_reply import candidate_ids, _retry_anchor

class NativeContinuity(unittest.TestCase):
    def setUp(self):
        self.prev=(11,22,33,100,(1,2,3,4,5))
    def check(self,ids,**kw):
        return candidate_ids(kw.get('prev',self.prev),kw.get('now',103),kw.get('rid',11),kw.get('pid',22),kw.get('win',33),[(x,) for x in ids])
    def test_fresh(self):self.assertEqual(self.check([3,4,5,6,7]),[6,7])
    def test_baseline(self):self.assertEqual(self.check([3,4,5,6],prev=None),[])
    def test_repeat(self):self.assertEqual(self.check([1,2,3,4,5]),[])
    def test_retry_keeps_age_and_target(self):
        tail=[(i,i,'other','sample',9) for i in range(3,7)]
        ticket=_retry_anchor(self.prev,103,11,22,33,tail)
        self.assertEqual(ticket[:5],self.prev)
        self.assertEqual(_retry_anchor(ticket,110,11,22,33,tail),ticket)
        for args in ((116,11,22,33),(105,12,22,33),(104,11,23,33),(104,11,22,34)):
            self.assertIsNone(_retry_anchor(ticket,*args,tail))
    def test_retry_blocks_changed_body_sender_self_and_restart(self):
        tail=[(i,i,'other','sample',9) for i in range(3,7)]
        ticket=_retry_anchor(self.prev,103,11,22,33,tail)
        self.assertIsNone(_retry_anchor(None,104,11,22,33,tail))
        for row in [(6,6,'other','changed',9),(6,6,'other','sample',7),(6,6,'self','sample',9)]:
            self.assertIsNone(_retry_anchor(ticket,105,11,22,33,tail[:-1]+[row]))
    def test_changed_target(self):
        for kw in ({'win':34},{'pid':23},{'rid':12},{'now':120}):self.assertEqual(self.check([3,4,5,6],**kw),[])
    def test_old_or_missing(self):
        for ids in ([1,2,3],[1,3,5,6],[4,5,6],[3,4,5,1]):self.assertEqual(self.check(ids),[])
