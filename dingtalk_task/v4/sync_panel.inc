// Phase 3 Round 4 (P0-01/P0-04/P2-01): Native Sync Management & Auto-Backfill Control Panel
// Displays 4 distinct runtime states, 3 explicit sync modes, 1-click pause, and 9 per-room statuses.

static NSString *autoSyncScriptPath(void){
 NSString *env=NSProcessInfo.processInfo.environment[@"XINJIAN_V4_DIR"];
 if(env.length)return [env stringByAppendingPathComponent:@"auto_sync.py"];
 NSString *fixed=[NSHomeDirectory() stringByAppendingPathComponent:@"Library/Application Support/ReplyPilot/v4/auto_sync.py"];
 if([NSFileManager.defaultManager isReadableFileAtPath:fixed])return fixed;
 return [[NSBundle.mainBundle.bundlePath stringByDeletingLastPathComponent] stringByAppendingPathComponent:@"auto_sync.py"];
}

static NSDictionary *runAutoSyncCLI(NSArray<NSString*> *subArgs){
 NSString *script=autoSyncScriptPath();
 if(![NSFileManager.defaultManager isReadableFileAtPath:script])return @{@"ok":@NO,@"error":@"找不到 auto_sync.py"};
 NSString *dbp=contactsDBPath();
 if(!dbp.length||![NSFileManager.defaultManager isReadableFileAtPath:dbp])return @{@"ok":@NO,@"error":@"统一数据库不可访问"};
 NSTask *task=[NSTask new];
 task.executableURL=[NSURL fileURLWithPath:contactsPythonPath()];
 NSMutableArray *args=[NSMutableArray arrayWithObjects:@"-B",script,@"--db",dbp,nil];
 [args addObjectsFromArray:subArgs];
 task.arguments=args;
 NSPipe *outP=[NSPipe pipe],*errP=[NSPipe pipe];
 task.standardOutput=outP;task.standardError=errP;
 if(![task launchAndReturnError:nil])return @{@"ok":@NO,@"error":@"无法启动 python3"};
 __block NSData *outD=nil,*errD=nil;
 dispatch_group_t g=dispatch_group_create();
 dispatch_queue_t q=dispatch_get_global_queue(QOS_CLASS_USER_INITIATED,0);
 dispatch_group_async(g,q,^{outD=[outP.fileHandleForReading readDataToEndOfFile];});
 dispatch_group_async(g,q,^{errD=[errP.fileHandleForReading readDataToEndOfFile];});
 if(dispatch_group_wait(g,dispatch_time(DISPATCH_TIME_NOW,(int64_t)(10*NSEC_PER_SEC)))!=0){
  if(task.isRunning)[task terminate];
  return @{@"ok":@NO,@"error":@"同步状态查询超时"};
 }
 [task waitUntilExit];
 if(outD.length){
  NSDictionary *d=[NSJSONSerialization JSONObjectWithData:outD options:0 error:nil];
  if([d isKindOfClass:NSDictionary.class])return d;
 }
 NSString *es=[[NSString alloc]initWithData:errD encoding:NSUTF8StringEncoding]?:@"未知错误";
 return @{@"ok":@NO,@"error":trim(es)};
}

@interface SyncPanelController:NSObject<NSTableViewDataSource,NSTableViewDelegate>
@property (nonatomic,strong) NSWindow *win;
@property (nonatomic,strong) NSDictionary *lastDash;
-(void)showPanel;
-(void)reloadDashboard;
-(BOOL)runSmokeTest;
@end

@implementation SyncPanelController {
 NSPopUpButton *modePop;
 NSButton *pauseBtn,*refreshBtn;
 NSTextField *runtimeLbl,*metricsLbl,*pauseReasonLbl,*footerLbl;
 NSTableView *roomsTable;
 NSArray *roomRows;
}

-(instancetype)init{
 if(!(self=[super init]))return nil;
 roomRows=@[];
 [self buildWindow];
 return self;
}

-(NSString*)fmtEpoch:(id)val{
 if(![val isKindOfClass:NSNumber.class]||[val doubleValue]<=0)return @"暂无";
 NSDateFormatter *f=[NSDateFormatter new];f.dateFormat=@"MM-dd HH:mm:ss";
 return [f stringFromDate:[NSDate dateWithTimeIntervalSince1970:[val doubleValue]]];
}

