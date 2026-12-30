import os,sys,subprocess,plistlib,time,fcntl,json
from pathlib import Path
import config as _cfg
D=Path(__file__).resolve().parent
STOP=_cfg.stop_file(create_dir=False);HEALTH=_cfg.health_file(create_dir=False);LABEL='app.replypilot.desktop.reader4';DOMAIN='gui/'+str(os.getuid());JOB=DOMAIN+'/'+LABEL
P=Path.home()/'Library/LaunchAgents'/(LABEL+'.plist')
PROBE=_cfg.agent_proof_file(create_dir=False)
def _resolve_host():
    for cand in (
        D / '信笺监听服务.app/Contents/MacOS/信笺监听服务',
        _cfg.APP_BUNDLE.parent / '信笺监听服务.app/Contents/MacOS/信笺监听服务',
    ):
        if cand.is_file():
            return cand
    return D / '信笺监听服务.app/Contents/MacOS/信笺监听服务'


HOST = _resolve_host()

ERROR_HINTS={
 'accessibility_not_trusted':'辅助功能未授权：launchd 后台进程缺少辅助功能权限',
 'permission_denied_filesystem':'文件访问被拒绝：检查 Documents 与外接盘权限',
 'disk_or_path_unavailable':'外接盘或工作目录不可用，请检查 数据盘 是否已挂载',
 'window_or_session_unverified':'未找到可核实的钉钉会话窗口',
 'window_too_small':'钉钉聊天窗口过小或未显示聊天区',
 'reader_timeout':'读取钉钉窗口超时',
 'reader_generic_failure':'读取程序失败',
 'invalid_reader_output':'读取程序输出无法解析',
 'database_error':'统一数据库写入失败',
 'no_rows_in_window':'聊天窗口内没有可见消息',
 'session_unverified':'当前会话标题未核实',
 'db_identity_missing':'统一数据库不存在，禁止自动创建空库',
 'db_identity_not_unified_db':'路径存在但不是统一库，已暂停写入',
 'db_identity_integrity_failed':'数据库完整性检查失败，已暂停写入',
 'db_identity_verify_failed':'数据库身份核验失败，已暂停写入',
}
WINDOW_HINTS={
 'app_not_running':'钉钉未启动，启动后将自动继续',
 'window_not_found':'未找到钉钉窗口，恢复窗口后将自动继续',
 'window_minimized':'钉钉窗口已最小化，恢复窗口后将自动继续',
 'non_chat_page':'当前不是聊天页面，返回会话后将自动继续',
 'chat_area_not_found':'无法定位聊天区域，等待页面稳定后自动重试',
 'session_title_missing':'会话标题未核实，等待会话切换完成',
 'session_changed':'正在切换会话，稍后自动重新核对',
 'session_ambiguous':'多个候选会话无法唯一确认，不写入上一次会话',
}

def ctl(*args):return subprocess.run(['/bin/launchctl',*args],capture_output=True).returncode==0
def loaded():return ctl('print',JOB)
def busy():
    lp=_cfg.lock_file()
    lp.parent.mkdir(parents=True,exist_ok=True)
    with open(lp,'a') as f:
        try:fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:return True
    return False
def read_health():
    for cand in (_cfg.health_file(create_dir=False), HEALTH, D/'.sync-health'):
        try:
            if cand.is_file():
                return json.loads(cand.read_text())
        except Exception:
            continue
    return {}

