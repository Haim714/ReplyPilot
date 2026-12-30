from tempfile import TemporaryDirectory
from pathlib import Path
from sync import Timeline,digest_rows
from test_account_fixture import TEST_ACCOUNT_UUID

def _tl():
    return Timeline(':memory:', account_id=TEST_ACCOUNT_UUID)

def row(direction,sender,body,stamp=None):return [None,direction,sender,body,stamp]

def check(ok,msg):
    if not ok:raise AssertionError(msg)

def bridge_test():
    t=_tl()
    t.ingest('A',[row('other','甲','m%d'%i) for i in range(8,13)],'history')
    pending=[row('other','甲','m%d'%i) for i in range(1,6)]
    t.ingest('A',pending,'history')
    check(t.db.execute('select count(*) from pending').fetchone()==(1,),'无重叠旧页未保留待定位')
    check(t.db.execute('select count(*) from events').fetchone()==(5,),'待定位不应丢已有事件')
    s=t.db.execute('select status,batch from snapshots where room=1 and digest=?',(digest_rows(pending),)).fetchone()
    check(s and s[0]=='pending' and s[1] and 'm1' in s[1],'原始快照未保留')
    bridge=[row('other','甲','m%d'%i) for i in range(4,10)]
    t.ingest('A',bridge,'history')
    t.ingest('A',[row('other','甲','m%d'%i) for i in range(8,13)],'history')
    check(t.db.execute('select count(*) from pending').fetchone()==(0,),'桥接后待定位未自动合并')
    got=[x[0] for x in t.db.execute('select body from events order by position')]
    check(got==['m%d'%i for i in range(1,13)],'桥接合并顺序不符')
    st=t.db.execute('select status from snapshots where room=1 and digest=?',(digest_rows(pending),)).fetchone()
    check(st==('saved',),'合并后快照状态未更新')
    t.db.close()

def duplicate_send_test():
    t=_tl()
    a=row('other','甲','重复');b=row('other','乙','B');c=row('other','丙','C')
    t.ingest('D',[a,b,c],'history')
    t.ingest('D',[a,b,c,a],'history')
    check(t.db.execute('select count(*) from events').fetchone()==(4,),'同文重复发送被合并丢失')
    bodies=[x[0] for x in t.db.execute('select body from events order by position')]
    check(bodies==['重复','B','C','重复'],'重复发送顺序不符')
    for _ in range(10):t.ingest('D',[a,b,c,a],'history')
    check(t.db.execute('select count(*) from events').fetchone()==(4,),'重放新增重复记录')
    check(t.db.execute('select count(*) from pending').fetchone()==(0,),'重复页误入待定位')
    t.db.close()

def bot_stream_test():
    t=_tl()
    q=row('self','','问题')
    thinking=row('other','AI小钉','思考中...\n任务列表我的任务进入项目AI听记')
    final=row('other','AI小钉','@甲 回答内容\n任务列表我的任务进入项目AI听记')
    t.ingest('G',[q,thinking],'history')
    check(t.db.execute('select count(*) from events').fetchone()==(2,),'初始两行写入失败')
    t.ingest('G',[q,final],'history')
    check(t.db.execute('select count(*) from events').fetchone()==(2,),'流式更新被当成新增消息')
    body=t.db.execute("select body from events order by position limit 1 offset 1").fetchone()[0]
    check(body=='@甲 回答内容','流式正文未更新或未清洗工具栏')
    rev=t.db.execute('select reason,old_body,new_body from revisions').fetchall()
    check(rev and rev[0][0]=='stream_update' and '思考中' in rev[0][1] and rev[0][2]=='@甲 回答内容','修订证据未记录')
    t.ingest('G',[q,thinking],'history')
    check(t.db.execute('select count(*) from events').fetchone()==(2,),'旧快照回放新增记录')
    body2=t.db.execute("select body from events order by position limit 1 offset 1").fetchone()[0]
    check(body2=='@甲 回答内容','旧占位快照把完成回复覆盖回退')
    check(t.db.execute('select count(*) from revisions').fetchone()==(1,),'旧快照产生重复修订')
    t.db.close()

def single_duplicate_test():
    t=_tl()
    a=row('other','甲','同一句')
    t.ingest('E',[a],'history')
    t.ingest('E',[a,a],'history')
    check(t.db.execute('select count(*) from events').fetchone()==(1,),'单锚点重复页被强行拼接')
    check(t.db.execute('select count(*) from pending').fetchone()==(1,),'单锚点重复页未保留待定位')
    check(t.db.execute('select count(*) from snapshots where status=\'pending\'').fetchone()==(1,),'待定位快照未留存')
    t.db.close()

def sender_upgrade_test():
    t=_tl()
    t.ingest('F',[row('other','身份未确认','你好')],'history')
    t.ingest('F',[row('other','张三','你好')],'history')
    label=t.db.execute("select coalesce(label,'') from events left join identities on author=identities.id order by position").fetchone()[0]
    check(label=='张三','后到姓名未补全')
    check(t.db.execute('select count(*) from events').fetchone()==(1,),'姓名补全造成重复')
    t.db.close()

def cluster_tail_test():
    t=_tl()
    base=[row('other','甲','旧1'),row('other','乙','旧2'),row('other','AI小钉','旧答')]
    t.ingest('H',base,'history')
    s1=[base[-1],row('self','','新问'),row('other','AI小钉','新答草稿')]
    t.ingest('H',s1,'history')
    check(t.db.execute('select count(*) from events').fetchone()==(3,),'单锚点尾页被直接拼入')
    check(t.db.execute('select count(*) from pending').fetchone()==(1,),'单锚点尾页未保留待定位')
    s2=[base[-1],row('self','','新问'),row('other','AI小钉','新答完成\n任务列表我的任务进入项目AI听记')]
    t.ingest('H',s2,'history')
    s3=[row('self','','新问'),row('other','AI小钉','新答完成'),row('self','','再问')]
    t.ingest('H',s3,'history')
    t.ingest('H',s3,'history')
    check(t.db.execute('select count(*) from pending').fetchone()==(0,),'链式快照桥接后仍待定位')
    got=[x[0] for x in t.db.execute('select body from events order by position')]
    check(got==['旧1','旧2','旧答','新问','新答完成','再问'],'链式合并顺序或流式终稿不符')
    check(t.db.execute('select count(*) from events').fetchone()==(6,),'链式合并数量不符')
    t.db.close()

def mirror_direction_test():
    t=_tl()
    t.ingest('I',[row('other','甲','前一条'),row('self','','我的问题'),row('other','AI小钉','我的回答')],'history')
    t.ingest('I',[row('other','身份未确认','我的问题'),row('other','AI小钉','我的回答')],'history')
    check(t.db.execute('select count(*) from events').fetchone()==(3,),'方向误判快照被当成新消息')
    dirs=[x[0] for x in t.db.execute('select direction from events order by position')]
    check(dirs==['other','self','other'],'方向误判快照覆盖了已保存方向')
    check(t.db.execute('select count(*) from pending').fetchone()==(0,),'周围锚点确认后方向误判未收敛')
    t.db.close()

if __name__=='__main__':
    bridge_test();duplicate_send_test();bot_stream_test();single_duplicate_test();sender_upgrade_test()
    cluster_tail_test();mirror_direction_test()
    print('PASS pending merge, bridge chain, bot stream revision, duplicate send kept, single anchor held')