-(void)buildWindow{
 self.win=[[NSWindow alloc]initWithContentRect:NSMakeRect(0,0,920,600)
                                     styleMask:NSWindowStyleMaskTitled|NSWindowStyleMaskClosable|NSWindowStyleMaskResizable
                                       backing:NSBackingStoreBuffered defer:NO];
 self.win.minSize=NSMakeSize(780,480);
 self.win.title=@"同步管理与非当前会话补录（三种模式清晰分离）";
 self.win.releasedWhenClosed=NO;
 ThemedView *root=[[ThemedView alloc]initWithFrame:NSMakeRect(0,0,920,600)];
 root.wantsLayer=YES;root.bgColor=xjBgCanvas();
 self.win.contentView=root;

 NSTextField *mLbl=[NSTextField labelWithString:@"同步模式："];
 mLbl.font=[NSFont systemFontOfSize:12 weight:NSFontWeightMedium];mLbl.textColor=xjTextPrimary();
 mLbl.frame=NSMakeRect(16,562,68,20);mLbl.autoresizingMask=NSViewMinYMargin;[root addSubview:mLbl];

 modePop=[[NSPopUpButton alloc]initWithFrame:NSMakeRect(84,558,310,28) pullsDown:NO];
 [modePop addItemsWithTitles:@[
  @"模式一：静默同步（默认 · 不切会话不改已读）",
  @"模式二：空闲自动补录（可能改变已读状态）",
  @"模式三：自然打开补录（切回会话后自动补全）"
 ]];
 modePop.target=self;modePop.action=@selector(modeChanged:);
 modePop.autoresizingMask=NSViewMinYMargin;[root addSubview:modePop];

 pauseBtn=[NSButton buttonWithTitle:@"一键暂停自动补录" target:self action:@selector(togglePause:)];
 pauseBtn.frame=NSMakeRect(408,558,150,28);pauseBtn.autoresizingMask=NSViewMinYMargin;[root addSubview:pauseBtn];

 refreshBtn=[NSButton buttonWithTitle:@"刷新状态" target:self action:@selector(reloadDashboard)];
 refreshBtn.frame=NSMakeRect(816,558,88,28);refreshBtn.autoresizingMask=NSViewMinXMargin|NSViewMinYMargin;[root addSubview:refreshBtn];

 runtimeLbl=[NSTextField wrappingLabelWithString:@""];
 runtimeLbl.font=[NSFont systemFontOfSize:12 weight:NSFontWeightMedium];runtimeLbl.textColor=xjTextPrimary();
 runtimeLbl.frame=NSMakeRect(16,522,888,30);runtimeLbl.autoresizingMask=NSViewWidthSizable|NSViewMinYMargin;[root addSubview:runtimeLbl];

 metricsLbl=[NSTextField wrappingLabelWithString:@""];
 metricsLbl.font=[NSFont systemFontOfSize:11];metricsLbl.textColor=xjTextSecondary();
 metricsLbl.frame=NSMakeRect(16,488,888,30);metricsLbl.autoresizingMask=NSViewWidthSizable|NSViewMinYMargin;[root addSubview:metricsLbl];

 pauseReasonLbl=[NSTextField wrappingLabelWithString:@""];
 pauseReasonLbl.font=[NSFont systemFontOfSize:11];pauseReasonLbl.textColor=xjDynColor(0xc16b36,0xf0a05f);
 pauseReasonLbl.frame=NSMakeRect(16,464,888,20);pauseReasonLbl.autoresizingMask=NSViewWidthSizable|NSViewMinYMargin;[root addSubview:pauseReasonLbl];

 NSScrollView *sv=[[NSScrollView alloc]initWithFrame:NSMakeRect(16,42,888,414)];
 sv.hasVerticalScroller=YES;sv.borderType=NSBezelBorder;
 sv.autoresizingMask=NSViewWidthSizable|NSViewHeightSizable;
 roomsTable=[[NSTableView alloc]initWithFrame:sv.bounds];
 roomsTable.usesAlternatingRowBackgroundColors=YES;roomsTable.rowHeight=24;
 NSArray *cols=@[
  @[@"title",@"会话名称",@185],
  @[@"status",@"同步状态",@120],
  @[@"unread",@"未读数",@60],
  @[@"events",@"有效消息",@70],
  @[@"reason",@"状态说明 / 无法同步原因",@435],
 ];
 for(NSArray *spec in cols){
  NSTableColumn *tc=[[NSTableColumn alloc]initWithIdentifier:spec[0]];
  tc.title=spec[1];tc.width=[spec[2] doubleValue];
  [roomsTable addTableColumn:tc];
 }
 roomsTable.delegate=self;roomsTable.dataSource=self;
 sv.documentView=roomsTable;[root addSubview:sv];

 footerLbl=[NSTextField labelWithString:@"说明：静默同步绝不切换窗口或改变已读；自然打开补录不是后台静默全文同步；空闲自动补录默认关闭，开启后若检测到用户输入/草稿/弹窗/通话将立刻暂停让权。"];
 footerLbl.font=[NSFont systemFontOfSize:11];footerLbl.textColor=xjTextSecondary();
 footerLbl.frame=NSMakeRect(16,14,888,18);footerLbl.autoresizingMask=NSViewWidthSizable;[root addSubview:footerLbl];
}