def summarize(h):
    if not h:return '状态文件不可读'
    state=h.get('state','?');err=h.get('error');detail=h.get('detail')
    if state=='permission_missing':
        return '权限缺失 '+str(err)+'（退出码 '+str(h.get('exit_code'))+'）：'+ERROR_HINTS.get(err,'')
    if state=='storage_unavailable':
        return '存储不可用 '+str(err)+'：'+ERROR_HINTS.get(err,'')
    if state=='write_failed':
        note='：'+(str(detail) if detail else ERROR_HINTS.get(err,''))
        return '写入失败 '+str(err)+note+'（连续 '+str(h.get('failures',0))+' 次，等待重试）'
    if state in ('retry','wrong'):
        note='：'+(str(detail) if detail else ERROR_HINTS.get(err,''))
        return '读取失败 '+str(err)+note+'（退出码 '+str(h.get('exit_code'))+'，连续 '+str(h.get('failures',0))+' 次，等待重试）'
    if state in WINDOW_HINTS:
        return WINDOW_HINTS[state]+'（连续 '+str(h.get('failures',0))+' 次；会话核实=false，不会写入上一次会话或重置权限）'
    if state in ('ok','waiting_for_new_page'):
        saved=' 已保存='+str(h.get('events'))+' 待定位='+str(h.get('pending_batches'))
        gap=h.get('sync_gap_state');extra=''
        if gap and gap not in ('none','rechecked_no_gap'):extra+=' 同步缺口='+str(gap)
        if h.get('window_state'):extra+=' 窗口='+str(h.get('window_state'))
        if h.get('discovery_state'):extra+=' 非当前会话发现='+str(h.get('discovery_state'))
        return '正常 '+state+' 会话已核实'+saved+extra
    return state+' '+str(err or '')

def stop():
    sf=_cfg.stop_file()
    sf.parent.mkdir(parents=True,exist_ok=True)
    sf.touch()
    if loaded():ctl('bootout',JOB)
    for _ in range(50):
        if not busy() and not loaded():
            if P.is_file() and plistlib.loads(P.read_bytes()).get('ProgramArguments')==[str(HOST)]:P.unlink()
            return
        time.sleep(.4)
    raise SystemExit('未确认停止')
def install():
    if not HOST.is_file():raise SystemExit('missing signed reader host')
    cfg=dict(Label=LABEL,ProgramArguments=[str(HOST)],RunAtLoad=True,
             KeepAlive=dict(SuccessfulExit=False),ThrottleInterval=10,ProcessType='Background',
             EnvironmentVariables={'XJ_LOGIN_AGENT':'1'})
    P.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    if P.exists() and plistlib.loads(P.read_bytes()).get('ProgramArguments')!=cfg['ProgramArguments']:
        raise SystemExit('unexpected login agent: '+str(P))
    tmp=P.with_suffix('.tmp');tmp.write_bytes(plistlib.dumps(cfg));tmp.replace(P)
    if not loaded():
        r=subprocess.run(['/bin/launchctl','bootstrap',DOMAIN,str(P)],capture_output=True,text=True)
        if r.returncode:raise SystemExit(r.stderr.strip() or 'bootstrap failed')

def start():
    STOP.unlink(missing_ok=True)
    install()
    if not busy():ctl('kickstart',JOB)
    elif not read_health().get('login_agent'):
        try:proof=json.loads(PROBE.read_text())
        except (ValueError,OSError):proof={}
        if proof.get('code')!=0 or time.time()-proof.get('checked',0)>18:
            raise SystemExit('独立服务未通过读取验证，保留原监听。请确认信笺监听服务的辅助功能权限，并打开钉钉聊天。')
        stop()
        STOP.unlink(missing_ok=True)
        install()

