"""Read-only DingTalk capture. One explicitly selected local profile per account."""
import argparse, hashlib, os, sqlite3, subprocess, time
from pathlib import Path
from sync import Timeline
from config import PROFILE, DB_ROOT as ROOT, db_path, publish_path

class Store:
    def __init__(self,root,profile,*,account_uuid=None,account_id=None,base_root=None,readonly=None,allow_during_global_stop=True):
        import account_context as ctx_mod
        import account_guard as guard
        import account_registry as reg
        import account_storage as storage
        import config as _cfg

        # P0 #2: Even if caller passes legacy DEFAULT_DB_ROOT (`Store(ROOT, PROFILE)`), in multi-account
        # mode NEVER bypass account_context to open the old legacy unified DB!
        effective_root = root
        if account_uuid is None and _cfg._is_legacy_default_db_root(root) and _cfg._strict_account_mode_enabled(base_root=base_root):
            effective_root = None

        ctx = ctx_mod.current_context() if (account_uuid is None and effective_root is None) else None
        self._context_token = None
        if account_uuid is not None:
            auid = guard.assert_valid_account_uuid(account_uuid)
            self.account_uuid = auid
            rec = reg.get_account(auid, base_root=base_root)
            is_ro, _ = guard.is_account_readonly(rec) if rec else (False, '')
            eff_ro = is_ro if readonly is None else bool(readonly)
            if not eff_ro and rec is not None:
                guard.assert_write_permitted(rec, allow_during_global_stop=allow_during_global_stop, base_root=base_root)
            self.path = storage.account_db_path(auid, base_root=base_root, allow_missing=False)
            self.t = Timeline(self.path, account_id=auid, readonly=eff_ro)
            db_meta = guard.verify_db_ownership(self.t.db, auid)
            if not eff_ro and db_meta.get('readonly_archive'):
                self.t.db.close()
                raise guard.AccountReadOnlyError('该账号数据库标记为只读归档，禁止通过 Store 写入')
            self.readonly = eff_ro
            ctx_mod.register_connection(self.t.db, account_uuid=auid)
        elif ctx is not None:
            self.account_uuid = ctx.account_uuid
            rec = reg.get_account(ctx.account_uuid, base_root=ctx.base_root)
            is_ro, _ = guard.is_account_readonly(rec)
            eff_ro = is_ro if readonly is None else bool(readonly)
            if not eff_ro:
                guard.assert_write_permitted(rec, allow_during_global_stop=allow_during_global_stop, base_root=ctx.base_root)
            self.path = Path(ctx.db_path)
            self.t = Timeline(self.path, account_id=ctx.account_uuid, readonly=eff_ro)
            db_meta = guard.verify_db_ownership(self.t.db, ctx.account_uuid, ctx.storage_uuid)
            if not eff_ro and db_meta.get('readonly_archive'):
                self.t.db.close()
                raise guard.AccountReadOnlyError('当前账号数据库标记为只读归档，禁止通过 Store 写入')
            self.readonly = eff_ro
            self._context_token = ctx.token()
            ctx_mod.register_connection(self.t.db, account_uuid=ctx.account_uuid, context_generation=ctx.context_generation)
        else:
            if not profile.strip():raise ValueError('请指定账号档案')
            self.account_uuid = None
            self.readonly = bool(readonly)
            self.path=db_path(profile,effective_root,base_root=base_root)
            eff_aid = guard.assert_valid_account_uuid(account_id) if account_id is not None else None
            self.t=Timeline(self.path, account_id=eff_aid, readonly=self.readonly)
            # If an account context happens to be bound to this exact path, still track its connection!
            active_ctx = ctx_mod.current_context()
            if active_ctx is not None and Path(self.path).resolve() == Path(active_ctx.db_path).resolve():
                self._context_token = active_ctx.token()
                ctx_mod.register_connection(self.t.db, account_uuid=active_ctx.account_uuid, context_generation=active_ctx.context_generation)
        self.db=self.t.db
        self.db.execute('pragma busy_timeout=5000')
        if not self.readonly:
            self.db.execute('create table if not exists recent(room text primary key, digest text not null)')
            self.db.execute('create table if not exists stable_recent(room text primary key, digest text not null)')
            self.db.commit()
        self.last_room_id=None
        self.last_resolution=None
        if self.account_uuid is None and not self.readonly and effective_root is None:
            try:
                if self.path==db_path():publish_path(self.path)
            except Exception:
                pass
    def stats(self,room,room_id=None):
        if room_id is not None:
            rid=(room_id,)
        else:
            rid=self.db.execute('select min(id) from conversations where title=? and platform=? and account_id=? having count(*)=1', (room,self.t.platform,self.t.account_id)).fetchone()
        if not rid:return 0,0
        return tuple(self.db.execute('select (select count(*) from events where room=?),(select count(*) from pending where room=?)',rid*2).fetchone())
    def put(self,room,rows,evidence=None,mode='history',room_meta=None,expected_room_id=None,post_ingest_hook=None):
        if not rows or not room.strip() or '未核实' in room:raise ValueError('未核实会话')
        from sync import stable_page_digest
        digest=hashlib.sha256(repr([tuple(r) for r in rows]).encode()).hexdigest()
        stable=stable_page_digest(rows)
        self.last_resolution=self.last_room_id=None
        self.t.ingest(room,rows,mode,evidence=evidence,room_meta=room_meta,expected_room_id=expected_room_id,post_ingest_hook=post_ingest_hook)
        self.last_resolution=self.t.last_resolution
        self.last_room_id=self.last_resolution.get('room_id') if isinstance(self.last_resolution,dict) else None
        if self.last_room_id is None:
            return False
        rkey=f"id:{self.last_room_id}"
        if not evidence and not room_meta and mode=='history' and self.db.execute('select digest from stable_recent where room=?',(rkey,)).fetchone()==(stable,):
            return False
        with self.db:
            self.db.execute('insert or replace into recent values(?,?)',(rkey,digest))
            self.db.execute('insert or replace into stable_recent values(?,?)',(rkey,stable))
        return True
    def close(self):
        try:
            import account_context as ctx_mod
            ctx_mod.unregister_connection(self.db)
        except Exception:
            pass
        self.db.close()