-(void)showPanel{
 [self reloadDashboard];
 [self.win center];
 [self.win makeKeyAndOrderFront:nil];
}

-(void)modeChanged:(id)sender{
 NSArray *modes=@[@"silent",@"idle_auto_sync",@"natural_open"];
 NSInteger idx=modePop.indexOfSelectedItem;
 if(idx<0||idx>=(NSInteger)modes.count)return;
 NSString *m=modes[idx];
 NSMutableArray *args=[NSMutableArray arrayWithObjects:@"set-config",@"--mode",m,nil];
 if([m isEqual:@"idle_auto_sync"]){
  NSAlert *a=[NSAlert new];
  a.messageText=@"确认开启「模式二：空闲自动补录」？";
  a.informativeText=@"该模式在您长时间未操作电脑、输入框无草稿且无弹窗/通话时，会自动切换钉钉未读会话以获取完整正文并随后尝试恢复原会话。\n\n注意：打开未读会话可能改变消息的「已读」状态；您随时可点击「一键暂停自动补录」或切回「静默同步」。";
  [a addButtonWithTitle:@"我已了解并开启"];[a addButtonWithTitle:@"取消"];
  if([a runModal]!=NSAlertFirstButtonReturn){[self reloadDashboard];return;}
  [args addObject:@"--ack-read-warning"];
 }
 NSDictionary *res=runAutoSyncCLI(args);
 if(![res[@"ok"] boolValue])pauseReasonLbl.stringValue=[@"模式切换失败：" stringByAppendingString:res[@"error"]?:@""];
 [self reloadDashboard];
}

-(void)togglePause:(id)sender{
 BOOL isPaused=[self.lastDash[@"paused"] boolValue];
 NSDictionary *res=runAutoSyncCLI(isPaused?@[@"resume"]:@[@"pause",@"--reason",@"用户从同步管理界面一键暂停"]);
 if(![res[@"ok"] boolValue])pauseReasonLbl.stringValue=[@"切换暂停状态失败：" stringByAppendingString:res[@"error"]?:@""];
 [self reloadDashboard];
}

