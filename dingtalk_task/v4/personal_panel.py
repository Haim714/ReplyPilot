"""Local preferences and review panel. No send bridge, model call or transcript export."""
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import time
import AppKit as A
import config
import draft_session
import listener_service as service
import personal_rules as dm
import scoped_reply as sender


def ready():
    h=service.read_health()
    return (h.get('dm_rules_version',0)>=1 and 0<=time.time()-h.get('heartbeat',0)<20
            and not service.STOP.exists())


def reload_idle(db):
    h=service.read_health()
    if ready():return '新版规则已加载。'
    if not (service.loaded() and h.get('login_agent') and not service.STOP.exists()
            and 0<=time.time()-h.get('heartbeat',0)<15):return '请先恢复正式监听。'
    with db:
        db.execute('BEGIN IMMEDIATE')
        if (sender.active(db) or db.execute("SELECT 1 FROM inbox_draft_jobs WHERE status IN ('generating','waiting_batch','pending_analysis')").fetchone()
                or db.execute("SELECT 1 FROM real_send_receipts WHERE final_status IN ('PREPARING','PREPARED','SUBMITTING')").fetchone()):
            return '仍有临时授权或未完成任务。请在到期并空闲后加载。'
        def proc(pid):
            return subprocess.check_output(['/bin/ps','-p',str(int(pid)),'-o','ppid=,args='],text=True).strip().split(None,1)
        worker=int(h['pid']); parent,cmd=proc(worker);host,supervisor=proc(parent)
        if (not cmd.endswith(' -B '+str(service.D/'background_sync.py')) or int(host)!=h.get('host_pid')
                or not supervisor.endswith(' -B '+str(service.D/'listener_service.py')+' supervise')
                or service.STOP.exists() or service.read_health().get('pid')!=worker):return '监听进程未核实，未重载。'
        os.kill(worker,signal.SIGTERM)
    return '已请求重载。约 10 秒后点刷新，确认显示「规则已加载」。'


def alert(title,detail,button=None):
    a=A.NSAlert.alloc().init();a.setMessageText_(title);a.setInformativeText_(detail)
    a.addButtonWithTitle_('取消' if button else '知道了')
    if button:a.addButtonWithTitle_(button)
    return a.runModal()==A.NSAlertSecondButtonReturn


