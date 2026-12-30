import json, re, sqlite3, hashlib, difflib, datetime, calendar
from pathlib import Path
import contacts
import room_identity
import evidence

TOOLBAR=('任务列表','我的任务','进入项目','AI听记','创建任务','查看详情')
UI_WORDS=set(TOOLBAR)|{'全部已读','已送达','未读','已读','回复','点赞','点踩','复制','智能群助手','[交互卡片消息]',
                       '收藏','稍后处理','撤回','多选','更多删除','转发','删除','翻译','引用','搜索','全选','置顶','免打扰'}
BOT_MARKS=('机器人','AI小钉','智能群助手')
RECEIPT_RE=re.compile(r'^(全部已读|已送达|未读|已读|[0-9]+人未读|[0-9]+条回复)$')
TIME_RE=re.compile(r'^(刚刚|[0-9]+(秒|分钟|小时|天|周|个月|年)前|((昨天|今天)\s*)?(上午|下午)?\s*[0-9]{1,2}:[0-9]{2}|(星期|周)[一二三四五六日天].*|(昨天|今天).*|[0-9]{1,2}月[0-9]{1,2}日.*)$')
SYSTEM_RE=re.compile(r'^(对方无应答|对方已取消|通话已取消|未接听|已取消|已拒绝|任务列表|我的任务)$')
TIME_ONLY_RE=re.compile(r'^(凌晨|上午|中午|下午|晚上)?\s*([0-9]{1,2}):([0-9]{2})$')
RELATIVE_RE=re.compile(r'^(刚刚|[0-9]+\s*(秒|分钟|小时|天|周|个月|年)前)$')
DAY_RE=re.compile(r'^(今天|昨天|前天)$')
DAY_TIME_RE=re.compile(r'^(今天|昨天|前天)\s*(凌晨|上午|中午|下午|晚上)?\s*([0-9]{1,2}):([0-9]{2})$')
WEEKDAY_RE=re.compile(r'^(?:星期([一二三四五六日天])(?:\s*(凌晨|上午|中午|下午|晚上)?\s*([0-9]{1,2}):([0-9]{2}))?|周([一二三四五六日天])\s*(凌晨|上午|中午|下午|晚上)?\s*([0-9]{1,2}):([0-9]{2}))$')
MD_RE=re.compile(r'^([0-9]{1,2})[月/-]([0-9]{1,2})日?(?:\s*(凌晨|上午|中午|下午|晚上)?\s*([0-9]{1,2}):([0-9]{2}))?$')
YMD_RE=re.compile(r'^([0-9]{4})[年/-]([0-9]{1,2})[月/-]([0-9]{1,2})日?(?:\s*(凌晨|上午|中午|下午|晚上)?\s*([0-9]{1,2}):([0-9]{2}))?$')
DAYMAP={'一':0,'二':1,'三':2,'四':3,'五':4,'六':5,'日':6,'天':6}


def is_time_label(s):
    t=str(s or '').strip()
    if not t or len(t)>40:return False
    return bool(TIME_ONLY_RE.match(t) or RELATIVE_RE.match(t) or DAY_TIME_RE.match(t) or DAY_RE.match(t) or WEEKDAY_RE.match(t) or MD_RE.match(t) or YMD_RE.match(t))


BAD_SENDER_RE = re.compile(r'^\d+\s*条回复$')


def plausible_sender_label(label):
    """发送人标签必须是像姓名的短文本；界面元素、时间行、整句正文不得建档为人。"""
    t = str(label or '').strip()
    if not t or t in ('身份未确认', '__self__'):
        return False
    if len(t) > 24:
        return False
    if any(m in t for m in BOT_MARKS):
        return True
    if t in UI_WORDS or SYSTEM_RE.fullmatch(t) or RECEIPT_RE.fullmatch(t) or BAD_SENDER_RE.match(t) or t.endswith(('：', ':')):
        return False
    if any(ch in t for ch in '。？！?!；;，,'):
        return False
    if is_time_label(t):
        return False
    return True


def base_person_name(label):
    """人员档案名：去掉钉钉姓名标签末尾的 (昵称/部门) 注释；身份键仍保留完整标签。"""
    t=str(label or '').strip()
    m=re.match(r'^(.{1,24}?)[（(][^（()）]{1,24}[)）]$',t)
    return m.group(1).strip() if m and m.group(1).strip() else t


def hash_avatar(url):
    """头像 AXURL 只保留不可逆短哈希用于跨会话稳定关联，过滤默认头像与临时参数，不存原始地址。"""
    fp, is_def = contacts.normalize_avatar_fingerprint(url)
    return None if is_def else fp


def _hour24(ampm,h):
    h=int(h)
    if ampm in ('下午','晚上'):return h%12+12 if h<12 else h
    if ampm=='中午':return 12 if h==12 else (h+12 if 1<=h<=6 else h)
    if ampm in ('上午','凌晨'):return h%12
    return h


def parse_time_label(s, observed_dt=None):
    try:return _parse_time(s,observed_dt)
    except (ValueError,OverflowError):return dict(sent_at=None,resolved_at=None,source='invalid',precision='unknown',detail=str(s))


def _parse_time(s, observed_dt=None):
    """只把时间分隔线解析为锚点；不确定时不返回 sent_at，绝不拿 captured_at 冒充。"""
    t=str(s or '').strip();now=observed_dt or datetime.datetime.now()
    relative=RELATIVE_RE.match(t)
    if relative:
        n=int(re.match(r'[0-9]+',t).group()) if t!='刚刚' else 0
        unit='秒' if '秒' in t else '分钟' if '分钟' in t else '小时' if '小时' in t else '天' if '天' in t else '周' if '周' in t else '个月' if '个月' in t else '年'
        delta={'秒':n,'分钟':n*60,'小时':n*3600,'天':n*86400,'周':n*7*86400,'个月':n*30*86400,'年':n*365*86400}[unit]
        dt=now-datetime.timedelta(seconds=delta)
        return dict(sent_at=None, resolved_at=dt.isoformat(timespec='seconds'), source='relative_label', precision='relative_range', detail=t)
    day_time=DAY_TIME_RE.match(t)
    if day_time:
        off={'今天':0,'昨天':1,'前天':2}[day_time.group(1)]
        d=(now.date()-datetime.timedelta(days=off))
        h=_hour24(day_time.group(2),day_time.group(3));mi=int(day_time.group(4))
        dt=datetime.datetime(d.year,d.month,d.day,h,mi)
        return dict(sent_at=dt.isoformat(timespec='seconds'), resolved_at=dt.isoformat(timespec='seconds'), source='relative_day', precision='minute', detail=t)
    if DAY_RE.match(t):
        off={'今天':0,'昨天':1,'前天':2}[t]
        dt=(now-datetime.timedelta(days=off)).date()
        return dict(sent_at=None, resolved_at=dt.isoformat(), source='relative_day', precision='date', detail=t)
    wm=WEEKDAY_RE.match(t)
    if wm:
        wch=wm.group(1) or wm.group(5)
        wampm=wm.group(2) if wm.group(1) else wm.group(6)
        wh=wm.group(3) if wm.group(1) else wm.group(7)
        wmi=wm.group(4) if wm.group(1) else wm.group(8)
        wd=DAYMAP[wch]
        diff=(now.weekday()-wd)%7
        if diff==0:diff=7
        d=now.date()-datetime.timedelta(days=diff)
        if wh is not None and wmi is not None:
            dt=datetime.datetime(d.year,d.month,d.day,_hour24(wampm,wh),int(wmi))
            return dict(sent_at=None, resolved_at=dt.isoformat(timespec='seconds'), source='weekday_label', precision='weekday_range', detail=t)
        return dict(sent_at=None, resolved_at=d.isoformat(), source='weekday_label', precision='weekday_range', detail=t)
    m=YMD_RE.match(t)
    explicit_year=bool(m)
    if m:
        y,mo,d=int(m.group(1)),int(m.group(2)),int(m.group(3));ampm,h,mi=m.group(4),m.group(5),m.group(6)
    else:
        m=MD_RE.match(t)
        if not m:
            m=TIME_ONLY_RE.match(t)
            if not m:return dict(sent_at=None,resolved_at=None,source='unknown',precision='unknown',detail=t)
            ampm,h,mi=m.group(1),int(m.group(2)),int(m.group(3))
            return dict(sent_at=None,resolved_at=None,source='time_only',precision='time_only',detail=t)
        mo,d=int(m.group(1)),int(m.group(2));ampm,h,mi=m.group(3),m.group(4),m.group(5)
        y=now.year
        try:datetime.date(y,mo,d)
        except ValueError:return dict(sent_at=None,resolved_at=None,source='date_label',precision='unknown',detail=t)
        if y>now.year or (y==now.year and datetime.date(y,mo,d)>now.date()+datetime.timedelta(days=1)):y-=1
    if h is None or mi is None:
        return dict(sent_at=None,resolved_at=datetime.date(y,mo,d).isoformat(),source='explicit_year' if explicit_year else 'date_label',precision='date',detail=t)
    dt=datetime.datetime(y,mo,d,_hour24(ampm,h),int(mi))
    key='explicit_year' if explicit_year else 'date_label'
    return dict(sent_at=dt.isoformat(timespec='seconds'),resolved_at=dt.isoformat(timespec='seconds'),source=key,precision='minute',detail=t)


def is_time_divider_row(row, ev=None, has_explicit_time=False):
    """统一判断单行是否为系统时间分隔线（绝不把确认位于真实消息气泡内的时间格式正文误判为分隔线）。"""
    if not row or len(row) < 4:
        return False
    key, direction, sender, body = row[0], row[1], row[2], row[3]
    if direction == 'time':
        return True
    if isinstance(ev, dict):
        st = str(ev.get('sender_type') or '')
        ss = str(ev.get('sender_source') or '')
        path = str(ev.get('path') or '')
        if st == 'time' or ss == 'time_divider' or ev.get('direction') == 'time':
            return True
        if direction in ('self', 'other') and (
            path == 'structured'
            or ev.get('has_avatar')
            or ev.get('bubble_group')
            or key
            or ss in ('self', 'header_name', 'header_bot', 'group_inherited', 'avatar_desc', 'no_header', 'fallback_label', 'fallback_bot')
        ):
            return False
    if direction in ('self', 'other') and key:
        return False
    if has_explicit_time and direction in ('self', 'other'):
        return False
    # 旧式无结构化证据、无 message_key 的快照兼容：
    # 仅将相对时间（如 '2分钟前'）及复合日期时刻（如 '昨天 20:48'、'8月26日 15:00'）视为旧式时间分隔线；
    # 真实用户方向发送的裸时刻/裸日期（如 '20:48'、'今天'、'昨天'、'12月20日'）不得仅凭字符串过滤。
    t = str(body or '').strip()
    if not is_time_label(t):
        return False
    if RELATIVE_RE.match(t) or DAY_TIME_RE.match(t):
        return True
    m = MD_RE.match(t)
    if m and m.group(4) is not None:
        return True
    m = YMD_RE.match(t)
    if m and m.group(5) is not None:
        return True
    return False


def row_class(row, ev=None, has_explicit_time=False):
    body=str(row[3] or '').strip()
    if is_time_divider_row(row, ev=ev, has_explicit_time=has_explicit_time):return 'time_anchor'
    if isinstance(ev, dict) and ev.get('path') == 'structured' and row[1] in ('self', 'other') and body:
        return 'dynamic' if (is_bot(row) or is_card(row)) else 'message'
    # P0-01 (逻辑增量 4064): a row carrying an explicit timestamp stamp is a REAL message row,
    # never UI chrome, even if its text is short and it has no message_key yet.
    _has_stamp = bool(len(row) >= 5 and row[4])
    if (not norm(body)) or body in UI_WORDS or RECEIPT_RE.match(body) or SYSTEM_RE.match(body) or (len(body)<=2 and not row[0] and not _has_stamp) or (body.startswith('[') and body.endswith(']') and len(body)<=8):
        return 'system_element'
    if len(norm(body))<10 and not row[0] and row[1]!='self':return 'partial'
    if is_bot(row) or is_card(row):return 'dynamic'
    return 'message'


def classify_batch(rows, evs=None):
    has_explicit=any(r and len(r)>=2 and r[1]=='time' for r in rows)
    classes=[row_class(r, ev=(evs[i] if evs and i<len(evs) else None), has_explicit_time=has_explicit) for i,r in enumerate(rows)]
    uniq=set(classes);texts=[norm(r[3]) for r in rows if norm(r[3])]
    if uniq=={'time_anchor'}:return 'time_anchor','all_rows_time_labels',classes
    if 'partial' in uniq and uniq <= {'partial','message','system_element'}:return 'partial','edge_or_split_fragment',classes
    if len(texts)==len(rows)==1 and texts[0] and all(r[1]==rows[0][1] for r in rows):
        return 'ambiguous','single_row_position_ambiguous',classes
    if uniq and uniq<= {'system_element','time_anchor'} and len(texts)<=2:return 'system_element','ui_or_fragment_only',classes
    if 'dynamic' in uniq and len(rows)<=3:return 'dynamic','mutable_card_or_bot',classes
    return 'waiting_anchor','no_unique_historical_overlap',classes