def _view_meta(view):
    meta=view[4] if len(view)>4 and isinstance(view[4],dict) else {}
    return meta.get('sender_evidence'),meta.get('room_meta')

def sync_view(store,view,driver,target,force=False):
    room,rows=view[:2];initial,pending=store.stats(room)
    ev0,rm0=_view_meta(view)
    store.put(room,rows,evidence=ev0,mode='history',room_meta=rm0)
    count,pending=store.stats(room)
    if not force and (initial or count>=target):return True
    if pending and not force:return True
    before=view;steps=0
    for _ in range(min(60,3*target)):
        if count>=target or (pending and not force):break
        if driver.stable(room)!=before:raise SystemExit('页面变化，已暂停')
        driver.call('-12',title=room);time.sleep(.38);now=driver.stable(room)
        if now==before:break
        if driver.movement(before,now)!=1:
            # Wait for layout reflow. Never append an unconfirmed page.
            time.sleep(.65)
            now=driver.stable(room)
            if now==before:break
            if driver.movement(before,now)!=1:
                if driver.stable(room)!=now:return False
                driver.call('12',title=room);time.sleep(.5)
                if driver.stable(room)!=before:return False
                break
        steps+=1;before=now
        ev,rm=_view_meta(now)
        store.put(room,now[1],evidence=ev,mode='history_up',room_meta=rm);count,pending=store.stats(room)
    for _ in range(steps):
        if driver.stable(room)!=before:raise SystemExit('页面变化，停止回滚')
        driver.call('12',title=room);time.sleep(.38);now=driver.stable(room)
        if now!=view and driver.movement(before,now)!=-1:break
        ev,rm=_view_meta(now)
        store.put(room,now[1],evidence=ev,mode='history_down',room_meta=rm);before=now
        if now==view:break
    return driver.stable(room)==view

def main():
    import chat_walk as driver
    parser=argparse.ArgumentParser();parser.add_argument('--limit',choices=(20,50,100),type=int,default=20)
    parser.add_argument('--profile',default=PROFILE);parser.add_argument('--watch',action='store_true');parser.add_argument('--fill',action='store_true')
    args=parser.parse_args();os.umask(0o077)
    if not ROOT.parent.is_dir():raise SystemExit('请连接 数据盘')
    ROOT.mkdir(exist_ok=True);store=Store(ROOT,args.profile)
    try:
        subprocess.run(['open','-b','com.alibaba.DingTalkMac'],check=True);time.sleep(1)
        print('只读同步，切换钉钉账号前请停止并更换档案。Ctrl+C 停止。',flush=True)
        force=args.fill
        while True:
            view=driver.stable();room=view[0];old=store.stats(room)
            restored=sync_view(store,view,driver,args.limit,force);force=False
            n,pending=store.stats(room)
            if (n,pending)!=old or not args.watch:print('本次新增',n-old[0],'累计',n,'待定位批次',pending,'位置一致',restored,flush=True)
            if not restored or not args.watch:break
            time.sleep(3)
    finally:store.close()
if __name__=='__main__':
    try:main()
    except KeyboardInterrupt:print('已停止')
    except (OSError,sqlite3.Error) as e:raise SystemExit('存档或读取失败，请检查 数据盘 和钉钉：'+type(e).__name__)