def build(db):
    win=A.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(A.NSMakeRect(0,0,720,535),
        A.NSWindowStyleMaskTitled|A.NSWindowStyleMaskClosable|A.NSWindowStyleMaskMiniaturizable,A.NSBackingStoreBuffered,False)
    win.setTitle_('信笺助手  ·  钉钉私聊');win.setReleasedWhenClosed_(False)
    root=win.contentView()
    def add(obj,x,y,w,h=26):
        obj.setFrame_(A.NSMakeRect(x,y,w,h));root.addSubview_(obj);return obj
    def label(text,x,y,w=655,size=13,heading=False):
        obj=add(A.NSTextField.labelWithString_(text),x,y,w,25)
        obj.setFont_((A.NSFont.boldSystemFontOfSize_ if heading else A.NSFont.systemFontOfSize_)(size))
        if not heading:obj.setTextColor_(A.NSColor.secondaryLabelColor())
        return obj
    def pop(items,x,y,w):
        obj=add(A.NSPopUpButton.alloc().initWithFrame_pullsDown_(A.NSZeroRect,False),x,y,w)
        obj.addItemsWithTitles_(list(items));return obj
    def button(text,action,x,y,w):return add(A.NSButton.buttonWithTitle_target_action_(text,ctl,action),x,y,w,30)
    peers=dm.contacts(db);reviews=[]
    def pick():
        i=contact.indexOfSelectedItem()
        if i<0 or tuple(peers[i]) not in [tuple(x) for x in dm.contacts(db)]:raise ValueError('contact changed')
        return peers[i]
    def refresh():
        state.setStringValue_('规则已加载' if ready() else '等待加载新版规则')
        load.setEnabled_(not ready());save.setEnabled_(bool(peers) and ready())
        if peers:
            room,person,author,title=pick();r=dm.get(db,room);g=dm.live_grant(db,room,person,time.time())
            value=(r or {}).get('mode','off')
            mode.selectItemAtIndex_(list(dm.MODES).index(value));style.selectItemAtIndex_(list(dm.STYLES).index((r or {}).get('style','natural')))
            gap.selectItemAtIndex_(dm.GAPS.index((r or {}).get('gap',5)))
            msg=dm.MODES[value] if r else '未单独设置，沿用原策略'
            if g:msg=('低风险授权' if dm.is_natural(g[0]) else '仅收悉短句授权')+'至 '+time.strftime('%H:%M:%S',time.localtime(g[1]))
            elif value=='natural':msg='自动授权未生效或已过期，需重新确认'
            status.setStringValue_('当前：'+msg+'   ·   '+('模型会话就绪' if g and draft_session.binding(db) and draft_session.binding(db)[:2]==(room,person) and service.read_health().get('draft_access')=='ready' else '模型会话未确认'))
        reviews.clear();queue.removeAllItems()
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='inbox_review'").fetchone():
            reviews.extend(db.execute('''SELECT v.tail,c.title,v.reason,v.opened FROM inbox_review v JOIN conversations c ON c.id=v.room
                WHERE handled IS NULL ORDER BY v.opened DESC'''))
        count.setStringValue_(f'人工审核   {len(reviews)}')
        for tail,name,reason,stamp in reviews:
            queue.addItemWithTitle_(time.strftime('%m/%d %H:%M',time.localtime(stamp))+f'    {name}   ·   {dm.REASONS.get(reason,reason)}   #{tail}')
        if not reviews:queue.addItemWithTitle_('暂无待审核消息')
        done.setEnabled_(bool(reviews));queue.setEnabled_(bool(reviews))
        preview()
    def preview():
        s=list(dm.STYLES)[style.indexOfSelectedItem()];auto=mode.indexOfSelectedItem()==3
        minutes.setEnabled_(auto);example.setStringValue_('示例  ·  对方说「在吗？」    →    '+dm.EXAMPLES[s][1])
    def apply():
        if not ready():return '请先加载新版规则。'
        room,person,author,title=pick();m=list(dm.MODES)[mode.indexOfSelectedItem()]
        s=list(dm.STYLES)[style.indexOfSelectedItem()];g=dm.GAPS[gap.indexOfSelectedItem()]
        if m!='natural':
            if alert('保存「'+title+'」的规则？',dm.MODES[m]+'。该私聊已有发送授权将同时撤销。只处理后续来信。','确认保存'):
                dm.save(db,room,person,author,m,s,g);return '已保存。该联系人不会自动发送。'
            return
        duration=(10,30,60)[minutes.indexOfSelectedItem()]
        h=service.read_health()
        if h.get('active_room_id')!=room or not h.get('session_verified') or not h.get('live_account_verified'):
            return '请先在钉钉打开此私聊并停在底部，待监听确认后再授权。'
        receipt=db.execute("""SELECT id FROM real_send_receipts WHERE room_id=? AND person_id=? AND is_simulated=0
            AND reply_kind='single_test' AND final_status IN ('CONFIRMED_LOCAL','DELIVERED') ORDER BY id DESC LIMIT 1""",(room,person)).fetchone()
        if not receipt and not sender._authorized(db,room,person,sender.executor.get_real_send_policy(db)):
            return '该私聊没有已核实的单次测试回执，也未完成双方身份及发送授权。可以先选「只生成草稿」。'
        if not alert(f'允许真实发送给「{title}」？',f'钉钉私聊 #{room}  ·  {duration} 分钟  ·  {dm.STYLES[s]}  ·  连发合并 {g} 秒\n仅授权后的新消息。问候、询问是否在、澄清或收悉可自动发送。其他事项交本人处理。GPT 分析可能产生费用。','允许限时发送'):return
        if not ready() or pick()!=(room,person,author,title):return '会话已改变，请重新核实。'
        result=sender.configure(db,room,person,minutes=duration,confirmed=True,natural_author=author,
            style=s,gap=g,confirm_natural=True,test_receipt=receipt[0] if receipt else None,dingtalk_pid=h.get('dingtalk_pid'))
        if result!='enabled_future_only':
            return {'draft_consent_required':'请先启用后台 GPT 草稿。','missing_history_anchor':'聊天记录不足，暂不授权。'}.get(result,'会话身份、发送权限或回执未通过核验，未授权。')
        return '限时授权已保存。等待核实聊天底部后，请点「授权 GPT」，看到模型会话就绪再测试。' if receipt else '限时授权已保存，仍须通过 GPT 与发送策略检查。'
    def action(sender_button):
        if sender_button==load:
            if alert('加载新版规则？','仅在空闲且没有临时授权时重启监听进程，不重置系统权限。','加载'):return reload_idle(db)
        elif sender_button==save:return apply()
        elif sender_button==revoke:
            room,person,*_=pick();sender.configure(db,room,person);return '已撤销该联系人发送授权。'
        elif sender_button==authorize:
            scope=draft_session.binding(db)
            if not scope or scope[:2]!=tuple(pick()[:2]):return '请先确认该测试私聊有有效授权，并等待聊天底部核验完成。'
            draft_session.REQUEST.touch(mode=0o600);return '请在系统面板中确认，随后点刷新。'
        elif sender_button==done and reviews:
            tail,title,reason,_=reviews[queue.indexOfSelectedItem()]
            if alert('已在钉钉处理这条消息？',f'{title}  ·  #{tail}  ·  {dm.REASONS.get(reason,reason)}\n只结束提醒，不发送消息，不重新分析。','标为已处理'):
                now_t=time.time()
                with db:
                    row_r=db.execute('SELECT room FROM inbox_review WHERE tail=? AND handled IS NULL',(tail,)).fetchone()
                    db.execute('UPDATE inbox_review SET handled=? WHERE tail=? AND handled IS NULL',(now_t,tail))
                    if row_r:
                        import message_ledger as ml
                        ml.mark_review_handled(db, row_r[0], tail, terminal_state='已取消', terminal_reason='user_marked_handled', now_ts=now_t)
    def dispatch(obj):
        try:
            if obj in (mode,style):preview();return
            msg=action(obj);refresh()
            if msg:notice.setStringValue_(msg)
        except Exception:
            db.rollback();notice.setStringValue_('操作未核实，请检查外接盘和监听状态，重新打开设置。')
    ctl=Controller.alloc().init();ctl.callback=dispatch;win.setDelegate_(ctl)
    label('联系人与回复',28,479,225,22,True);state=label('',260,475,160)
    load=button('加载新版规则','click:',432,477,145);button('刷新','click:',581,477,110)
    label('钉钉私聊',30,423,95);contact=pop([f'{p[3]}   ·   #{p[0]}' for p in peers],126,426,360)
    revoke=button('撤销此人发送授权','click:',493,425,198)
    status=label('',130,392,570)
    label('处理方式',30,349,95);mode=pop(dm.MODES.values(),126,352,290);minutes=pop(['10 分钟','30 分钟','60 分钟'],427,352,264)
    label('回复风格',30,309,95);style=pop(dm.STYLES.values(),126,312,196);label('连续消息合并',345,309,110)
    gap=pop([f'等待 {x} 秒' for x in dm.GAPS],453,312,238);example=label('',130,278,540)
    label('群聊不继承私聊权限。高风险来信不交给 GPT。',30,229,375)
    authorize=button('授权 GPT','click:',413,231,125);save=button('保存此人规则','click:',544,231,147)
    add(A.NSBox.alloc().init(),30,209,660,1)
    count=label('人工审核',30,162,280,17,True);queue=pop([],27,126,665)
    label('在钉钉核对原文并亲自回复。标记处理不会代发。',30,85,470);done=button('标为已处理','click:',534,86,157)
    notice=label('只对保存后的新消息生效，不补发历史消息。',30,24,668,12)
    for obj in (mode,style,contact):obj.setTarget_(ctl);obj.setAction_('click:')
    refresh();return win,ctl


class Controller(A.NSObject):
    def click_(self,sender):self.callback(sender)
    def windowWillClose_(self,note):A.NSApp().terminate_(None)


if __name__=='__main__':
    app=A.NSApplication.sharedApplication();app.setActivationPolicy_(A.NSApplicationActivationPolicyRegular)
    try:
        db=sqlite3.connect(config.db_path().as_uri()+'?mode=rw',uri=True,timeout=3)
        db.execute('PRAGMA foreign_keys=ON');window,controller=build(db)
    except Exception:
        alert('无法打开设置','请确认 数据盘 外接盘已连接，信笺助手正在运行。');raise SystemExit(1)
    window.center();window.makeKeyAndOrderFront_(None);app.activateIgnoringOtherApps_(True);app.run()