def stable_page_digest(rows):
    stable=[]
    for r in rows:
        b = str(r[3] or '').strip()
        if r[1] == 'time' and RELATIVE_RE.match(b):
            tok = '<rel_time>'
        else:
            tok = norm(b) or b
        stable.append((r[1],r[2] if r[2] not in ('','身份未确认') else '',tok,r[0],r[4]))
    return hashlib.sha256(json.dumps(stable,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()


def norm(s):
    s=s or ''
    for x in ('[交互卡片消息]','@AI小钉','全部已读','已送达','未读'):s=s.replace(x,'')
    s=re.sub(r'[0-9]+(秒|分钟|小时|天|周|个月|年)前','',s).replace('刚刚','')
    for x in TOOLBAR:s=s.replace(x,'')
    return ''.join(s.split())

def clean_store(s, structured=False):
    """Store readable body without UI chrome; structured bubbles keep real text intact (e.g. '20:48', '已读')."""
    raw=str(s or '')
    if structured:
        return '\n'.join(line.rstrip() for line in raw.splitlines()).strip('\n')
    out=[]
    for line in raw.splitlines():
        t=line.strip()
        if not t:continue
        if t in UI_WORDS or RECEIPT_RE.match(t) or SYSTEM_RE.match(t):continue
        collapsed=t
        for tok in TOOLBAR:collapsed=collapsed.replace(tok,'')
        if not collapsed.strip():continue
        out.append(line.rstrip())
    text='\n'.join(out).strip('\n')
    return text if text else raw.strip()

def digest_rows(rows):
    return hashlib.sha256(json.dumps(rows,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()

def sender_compat(a,b):
    return a==b or a in ('','身份未确认') or b in ('','身份未确认')

def is_bot(row):
    name=row[2] or ''
    return any(m in name for m in BOT_MARKS)

def is_card(row):
    return '[交互卡片消息]' in (row[3] or '')

def is_mutable(row):
    return is_bot(row) or is_card(row)

def is_exact(a,b):
    same_key=bool(a[0] and b[0] and a[0]==b[0])
    if a[0] and b[0] and a[0]!=b[0]:return False
    if a[1]!=b[1]:return False
    if not same_key and not sender_compat(a[2],b[2]):return False
    na,nb=norm(a[3]),norm(b[3])
    if na!=nb:return False
    if not na and str(a[3] or '').strip()!=str(b[3] or '').strip():return False
    if a[4] and b[4] and a[4]!=b[4]:return False
    return True

def is_revision(a,b):
    same_key=bool(a[0] and b[0] and a[0]==b[0])
    if a[0] and b[0] and a[0]!=b[0]:return False
    if a[1]!=b[1]:return False
    if not same_key and not sender_compat(a[2],b[2]):return False
    if a[4] and b[4] and a[4]!=b[4]:return False
    na,nb=norm(a[3]),norm(b[3])
    if na==nb:return False
    if is_mutable(a) or is_mutable(b):return True
    if len(na)>=2 and len(nb)>=2 and difflib.SequenceMatcher(None,na,nb).ratio()>=0.8:return True
    return False

def anchor_sig(row):
    sender=row[2] if row[2] not in ('','身份未确认') else ''
    return (row[1],sender,norm(row[3]))

def is_placeholder(row):
    if not is_bot(row):return False
    body=re.sub(r'[.。…]+$','',norm(row[3]))
    return body in ('思考中','正在思考','正在输入','正在生成','AI思考中')

def should_update_revision(old,row):
    if is_bot(old) or is_bot(row):
        old_p,new_p=is_placeholder(old),is_placeholder(row)
        if old_p and not new_p:return True
        if not old_p and new_p:return False
        a,b=norm(old[3]),norm(row[3])
        if a.startswith(b):return False  # stale shorter/partial frame
        return True
    return True

def is_distinct_follow(a, b):
    """P0-01 (逻辑增量 4064): True when row `b` is demonstrably a DIFFERENT real message from the
    immediately preceding row `a` even though direction/body look alike (same-text repeat send).
    Only explicit independent evidence counts: a different message_key, a different explicit
    timestamp stamp on both rows, or two different CONFIRMED sender names. Never used to merge;
    used solely to allow appending genuinely independent trailing messages at the live bottom."""
    if not a or not b or len(a) < 4 or len(b) < 4:
        return False
    if a[0] and b[0]:
        return str(a[0]) != str(b[0])
    if a[1] != b[1] or norm(a[3]) != norm(b[3]):
        return False
    sa = str(a[4] or '').strip() if len(a) >= 5 else ''
    sb = str(b[4] or '').strip() if len(b) >= 5 else ''
    if sa and sb and sa != sb:
        return True
    na = str(a[2] or '').strip()
    nb = str(b[2] or '').strip()
    if na and nb and na not in ('身份未确认',) and nb not in ('身份未确认',) and na != nb:
        return True
    return False


def is_mirror(a,b):
    """同一正文在未核实身份下被误判了方向；只在周围锚点确认位置时用于对齐，不改写方向。"""
    if a[0]!=b[0] or a[1]==b[1]:return False
    if norm(a[3])!=norm(b[3]):return False
    if a[4] and b[4] and a[4]!=b[4]:return False
    if {a[1],b[1]}!={'self','other'}:return False
    other=a if a[1]=='other' else b
    return other[2] in ('','身份未确认') and (a[2] in ('','身份未确认') or b[2] in ('','身份未确认'))

def merge_exact_row(a,b):
    r=[b[0] or a[0],b[1],b[2],b[3],b[4] or a[4]]
    if norm(a[3])==norm(b[3]):
        ca,cb=clean_store(a[3]),clean_store(b[3])
        r[3]=cb if len(cb)>=len(ca) else ca
    if r[2] in ('','身份未确认') and a[2] not in ('','身份未确认'):r[2]=a[2]
    return r

def merge_revision_row(a,b):
    r=list(b if should_update_revision(a,b) else a)
    r[3]=clean_store(r[3])
    if r[2] in ('','身份未确认') and a[2] not in ('','身份未确认'):r[2]=a[2]
    if r[2] in ('','身份未确认') and b[2] not in ('','身份未确认'):r[2]=b[2]
    if not r[0]:r[0]=a[0] or b[0]
    if not r[4]:r[4]=a[4] or b[4]
    return r

def merge_rows(A,B):
    """合并两个快照序列（A 较早，B 较晚）；偏移必须唯一，修订限定于机器人/卡片或高相似正文。"""
    if not A or not B:return None
    M,N=len(A),len(B);cands=[]
    for st in range(1-N,M):
        lo=max(0,-st);hi=min(N,M-st)
        if lo>=hi:continue
        ps=[];ec=0;rc=0;valid=True
        for i in range(lo,hi):
            a=A[st+i];b=B[i]
            if is_exact(a,b):ps.append((st+i,i,'exact'));ec+=1
            elif is_revision(a,b):ps.append((st+i,i,'rev'));rc+=1
            elif is_mirror(a,b):ps.append((st+i,i,'mirror'));rc+=1
            else:valid=False;break
        if valid:cands.append((ec*100+rc*5,st,ps,ec,rc))
    if not cands:return None
    top=max(c[0] for c in cands);best=[c for c in cands if c[0]==top]
    if len(best)!=1:return None
    _,start,pairs,ec,rc=best[0]
    exact_sigs=set();mirror_sigs=set();keys=set();has_bridge=False
    for ai,bi,kind in pairs:
        if kind=='exact':
            exact_sigs.add(anchor_sig(A[ai]))
            if A[ai][0] and A[ai][0]==B[bi][0]:keys.add(A[ai][0])
        elif kind=='mirror':mirror_sigs.add(anchor_sig(A[ai]))
    for ai,bi,kind in pairs:
        if kind!='rev' or not (is_mutable(A[ai]) or is_mutable(B[bi])):continue
        for ai2,bi2,kind2 in pairs:
            if kind2=='exact' and (abs(ai-ai2)==1 or abs(bi-bi2)==1):has_bridge=True;break
    full=M==N and start==0 and len(pairs)==M and all(k=='exact' for _,_,k in pairs)
    if not (keys or len(exact_sigs)>=2 or (len(exact_sigs)>=1 and (has_bridge or len(exact_sigs|mirror_sigs)>=2)) or full):return None
    out=[];lo=min(0,start);hi=max(M,start+N)
    for idx in range(lo,hi):
        ia=A[idx] if 0<=idx<M else None
        j=idx-start;ib=B[j] if 0<=j<N else None
        if ia is not None and ib is not None:
            if is_exact(ia,ib):out.append(merge_exact_row(ia,ib))
            elif is_revision(ia,ib):out.append(merge_revision_row(ia,ib))
            else:out.append(list(ia))
        elif ia is not None:out.append(list(ia))
        else:
            r=list(ib);r[3]=clean_store(r[3]);out.append(r)
    return out

def consolidate_pending(batches):
    """把彼此有重叠的待定位快照串成簇；成员仍全部保留原始快照证据。"""
    clusters=[{'ids':[rowid],'rows':[list(r) for r in rows],'first':rowid} for rowid,rows in sorted(batches)]
    changed=True
    while changed:
        changed=False
        for i in range(len(clusters)):
            for j in range(i+1,len(clusters)):
                a,b=clusters[i],clusters[j]
                if a['first']>b['first']:a,b=b,a
                merged=merge_rows(a['rows'],b['rows'])
                if merged is not None:
                    new={'ids':a['ids']+b['ids'],'rows':merged,'first':min(a['first'],b['first'])}
                    clusters=[c for k,c in enumerate(clusters) if k not in (i,j)]+[new]
                    changed=True;break
            if changed:break
    return clusters

def _normalize_evidence(ev):
    if not isinstance(ev,dict):return None
    texts=ev.get('header_texts')
    if not isinstance(texts,list):texts=[]
    return {'key':str(ev.get('key') or ''),'direction':ev.get('direction') or '','sender':str(ev.get('sender') or ''),
            'sender_type':str(ev.get('sender_type') or ''),
            'sender_source':str(ev.get('sender_source') or ''),'header_text':str(ev.get('header_text') or ''),
            'header_texts':[str(t) for t in texts],'has_avatar':bool(ev.get('has_avatar')),
            'avatar_hash':hash_avatar(ev.get('avatar_url') or ev.get('avatar_hash') or ''),
            'avatar_raw':str(ev.get('avatar_url') or ev.get('avatar_hash') or ''),
            'avatar_desc':str(ev.get('avatar_desc') or ''),
            'avatar_side':str(ev.get('avatar_side') or ''),
            'stable_user_id':str(ev.get('stable_user_id') or ''),
            'organization':str(ev.get('organization') or ''),
            'bubble_group':str(ev.get('bubble_group') or ''),
            'inherited_group':str(ev.get('inherited_group') or ''),
            'clipped':bool(ev.get('clipped')),
            'path':str(ev.get('path') or '')}


class Timeline:
    def __init__(self, path, platform=contacts.DEFAULT_PLATFORM, account_id=contacts.DEFAULT_ACCOUNT, *, readonly=False):
        self.platform=str(platform or contacts.DEFAULT_PLATFORM)
        self.account_id=str(account_id).strip() if account_id is not None else ''
        self.readonly=bool(readonly)
        _use_fenced = False
        try:
            import account_context as _actx_init
            import account_registry as _areg_init
            _cur_init = _actx_init.current_context()
            if not self.account_id and _cur_init is not None:
                self.account_id = _cur_init.account_uuid
            _use_fenced = bool(_areg_init.is_valid_account_uuid(self.account_id) or _cur_init is not None)
        except ImportError:
            _actx_init = None
        if self.readonly:
            if _use_fenced and _actx_init is not None:
                self.db=_actx_init.connect_fenced('file:'+str(path)+'?mode=ro',uri=True,timeout=5,readonly=True)
            else:
                self.db=sqlite3.connect('file:'+str(path)+'?mode=ro',uri=True,timeout=5)
                self.db.execute('pragma busy_timeout=5000')
                self.db.execute('pragma query_only=on')
            try:
                if not self.account_id and self.db.execute("select 1 from sqlite_master where type='table' and name='account_db_metadata'").fetchone():
                    _mr = self.db.execute("select account_uuid from account_db_metadata where id=1").fetchone()
                    if _mr and _mr[0]:
                        self.account_id = str(_mr[0]).strip().lower()
            except sqlite3.Error:
                pass
            self.bottom=None
            self.last_resolution=None
        else:
            # Probe existing isolated DB metadata read-only before writable open
            if str(path) != ':memory:' and Path(path).is_file():
                try:
                    import account_guard as _ag_chk
                    import account_storage as _as_chk
                    _pr = _as_chk._open_fenced_ro(Path(path), timeout=2.0)
                    try:
                        if _pr.execute("select 1 from sqlite_master where type='table' and name='account_db_metadata'").fetchone():
                            _mr = _pr.execute("select account_uuid, coalesce(readonly_archive,0) from account_db_metadata where id=1").fetchone()
                            if _mr and _mr[0]:
                                _db_auid = str(_mr[0]).strip().lower()
                                if not self.account_id:
                                    self.account_id = _db_auid
                                elif str(self.account_id).strip().lower() != _db_auid:
                                    raise _ag_chk.AccountOwnershipMismatchError(
                                        f'Timeline 传入 account_id ({self.account_id}) 与数据库归属账号 ({_db_auid}) 不一致'
                                    )
                                if int(_mr[1] or 0) == 1:
                                    raise _ag_chk.AccountReadOnlyError('当前数据库为只读历史归档，禁止通过 Timeline 写入')
                    finally:
                        _pr.close()
                except _ag_chk.AccountGuardError:
                    raise
                except Exception:
                    pass
            if _use_fenced and _actx_init is not None:
                self.db=_actx_init.connect_fenced(str(path),uri=False,timeout=5,readonly=False)
            else:
                self.db=sqlite3.connect(path)
            if not self.account_id:
                try:
                    if self.db.execute("select 1 from sqlite_master where type='table' and name='account_db_metadata'").fetchone():
                        _mr = self.db.execute("select account_uuid from account_db_metadata where id=1").fetchone()
                        if _mr and _mr[0]:
                            self.account_id = str(_mr[0]).strip().lower()
                except sqlite3.Error:
                    pass
            if not self.db.execute("select 1 from sqlite_master where name='events'").fetchone():
                self.db.executescript(Path(__file__).with_name('schema.sql').read_text())
            self.db.execute('pragma foreign_keys=on')
            try:
                import account_registry as _areg_init
                import account_storage as _astor_init
                if (
                    self.account_id
                    and _areg_init.is_valid_account_uuid(self.account_id)
                    and not self.db.execute("select 1 from sqlite_master where type='table' and name='account_db_metadata'").fetchone()
                ):
                    _astor_init.stamp_db_ownership(
                        self.db,
                        self.account_id,
                        self.account_id,
                        platform=self.platform,
                    )
            except ImportError:
                pass
            self.db.execute('create table if not exists pending(room integer, batch text, unique(room,batch))')
            self.db.execute('create table if not exists snapshots(id integer primary key, room integer not null, digest text not null, batch text not null, source text, status text not null default \'pending\', captured_at text default current_timestamp, last_seen text default current_timestamp, resolved_at text, note text, unique(room,digest))')
            self.db.execute('create table if not exists revisions(id integer primary key, room integer not null, event_id integer not null, position integer, reason text not null, old_body text, new_body text, old_label text, new_label text, captured_at text default current_timestamp, unique(room,event_id,old_body,new_body,reason))')
            self.db.commit()
            self._migrate()
            with self.db:
                evidence.install(self.db)
                contacts.install(self.db, platform=self.platform, account_id=(self.account_id or None))
                room_identity.install(self.db)
            self.bottom=None
            self.last_resolution=None
            # 重启后先尝试用现有证据合并历史待定位批次
            with self.db:self.resolve_pending()
        # P0-03: Register Timeline connections tied to an active account context so switching closes them cleanly.
        try:
            import account_context as _actx
            import account_registry as _areg
            _cur = _actx.current_context()
            if _cur is not None:
                _p_res = Path(path).resolve()
                _c_res = Path(_cur.db_path).resolve()
                if _p_res == _c_res or (_areg.is_valid_account_uuid(self.account_id) and self.account_id.lower() == _cur.account_uuid):
                    _actx.register_connection(self.db, account_uuid=_cur.account_uuid, context_generation=_cur.context_generation)
        except ImportError:
            pass

    def _has_column(self,table,column):
        return any(r[1]==column for r in self.db.execute('pragma table_info(%s)'%table))

    def _migrate(self):
        """向后兼容旧库：只 ADD COLUMN / CREATE TABLE，不删除或重写原始记录。"""
        with self.db:
            adds=(
                ('people','kind',"TEXT NOT NULL DEFAULT 'unknown'"),
                ('people','source','TEXT'),
                ('people','created_at','TEXT'),
                ('people','updated_at','TEXT'),
                ('identities','sender_type',"TEXT NOT NULL DEFAULT 'unknown'"),
                ('identities','confidence','REAL NOT NULL DEFAULT 0'),
                ('identities','stable_id','TEXT'),
                ('identities','last_seen','TEXT'),
                ('events','raw_body','TEXT'),
                ('events','time_source',"TEXT NOT NULL DEFAULT 'unknown'"),
                ('events','time_precision',"TEXT NOT NULL DEFAULT 'unknown'"),
                ('events','time_anchor','INTEGER'),
                ('conversations','kind_confidence',"TEXT NOT NULL DEFAULT 'none'"),
                ('conversations','kind_evidence','TEXT'),
            )
            for table,column,ddl in adds:
                if self.db.execute("select 1 from sqlite_master where type='table' and name=?",(table,)).fetchone() and not self._has_column(table,column):
                    self.db.execute('alter table %s add column %s %s'%(table,column,ddl))
            if self._has_column('people','created_at'):
                self.db.execute("update people set created_at=coalesce(created_at,current_timestamp),updated_at=coalesce(updated_at,current_timestamp) where created_at is null or updated_at is null")
            if self._has_column('identities','last_seen'):
                self.db.execute("update identities set last_seen=coalesce(last_seen,current_timestamp) where last_seen is null")
            for ddl in (
                'create table if not exists pending_meta(room integer not null,batch text not null,status text not null default \'pending\',reason text,row_classes text,observations integer not null default 1,first_seen text default current_timestamp,last_seen text default current_timestamp,resolved_at text,unique(room,batch))',
                'create table if not exists time_anchors(id integer primary key,room integer not null,page_digest text,position_in_page integer,raw_label text not null,label_hash text not null,resolved_at text,time_source text,time_precision text,detail text,created_at text default current_timestamp,unique(room,page_digest,position_in_page,label_hash))',
                'create table if not exists desk_dedupe(legacy_id integer,event_id integer,room text not null,classification text not null,score real,reason text,created_at text default current_timestamp,primary key(legacy_id,event_id))',
                'create table if not exists discovered_sessions(id integer primary key,room_hash text not null,title text,preview_hash text,unread integer not null default 0,preview_time text,source text not null,first_seen text default current_timestamp,last_seen text default current_timestamp,status text not null default \'discovered\',unique(room_hash,source))',
                'create table if not exists discovery_messages(id integer primary key,source text not null,room_hash text not null,fingerprint text not null,preview_time text,unread integer not null default 0,linked_event_id integer,status text not null default \'waiting_sync\',first_seen text default current_timestamp,last_seen text default current_timestamp,unique(source,fingerprint))',
                'create table if not exists identity_candidates(id integer primary key,person_a integer not null,person_b integer not null,evidence text not null,confidence real not null,status text not null default \'candidate\',created_at text default current_timestamp,unique(person_a,person_b,evidence))',
                'create table if not exists sync_state(key text primary key,value text not null,updated_at text default current_timestamp)',
                'create table if not exists stable_recent(room text primary key,digest text not null)',
                'create table if not exists compatibility_profile(id integer primary key check(id=1),app_version text,structure_hash text,rule_version text not null default \'dingtalk-ax-v4\',validated_at text,last_check text,status text not null default \'unknown\')',
                'create table if not exists sync_gaps(id integer primary key,room integer,room_hash text,started_at real not null,last_trusted_position integer,last_trusted_event_id integer,last_trusted_key text,state text not null default \'open\',reason text,evidence text,resolved_at real,updated_at real)',
                'create table if not exists sender_evidence(id integer primary key,event_id integer not null references events(id),room integer not null,snapshot_digest text,page_row integer,message_key text,direction text,sender_label text,sender_source text,header_text text,avatar_hash text,has_avatar integer not null default 0,evidence_json text,captured_at text default current_timestamp,unique(event_id,snapshot_digest,page_row))',
                'create table if not exists conversation_kind_evidence(id integer primary key,room integer not null references conversations(id),observed_kind text not null,confidence text not null,source text not null,detail text,observed_at text default current_timestamp,unique(room,observed_kind,source,detail))',
            ):
                self.db.execute(ddl)
            # 本人身份不进入普通联系人池；用稳定 self 档案承接全部本人消息。
            if not self.db.execute("select 1 from people where stable_id='self'").fetchone():
                pid=self.db.execute("insert into people(name,stable_id,kind,source) values(?,?,?,?)",('我','self','self','runtime')).lastrowid
            else:
                pid=self.db.execute("select id from people where stable_id='self'").fetchone()[0]
            self.db.execute("update people set kind='self',updated_at=current_timestamp where id=?",(pid,))
            self.db.execute("update identities set label='',sender_type='self' where label='__self__'")
            if not self._has_column('identities','manual_state'):
                self.db.execute("alter table identities add column manual_state TEXT NOT NULL DEFAULT 'normal'")
            if not self._has_column('identities','auto_link_blocked'):
                self.db.execute("alter table identities add column auto_link_blocked INTEGER NOT NULL DEFAULT 0")
            for iid,label in self.db.execute("select id,label from identities where person is null and label not in ('','身份未确认') and coalesce(auto_link_blocked,0)=0 and coalesce(manual_state,'normal')!='manual_unassigned'").fetchall():
                if not plausible_sender_label(label):
                    self.db.execute("update identities set label='身份未确认',person=null,sender_type='unknown',confidence=0.3,stable_id=null where id=?",(iid,))
                    continue
                bot=any(m in label for m in BOT_MARKS)
                stable=('bot:'+label) if bot else ('legacy_identity:%d:%s'%(iid,label))
                legacy_pid=self._person(label,'bot' if bot else 'human','identity_label',stable)
                if legacy_pid:self.db.execute('update identities set person=?,sender_type=?,confidence=case when sender_type=? then confidence else ? end,stable_id=coalesce(stable_id,?) where id=?',
                                       (legacy_pid,'bot' if bot else 'human','bot' if bot else 'human',0.9 if bot else 0.6,'bot:'+label if bot else None,iid))
            # 纠正误把界面元素/正文当发送人的派生身份；仅改身份索引，不改事件正文与顺序。
            for iid,label in self.db.execute("select id,label from identities where label not in ('','身份未确认')").fetchall():
                if not plausible_sender_label(label):
                    self.db.execute("update identities set label='身份未确认',person=null,sender_type='unknown',confidence=0.3,stable_id=null where id=?",(iid,))
            self.db.execute("update identities set person=(select id from people where stable_id='self') where sender_type='self' and label=''")
            for dpid,dname in self.db.execute("select id,name from people where kind='human'").fetchall():
                if self.db.execute('select 1 from identities where person=? limit 1',(dpid,)).fetchone():continue
                if not plausible_sender_label(dname):
                    self.db.execute('delete from people where id=?',(dpid,))
            for rid,raw in self.db.execute('select room,batch from pending').fetchall():
                try:rows=json.loads(raw)
                except (ValueError,TypeError):continue
                status,_reason,_classes=classify_batch(rows)
                if status!='time_anchor':continue
                digest=digest_rows(rows)
                for i,r in enumerate(rows):
                    if not is_time_label(r[3]):continue
                    info=parse_time_label(r[3]);label_hash=hashlib.sha256(str(r[3]).encode()).hexdigest()[:20]
                    self.db.execute('insert or ignore into time_anchors(room,page_digest,position_in_page,raw_label,label_hash,resolved_at,time_source,time_precision,detail) values(?,?,?,?,?,?,?,?,?)',
                                    (rid,digest,i,str(r[3]),label_hash,info['resolved_at'],info['source'],info['precision'],info['detail']))
            for rid, in self.db.execute('select id from conversations').fetchall():
                if not self.db.execute("select 1 from identities where room=? and label='' and sender_type='self'",(rid,)).fetchone():
                    self.db.execute("insert into identities(room,label,person,sender_type,confidence,stable_id) values(?,'',?,'self',1,'self')",(rid,pid))
            # 已有事件的方向归属补齐，不改动正文与顺序。
            self.db.execute("update events set author=(select id from identities where identities.room=events.room and label='' and sender_type='self') where direction='self' and author is null")
            self.db.execute("update identities set sender_type='bot',confidence=max(confidence,0.9) where label in ('AI小钉','智能群助手') or label like '%机器人%'")
            self.db.execute("update identities set sender_type='unknown',confidence=max(confidence,0.3) where label='身份未确认'")
            self.db.execute("update identities set sender_type='human',confidence=max(confidence,0.6) where sender_type='unknown' and label not in ('身份未确认','__self__')")

    def bump_history_version(self):
        self.db.execute("insert or replace into sync_state(key,value) values('history_version',strftime('%Y%m%d%H%M%S', 'now')||'-'||random())")

    def _person(self,name,kind,source,stable_id=None):
        if stable_id:
            row=self.db.execute('select id from people where stable_id=?',(stable_id,)).fetchone()
            if row:return row[0]
        if not stable_id:
            row=self.db.execute('select id from people where name=? and kind=?',(name,kind)).fetchone()
            if row:return row[0]
        sid=stable_id or hashlib.sha256((kind+'|'+name).encode()).hexdigest()[:24]
        new_id=self.db.execute("insert or ignore into people(name,stable_id,kind,source) values(?,?,?,?)",(name,sid,kind,source)).lastrowid
        if new_id:return new_id
        row=self.db.execute('select id from people where stable_id=?',(sid,)).fetchone() or self.db.execute('select id from people where name=? and kind=?',(name,kind)).fetchone()
        return row[0] if row else None

    def _room_scope(self, rid):
        r = self.db.execute("select coalesce(platform,?), coalesce(account_id,?) from conversations where id=?", (self.platform, self.account_id, rid)).fetchone()
        return (r[0], r[1]) if r else (self.platform, self.account_id)

    def _identity(self,rid,label,direction='other',avatar_hash=None,sender_source=None,sender_type=None,stable_user_id=None,organization=None):
        plat, acct = self._room_scope(rid)
        if direction=='self' or label=='__self__':
            pid, _, _, _ = contacts.resolve_or_create_person(self.db, rid, '__self__', sender_type='self', platform=plat, account_id=acct)
            row=self.db.execute("select id from identities where room=? and label='' and sender_type='self'",(rid,)).fetchone()
            if row:iid=row[0]
            else:iid=self.db.execute("insert into identities(room,label,person,sender_type,confidence,stable_id,platform,account_id) values(?,'',?,'self',1,'self',?,?)",(rid,pid,plat,acct)).lastrowid
            self.db.execute('update identities set person=?,last_seen=current_timestamp where id=?',(pid,iid))
            self.db.execute("insert or ignore into identity_links(identity_id,person_id,level,link_source,confidence,evidence) values(?,?,'A_stable_id','collected',1.0,'self_account')",(iid,pid))
            self.db.execute("insert into conversation_members(room,identity_id,person_id,role) values(?,?,?,'self') on conflict(room,identity_id) do update set person_id=excluded.person_id,last_seen=current_timestamp",(rid,iid,pid))
            return iid
        if direction=='system' or sender_type=='system':
            return None
        ah, av_is_def = contacts.normalize_avatar_fingerprint(avatar_hash)
        s_uid = str(stable_user_id or '').strip() or None
        org = str(organization or '').strip() or None
        clean=str(label or '').strip()
        if not clean or clean=='身份未确认':
            if direction!='other':return None
            if s_uid:
                uid_hits=self.db.execute("select id from identities where room=? and stable_user_id=? and person is not null and sender_type in ('human','bot')",(rid,s_uid)).fetchall()
                if len(uid_hits)==1:
                    self.db.execute('update identities set last_seen=current_timestamp where id=?',(uid_hits[0][0],))
                    return uid_hits[0][0]
            # 若同会话已有同一非默认头像哈希对应的唯一核实身份，直接复用（绝不虚构姓名）。
            if ah and not av_is_def:
                av_hits=self.db.execute("select id from identities where room=? and avatar_hash=? and coalesce(avatar_is_default,0)=0 and person is not null and sender_type in ('human','bot')",(rid,ah)).fetchall()
                if len(av_hits)==1:
                    self.db.execute('update identities set last_seen=current_timestamp where id=?',(av_hits[0][0],))
                    return av_hits[0][0]
            peers=self.db.execute("select distinct i.id,i.sender_type from context_events e join conversations c on c.id=e.room join identities i on e.author=i.id and i.room=e.room where c.kind='direct' and coalesce(c.kind_confidence,'confirmed')!='suspected' and e.direction='other' and e.room=? and i.person is not null",(rid,)).fetchall()
            if peers:return peers[0][0] if len(peers)==1 and peers[0][1]=='human' else None
            # 只有高可信私聊（kind='direct' 且非 suspected）才允许用标题作为对方姓名；suspected_direct 不得自动按标题建档。
            direct=self.db.execute("select title from conversations where id=? and kind='direct' and coalesce(kind_confidence,'confirmed')!='suspected'",(rid,)).fetchone()
            if direct and plausible_sender_label(direct[0]):clean=direct[0]
            else:return None
        if clean=='__self__':clean=''
        if clean and clean!='身份未确认' and not plausible_sender_label(clean):
            clean='身份未确认'
        bot=any(m in clean for m in BOT_MARKS) or sender_type=='bot'
        if clean=='身份未确认' or not clean:return None
        kind='bot' if bot else 'human'

        # 优先按同会话稳定用户 ID 匹配（昵称或头像变化时保持原身份及人员档案不断开）
        row=None
        if s_uid:
            row=self.db.execute("select id,sender_type,confidence,avatar_hash,person,stable_user_id,label,coalesce(manual_state,'normal'),coalesce(auto_link_blocked,0) from identities where room=? and stable_user_id=? order by id limit 1",(rid,s_uid)).fetchone()
        if row is None:
            existing_rows=self.db.execute("select id,sender_type,confidence,avatar_hash,person,stable_user_id,label,coalesce(manual_state,'normal'),coalesce(auto_link_blocked,0) from identities where room=? and label=? order by id",(rid,clean)).fetchall()
            for cand in existing_rows:
                # 真人与机器人同名不得合并为同一身份
                if cand[1] in ('human','bot') and cand[1]!=kind:
                    continue
                # 稳定用户ID冲突不合并
                if s_uid and cand[5] and cand[5]!=s_uid:
                    continue
                # 同会话同名但非默认头像哈希明确不同：视为不同人，不合并
                if ah and not av_is_def and cand[3] and cand[3]!=ah and not s_uid:
                    continue
                row=cand;break

        existing_iid = row[0] if row else None
        # P0-03: 若用户已明确将该来源身份手动退回待确认（manual_unassigned / auto_link_blocked），
        # 绝不重新自动归集或反复新建人员档案；新消息仍正常保存并保持待确认状态。
        if row is not None and (row[7] == 'manual_unassigned' or int(row[8] or 0) == 1):
            iid = row[0]
            self.db.execute(
                """update identities set
                   avatar_hash=case when ? is not null then ? else avatar_hash end,
                   avatar_is_default=case when ? is not null then 0 else avatar_is_default end,
                   stable_user_id=coalesce(?,stable_user_id),
                   organization=coalesce(?,organization),
                   last_seen=current_timestamp where id=?""",
                (ah, ah, ah, s_uid, org, iid),
            )
            self.db.execute(
                """insert into conversation_members(room,identity_id,person_id,role) values(?,?,null,?)
                   on conflict(room,identity_id) do update set person_id=null, role=excluded.role, last_seen=current_timestamp""",
                (rid, iid, 'bot' if bot else 'member'),
            )
            return iid

        # 若该身份已被用户手动关联/拆分（link_source='manual'），绝不由自动采集覆盖其 person 归属！
        manual_link = None
        if existing_iid is not None:
            manual_link = self.db.execute("select person_id, level, confidence, evidence from identity_links where identity_id=? and link_source='manual'", (existing_iid,)).fetchone()

        if manual_link:
            pid, lvl, lconf, lev = manual_link[0], manual_link[1], manual_link[2], manual_link[3]
            lsrc = 'manual'
        else:
            pid, lvl, lev, lconf = contacts.resolve_or_create_person(
                self.db, rid, clean, sender_type=kind, avatar_hash=(None if av_is_def else ah),
                organization=org, stable_user_id=s_uid, platform=plat, account_id=acct, identity_id=existing_iid,
            )
            lsrc = 'collected' if kind in ('self', 'bot') or lvl == 'A_stable_id' else 'system'

        conf=max(lconf, 0.9 if bot else (0.85 if ah else (0.75 if sender_source in ('header_name','group_inherited','avatar_desc') else 0.6)))
        stable = ('bot:'+clean) if bot else (f'uid:{s_uid}' if s_uid else (f'person:{base_person_name(clean)}:{ah}' if ah else f'room:{rid}:{clean}'))
        if row:
            iid=row[0]
            old_lbl = row[6]
            if s_uid and old_lbl and old_lbl != clean:
                self.db.execute("update identities set label=?, display_name=? where id=?", (clean, clean, iid))
                if pid:
                    contacts._record_former_name(self.db, pid, old_lbl)
            new_pid = pid if manual_link else (pid if (s_uid or (ah and not row[3]) or row[4] is None) else row[4])
            if new_pid != pid and not manual_link and row[4] is not None:
                # 保持原已归属 person，除非新证据为更高等级且未排除
                if lvl == 'A_stable_id' or (lvl == 'B_name_avatar' and not row[3]):
                    new_pid = pid
            self.db.execute(
                """update identities set person=?,sender_type=?,confidence=?,stable_id=?,
                   avatar_hash=case when ? is not null then ? else avatar_hash end,
                   avatar_is_default=case when ? is not null then 0 else avatar_is_default end,
                   stable_user_id=coalesce(?,stable_user_id),
                   organization=coalesce(?,organization),
                   display_name=coalesce(display_name,?),
                   last_seen=current_timestamp where id=?""",
                (new_pid, kind, max(conf, row[2] or 0), stable, ah, ah, ah, s_uid, org, clean, iid),
            )
            pid = new_pid
        else:
            iid=self.db.execute(
                """insert into identities(room,label,display_name,person,sender_type,confidence,stable_id,avatar_hash,avatar_is_default,organization,platform,account_id,stable_user_id,first_seen,last_seen)
                   values(?,?,?,?,?,?,?,?,?,?,?,?,?,current_timestamp,current_timestamp)""",
                (rid, clean, clean, pid, kind, conf, stable, ah, 1 if (avatar_hash and av_is_def) else 0, org, plat, acct, s_uid),
            ).lastrowid

        if pid is not None and not manual_link:
            self.db.execute(
                """insert into identity_links(identity_id,person_id,level,link_source,confidence,evidence,updated_at)
                   values(?,?,?,?,?,?,current_timestamp)
                   on conflict(identity_id) do update set person_id=excluded.person_id, level=excluded.level,
                   link_source=excluded.link_source, confidence=excluded.confidence, evidence=excluded.evidence,
                   updated_at=current_timestamp where identity_links.link_source!='manual'""",
                (iid, pid, lvl, lsrc, conf, lev),
            )
        self.db.execute(
            """insert into conversation_members(room,identity_id,person_id,role) values(?,?,?,?)
               on conflict(room,identity_id) do update set person_id=excluded.person_id, role=excluded.role, last_seen=current_timestamp""",
            (rid, iid, pid, 'bot' if bot else 'member'),
        )
        return iid

    def _record_kind_evidence(self,rid,observed_kind,confidence,source,detail=''):
        try:
            self.db.execute(
                "insert or ignore into conversation_kind_evidence(room,observed_kind,confidence,source,detail) values(?,?,?,?,?)",
                (rid,observed_kind,confidence,source,str(detail or '')[:200]),
            )
        except sqlite3.Error:
            pass

    def _merge_room_meta(self,rid,meta):
        """合并而非覆盖历史 room_meta 关键信号，防止后续空探测覆盖先前捕获的顶栏证据。"""
        if not isinstance(meta,dict) or not meta:return {}
        prev={}
        try:
            r=self.db.execute("select value from sync_state where key=?",('room_meta:'+str(rid),)).fetchone()
            if r and r[0]:prev=json.loads(r[0])
        except (sqlite3.Error,ValueError,TypeError):
            prev={}
        merged=dict(prev)
        gs=list(dict.fromkeys((prev.get('group_signals') or [])+(meta.get('group_signals') or [])))
        ds=list(dict.fromkeys((prev.get('direct_signals') or [])+(meta.get('direct_signals') or [])))
        mc=max(int(prev.get('member_count') or 0),int(meta.get('member_count') or 0))
        org=meta.get('organization') or prev.get('organization') or ''
        hint=meta.get('room_kind_hint') or 'unknown'
        if gs or mc>=2 or hint=='group' or prev.get('room_kind_hint')=='group':
            hint='group'
        elif ds or hint=='direct' or prev.get('room_kind_hint')=='direct':
            hint='direct'
        merged.update({'room_kind_hint':hint,'group_signals':gs,'direct_signals':ds,'member_count':mc,'organization':org})
        try:
            self.db.execute("insert or replace into sync_state(key,value) values(?,?)",('room_meta:'+str(rid),json.dumps(merged,ensure_ascii=False)))
        except sqlite3.Error:
            pass
        return merged

    def _has_independent_sender_evidence(self,eid,rid):
        """检查事件是否具备独立可靠的发言人证据（如真实群昵称头、机器人头、头像描述或分组继承），此类归属不得因群聊改判而被撤销。"""
        row=self.db.execute(
            """select 1 from sender_evidence where event_id=? and room=?
               and sender_source in ('header_name','header_bot','avatar_desc','group_inherited','fallback_label','fallback_bot')
               and coalesce(sender_label,'') not in ('','身份未确认') limit 1""",
            (eid,rid),
        ).fetchone()
        return bool(row)

    def _correct_false_direct_attributions(self,rid):
        """会话从 direct/suspected_direct 纠正为 group 时，自动撤销仅依赖私聊假设的身份映射；独立核实身份保持不变。"""
        direct_only_prefixes=('confirmed_direct_peer','direct_title_inferred','aligned_page_no_header','aligned_page_unknown')
        rows=self.db.execute(
            """select h.event_id,h.new_author,h.evidence from attribution_history h
               join events e on e.id=h.event_id
               where e.room=? and e.author=h.new_author""",
            (rid,),
        ).fetchall()
        reverted=0
        touched_authors=set()
        for eid,new_aid,ev_str in rows:
            if not any(str(ev_str or '').startswith(p) for p in direct_only_prefixes):
                continue
            if self._has_independent_sender_evidence(eid,rid):
                continue
            n=evidence.revert_attribution(self.db,event_id=eid,reason='reclassified_direct_to_group')
            if n:
                reverted+=n
                if new_aid is not None:
                    touched_authors.add(new_aid)
        # 若被撤销的身份在该会话内已无任何独立核实事件，清除其自动关联标记与头像挂载（保留行用于审计），防止 backfill_by_avatar 重新回填。
        for aid in touched_authors:
            still_used=self.db.execute("select 1 from events where room=? and author=? limit 1",(rid,aid)).fetchone()
            if not still_used:
                self.db.execute(
                    "update identities set person=null,sender_type='unknown',avatar_hash=null,confidence=0 where id=? and room=?",
                    (aid,rid),
                )
                self.db.execute("delete from identity_links where identity_id=?",(aid,))
                self.db.execute("update conversation_members set person_id=null where identity_id=?",(aid,))
        if reverted:
            self.db.execute("delete from message_relations where room=? and relation_type='direct_peer_reply'",(rid,))
            self.bump_history_version()
        return reverted

    def _apply_kind_evidence(self,rid,rows,evs,room_meta=None):
        """分层判断会话类型：明确群聊(group/confirmed)、明确私聊(direct/confirmed)、疑似私聊(suspected_direct/suspected)、未知(unknown/none)。
        保留历史判断依据；从私聊改判群聊时自动执行可撤销纠正。"""
        meta=self._merge_room_meta(rid,room_meta) if isinstance(room_meta,dict) and room_meta else {}
        cur_row=self.db.execute('select kind,coalesce(kind_confidence,\'none\') from conversations where id=?',(rid,)).fetchone()
        cur_kind=cur_row[0] if cur_row else 'unknown'
        group_signals=meta.get('group_signals') or []
        direct_signals=meta.get('direct_signals') or []
        member_count=int(meta.get('member_count') or 0)
        is_group=False;group_src='';group_detail=''
        if group_signals or member_count>=2 or meta.get('room_kind_hint')=='group':
            is_group=True;group_src='header_group_signal';group_detail=','.join(group_signals) or ('member_count='+str(member_count) if member_count>=2 else 'room_kind_hint=group')
        names=[ev for ev in evs if isinstance(ev,dict) and ev.get('direction')=='other']
        if not is_group and any(isinstance(ev,dict) and (ev.get('sender_source') in ('header_name','group_inherited','header_bot') or (ev.get('path')=='structured' and bool(ev.get('header_text')))) for ev in evs):
            is_group=True;group_src='dom_member_header';group_detail='msg-user-name-wrapper'
        # 结合当前页与历史 sender_evidence 统计对方不同头像数
        avs={ev.get('avatar_hash') for ev in names if ev.get('avatar_hash')}
        hist_avs={r[0] for r in self.db.execute("select distinct avatar_hash from sender_evidence where room=? and direction='other' and avatar_hash is not null and avatar_hash<>''",(rid,)).fetchall()}
        all_avs=avs|hist_avs
        if not is_group and len(all_avs)>=2:
            is_group=True;group_src='multi_avatar';group_detail='distinct_other_avatars='+str(len(all_avs))
        if is_group:
            self._record_kind_evidence(rid,'group','confirmed',group_src,group_detail)
            self.db.execute("update conversations set kind='group',kind_confidence='confirmed',kind_evidence=? where id=?",(group_src+':'+group_detail,rid))
            # 若此前曾被判为 direct/suspected_direct 或存在私聊假设回填，立即审计并撤销仅依赖私聊假设的映射。
            self._correct_false_direct_attributions(rid)
            return
        # 若历史上已有明确群聊证据，永不降级为私聊。
        if cur_kind=='group' or self.db.execute("select 1 from conversation_kind_evidence where room=? and observed_kind='group' and confidence='confirmed' limit 1",(rid,)).fetchone():
            return
        title=self.db.execute('select title from conversations where id=?',(rid,)).fetchone()
        if not title or not plausible_sender_label(title[0]):return
        t=str(title[0])
        if any(k in t for k in ('群','通知','助手','机器人','秘书','邮箱','团队','发布','小组','福利','关怀','赛事','我（')):return
        # 高可信私聊：必须具备明确顶栏单聊信号（如组织信息/单聊控件且无群信号）。
        if direct_signals and meta.get('room_kind_hint')=='direct':
            detail=','.join(direct_signals)
            self._record_kind_evidence(rid,'direct','confirmed','header_direct_signal',detail)
            self.db.execute("update conversations set kind='direct',kind_confidence='confirmed',kind_evidence=? where id=? and kind in ('unknown','','suspected_direct','direct')",(('header_direct_signal:'+detail),rid))
            return
        if not names:return
        # 单一头像 + 无姓名头 + 无明确顶栏私聊证据：只能标为疑似私聊(suspected_direct)，不得直接升级为高可信 direct 或批量回填。
        structured_other=[ev for ev in names if ev.get('path')=='structured' or ev.get('has_avatar')]
        if len(structured_other)==len(names) and len(all_avs)==1 and all(ev.get('sender_source') in ('no_header','avatar_desc') for ev in names):
            self._record_kind_evidence(rid,'suspected_direct','suspected','single_avatar_no_header','avatar='+next(iter(all_avs)))
            if cur_kind in ('unknown',''):
                self.db.execute("update conversations set kind='suspected_direct',kind_confidence='suspected',kind_evidence='single_avatar_no_header' where id=? and kind in ('unknown','')",(rid,))

    def _record_evidence(self,rid,eid,sdig,row_index,ev):
        if not isinstance(ev,dict):return
        if not (ev.get('key') or ev.get('avatar_hash') or ev.get('sender_source') or ev.get('path')):return
        try:
            self.db.execute('insert or ignore into sender_evidence(event_id,room,snapshot_digest,page_row,message_key,direction,sender_label,sender_source,header_text,avatar_hash,has_avatar,evidence_json) values(?,?,?,?,?,?,?,?,?,?,?,?)',(eid,rid,sdig,row_index,str(ev.get('key') or ''),ev.get('direction') or '',ev.get('sender') or '',ev.get('sender_source') or '',ev.get('header_text') or '',ev.get('avatar_hash'),int(bool(ev.get('has_avatar'))),json.dumps({k:ev.get(k) for k in ('sender_type','sender_source','header_text','has_avatar','avatar_hash','avatar_side','bubble_group','inherited_group','clipped','path')},ensure_ascii=False)))
        except sqlite3.Error:
            pass

    def _notify_memory_event_change(self, eid, reason='sync_event_changed'):
        """P0-02 (Build 4020) & P0-00/P0-12 (Build 4022): Automatically reconcile linked memories, style
        examples, work items, commitments, and active decisions when an event is revised/recalled/re-attributed."""
        try:
            import memory_engine as _me
            _me.reconcile_memory_after_event_change(self.db, int(eid), reason=reason)
        except Exception:
            pass
        try:
            import decision_engine as _de
            _de.reconcile_decisions_after_event_change(self.db, int(eid), reason=reason, recompute=False)
        except Exception:
            pass

    def _bind_sender(self,rid,eid,aid,reason):
        old=self.db.execute("""select e.author from context_events e left join identities i on e.author=i.id
            join identities n on n.id=? and n.room=e.room and n.person is not null and n.sender_type in ('human','bot')
            where e.id=? and e.room=? and e.direction='other' and i.person is null and coalesce(i.sender_type,'unknown')='unknown'""",(aid,eid,rid)).fetchone()
        if not old:return
        self.db.execute('insert or ignore into attribution_history(event_id,original_author,new_author,evidence) values(?,?,?,?)',(eid,old[0],aid,reason))
        self.db.execute('update events set author=? where id=?',(aid,eid))
        self._notify_memory_event_change(eid, reason=f'bind_sender:{reason}')

    def revert_attribution(self,event_id=None,room=None,evidence_prefix=None,reason='manual_revert'):
        with self.db:
            n=evidence.revert_attribution(self.db,event_id=event_id,room=room,evidence_prefix=evidence_prefix,reason=reason)
            if n:self.bump_history_version()
        if n:
            if event_id is not None:
                self._notify_memory_event_change(event_id, reason=f'revert_attribution:{reason}')
            elif room is not None:
                try:
                    import memory_engine as _me
                    _me.reconcile_stale_records_for_scope(self.db, room_id=int(room))
                except Exception:
                    pass
        return n

    def backfill_by_avatar(self,rid):
        """同会话中已采集到稳定 avatar_hash 的未知事件，若该会话内该头像唯一对应一位已核实发送人，则可安全回填（可撤销）。"""
        pending=self.db.execute("""select distinct e.id,se.avatar_hash from context_events e
            join sender_evidence se on se.event_id=e.id and se.room=e.room
            left join identities i on i.id=e.author
            where e.room=? and e.direction='other' and i.person is null and coalesce(i.sender_type,'unknown')='unknown'
              and coalesce(i.auto_link_blocked,0)=0 and coalesce(i.manual_state,'normal')!='manual_unassigned'
              and se.avatar_hash is not null and se.avatar_hash<>''""",(rid,)).fetchall()
        for eid,ah in pending:
            hits=self.db.execute(
                """select i.id from identities i
                   where i.room=? and i.avatar_hash=? and i.person is not null and i.sender_type in ('human','bot')
                     and exists(select 1 from events e2 where e2.room=i.room and e2.author=i.id)""",
                (rid,ah),
            ).fetchall()
            if len(hits)==1:
                self._bind_sender(rid,eid,hits[0][0],'confirmed_same_room_avatar')

    def backfill_direct(self,rid):
        # 只有高可信私聊（kind='direct' 且 kind_confidence != 'suspected'）才允许批量回填历史未知消息。
        row=self.db.execute("select title from conversations where id=? and kind='direct' and coalesce(kind_confidence,'confirmed')!='suspected'",(rid,)).fetchone()
        if not row or not plausible_sender_label(row[0]):return
        peers=self.db.execute("select distinct i.id,i.sender_type from context_events e join identities i on i.id=e.author where e.room=? and e.direction='other' and i.person is not null",(rid,)).fetchall()
        if len(peers)>1 or any(k!='human' for _,k in peers):return
        pending=self.db.execute("""select e.id from context_events e left join identities i on i.id=e.author
            where e.room=? and e.direction='other' and i.person is null and coalesce(i.sender_type,'unknown')='unknown'
              and coalesce(i.auto_link_blocked,0)=0 and coalesce(i.manual_state,'normal')!='manual_unassigned'""",(rid,)).fetchall()
        if not pending:return
        # 若该会话已采集到唯一对方头像哈希，建档时一并带上以支持跨会话 name+avatar 关联。
        av_rows=self.db.execute("select distinct avatar_hash from sender_evidence where room=? and direction='other' and avatar_hash is not null and avatar_hash<>''",(rid,)).fetchall()
        ah=av_rows[0][0] if len(av_rows)==1 else None
        aid=peers[0][0] if peers else self._identity(rid,row[0],avatar_hash=ah,sender_source='confirmed_direct_peer')
        if aid:
            for eid, in pending:self._bind_sender(rid,eid,aid,'confirmed_direct_peer')

    def _author_for(self,rid,row,ev=None):
        if row[1]=='self':return self._identity(rid,'__self__','self')
        ah=(ev.get('avatar_raw') or ev.get('avatar_hash')) if isinstance(ev,dict) else None
        src=ev.get('sender_source') if isinstance(ev,dict) else None
        st=ev.get('sender_type') if isinstance(ev,dict) else None
        suid=ev.get('stable_user_id') if isinstance(ev,dict) else None
        org=ev.get('organization') if isinstance(ev,dict) else None
        return self._identity(rid,row[2],row[1],avatar_hash=ah,sender_source=src,sender_type=st,stable_user_id=suid,organization=org)

    def _record_direct_inferred_if_needed(self,rid,eid,row,ev,author):
        """若新插入的对方消息原无具名标签且无独立头像匹配，仅因私聊标题回退获得了 author，记录可撤销归属审计。"""
        if not author or row[1]!='other':return
        if str(row[2] or '').strip() not in ('','身份未确认'):return
        if self._has_independent_sender_evidence(eid,rid):return
        self.db.execute('insert or ignore into attribution_history(event_id,original_author,new_author,evidence) values(?,?,?,?)',(eid,None,author,'direct_title_inferred'))

    def _all_keys_already_saved(self, rid, rows):
        has_ex = any(r and len(r) >= 2 and r[1] == 'time' for r in (rows or []))
        msgs = [r for r in (rows or []) if r and len(r) >= 4 and r[1] in ('self', 'other') and not is_time_divider_row(r, has_explicit_time=has_ex) and norm(str(r[3] or ''))]
        if not msgs or not all(r[0] for r in msgs):
            return False
        keys = {str(r[0]) for r in msgs}
        ph = ','.join('?' for _ in keys)
        found = {r[0] for r in self.db.execute(f"SELECT message_key FROM events WHERE room=? AND message_key IN ({ph})", (rid, *keys)).fetchall()}
        return len(found) == len(keys)

    def update_pending_meta(self,rid,title,raw):
        parsed = json.loads(raw)
        if self._all_keys_already_saved(rid, parsed):
            status, reason, classes = 'duplicate', 'all_message_keys_already_in_events', ['duplicate'] * len(parsed)
        else:
            status,reason,classes=classify_batch(parsed)
        row=self.db.execute('select observations from pending_meta where room=? and batch=?',(rid,raw)).fetchone()
        if row:
            self.db.execute('update pending_meta set status=?,reason=?,row_classes=?,observations=observations+1,last_seen=current_timestamp,resolved_at=CASE WHEN ?=\'duplicate\' THEN current_timestamp ELSE null END where room=? and batch=?',(status,reason,json.dumps(classes),status,rid,raw))
        else:
            self.db.execute('insert into pending_meta(room,batch,status,reason,row_classes,resolved_at) values(?,?,?,?,?,CASE WHEN ?=\'duplicate\' THEN current_timestamp ELSE null END)',(rid,raw,status,reason,json.dumps(classes),status))
        return status,reason

    def _conv(self,room):
        row=self.db.execute('select id from conversations where source_key=? and platform=? and account_id=?',(room,self.platform,self.account_id)).fetchone()
        if row:return row[0]
        row2=self.db.execute('select id from conversations where title=? and platform=? and account_id=? order by id limit 1',(room,self.platform,self.account_id)).fetchone()
        if row2:return row2[0]
        sk=room if not self.db.execute('select 1 from conversations where source_key=?',(room,)).fetchone() else f"room:{self.platform}:{self.account_id}:{hashlib.sha256(f'{room}:{time.time()}'.encode()).hexdigest()[:12]}"
        self.db.execute('insert into conversations(title,source_key,platform,account_id) values(?,?,?,?)',(room,sk,self.platform,self.account_id))
        return self.db.execute('select id from conversations where source_key=?',(sk,)).fetchone()[0]

    def remember_snapshot(self,rid,rows,source):
        digest=digest_rows(rows)
        self.db.execute('insert or ignore into snapshots(room,digest,batch,source,status) values(?,?,?,?,?)',(rid,digest,json.dumps(rows,ensure_ascii=False),source,'pending'))
        self.db.execute('update snapshots set last_seen=current_timestamp where room=? and digest=?',(rid,digest))
        return digest

    def _mark_snapshot(self,rid,rows,status,note=None):
        digest=digest_rows(rows)
        self.db.execute('update snapshots set status=?,resolved_at=current_timestamp,note=? where room=? and digest=?',(status,note,rid,digest))

    def _ingest_into_room(self, rid, room, rows, mode, evidence=None, room_meta=None):
        """Internal write path once `rid` has been authoritatively resolved by room_identity."""
        import personal_rules as dm
        if dm.disabled(self.db,rid):return []
        rows=[list(r) for r in rows]
        aligned=None
        if evidence and len(evidence)==len(rows):
            aligned=[_normalize_evidence(e) for e in evidence]
        self.remember_snapshot(rid,rows,mode)
        digest=digest_rows(rows)
        has_explicit_time=any(r and len(r)>=2 and r[1]=='time' for r in rows)
        anchors=[];message_rows=[];message_evs=[]
        for i,r in enumerate(rows):
            ev_i=aligned[i] if aligned else None
            if is_time_divider_row(r,ev=ev_i,has_explicit_time=has_explicit_time):
                anchors.append((i,r))
            else:
                message_rows.append(r);message_evs.append(ev_i)
        for i,r in anchors:
            info=parse_time_label(r[3])
            label_hash=hashlib.sha256(str(r[3]).encode()).hexdigest()[:20]
            # P1 #12: Avoid unbounded redundant growth of identical relative-range anchors ("刚刚"/"N分钟前")
            if info.get('precision') == 'relative_range':
                last_a = self.db.execute(
                    'select label_hash, resolved_at, page_digest from time_anchors where room=? order by id desc limit 1',
                    (rid,),
                ).fetchone()
                if last_a and last_a[0] == label_hash and (last_a[1] == info['resolved_at'] or last_a[2] == digest):
                    continue
                if last_a and last_a[0] == label_hash and last_a[1] and info['resolved_at']:
                    try:
                        t_prev = datetime.datetime.fromisoformat(last_a[1])
                        t_cur = datetime.datetime.fromisoformat(info['resolved_at'])
                        if abs((t_cur - t_prev).total_seconds()) <= 120:
                            continue
                    except ValueError:
                        pass
            self.db.execute('insert or ignore into time_anchors(room,page_digest,position_in_page,raw_label,label_hash,resolved_at,time_source,time_precision,detail) values(?,?,?,?,?,?,?,?,?)',
                            (rid,digest,i,str(r[3]),label_hash,info['resolved_at'],info['source'],info['precision'],info['detail']))
        self._update_pending_meta_from_rows(rid,rows)
        if not message_rows:
            self._mark_snapshot(rid,rows,'time_anchor' if anchors else 'system_element','isolated_non_message')
            self.resolve_pending(room_id=rid)
            return []
        keys=[r[0] for r in message_rows if r[0]]
        if len(keys)!=len(set(keys)):
            self.db.execute('insert or ignore into pending values(?,?)',(rid,json.dumps(rows)))
            self.update_pending_meta(rid,room,json.dumps(rows))
            return []
        if any(message_evs) or room_meta:self._apply_kind_evidence(rid,message_rows,message_evs,room_meta=room_meta)
        result=self._place(room,message_rows,mode,original=rows,evidence=message_evs,original_evidence=aligned,rid=rid)
        if result is not None:
            self._apply_anchor_links(rid,digest,rows,aligned=aligned)
            self._mark_snapshot(rid,rows,'saved','ingested')
        self.resolve_pending(room_id=rid)
        self.backfill_direct(rid)
        self.backfill_by_avatar(rid)
        contacts.rebuild_message_relations(self.db, room_id=rid)
        return result or []

    @staticmethod
    def _keyed_chain_from_pending(db, rid, live_keys, max_chain=60):
        """Build a uniquely ordered, overlap-consistent chain of keyed pending batches
        that ends at the live visible tail. Returns (merged_rows, consumed_raw_batches)."""
        batches = []
        for (raw,) in db.execute('select batch from pending where room=?', (rid,)).fetchall():
            try:
                parsed = json.loads(raw)
            except (ValueError, TypeError):
                continue
            has_ex = any(r and len(r) >= 2 and r[1] == 'time' for r in parsed)
            msgs = [r for r in parsed if r and len(r) >= 2 and r[1] in ('self', 'other')
                    and not is_time_divider_row(r, has_explicit_time=has_ex)
                    and str(r[3] or '').strip()]
            if not msgs or not all(str(r[0] or '').strip() for r in msgs):
                continue
            keys = [str(r[0]).strip() for r in msgs]
            if len(set(keys)) != len(keys):
                continue
            batches.append({'raw': raw, 'rows': msgs, 'keys': keys})
        live_tail = live_keys[-1]
        seeds = [b for b in batches if b['keys'][-1] == live_tail
                 and len(b['keys']) <= len(live_keys)
                 and live_keys[len(live_keys) - len(b['keys']):] == b['keys']]
        if len(seeds) != 1:
            return None, []
        chain = [seeds[0]]
        used = {seeds[0]['raw']}
        while len(chain) < max_chain:
            head = chain[0]['keys']
            prevs = []
            for b in batches:
                if b['raw'] in used:
                    continue
                for k in range(min(len(b['keys']), len(head)), 0, -1):
                    if b['keys'][-k:] == head[:k]:
                        prevs.append((k, b))
                        break
            if not prevs:
                break
            best_k = max(k for k, _ in prevs)
            top = [b for k, b in prevs if k == best_k]
            if len(top) != 1:
                return None, []
            chain.insert(0, top[0])
            used.add(top[0]['raw'])
        merged = list(chain[0]['rows'])
        for b in chain[1:]:
            mkeys = [str(r[0]).strip() for r in merged]
            overlap = 0
            for k in range(min(len(mkeys), len(b['keys'])), 0, -1):
                if mkeys[-k:] == b['keys'][:k]:
                    overlap = k
                    break
            if overlap <= 0:
                return None, []
            merged = merged[:-overlap] + list(b['rows'])
        final_keys = [str(r[0]).strip() for r in merged]
        if len(set(final_keys)) != len(final_keys) or len(merged) > max_chain:
            return None, []
        positions = {k: i for i, k in enumerate(final_keys)}
        for b in chain:
            ordered = [k for k in b['keys'] if k in positions]
            if ordered != sorted(ordered, key=positions.get):
                return None, []
            if any(final_keys[positions[ordered[0]] + i] != k for i, k in enumerate(ordered)):
                return None, []
        return merged, [b['raw'] for b in chain]

    def _attach_keyed_chain_in_place(self, rid, chain, live_ev_map, live_rows=None):
        """P0-01 (逻辑增量 4062/4063): Deduplicate keyed pending chain against EXISTING unkeyed legacy rows.

        Supports BOTH:
        1. Full tail match (e.g. legacy [A,B,C] + keyed [A,B,C] -> 3 rows, keys supplemented in place).
        2. Partial tail-to-prefix overlap (e.g. legacy [A,B,C] + keyed [B,C,D] -> 4 rows [A,B,C,D],
           supplementing keys onto B,C in place and inserting ONLY genuinely new D; NEVER 6 rows!).

        Refuses with `ambiguous_existing_unkeyed_duplicates` whenever the matched overlap sequence
        appears more than once in legacy unkeyed rows, or `chain_matches_interior_unkeyed_history`
        if the whole chain already sits inside earlier legacy history.
        """
        db = self.db
        k = len(chain or [])
        if k <= 0:
            return {'matched': False}
        unkeyed = db.execute(
            "select id,direction,body from events where room=? and (message_key is null or message_key='') order by position,id",
            (rid,),
        ).fetchall()
        if not unkeyed:
            return {'matched': False}

        def _sig(d, b):
            return (str(d or ''), norm(str(b or '')))

        unkeyed_sigs = [_sig(d, b) for (_i, d, b) in unkeyed]
        chain_sigs = [_sig(r[1], r[3] if len(r) > 3 else '') for r in chain]

        # Find the longest tail-of-unkeyed == prefix-of-chain overlap (ov in min(len(unkeyed), k) .. 1).
        ov = 0
        max_ov = min(len(unkeyed_sigs), k)
        for cand_ov in range(max_ov, 0, -1):
            if unkeyed_sigs[-cand_ov:] == chain_sigs[:cand_ov]:
                ov = cand_ov
                break

        if ov == 0:
            # Guard: if the entire chain already appears as an interior contiguous slice of unkeyed history,
            # refuse instead of duplicating older history onto the bottom!
            if len(unkeyed_sigs) >= k:
                for start in range(len(unkeyed_sigs) - k + 1):
                    if unkeyed_sigs[start:start + k] == chain_sigs:
                        return {'matched': True, 'ok': False, 'reason': 'chain_matches_interior_unkeyed_history'}
            return {'matched': False}

        overlap_sigs = chain_sigs[:ov]
        # Verify the overlap slice occurs strictly ONCE in unkeyed_sigs (no duplicate-content ambiguity!).
        occ = sum(
            1 for start in range(len(unkeyed_sigs) - ov + 1)
            if unkeyed_sigs[start:start + ov] == overlap_sigs
        )
        if occ != 1:
            return {'matched': True, 'ok': False, 'reason': 'ambiguous_existing_unkeyed_duplicates'}
        # For a full-chain match, also preserve 4062's per-element uniqueness check when any row repeats.
        if ov == k:
            counts = {}
            for sg in unkeyed_sigs:
                counts[sg] = counts.get(sg, 0) + 1
            if any(counts.get(sg, 0) > 1 for sg in overlap_sigs):
                return {'matched': True, 'ok': False, 'reason': 'ambiguous_existing_unkeyed_duplicates'}

        chain_keys = [str(r[0]).strip() for r in chain]
        if len(set(chain_keys)) != len(chain_keys):
            return {'matched': True, 'ok': False, 'reason': 'duplicate_chain_keys'}
        if any(db.execute('select 1 from events where room=? and message_key=?', (rid, ck)).fetchone() for ck in chain_keys):
            return {'matched': True, 'ok': False, 'reason': 'chain_key_already_in_db'}

        rows = list(live_rows or chain)
        sdig = digest_rows(rows)
        overlap_rows = unkeyed[-ov:]
        updated_ids = [int(t[0]) for t in overlap_rows]
        overlap_keys = chain_keys[:ov]
        new_suffix = chain[ov:]
        inserted_ids = []
        right = db.execute('select max(position) from events where room=?', (rid,)).fetchone()[0]
        base = (int(right) + 1) if right is not None else 0

        with db:
            self.remember_snapshot(rid, rows, 'keyed_tail_backfill' if not new_suffix else 'keyed_partial_overlap_merge')
            sid_row = db.execute('select id from snapshots where room=? and digest=?', (rid, sdig)).fetchone()
            sid = sid_row[0] if sid_row else None
            for idx, (eid, ck) in enumerate(zip(updated_ids, overlap_keys)):
                db.execute("update events set message_key=? where id=? and room=? and (message_key is null or message_key='')",
                           (ck, eid, rid))
                self._record_evidence(rid, eid, sdig, idx, live_ev_map.get(ck))
                if sid is not None:
                    try:
                        db.execute('insert or ignore into capture_links values(?,?,?,?)', (sid, eid, idx, 'backfilled'))
                    except sqlite3.Error:
                        pass
            for s_idx, r in enumerate(new_suffix):
                key, direction, name, body, stamp = (list(r) + [None] * 5)[:5]
                key = str(key).strip()
                direction = str(direction or '')
                if direction not in ('self', 'other'):
                    continue
                ev = live_ev_map.get(key)
                author = self._author_for(rid, r, ev)
                eid = db.execute(
                    'insert into events(room,author,direction,body,raw_body,sent_at,captured_at,time_source,time_precision,position,source,message_key,eligible) '
                    'values(?,?,?,?,?,?,CURRENT_TIMESTAMP,?,?,?,?,?,?)',
                    (rid, author, direction, clean_store(str(body or ''), structured=bool(ev)),
                     str(body or ''), stamp, 'row_stamp' if stamp else 'unknown',
                     'row_stamp' if stamp else 'unknown', base + s_idx, 'snapshot', key, 0),
                ).lastrowid
                inserted_ids.append(int(eid))
                self._record_evidence(rid, eid, sdig, ov + s_idx, ev)
                if sid is not None:
                    try:
                        db.execute('insert or ignore into capture_links values(?,?,?,?)', (sid, eid, ov + s_idx, 'created'))
                    except sqlite3.Error:
                        pass
            reason_tag = 'keyed_backfill_in_place' if not inserted_ids else 'keyed_partial_overlap_merge'
            self._mark_snapshot(rid, rows, 'saved', reason_tag)
            self.bump_history_version()
        contacts.rebuild_message_relations(db, room_id=rid)
        return {'matched': True, 'ok': True, 'reason': reason_tag,
                'updated_ids': updated_ids, 'inserted_ids': inserted_ids,
                'overlap_count': ov, 'chain_keys': chain_keys}

    def bootstrap_keyed_tail(self, rid, room, live_rows, evidence=None, *,
                             live_confirmed=True, at_bottom=True, max_chain=60):
        """P0 (逻辑增量 4060/4063): Evidence-gated keyed-tail bootstrap for legacy keyless rooms.

        Only attaches/appends a uniquely chained, structured message_key suffix that is visibly
        confirmed at the live chat bottom. Deduplicates full AND partial tail overlaps in place
        (ABC + BCD -> ABCD, never 6 rows). NEVER fabricates bottom trust, NEVER marks bootstrapped
        rows as live-eligible for auto-reply.
        """
        db = self.db
        if not live_confirmed or not at_bottom or rid is None or not room:
            return {'ok': False, 'reason': 'guard_rejected'}
        keyed = db.execute("select count(*) from context_events where room=? and message_key is not null and message_key!=''", (rid,)).fetchone()[0]
        if keyed:
            return {'ok': False, 'reason': 'room_already_has_keyed_events'}
        has_ex = any(r and len(r) >= 2 and r[1] == 'time' for r in (live_rows or []))
        live_msgs = [r for r in (live_rows or []) if r and len(r) >= 2 and r[1] in ('self', 'other')
                     and not is_time_divider_row(r, has_explicit_time=has_ex) and str(r[3] or '').strip()]
        live_ev_map = {}
        if evidence and len(evidence) == len(live_rows):
            for r, ev in zip(live_rows, evidence):
                if r and r[0]:
                    ne = _normalize_evidence(ev)
                    if ne and ne.get('path') == 'structured' and ne.get('key') == str(r[0]).strip():
                        live_ev_map[str(r[0]).strip()] = ne
        if not live_msgs or not all(str(r[0] or '').strip() and str(r[0]).strip() in live_ev_map for r in live_msgs):
            return {'ok': False, 'reason': 'live_rows_not_structured_keyed'}
        live_keys = [str(r[0]).strip() for r in live_msgs]
        if len(set(live_keys)) != len(live_keys):
            return {'ok': False, 'reason': 'live_duplicate_keys'}
        chain, consumed = self._keyed_chain_from_pending(db, rid, live_keys, max_chain=max_chain)
        if not chain:
            return {'ok': False, 'reason': 'no_unique_keyed_pending_chain'}
        chain_keys = [str(r[0]).strip() for r in chain]
        # P0-01 (逻辑增量 4062/4063): First try full OR partial overlap dedup against existing unkeyed rows
        # (ABC + ABC -> 3 rows; ABC + BCD -> 4 rows ABCD, NEVER 6!).
        attach = self._attach_keyed_chain_in_place(rid, chain, live_ev_map, live_rows=live_rows)
        if attach.get('matched'):
            if not attach.get('ok'):
                return {'ok': False, 'reason': attach.get('reason') or 'attach_rejected'}
            with db:
                db.execute('create table if not exists resolved_batches(room integer,batch text,unique(room,batch))')
                for raw in consumed:
                    db.execute("update pending_meta set status='merged',resolved_at=current_timestamp where room=? and batch=?", (rid, raw))
                    db.execute('insert or ignore into resolved_batches(room,batch) values(?,?)', (rid, raw))
                    db.execute('delete from pending where room=? and batch=?', (rid, raw))
            cnt = db.execute('select count(*) from context_events where room=?', (rid,)).fetchone()[0]
            return {'ok': True, 'reason': attach['reason'],
                    'inserted_ids': attach.get('inserted_ids', []),
                    'updated_ids': attach.get('updated_ids', []),
                    'overlap_count': attach.get('overlap_count', len(attach.get('updated_ids', []))),
                    'chain_keys': attach['chain_keys'], 'consumed_pending': len(consumed),
                    'event_count': int(cnt)}
        if any(db.execute('select 1 from events where room=? and message_key=?', (rid, k)).fetchone() for k in chain_keys):
            return {'ok': False, 'reason': 'chain_key_already_in_db'}
        right = db.execute('select max(position) from events where room=?', (rid,)).fetchone()[0]
        base = (int(right) + 1) if right is not None else 0
        sdig = digest_rows(live_rows)
        with db:
            self.remember_snapshot(rid, live_rows, 'live_tail_bootstrap')
            sid = db.execute('select id from snapshots where room=? and digest=?', (rid, sdig)).fetchone()[0]
            ids = []
            for idx, r in enumerate(chain):
                key, direction, name, body, stamp = (list(r) + [None] * 5)[:5]
                key = str(key).strip()
                direction = str(direction or '')
                if direction not in ('self', 'other'):
                    continue
                ev = live_ev_map.get(key)
                author = self._author_for(rid, r, ev)
                eid = db.execute('insert into events(room,author,direction,body,raw_body,sent_at,captured_at,time_source,time_precision,position,source,message_key,eligible) values(?,?,?,?,?,?,CURRENT_TIMESTAMP,?,?,?,?,?,?)',
                                 (rid, author, direction, clean_store(str(body or ''), structured=bool(ev)),
                                  str(body or ''), stamp, 'row_stamp' if stamp else 'unknown',
                                  'row_stamp' if stamp else 'unknown', base + idx, 'snapshot', key, 0)).lastrowid
                ids.append(eid)
                self._record_evidence(rid, eid, sdig, idx, ev)
            if ids:
                db.executemany('insert or ignore into capture_links values(?,?,?,?)',
                               [(sid, eid, idx, 'created') for idx, eid in enumerate(ids)])
            db.execute('create table if not exists resolved_batches(room integer,batch text,unique(room,batch))')
            for raw in consumed:
                db.execute("update pending_meta set status='merged',resolved_at=current_timestamp where room=? and batch=?", (rid, raw))
                db.execute('insert or ignore into resolved_batches(room,batch) values(?,?)', (rid, raw))
                db.execute('delete from pending where room=? and batch=?', (rid, raw))
            self._mark_snapshot(rid, live_rows, 'saved', 'keyed_tail_bootstrap')
            self.bump_history_version()
        if ids:
            contacts.rebuild_message_relations(db, room_id=rid)
        return {'ok': bool(ids),
                'reason': 'keyed_tail_bootstrap' if ids else 'no_inserted_rows',
                'inserted_ids': ids, 'chain_keys': chain_keys,
                'consumed_pending': len(consumed)}

    def ingest(self, room, rows, mode, evidence=None, room_meta=None, expected_room_id=None, post_ingest_hook=None):
        # rows: stable ID or None, direction, sender, body, original timestamp or None
        # evidence: 与 rows 对齐的读取证据（结构化姓名头/头像哈希/方向），可为空。
        if not rows or mode=='notification': return []
        rows=[list(r) for r in rows]
        aligned=None
        if evidence and len(evidence)==len(rows):
            aligned=[_normalize_evidence(e) for e in evidence]
        with self.db:
            if expected_room_id is not None and not self.db.in_transaction:
                self.db.execute('BEGIN IMMEDIATE')
            c0=self.db.total_changes
            res=room_identity.resolve_conversation_identity(
                self.db, room, rows, evidence=aligned, room_meta=room_meta,
                platform=self.platform, account_id=self.account_id, mode=mode,
            )
            self.last_resolution=res
            if expected_room_id is not None and (res['status']!='resolved' or res['room_id']!=expected_room_id):
                raise ValueError('target_changed_during_ingest')
            if res['status']!='resolved' or res['room_id'] is None:
                if self.db.total_changes>c0:self.bump_history_version()
                return []
            rid=res['room_id']
            result=self._ingest_into_room(rid, room, rows, mode, evidence=evidence, room_meta=room_meta)
            if post_ingest_hook is not None:
                post_ingest_hook(self.db, rid, result)
            if self.db.total_changes>c0:self.bump_history_version()
        return result or []

    def _update_pending_meta_from_rows(self,rid,rows):
        raw=json.dumps(rows)
        if self.db.execute('select 1 from pending where room=? and batch=?',(rid,raw)).fetchone():
            self.update_pending_meta(rid,'',raw)

    def _apply_anchor_links(self,rid,digest,rows,aligned=None):
        """时间分隔线只影响其后、下一分隔线前的消息；多条共享时标为范围，不伪造 sent_at。
        P1-02: 向上滚动补充历史时间分隔线时，同时向后覆盖到下一条时间锚点前的未知时间历史消息（仅补范围锚点，绝不伪造精确 sent_at）。"""
        has_explicit=any(r and len(r)>=2 and r[1]=='time' for r in rows)
        def _is_div(idx):
            ev_i=aligned[idx] if aligned and idx<len(aligned) else None
            return is_time_divider_row(rows[idx],ev=ev_i,has_explicit_time=has_explicit)
        anchors=self.db.execute('select id,position_in_page,resolved_at,time_source,time_precision from time_anchors where room=? and page_digest=? order by position_in_page',(rid,digest)).fetchall()
        for aid,pos,resolved,source,precision in anchors:
            nxt=pos+1
            if nxt>=len(rows) or _is_div(nxt):continue
            end=nxt+1
            while end<len(rows) and not _is_div(end):end+=1
            targets=[eid for (eid,) in self.db.execute("select l.event_id from capture_links l join snapshots s on s.id=l.snapshot_id where s.room=? and s.digest=? and l.row_index>=? and l.row_index<?",(rid,digest,nxt,end))]
            if not targets:continue
            if resolved and precision=='minute' and end-nxt==1 and len(targets)==1:
                self.db.execute('update events set sent_at=coalesce(sent_at,?),time_source=?,time_precision=?,time_anchor=? where id=? and sent_at is null',(resolved,source,precision,aid,targets[0]))
            else:
                self.db.execute('update events set time_source=case when time_source=\'unknown\' then ? else time_source end,time_precision=case when time_precision=\'unknown\' then ? else time_precision end,time_anchor=coalesce(time_anchor,?) where id in (%s)'%','.join('?'*len(targets)),(source+'range' if resolved else source,'range' if resolved else precision,aid,*targets))
            # P1-02: If this is the LAST divider on an upward-scrolled historical page and has a resolved date/range,
            # propagate its range anchor to subsequent room events up to (but not past) the next already-anchored event!
            if resolved and end==len(rows):
                t_pos_row=self.db.execute('select max(position) from events where room=? and id in (%s) and position is not null'%','.join('?'*len(targets)),(rid,*targets)).fetchone()
                if t_pos_row and t_pos_row[0] is not None:
                    start_p=int(t_pos_row[0])
                    next_anchored=self.db.execute('select min(position) from events where room=? and position>? and (time_anchor is not null or sent_at is not null)',(rid,start_p)).fetchone()
                    stop_p=int(next_anchored[0]) if (next_anchored and next_anchored[0] is not None) else None
                    range_src=source+'range'
                    if stop_p is not None:
                        self.db.execute("update events set time_source=case when time_source='unknown' then ? else time_source end, time_precision=case when time_precision='unknown' then 'range' else time_precision end, time_anchor=coalesce(time_anchor,?) where room=? and position>? and position<? and time_anchor is null and sent_at is null",(range_src,aid,rid,start_p,stop_p))
                    else:
                        self.db.execute("update events set time_source=case when time_source='unknown' then ? else time_source end, time_precision=case when time_precision='unknown' then 'range' else time_precision end, time_anchor=coalesce(time_anchor,?) where room=? and position>? and time_anchor is null and sent_at is null",(range_src,aid,rid,start_p))

        # P1 #12: Live burst continuity — when DingTalk omits repeating a time divider for new messages
        # sent within the same short burst (<=600s captured_at delta from the immediately preceding
        # anchored message in the same room), safely link the preceding range anchor WITHOUT ever
        # fabricating an exact `sent_at` timestamp!
        unanchored = self.db.execute(
            """SELECT e.id, e.position, e.captured_at
               FROM capture_links l
               JOIN snapshots s ON s.id=l.snapshot_id
               JOIN events e ON e.id=l.event_id
               WHERE s.room=? AND s.digest=? AND e.room=? AND e.position IS NOT NULL
                 AND e.sent_at IS NULL AND e.time_anchor IS NULL
               ORDER BY e.position ASC, e.id ASC""",
            (rid, digest, rid),
        ).fetchall()
        for u_eid, u_pos, u_cap in unanchored:
            prev_ev = self.db.execute(
                """SELECT e.time_anchor, e.time_source, e.captured_at, ta.time_source, ta.resolved_at
                   FROM events e
                   LEFT JOIN time_anchors ta ON ta.id=e.time_anchor
                   WHERE e.room=? AND e.position IS NOT NULL AND e.position<? AND e.time_anchor IS NOT NULL
                   ORDER BY e.position DESC, e.id DESC LIMIT 1""",
                (rid, u_pos),
            ).fetchone()
            if not prev_ev or not prev_ev[0] or not prev_ev[4]:
                continue
            within_burst = False
            if u_cap and prev_ev[2]:
                try:
                    dt_u = datetime.datetime.fromisoformat(str(u_cap).replace(' ', 'T')[:19])
                    dt_p = datetime.datetime.fromisoformat(str(prev_ev[2]).replace(' ', 'T')[:19])
                    within_burst = 0 <= (dt_u - dt_p).total_seconds() <= 600
                except ValueError:
                    within_burst = False
            if within_burst:
                base_src = str(prev_ev[3] or prev_ev[1] or 'relative_day')
                range_src = base_src if base_src.endswith('range') else (base_src + 'range')
                self.db.execute(
                    """UPDATE events
                       SET time_source=case when time_source='unknown' then ? else time_source end,
                           time_precision=case when time_precision='unknown' then 'range' else time_precision end,
                           time_anchor=coalesce(time_anchor,?)
                       WHERE id=? AND sent_at IS NULL AND time_anchor IS NULL""",
                    (range_src, int(prev_ev[0]), int(u_eid)),
                )

    def _fragment_evidence(self,rid,rows,raw):
        # Do not merge by substring. Preserve the original batch for subsequent replay.
        if len(rows)<2 or any(r[1] not in ('self','other') or r[0] or r[4] for r in rows):return False
        def _strip_punct(s):
            return re.sub(r'[\s:：,，。!！?？@\[\]（）()]+','',str(s or ''))
        # 1) 检查是否为纯界面控件/工具栏/表情/@ 碎片帧（无任何完整自然语句）。
        def _is_ui_frag(r):
            b=str(r[3] or '').strip()
            if not b or b in UI_WORDS or RECEIPT_RE.match(b) or SYSTEM_RE.match(b):return True
            if b.startswith('[') and b.endswith(']') and len(b)<=8:return True
            if b in ('@','@AI小钉','AI小钉:','AI小钉：'):return True
            if b.endswith((':', '：')) and len(b)<=16:return True
            return False
        if all(_is_ui_frag(r) for r in rows):
            self.db.execute("update pending_meta set reason=? where room=? and batch=?",('ui_toolbar_and_mention_fragments',rid,raw))
            return True
        if any(r[1]!='self' for r in rows):return False
        joined=''.join(norm(r[3]) for r in rows)
        if len(joined)>=8:
            found=[eid for eid,body in self.db.execute("select id,body from context_events where room=? and direction='self'",(rid,)) if norm(body)==joined]
            if len(found)==1 and self.db.execute("select 1 from capture_links where event_id=? and method in ('created','observed')",(found[0],)).fetchone():
                self.db.execute("update pending_meta set reason=? where room=? and batch=?",('possible_split_of_event_'+str(found[0]),rid,raw))
                return True
        # 2) 检查 @提及 拆行/乱序碎片（如 ['AI小钉:', '发了', '@'] 对应已捕获事件 '发了@AI小钉'）。
        raw_tokens=[str(r[3] or '').strip() for r in rows if str(r[3] or '').strip()]
        if any('@' in t for t in raw_tokens):
            sig=sorted(_strip_punct(t) for t in raw_tokens if _strip_punct(t))
            joined_raw=''.join(sig)
            if len(joined_raw)>=4:
                hits=[]
                for eid,body in self.db.execute("select id,body from context_events where room=? and direction='self'",(rid,)):
                    if '@' not in (body or ''):continue
                    # 拆分 @词 与剩余正文比对字符多重集，避免误匹配无关短句。
                    parts=re.findall(r'@?[^\s@:：]+',str(body or ''))
                    bsig=sorted(_strip_punct(p) for p in parts if _strip_punct(p))
                    if bsig==sig or sorted(_strip_punct(body))==sorted(joined_raw):
                        if self.db.execute("select 1 from capture_links where event_id=? and method in ('created','observed')",(eid,)).fetchone():
                            hits.append(eid)
                if len(hits)==1:
                    self.db.execute("update pending_meta set reason=? where room=? and batch=?",('possible_split_of_event_'+str(hits[0]),rid,raw))
                    return True
        return False

    def _find_original_snapshot(self,rid,msg_rows):
        """查找包含相同消息行且带有时间分隔锚点的原始快照，用于恢复时间证据。"""
        for (batch,) in self.db.execute('select batch from snapshots where room=? order by id desc',(rid,)).fetchall():
            try:
                snap=json.loads(batch)
            except (ValueError,TypeError):
                continue
            has_ex=any(r and len(r)>=2 and r[1]=='time' for r in snap)
            if not any(is_time_divider_row(r,has_explicit_time=has_ex) for r in snap if r and len(r)>=4):
                continue
            stripped=[r for r in snap if r and len(r)>=4 and not is_time_divider_row(r,has_explicit_time=has_ex)]
            if stripped==msg_rows:
                return snap
        return None

    def _chronological_tail_corroborated(self,original,msg_rows,anchor_pi,original_evidence=None):
        """检查快照中的显式日期/时间锚点是否严格证明锚点之后的新消息晚于锚点本身。"""
        if not original or len(original)<=len(msg_rows):return False
        has_ex=any(r and len(r)>=2 and r[1]=='time' for r in original)
        def _is_div(idx,r):
            ev_i=original_evidence[idx] if original_evidence and idx<len(original_evidence) else None
            return is_time_divider_row(r,ev=ev_i,has_explicit_time=has_ex)
        # 映射 msg_rows[anchor_pi] 在 original 中的索引
        msg_indices=[i for i,r in enumerate(original) if not _is_div(i,r)]
        if len(msg_indices)!=len(msg_rows) or anchor_pi>=len(msg_indices):return False
        anchor_orig=msg_indices[anchor_pi]
        pre_ts=[];post_ts=[]
        for i,r in enumerate(original):
            if not _is_div(i,r):continue
            info=parse_time_label(r[3])
            if not info.get('resolved_at') or info.get('source') not in ('date_label','explicit_year','relative_day'):continue
            if info.get('precision') not in ('minute','date'):continue
            if i<anchor_orig:pre_ts.append(info['resolved_at'])
            elif i>anchor_orig:post_ts.append(info['resolved_at'])
        if not post_ts:return False
        if pre_ts and min(post_ts)<=max(pre_ts):return False
        return True

    def _align_gapped(self,old,rows):
        """在严格连续偏移失败时，允许在明确双侧锚点约束下处理局部漏行、拆行、合行或受控修订。"""
        M,N=len(old),len(rows)
        if M<2 or N<2:return None
        # 1) 收集所有候选锚点 (oi, pi, weight)
        anchors=[]
        for oi in range(M):
            for pi in range(N):
                if is_exact(old[oi],rows[pi]):
                    w=120 if (old[oi][0] and old[oi][0]==rows[pi][0]) else 100
                    anchors.append((oi,pi,w))
        if len(anchors)<2:return None
        # 2) 判断两个相邻锚点间的间隔是否合法（允许纯漏行 <=2、2合1/1拆2 气泡等价、或单行受控修订）
        def gap_ok(oi1,pi1,oi2,pi2):
            do=oi2-oi1-1;dp=pi2-pi1-1
            if do<0 or dp<0:return None
            if do==0 and dp==0:return ('adj',[])
            if do==1 and dp==1:
                if is_revision(old[oi1+1],rows[pi1+1]):return ('rev',[(oi1+1,pi1+1,'rev')])
                if is_mirror(old[oi1+1],rows[pi1+1]):return ('mirror',[(oi1+1,pi1+1,'mirror')])
                return None
            # 2-to-1 merge in new rows (old split 2 rows -> new combined 1 row)
            if do==2 and dp==1:
                o1,o2=old[oi1+1],old[oi1+2];r=rows[pi1+1]
                if o1[1]==o2[1]==r[1] and sender_compat(o1[2],r[2]) and sender_compat(o2[2],r[2]):
                    if norm(o1[3])+norm(o2[3])==norm(r[3]):
                        return ('merge2to1',[(oi1+1,pi1+1,'merged_into_old'),(oi1+2,pi1+1,'merged_into_old')])
                return None
            # 1-to-2 split in new rows (old 1 row -> new split 2 rows)
            if do==1 and dp==2:
                o=old[oi1+1];r1,r2=rows[pi1+1],rows[pi1+2]
                if o[1]==r1[1]==r2[1] and sender_compat(o[2],r1[2]) and sender_compat(o[2],r2[2]):
                    if norm(r1[3])+norm(r2[3])==norm(o[3]):
                        return ('split1to2',[(oi1+1,pi1+1,'split_of_old'),(oi1+1,pi1+2,'split_of_old')])
                return None
            # 局部漏读（旧库缺 1~2 行、当前页缺 1~2 行，或旧库夹杂 <=4 条历史时间/引用/单字碎片，均须两侧被精确锚点夹住）
            if (do==0 and 1<=dp<=2) or (dp==0 and 1<=do<=2):
                return ('gap',[])
            if dp==0 and 3<=do<=4:
                skipped=old[oi1+1:oi2]
                if all(is_time_label(o[3]) or str(o[3] or '').strip().endswith((':', '：')) or len(norm(o[3]))<=1 for o in skipped):
                    return ('gap_legacy_noise',[])
            return None
        # 3) DP 寻找最高分且唯一的最优单调锚点链
        anchors.sort()
        K=len(anchors)
        dp_score=[a[2] for a in anchors]
        dp_prev=[-1]*K
        dp_ties=[False]*K
        dp_extra=[[] for _ in range(K)]
        for idx in range(K):
            oi2,pi2,w2=anchors[idx]
            for j in range(idx):
                oi1,pi1,_=anchors[j]
                if oi1>=oi2 or pi1>=pi2:continue
                g=gap_ok(oi1,pi1,oi2,pi2)
                if g is None:continue
                penalty=0 if g[0]=='adj' else (5 if g[0] in ('merge2to1','split1to2','rev') else 15)
                sc=dp_score[j]+w2-penalty
                if sc>dp_score[idx]:
                    dp_score[idx]=sc;dp_prev[idx]=j;dp_ties[idx]=dp_ties[j];dp_extra[idx]=g[1]
                elif sc==dp_score[idx]:
                    dp_ties[idx]=True
        best_sc=max(dp_score)
        best_ends=[i for i,s in enumerate(dp_score) if s==best_sc]
        if len(best_ends)!=1 or dp_ties[best_ends[0]]:return None
        chain=[];cur=best_ends[0]
        extra_pairs=[]
        while cur!=-1:
            chain.append(anchors[cur])
            extra_pairs.extend(dp_extra[cur])
            cur=dp_prev[cur]
        chain.reverse()
        exact_sigs={anchor_sig(old[oi]) for oi,pi,_ in chain}
        keys={old[oi][0] for oi,pi,_ in chain if old[oi][0] and old[oi][0]==rows[pi][0]}
        if len(exact_sigs)<2 and not (keys and len(chain)>=2):return None
        # 边界检查：链首之前的行仅允许在 oi==0 时前插，链尾之后的行仅允许在 oi==M-1 时追加；否则视为不完整重叠拒绝。
        first_oi,first_pi,_=chain[0];last_oi,last_pi,_=chain[-1]
        if first_pi>0 and first_oi>0:return None
        if last_pi<N-1 and last_oi<M-1:return None
        pairs=[(oi,pi,'exact') for oi,pi,_ in chain]+extra_pairs
        return pairs,first_oi,first_pi,last_oi,last_pi

    def resolve_pending(self,room=None,room_id=None):
        """Retry unresolved snapshots; bridge pages and coherent batches can unlock earlier ones."""
        saved_bottom=self.bottom;c0=self.db.total_changes
        try:
            while True:
                q='select p.rowid,c.id,c.source_key,p.batch from pending p join conversations c on c.id=p.room'
                args=()
                if room_id is not None:
                    q+=' where c.id=?';args=(room_id,)
                elif room is not None:
                    q+=' where c.source_key=?';args=(room,)
                items=self.db.execute(q,args).fetchall()
                progress=False
                statuses={}
                for rowid,rid,title,raw in items:
                    rows=json.loads(raw)
                    status,reason=self.update_pending_meta(rid,title,raw)
                    statuses[rowid]=status
                    if status in ('partial','waiting_anchor'):self._fragment_evidence(rid,rows,raw)
                    if status in ('system_element','time_anchor','duplicate','merged'):
                        if status=='duplicate':
                            self.db.execute('delete from pending where rowid=?',(rowid,))
                            progress=True
                        continue
                    self.remember_snapshot(rid,rows,'legacy_pending')
                    has_ex=any(r and len(r)>=2 and r[1]=='time' for r in rows)
                    msg_only=[r for r in rows if not is_time_divider_row(r,has_explicit_time=has_ex)]
                    orig=rows if any(is_time_divider_row(r,has_explicit_time=has_ex) for r in rows) else (self._find_original_snapshot(rid,msg_only) or rows)
                    if self._place(title,msg_only,'unknown',queue_on_fail=False,original=orig,rid=rid) is not None:
                        self._apply_anchor_links(rid,digest_rows(orig),orig)
                        self._mark_snapshot(rid,rows,'saved','merged_from_pending')
                        if orig!=rows:self._mark_snapshot(rid,orig,'saved','merged_from_pending')
                        self.db.execute("update pending_meta set status='merged',resolved_at=current_timestamp where room=? and batch=?",(rid,raw))
                        self.db.execute('delete from pending where rowid=?',(rowid,))
                        progress=True
                if progress:continue
                groups={}
                for rowid,rid,title,raw in items:
                    status=statuses.get(rowid)
                    if status in ('system_element','time_anchor','duplicate','merged'):
                        if status=='duplicate':
                            self.db.execute('delete from pending where rowid=?',(rowid,))
                            progress=True
                        continue
                    groups.setdefault((rid,title),[]).append((rowid,json.loads(raw)))
                for (rid,title),batches in groups.items():
                    if len(batches)<2:continue
                    rowmap={rowid:rows for rowid,rows in batches}
                    for cl in consolidate_pending(batches):
                        if len(cl['ids'])<2:continue
                        rows=cl['rows']
                        if self._place(title,rows,'unknown',queue_on_fail=False,allow_tail_chain=True,rid=rid) is not None:
                            self.remember_snapshot(rid,rows,'bridge_cluster')
                            self._mark_snapshot(rid,rows,'saved','merged_cluster')
                            for rowid in cl['ids']:
                                if rowid in rowmap:
                                    self._mark_snapshot(rid,rowmap[rowid],'saved','merged_cluster_member')
                                    self.db.execute("update pending_meta set status='merged',resolved_at=current_timestamp where room=? and batch=?",(rid,json.dumps(rowmap[rowid],ensure_ascii=False)))
                                self.db.execute('delete from pending where rowid=?',(rowid,))
                            progress=True;break
                    if progress:break
                if not progress:break
            self._close_orphan_snapshots()
            if self.db.total_changes>c0:self.bump_history_version()
        finally:
            self.bottom=saved_bottom

    def _close_orphan_snapshots(self):
        """已不在 pending 队列中的快照统一标记为已处理，原始证据仍保留。"""
        active=set()
        for room,batch in self.db.execute('select room,batch from pending'):
            try:active.add((room,digest_rows(json.loads(batch))))
            except Exception:pass
        for sid,room,digest in self.db.execute("select id,room,digest from snapshots where status='pending'").fetchall():
            if (room,digest) not in active:
                self.db.execute("update snapshots set status='saved',resolved_at=coalesce(resolved_at,current_timestamp),note=coalesce(note,'resolved') where id=?",(sid,))
        active_batches=set()
        for room,batch in self.db.execute('select room,batch from pending'):active_batches.add((room,batch))
        for room,batch in self.db.execute("select room,batch from pending_meta where coalesce(status,'pending') not in ('merged','duplicate')").fetchall():
            if (room,batch) not in active_batches:
                self.db.execute("update pending_meta set status='merged',resolved_at=coalesce(resolved_at,current_timestamp) where room=? and batch=?",(room,batch))

    def _blocked_keys(self,rid):
        return {r[0] for (batch,) in self.db.execute('select batch from pending where room=?',(rid,)) for r in json.loads(batch) if r and r[0]}

    def _place(self,room,rows,mode,queue_on_fail=True,allow_tail_chain=False,original=None,evidence=None,original_evidence=None,rid=None):
        db=self.db
        if rid is None:rid=self._conv(room)
        page=original or rows;sdig=digest_rows(page)
        evs=evidence if isinstance(evidence,list) and len(evidence)==len(rows) else [None]*len(rows)
        old_db=db.execute("select events.id,events.message_key,direction,coalesce(label,''),body,sent_at,events.position from context_events events left join identities on author=identities.id where events.room=? and events.position is not null order by events.position",(rid,)).fetchall()
        old=[(r[1],r[2],r[3],r[4],r[5]) for r in old_db]
        old_ids=[r[0] for r in old_db]
        old_positions=[r[6] for r in old_db]
        live=self.bottom==rid and mode=='bottom'
        self.bottom=None
        M,N=len(old),len(rows)
        pairs=[];start=0;gapped_mode=False;gapped_bounds=None
        if not old:
            anchor_ok=True
        else:
            candidates=[]
            for st in range(1-N,M):
                lo=max(0,-st);hi=min(N,M-st)
                if lo>=hi:continue
                ps=[];ec=0;rc=0;valid=True
                for i in range(lo,hi):
                    o=old[st+i];r=rows[i]
                    if is_exact(o,r):ps.append((st+i,i,'exact'));ec+=1
                    elif is_revision(o,r):ps.append((st+i,i,'rev'));rc+=1
                    elif is_mirror(o,r):ps.append((st+i,i,'mirror'));rc+=1
                    else:valid=False;break
                if not valid:continue
                candidates.append((ec*100+rc*5,st,ps,ec,rc))
            best=[]
            if candidates:
                top=max(c[0] for c in candidates)
                best=[c for c in candidates if c[0]==top]
            if len(best)!=1:
                # 严格连续偏移无唯一解时，尝试有双侧锚点约束的局部漏行/拆行/合行对齐。
                gapped=self._align_gapped(old,rows)
                if gapped is None:
                    if queue_on_fail and not self._all_keys_already_saved(rid, rows):db.execute('insert or ignore into pending values(?,?)',(rid,json.dumps(rows)))
                    return None
                pairs,first_oi,first_pi,last_oi,last_pi=gapped
                gapped_mode=True;gapped_bounds=(first_oi,first_pi,last_oi,last_pi)
                start=first_oi-first_pi
            else:
                _,start,pairs,ec,rc=best[0]
                exact_sigs=set();mirror_sigs=set();keys=set();has_bridge=False
                for oi,pi,kind in pairs:
                    if kind=='exact':
                        exact_sigs.add(anchor_sig(old[oi]))
                        if old[oi][0] and old[oi][0]==rows[pi][0]:keys.add(old[oi][0])
                    elif kind=='mirror':mirror_sigs.add(anchor_sig(old[oi]))
                for oi,pi,kind in pairs:
                    if kind!='rev':continue
                    if not (is_mutable(old[oi]) or is_mutable(rows[pi])):continue
                    for oi2,pi2,kind2 in pairs:
                        if kind2=='exact' and (abs(oi-oi2)==1 or abs(pi-pi2)==1):
                            has_bridge=True;break
                full_identical=(M==N and start==0 and len(pairs)==M and all(k=='exact' for _,_,k in pairs))
                # 仅当多批次已互相印证成链、且唯一锚点正好是已存时间线最后一条时，允许从尾部衔接延伸
                tail_chain_ok=bool(allow_tail_chain and M>0 and start==M-1 and start+N>M and
                                   any(oi==M-1 and kind=='exact' for oi,pi,kind in pairs))
                # 或唯一尾部锚点为高熵唯一长消息，且同一快照内含前后递增的显式日期时间分隔线佐证。
                chrono_tail_ok=False
                if not tail_chain_ok and M>0 and start==M-1 and start+N>M and len(exact_sigs)==1:
                    tail_hits=[(oi,pi) for oi,pi,k in pairs if oi==M-1 and k=='exact']
                    if len(tail_hits)==1:
                        toi,tpi=tail_hits[0]
                        tb=norm(old[toi][3]);td=old[toi][1]
                        uniq_in_room=sum(1 for o in old if norm(o[3])==tb and o[1]==td)==1
                        if uniq_in_room and len(tb)>=18 and self._chronological_tail_corroborated(original,rows,tpi,original_evidence=original_evidence):
                            chrono_tail_ok=True
                # P0-01 (4064): at the live bottom, a unique tail alignment followed by trailing rows
                # that are provably DISTINCT messages (different key / explicit timestamp / sender)
                # appends them as new rows instead of mis-merging or discarding them.
                distinct_follow_ok=False
                if live and M>0 and N>M-start and len(best)==1:
                    tail_pi=next((pi for oi,pi,k in pairs if oi==M-1 and k=='exact'), None)
                    paired_pis={pi for _oi,pi,_k in pairs}
                    if tail_pi is not None and all(i in paired_pis for i in range(0, tail_pi+1)) \
                       and any(i not in paired_pis for i in range(tail_pi+1, N)) \
                       and all(is_distinct_follow(rows[i-1], rows[i]) for i in range(tail_pi+1, N)):
                        distinct_follow_ok=True
                anchor_ok=bool(keys) or len(exact_sigs)>=2 or (len(exact_sigs)>=1 and (has_bridge or len(exact_sigs|mirror_sigs)>=2)) or full_identical or tail_chain_ok or chrono_tail_ok or distinct_follow_ok
                if not anchor_ok:
                    gapped=self._align_gapped(old,rows)
                    if gapped is None:
                        if queue_on_fail and not self._all_keys_already_saved(rid, rows):db.execute('insert or ignore into pending values(?,?)',(rid,json.dumps(rows)))
                        return None
                    pairs,first_oi,first_pi,last_oi,last_pi=gapped
                    gapped_mode=True;gapped_bounds=(first_oi,first_pi,last_oi,last_pi)
                    start=first_oi-first_pi
        # 滚动方向守卫：向上翻看历史（history_up）绝不允许把旧消息追加到最新位置之后，也不入普通 pending 绕过守卫。
        if M and mode=='history_up':
            appending=(gapped_bounds[3]<N-1) if gapped_mode else (start+N>M)
            if appending:
                self._mark_snapshot(rid,page,'rejected_direction','history_up_append_blocked')
                return None
        # A weak tail match must not append a whole page already seen further up,
        # while genuine new repeated sends with fresh message_keys at bottom remain allowed.
        if M and not gapped_mode and (start<0 or start+N>M):
            tail=rows[:max(0,-start)] if start<0 else rows[max(0,M-start):]
            existing_keys={o[0] for o in old if o[0]}
            for k in range(max(0,len(tail)-2)):
                run=tail[k:k+3]
                if len({norm(r[3]) for r in run})<3:continue
                fresh_keyed_live=(start+N>M and mode=='bottom' and all(r[0] and r[0] not in existing_keys for r in run))
                if fresh_keyed_live:continue
                if any(all(is_exact(old[j+i],r) for i,r in enumerate(run)) for j in range(M-2)):
                    # 若被重复守卫拦截的只是边缘弱偏移，先尝试带双侧锚点约束的 _align_gapped 看是否属于已有正文的内部对齐。
                    gapped=self._align_gapped(old,rows)
                    if gapped is not None and gapped[2]==0 and gapped[4]==N-1:
                        pairs,first_oi,first_pi,last_oi,last_pi=gapped
                        gapped_mode=True;gapped_bounds=(first_oi,first_pi,last_oi,last_pi)
                        start=first_oi-first_pi
                        break
                    if queue_on_fail and not self._all_keys_already_saved(rid, rows):db.execute('insert or ignore into pending values(?,?)',(rid,json.dumps(rows)))
                    return None
        blocked=self._blocked_keys(rid)
        base=next((p for p in old_positions if p is not None),0)
        by_page={}
        for oi,pi,kind in pairs:
            by_page.setdefault(pi,[]).append((oi,kind))
        if not gapped_mode and any(i not in by_page and 0<=start+i<M for i in range(N)):
            if queue_on_fail and not self._all_keys_already_saved(rid, rows):db.execute('insert or ignore into pending values(?,?)',(rid,json.dumps(rows)))
            return None
        # 1) matched rows: backfill time/label; apply controlled revisions
        for i in range(N):
            if i not in by_page:continue
            entries=by_page[i]
            r=rows[i]
            for oi,kind in entries:
                o=old[oi];eid=old_ids[oi]
                if kind=='exact':
                    if r[4] and not o[4]:
                        db.execute('update events set sent_at=? where id=? and sent_at is null',(r[4],eid))
                    if r[0] and not o[0] and not db.execute('select 1 from events where room=? and message_key=?',(rid,r[0])).fetchone():
                        db.execute('update events set message_key=? where id=? and message_key is null',(r[0],eid))
                    if r[1]=='other' and o[2] in ('','身份未确认'):
                        ev=evs[i] if isinstance(evs[i],dict) else {}
                        aid=self._identity(rid,r[2],avatar_hash=ev.get('avatar_hash'),sender_source=ev.get('sender_source'),sender_type=ev.get('sender_type'))
                        if aid:self._bind_sender(rid,eid,aid,'aligned_page_'+((ev.get('sender_source') or 'unknown')))
                elif kind in ('mirror','merged_into_old','split_of_old'):
                    if r[1]=='other' and o[2] in ('','身份未确认'):
                        ev=evs[i] if isinstance(evs[i],dict) else {}
                        aid=self._identity(rid,r[2],avatar_hash=ev.get('avatar_hash'),sender_source=ev.get('sender_source'),sender_type=ev.get('sender_type'))
                        if aid:self._bind_sender(rid,eid,aid,'aligned_gapped_'+((ev.get('sender_source') or 'unknown')))
                else:
                    reason='stream_update' if (is_bot(o) or is_bot(r)) else ('card_update' if (is_card(o) or is_card(r)) else 'content_revision')
                    is_struct=isinstance(evs[i],dict) and evs[i].get('path')=='structured'
                    new_body=clean_store(r[3],structured=is_struct)
                    old_body=o[3]
                    if should_update_revision(o,r) and (old_body!=new_body or norm(old_body)!=norm(new_body)):
                        db.execute('update events set body=?,captured_at=current_timestamp where id=?',(new_body,eid))
                        db.execute('insert or ignore into revisions(room,event_id,position,reason,old_body,new_body,old_label,new_label) values(?,?,?,?,?,?,?,?)',(rid,eid,old_positions[oi],reason,old_body,new_body,o[2],r[2]))
                        self._notify_memory_event_change(eid, reason=f'event_revision:{reason}')
                    if r[4] and not o[4]:
                        db.execute('update events set sent_at=? where id=? and sent_at is null',(r[4],eid))
                    if r[1]=='other' and o[2] in ('','身份未确认'):
                        ev=evs[i] if isinstance(evs[i],dict) else {}
                        aid=self._identity(rid,r[2],avatar_hash=ev.get('avatar_hash'),sender_source=ev.get('sender_source'),sender_type=ev.get('sender_type'))
                        if aid:self._bind_sender(rid,eid,aid,'aligned_page_revision_'+((ev.get('sender_source') or 'unknown')))
                self._record_evidence(rid,eid,sdig,i,evs[i])
        # 2) unmatched rows: edge rows (or bounded interior missing rows in gapped mode)
        candidates=[]
        links={i:old_ids[entries[0][0]] for i,entries in by_page.items() if entries[0][1]!='mirror'}
        right=db.execute('select max(position) from events where room=?',(rid,)).fetchone()[0]
        if not gapped_mode:
            for i in range(N):
                if i in by_page:continue
                old_idx=start+i
                key,direction,name,body,stamp=rows[i]
                ev=evs[i] if isinstance(evs[i],dict) else None
                is_struct=isinstance(ev,dict) and ev.get('path')=='structured'
                if key:
                    ex=db.execute('select id from events where room=? and message_key=? order by id limit 1',(rid,key)).fetchone()
                    if ex:
                        links[i]=ex[0]
                        self._record_evidence(rid,ex[0],sdig,i,ev)
                        continue
                author=self._author_for(rid,rows[i],ev)
                candidate=bool(live and old_idx>=M and key and key not in blocked and direction=='other' and name and name!='身份未确认' and not any(x in name for x in BOT_MARKS))
                if candidate:candidates.append(key)
                position=right+1+old_idx-M if right is not None and old_idx>=M else base+old_idx
                eid=db.execute('insert into events(room,author,direction,body,raw_body,sent_at,captured_at,time_source,time_precision,position,source,message_key,eligible) values(?,?,?,?,?,?,CURRENT_TIMESTAMP,?,?,?,?,?,?)',
                           (rid,author,direction,clean_store(body,structured=is_struct),str(body or ''),stamp,'row_stamp' if stamp else 'unknown','row_stamp' if stamp else 'unknown',position,'live' if candidate else 'snapshot',key,int(candidate))).lastrowid
                links[i]=eid
                self._record_evidence(rid,eid,sdig,i,ev)
                self._record_direct_inferred_if_needed(rid,eid,rows[i],ev,author)
        else:
            first_oi,first_pi,last_oi,last_pi=gapped_bounds
            # 依次处理：前置旧消息、双侧精确锚点夹住的内部缺失行、尾部新消息。
            # 2a) 前置旧消息 (i < first_pi, first_oi == 0)
            if first_pi>0 and first_oi==0:
                for i in range(first_pi):
                    key,direction,name,body,stamp=rows[i]
                    ev=evs[i] if isinstance(evs[i],dict) else None
                    is_struct=isinstance(ev,dict) and ev.get('path')=='structured'
                    if key:
                        ex=db.execute('select id from events where room=? and message_key=? order by id limit 1',(rid,key)).fetchone()
                        if ex:links[i]=ex[0];self._record_evidence(rid,ex[0],sdig,i,ev);continue
                    author=self._author_for(rid,rows[i],ev)
                    position=base-(first_pi-i)
                    eid=db.execute('insert into events(room,author,direction,body,raw_body,sent_at,captured_at,time_source,time_precision,position,source,message_key,eligible) values(?,?,?,?,?,?,CURRENT_TIMESTAMP,?,?,?,?,?,?)',
                               (rid,author,direction,clean_store(body,structured=is_struct),str(body or ''),stamp,'row_stamp' if stamp else 'unknown','row_stamp' if stamp else 'unknown',position,'snapshot',key,0)).lastrowid
                    links[i]=eid;self._record_evidence(rid,eid,sdig,i,ev)
                    self._record_direct_inferred_if_needed(rid,eid,rows[i],ev,author)
            # 2b) 内部缺失行（被两侧精确锚点夹住，且旧库无对应行）
            exact_chain=sorted([(pi,entries[0][0]) for pi,entries in by_page.items() if entries[0][1]=='exact'])
            shift=0
            for idx in range(len(exact_chain)-1):
                pi1,oi1=exact_chain[idx];pi2,oi2=exact_chain[idx+1]
                missing_pis=[pi for pi in range(pi1+1,pi2) if pi not in by_page]
                if not missing_pis or oi2!=oi1+1:continue
                insert_pos=old_positions[oi1]+1+shift
                # 腾出连续整数位置，保持时间线严格单调。
                db.execute('update events set position=position+? where room=? and position>=?',(len(missing_pis),rid,insert_pos))
                if right is not None:right+=len(missing_pis)
                for offset,pi in enumerate(missing_pis):
                    key,direction,name,body,stamp=rows[pi]
                    ev=evs[pi] if isinstance(evs[pi],dict) else None
                    is_struct=isinstance(ev,dict) and ev.get('path')=='structured'
                    if key:
                        ex=db.execute('select id from events where room=? and message_key=? order by id limit 1',(rid,key)).fetchone()
                        if ex:links[pi]=ex[0];self._record_evidence(rid,ex[0],sdig,pi,ev);continue
                    author=self._author_for(rid,rows[pi],ev)
                    eid=db.execute('insert into events(room,author,direction,body,raw_body,sent_at,captured_at,time_source,time_precision,position,source,message_key,eligible) values(?,?,?,?,?,?,CURRENT_TIMESTAMP,?,?,?,?,?,?)',
                               (rid,author,direction,clean_store(body,structured=is_struct),str(body or ''),stamp,'row_stamp' if stamp else 'unknown','row_stamp' if stamp else 'unknown',insert_pos+offset,'snapshot',key,0)).lastrowid
                    links[pi]=eid;self._record_evidence(rid,eid,sdig,pi,ev)
                    self._record_direct_inferred_if_needed(rid,eid,rows[pi],ev,author)
                shift+=len(missing_pis)
            # 2c) 尾部新消息 (i > last_pi, last_oi == M-1)
            if last_pi<N-1 and last_oi==M-1:
                for step,i in enumerate(range(last_pi+1,N),1):
                    key,direction,name,body,stamp=rows[i]
                    ev=evs[i] if isinstance(evs[i],dict) else None
                    is_struct=isinstance(ev,dict) and ev.get('path')=='structured'
                    if key:
                        ex=db.execute('select id from events where room=? and message_key=? order by id limit 1',(rid,key)).fetchone()
                        if ex:links[i]=ex[0];self._record_evidence(rid,ex[0],sdig,i,ev);continue
                    author=self._author_for(rid,rows[i],ev)
                    candidate=bool(live and key and key not in blocked and direction=='other' and name and name!='身份未确认' and not any(x in name for x in BOT_MARKS))
                    if candidate:candidates.append(key)
                    position=(right if right is not None else 0)+step
                    eid=db.execute('insert into events(room,author,direction,body,raw_body,sent_at,captured_at,time_source,time_precision,position,source,message_key,eligible) values(?,?,?,?,?,?,CURRENT_TIMESTAMP,?,?,?,?,?,?)',
                               (rid,author,direction,clean_store(body,structured=is_struct),str(body or ''),stamp,'row_stamp' if stamp else 'unknown','row_stamp' if stamp else 'unknown',position,'live' if candidate else 'snapshot',key,int(candidate))).lastrowid
                    links[i]=eid;self._record_evidence(rid,eid,sdig,i,ev)
                    self._record_direct_inferred_if_needed(rid,eid,rows[i],ev,author)
        self.remember_snapshot(rid,page,mode)
        sid=db.execute('select id from snapshots where room=? and digest=?',(rid,sdig)).fetchone()[0]
        if original:
            has_ex=any(r and len(r)>=2 and r[1]=='time' for r in page)
            indices=[i for i,r in enumerate(page) if not is_time_divider_row(r,ev=(original_evidence[i] if original_evidence and i<len(original_evidence) else None),has_explicit_time=has_ex)]
        else:
            indices=range(len(rows))
        db.executemany('insert or ignore into capture_links values(?,?,?,?)',
                       [(sid,eid,indices[i],'observed' if i in by_page else 'created') for i,eid in links.items()])
        db.execute('delete from pending where room=? and batch=?',(rid,json.dumps(rows)))
        if mode=='bottom' and (not old or (gapped_bounds[2]==M-1 if gapped_mode else start+N>=M)):self.bottom=rid
        return candidates

    # compatibility helper for older callers
    def _place_legacy(self,room,rows,mode):
        return self._place(room,rows,mode)