def supervise():
    stop_p = _cfg.stop_file()
    health_p = _cfg.health_file()
    probe_p = _cfg.agent_proof_file()
    child_env = dict(os.environ)
    child_env['PYTHONDONTWRITEBYTECODE'] = '1'
    if os.environ.get('XJ_LOGIN_AGENT')=='1':
        # Do not displace a working reader until the registered host can read on its own.
        while not stop_p.exists():
            try:
                rc=subprocess.run([str(D/'passive_reader')],cwd=D,stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL,timeout=18).returncode
            except (OSError,subprocess.TimeoutExpired):rc=-1
            probe_p.parent.mkdir(parents=True,exist_ok=True)
            probe_p.write_text(json.dumps(dict(host=os.getppid(),checked=time.time(),code=rc)))
            if not busy():break
            time.sleep(10)
    child_env['XJ_HOST_PID']=str(os.getppid())
    os.environ['XJ_HOST_PID']=str(os.getppid())
    crash_times=[]
    while not stop_p.exists():
        start=time.time();p=subprocess.Popen([sys.executable,'-B',str(D/'background_sync.py')],cwd=D,env=child_env)
        last_note=None
        while p.poll() is None:
            if stop_p.exists():
                try:p.wait(20);return
                except subprocess.TimeoutExpired:pass
                p.terminate()
                try:p.wait(5)
                except subprocess.TimeoutExpired:p.kill();p.wait()
                return
            h=read_health()
            now=time.time()
            hb=h.get('heartbeat') or (health_p.stat().st_mtime if health_p.exists() else start)
            # 卡死（心跳停更）才强制重启；读取失败由子进程按退避重试，不反复重启、不重置权限。
            if now-max(start,hb)>90:
                p.terminate()
                try:p.wait(5)
                except subprocess.TimeoutExpired:p.kill();p.wait()
                break
            note=(h.get('state'),h.get('error'),h.get('failure'))
            if note!=last_note and h.get('state') in ('permission_missing','storage_unavailable','retry'):
                last_note=note
            time.sleep(1)
        if stop_p.exists():return
        crash_times=[t for t in crash_times if time.time()-t<60]+[time.time()]
        # 进程异常退出时递增退避，避免不停重启。
        time.sleep(min(30,4*len(crash_times)))
def check():
    for _ in range(10):
        if busy() and HEALTH.exists() and time.time()-HEALTH.stat().st_mtime<10:break
        time.sleep(1)
    a=read_health();time.sleep(5);b=read_health()
    registered=subprocess.run(['/bin/launchctl','print',JOB],capture_output=True,text=True)
    locked=busy()
    pid=b.get('host_pid')
    live=bool(b.get('heartbeat') and a.get('heartbeat')!=b['heartbeat'] and 0<=time.time()-b['heartbeat']<10)
    independent=bool(registered.returncode==0 and locked and live and b.get('login_agent') and pid and
                     any(line.strip()==f'pid = {pid}' for line in registered.stdout.splitlines()))
    last=b.get('last_ok_read') or 0
    readable=bool(independent and b.get('session_verified') and last>=(b.get('started') or 0) and 0<=time.time()-last<15)
    print('注册',registered.returncode==0,'进程锁',locked,'独立服务持锁',independent,'独立读取',readable)
    if not independent:raise SystemExit('未验证独立监听进程及有效心跳')
    print('心跳',round(a.get('heartbeat',0),1),'->',round(b.get('heartbeat',0),1),'进程',b.get('pid'),flush=True)
    print('状态',summarize(b),flush=True)
    if b.get('last_ok_read'):print('最后成功读取',time.strftime('%H:%M:%S',time.localtime(b['last_ok_read'])),flush=True)
    if b.get('last_ok_write'):print('最后成功写入',time.strftime('%H:%M:%S',time.localtime(b['last_ok_write'])),flush=True)
    if b.get('state')=='permission_missing':print('辅助功能授权对象：',HOST.parents[2],flush=True)
    if not readable:raise SystemExit(2 if b.get('state')=='permission_missing' else 1)
if __name__=='__main__':
    os.umask(0o077);op=sys.argv[1]
    if op=='install':install()
    if op=='start':start();check()
    if op=='stop':stop();print('已停止')
    if op=='check':check()
    if op=='supervise':supervise()
    if op=='test':
        if STOP.exists():raise SystemExit('manually stopped')
        start();check();assert ctl('kill','SIGKILL',JOB);time.sleep(13);check();stop();time.sleep(6);assert not busy() and not loaded();print('manual stop pass');start();check()