-(void)reloadDashboard{
 NSDictionary *d=runAutoSyncCLI(@[@"status"]);
 self.lastDash=d;
 if(![d[@"ok"] boolValue]){
  runtimeLbl.stringValue=[@"同步状态读取失败：" stringByAppendingString:d[@"error"]?:@"未知错误"];
  return;
 }
 NSArray *modes=@[@"silent",@"idle_auto_sync",@"natural_open"];
 NSUInteger mi=[modes indexOfObject:(d[@"sync_mode"]?:@"silent")];
 [modePop selectItemAtIndex:(mi==NSNotFound?0:mi)];
 BOOL paused=[d[@"paused"] boolValue];
 pauseBtn.title=paused?@"恢复自动补录":@"一键暂停自动补录";

 NSDictionary *rt=d[@"runtime"]?:@{};
 NSDictionary *sm=d[@"summary"]?:@{};
 NSDictionary *lb=[sm[@"latest_batch"] isKindOfClass:NSDictionary.class]?sm[@"latest_batch"]:nil;
 NSString *appBuild=NSBundle.mainBundle.infoDictionary[@"CFBundleVersion"]?:@"dev";
 NSString *overallLbl=d[@"overall_status_label"]?:@"状态待核实";
 NSString *batchProg=lb?[NSString stringWithFormat:@"批次#%@(%@/%@,%@)",lb[@"batch_id"]?:@"",lb[@"fetched_other"]?:@0,lb[@"expected_incoming"]?:@0,lb[@"integrity_status"]?:@""]:@"无活动批次";
 NSString *restoreTxt=([rt[@"last_restore_verified"] isKindOfClass:NSNumber.class])?([rt[@"last_restore_verified"] boolValue]?@"恢复成功":@"未恢复"):@"—";
 runtimeLbl.stringValue=[NSString stringWithFormat:@"综合诊断：%@ · 应用Build %@ / 后台Build %@ · 存活：%@ · 读窗：%@ · 入库：%@ · 最近读取：%@",
  overallLbl,
  appBuild,
  rt[@"loaded_code_build_version"]?:@"unknown",
  [rt[@"process_running"] boolValue]?@"是":@"否",
  [rt[@"actual_read_ok"] boolValue]?@"正常":@"暂停/异常",
  [rt[@"actual_db_write_ok"] boolValue]?@"正常":@"待检查",
  [self fmtEpoch:rt[@"last_ok_read"]]];

 metricsLbl.stringValue=[NSString stringWithFormat:@"完整：%@ · 待补正文：%@ · 完整性风险：%@ · 未确认发言人：%@ · %@ · 上次恢复：%@ · 历史缺口：%@",
  sm[@"synced_complete"]?:@0,
  sm[@"waiting_full_body"]?:@0,
  sm[@"integrity_risk_rooms"]?:@0,
  sm[@"unverified_speaker_context_events"]?:@0,
  batchProg,
  restoreTxt,
  sm[@"open_sync_gaps"]?:@0];

 if(paused){
  pauseReasonLbl.stringValue=[NSString stringWithFormat:@"⏸ 自动补录已暂停：%@",[d[@"pause_reason"] length]?d[@"pause_reason"]:@"用户已暂停"];
 }else if([rt[@"paused_by_user_activity"] boolValue]){
  pauseReasonLbl.stringValue=[NSString stringWithFormat:@"🖐 检测到用户活动已自动让权暂停：%@",rt[@"last_auto_sync_pause_reason"]?:@""];
 }else if([rt[@"last_auto_sync_pause_reason"] length]){
  pauseReasonLbl.stringValue=[NSString stringWithFormat:@"ℹ 自动补录状态说明：%@",rt[@"last_auto_sync_pause_reason"]];
 }else{
  pauseReasonLbl.stringValue=@"✅ 自动操作保护已就绪（输入/草稿/弹窗/通话/滚轮/原位点击自动让权，单通道执行锁保护）";
 }

 roomRows=[d[@"rooms"] isKindOfClass:NSArray.class]?d[@"rooms"]:@[];
 [roomsTable reloadData];
}

-(NSInteger)numberOfRowsInTableView:(NSTableView*)t{return roomRows.count;}
-(NSView*)tableView:(NSTableView*)t viewForTableColumn:(NSTableColumn*)col row:(NSInteger)row{
 NSDictionary *item=roomRows[row];
 NSString *cid=col.identifier,*val=@"";
 if([cid isEqual:@"title"])val=item[@"title"]?:@"";
 else if([cid isEqual:@"status"])val=item[@"status_label"]?:@"";
 else if([cid isEqual:@"unread"])val=[NSString stringWithFormat:@"%@",item[@"unread"]?:@0];
 else if([cid isEqual:@"events"])val=[NSString stringWithFormat:@"%@",item[@"context_events"]?:@0];
 else if([cid isEqual:@"reason"])val=item[@"reason"]?:@"";
 NSTextField *tf=[NSTextField labelWithString:val];
 tf.font=[NSFont systemFontOfSize:11];
 tf.textColor=([cid isEqual:@"status"]&&![item[@"status_code"] isEqual:@"synced_complete"])?xjDynColor(0xc16b36,0xf0a05f):xjTextPrimary();
 tf.lineBreakMode=NSLineBreakByTruncatingTail;
 return tf;
}

-(BOOL)runSmokeTest{
 [self reloadDashboard];
 BOOL ok1=([self.lastDash[@"ok"] boolValue]&&[self.lastDash[@"sync_mode"] isEqual:@"silent"]&&roomRows.count>=1);
 NSDictionary *p=runAutoSyncCLI(@[@"pause",@"--reason",@"smoke_pause"]);
 [self reloadDashboard];
 BOOL ok2=([p[@"ok"] boolValue]&&[self.lastDash[@"paused"] boolValue]);
 NSDictionary *r=runAutoSyncCLI(@[@"resume"]);
 [self reloadDashboard];
 BOOL ok3=([r[@"ok"] boolValue]&&![self.lastDash[@"paused"] boolValue]);
 printf("sync_panel_smoke ok1=%d ok2=%d ok3=%d rooms=%lu\n",ok1,ok2,ok3,(unsigned long)roomRows.count);fflush(stdout);
 return ok1&&ok2&&ok3;
}
@end
