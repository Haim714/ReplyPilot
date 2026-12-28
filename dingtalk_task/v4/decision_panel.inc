// Phase 4 Round 3 (Build 4022 · P1-02 & P1-04):
// Native macOS Smart Inbox, Decision Center, Work-Hours Policy & Shadow-Run Report
// Calls v4/decision_engine.py (strictly local, ZERO cloud fees, ZERO real message sending).

static NSString *decisionEngineScriptPath(void){
 NSString *env=NSProcessInfo.processInfo.environment[@"XINJIAN_V4_DIR"];
 if(env.length)return [env stringByAppendingPathComponent:@"decision_engine.py"];
 NSString *fixed=[NSHomeDirectory() stringByAppendingPathComponent:@"Library/Application Support/ReplyPilot/v4/decision_engine.py"];
 if([NSFileManager.defaultManager isReadableFileAtPath:fixed])return fixed;
 return [[NSBundle.mainBundle.bundlePath stringByDeletingLastPathComponent] stringByAppendingPathComponent:@"decision_engine.py"];
}

static NSDictionary *runDecisionEngineCLI(NSArray<NSString*> *subArgs){
 NSString *script=decisionEngineScriptPath();
 if(![NSFileManager.defaultManager isReadableFileAtPath:script]){
  return @{@"ok":@NO,@"error_code":@"decision_script_missing",@"error":[@"找不到决策引擎 decision_engine.py: " stringByAppendingString:script]};
 }
 NSString *dbp=contactsDBPath();
 if(!dbp.length||![NSFileManager.defaultManager isReadableFileAtPath:dbp]){
  return @{@"ok":@NO,@"error_code":@"db_unavailable",@"error":@"统一数据库不可访问或外置磁盘已断开，已安全暂停决策操作"};
 }
 NSTask *task=[NSTask new];
 task.executableURL=[NSURL fileURLWithPath:contactsPythonPath()];
 NSMutableArray *args=[NSMutableArray arrayWithObjects:@"-B",script,@"--db",dbp,nil];
 [args addObjectsFromArray:subArgs];
 task.arguments=args;
 NSPipe *outPipe=[NSPipe pipe],*errPipe=[NSPipe pipe];
 task.standardOutput=outPipe;task.standardError=errPipe;
 NSError *err=nil;
 if(![task launchAndReturnError:&err]){
  return @{@"ok":@NO,@"error_code":@"launch_failed",@"error":err.localizedDescription?:@"无法启动 python3"};
 }
 __block NSData *outData=nil,*errData=nil;
 dispatch_group_t grp=dispatch_group_create();
 dispatch_queue_t ioq=dispatch_get_global_queue(QOS_CLASS_USER_INITIATED,0);
 dispatch_group_async(grp,ioq,^{outData=[outPipe.fileHandleForReading readDataToEndOfFile];});
 dispatch_group_async(grp,ioq,^{errData=[errPipe.fileHandleForReading readDataToEndOfFile];});
 if(dispatch_group_wait(grp,dispatch_time(DISPATCH_TIME_NOW,(int64_t)(15*NSEC_PER_SEC)))!=0){
  if(task.isRunning)[task terminate];
  return @{@"ok":@NO,@"error_code":@"timeout",@"error":@"决策引擎响应超时"};
 }
 [task waitUntilExit];
 if(outData.length){
  NSDictionary *parsed=[NSJSONSerialization JSONObjectWithData:outData options:0 error:nil];
  if([parsed isKindOfClass:NSDictionary.class])return parsed;
  return @{@"ok":@NO,@"error_code":@"invalid_json",@"error":@"决策引擎返回非有效 JSON"};
 }
 NSString *es=[[NSString alloc]initWithData:errData encoding:NSUTF8StringEncoding]?:@"未知错误";
 return @{@"ok":@NO,@"error_code":@"cli_failed",@"error":trim(es)};
}

@interface DecisionInboxController:NSObject<NSTableViewDataSource,NSTableViewDelegate>
@property (nonatomic,strong) NSWindow *win;
@property (nonatomic,copy) void (^onJumpToRoom)(NSNumber *roomID, NSNumber *eventID);
@property (nonatomic,copy) void (^onRequestDraft)(NSNumber *roomID);
@property (nonatomic,copy) void (^onRequestBoundDraft)(NSNumber *roomID, NSNumber *decisionID, NSNumber *personID, NSArray *triggerEventIDs);
@property (nonatomic,copy) void (^onOpenExecutionRecords)(void);
@property (nonatomic,copy) void (^onMutated)(void);
-(void)showPanel;
-(void)reloadInbox;
-(BOOL)runDecisionInboxSmokeTest;
-(BOOL)saveWindowScreenshotToPath:(NSString*)pngPath;
@end

@implementation DecisionInboxController {
 NSSegmentedControl *tabSeg;
 NSTabView *tabs;
 NSTextField *kpiLbl,*statusFooterLbl;
 NSPopUpButton *bucketPop;
 NSTableView *inboxTable;
 NSArray<NSDictionary*> *inboxRows;
 NSTextView *detailView;
 // Tab 1: Shadow-Run & Work-Hours Policy
 NSTextView *shadowReportView;
 NSButton *shadowEnableChk,*workHoursChk,*vacationChk,*meetingChk;
 NSTextField *burstWaitField,*policyStatusLbl;
}

-(instancetype)init{
 if(!(self=[super init]))return nil;
 inboxRows=@[];
 [self buildWindow];
 return self;
}

-(void)buildWindow{
 self.win=[[NSWindow alloc]initWithContentRect:NSMakeRect(0,0,980,640)
                                     styleMask:NSWindowStyleMaskTitled|NSWindowStyleMaskClosable|NSWindowStyleMaskResizable
                                       backing:NSBackingStoreBuffered defer:NO];
 self.win.minSize=NSMakeSize(820,540);
 self.win.title=@"智能收件箱与自主决策中心（仅决策与模拟，绝不自动发送 · Build 4026）";
 self.win.releasedWhenClosed=NO;
 ThemedView *root=[[ThemedView alloc]initWithFrame:NSMakeRect(0,0,980,640)];
 root.wantsLayer=YES;root.bgColor=xjBgWindow();
 self.win.contentView=root;

 tabSeg=[NSSegmentedControl segmentedControlWithLabels:@[@"智能收件箱",@"模拟运行日报与策略"] trackingMode:NSSegmentSwitchTrackingSelectOne target:self action:@selector(tabChanged:)];
 tabSeg.selectedSegment=0;
 tabSeg.frame=NSMakeRect(20,596,290,28);tabSeg.autoresizingMask=NSViewMinYMargin;
 [root addSubview:tabSeg];

 NSButton *tickBtn=[NSButton buttonWithTitle:@"立即本地增量决策" target:self action:@selector(runBgTickNow:)];
 tickBtn.frame=NSMakeRect(746,596,136,28);tickBtn.autoresizingMask=NSViewMinXMargin|NSViewMinYMargin;
 [root addSubview:tickBtn];

 NSButton *refBtn=[NSButton buttonWithTitle:@"刷新" target:self action:@selector(reloadAll:)];
 refBtn.frame=NSMakeRect(888,596,72,28);refBtn.autoresizingMask=NSViewMinXMargin|NSViewMinYMargin;
 [root addSubview:refBtn];

 kpiLbl=[NSTextField labelWithString:@"今日收到 0 · 待回复 0 · 紧急 0 · 待审核 0 · 已处理 0 · 无需回复 0 · 真实自动发送：关闭"];
 kpiLbl.font=[NSFont systemFontOfSize:12 weight:NSFontWeightMedium];
 kpiLbl.textColor=xjTextPrimary();
 kpiLbl.frame=NSMakeRect(20,564,940,22);kpiLbl.autoresizingMask=NSViewWidthSizable|NSViewMinYMargin;
 [root addSubview:kpiLbl];

 tabs=[[NSTabView alloc]initWithFrame:NSMakeRect(20,16,940,540)];
 tabs.tabViewType=NSNoTabsNoBorder;tabs.autoresizingMask=NSViewWidthSizable|NSViewHeightSizable;
 [root addSubview:tabs];

 // Tab 0: Smart Inbox (11 Buckets + Central Table + Right Detail & Action Bar)
 NSTabViewItem *t0=[[NSTabViewItem alloc]initWithIdentifier:@"inbox"];
 NSView *v0=[[NSView alloc]initWithFrame:NSMakeRect(0,0,940,540)];

 NSTextField *bl=[NSTextField labelWithString:@"收件箱分类："];bl.frame=NSMakeRect(0,508,82,20);bl.autoresizingMask=NSViewMinYMargin;[v0 addSubview:bl];
 bucketPop=[[NSPopUpButton alloc]initWithFrame:NSMakeRect(84,504,200,26) pullsDown:NO];
 [bucketPop addItemsWithTitles:@[
  @"全部消息",@"需要我回复",@"紧急处理",@"等待对方继续发送",@"可生成回复草稿",
  @"高风险待审核",@"等待完整内容",@"本人已经接管",@"已回复",@"无需回复",@"已取消或已过期"
 ]];
 bucketPop.target=self;bucketPop.action=@selector(reloadInbox);
 bucketPop.autoresizingMask=NSViewMinYMargin;[v0 addSubview:bucketPop];

 NSScrollView *sv=[[NSScrollView alloc]initWithFrame:NSMakeRect(0,72,580,424)];
 sv.hasVerticalScroller=YES;sv.borderType=NSBezelBorder;sv.autoresizingMask=NSViewWidthSizable|NSViewHeightSizable;
 inboxTable=[[NSTableView alloc]initWithFrame:sv.bounds];
 inboxTable.usesAlternatingRowBackgroundColors=YES;inboxTable.rowHeight=24;
 NSArray *cols=@[
  @[@"contact",@"联系人",@88],@[@"room",@"来源会话",@112],@[@"prio",@"优先级",@54],
  @[@"risk",@"风险",@52],@[@"status",@"处理建议",@110],@[@"summary",@"消息摘要",@150]
 ];
 for(NSArray *sp in cols){
  NSTableColumn *tc=[[NSTableColumn alloc]initWithIdentifier:sp[0]];
  tc.title=sp[1];tc.width=[sp[2] doubleValue];[inboxTable addTableColumn:tc];
 }
 inboxTable.delegate=self;inboxTable.dataSource=self;sv.documentView=inboxTable;[v0 addSubview:sv];

 NSScrollView *dsv=[[NSScrollView alloc]initWithFrame:NSMakeRect(592,72,348,424)];
 dsv.hasVerticalScroller=YES;dsv.borderType=NSBezelBorder;dsv.autoresizingMask=NSViewMinXMargin|NSViewHeightSizable;
 detailView=[[NSTextView alloc]initWithFrame:dsv.bounds];
 detailView.editable=NO;detailView.font=[NSFont systemFontOfSize:12.5];
 detailView.string=@"请选择一条决策记录查看详细判断原因、风险明细与处理建议。";
 dsv.documentView=detailView;[v0 addSubview:dsv];

 // Action bar
 CGFloat bx=0;
 NSArray *acts=@[
  @[@"生成草稿",@"actDraft:"],@[@"模拟执行",@"actSimulateExec:"],@[@"跳回原消息",@"actJump:"],@[@"标记无需回复",@"actNoReply:"],
  @[@"本人接管15分",@"actTakeover:"],@[@"执行记录",@"actOpenExecRecords:"],@[@"重判",@"actRecompute:"]
 ];
 for(NSArray *ap in acts){
  NSButton *b=[NSButton buttonWithTitle:ap[0] target:self action:NSSelectorFromString(ap[1])];
  CGFloat bw=MAX(84.0, [ap[0] length]*13.5+18.0);
  b.frame=NSMakeRect(bx,32,bw,28);
  [v0 addSubview:b];
  bx+=bw+8;
 }

 statusFooterLbl=[NSTextField labelWithString:@"安全边界：当前阶段仅进行本地决策分析与模拟评估，绝不自动写入钉钉输入框或发送消息。"];
 statusFooterLbl.font=[NSFont systemFontOfSize:11];statusFooterLbl.textColor=xjTextSecondary();
 statusFooterLbl.frame=NSMakeRect(0,4,940,18);statusFooterLbl.autoresizingMask=NSViewWidthSizable;
 [v0 addSubview:statusFooterLbl];
 t0.view=v0;[tabs addTabViewItem:t0];

 // Tab 1: Shadow-Run Report & Work-Hours Policy
 NSTabViewItem *t1=[[NSTabViewItem alloc]initWithIdentifier:@"shadow"];
 NSView *v1=[[NSView alloc]initWithFrame:NSMakeRect(0,0,940,540)];
 CGFloat y=506;
 shadowEnableChk=[NSButton checkboxWithTitle:@"启用「自动回复模拟运行」模式（纯内部候选评估，与真实发送完全分离，绝不真实发送）" target:nil action:NULL];
 shadowEnableChk.frame=NSMakeRect(0,y,760,22);[v1 addSubview:shadowEnableChk];

 y-=30;workHoursChk=[NSButton checkboxWithTitle:@"启用工作时间与夜间免打扰策略（仅调整处理时机，绝不降低高风险拦截等级）" target:nil action:NULL];
 workHoursChk.frame=NSMakeRect(0,y,720,22);[v1 addSubview:workHoursChk];

 y-=28;vacationChk=[NSButton checkboxWithTitle:@"临时休假模式" target:nil action:NULL];vacationChk.frame=NSMakeRect(0,y,140,22);[v1 addSubview:vacationChk];
 meetingChk=[NSButton checkboxWithTitle:@"会议模式（仅紧急提醒）" target:nil action:NULL];meetingChk.frame=NSMakeRect(160,y,200,22);[v1 addSubview:meetingChk];
 NSTextField *bwLbl=[NSTextField labelWithString:@"连续来信等待(秒)："];bwLbl.frame=NSMakeRect(380,y+2,126,18);[v1 addSubview:bwLbl];
 burstWaitField=[NSTextField textFieldWithString:@"5"];burstWaitField.frame=NSMakeRect(510,y,54,24);[v1 addSubview:burstWaitField];

 NSButton *savePolBtn=[NSButton buttonWithTitle:@"保存全局策略" target:self action:@selector(saveGlobalDecisionPolicy:)];
 savePolBtn.bezelColor=NSColor.controlAccentColor;savePolBtn.frame=NSMakeRect(590,y-2,130,28);[v1 addSubview:savePolBtn];

 y-=34;policyStatusLbl=[NSTextField labelWithString:@"模拟运行日报（以下节省调用为估算值，真实发送始终为 0 次）："];
 policyStatusLbl.font=[NSFont boldSystemFontOfSize:12.5];policyStatusLbl.frame=NSMakeRect(0,y,940,20);[v1 addSubview:policyStatusLbl];

 NSScrollView *rsv=[[NSScrollView alloc]initWithFrame:NSMakeRect(0,12,940,y-10)];
 rsv.hasVerticalScroller=YES;rsv.borderType=NSBezelBorder;rsv.autoresizingMask=NSViewWidthSizable|NSViewHeightSizable;
 shadowReportView=[[NSTextView alloc]initWithFrame:rsv.bounds];
 shadowReportView.editable=NO;shadowReportView.font=[NSFont monospacedSystemFontOfSize:12 weight:NSFontWeightRegular];
 rsv.documentView=shadowReportView;[v1 addSubview:rsv];
 t1.view=v1;[tabs addTabViewItem:t1];
}

-(void)showPanel{
 [self reloadAll:nil];
 [self.win center];[self.win makeKeyAndOrderFront:nil];
}
-(void)tabChanged:(id)sender{
 [tabs selectTabViewItemAtIndex:tabSeg.selectedSegment];
 if(tabSeg.selectedSegment==1)[self reloadShadowAndPolicy];
}
-(void)reloadAll:(id)sender{
 [self reloadInbox];
 [self reloadShadowAndPolicy];
}
-(void)runBgTickNow:(id)sender{
 NSDictionary *r=runDecisionEngineCLI(@[@"bg-tick",@"--batch-size",@"20"]);
 statusFooterLbl.stringValue=[r[@"ok"] boolValue]?[NSString stringWithFormat:@"已完成本地增量决策（本轮处理 %@ 批，云端调用 0 次）",r[@"decided_this_tick"]?:@0]:(r[@"error"]?:@"决策执行失败");
 [self reloadAll:nil];
 if(self.onMutated)self.onMutated();
}
-(NSString*)selectedBucketCode{
 NSArray *codes=@[@"all",@"needs_reply",@"urgent",@"waiting_more",@"draft_ready",@"high_risk_review",@"waiting_full_content",@"manual_takeover",@"replied",@"no_reply",@"cancelled_or_expired"];
 NSInteger idx=bucketPop.indexOfSelectedItem;
 return (idx>=0&&idx<(NSInteger)codes.count)?codes[idx]:@"all";
}
-(void)reloadInbox{
 NSDictionary *res=runDecisionEngineCLI(@[@"inbox",@"--bucket",[self selectedBucketCode],@"--limit",@"100"]);
 inboxRows=([res[@"ok"] boolValue]&&[res[@"items"] isKindOfClass:NSArray.class])?res[@"items"]:@[];
 NSDictionary *kpi=[res[@"kpi"] isKindOfClass:NSDictionary.class]?res[@"kpi"]:@{};
 kpiLbl.stringValue=[NSString stringWithFormat:@"今日收到 %@ · 待回复 %@ · 紧急 %@ · 待审核 %@ · 已处理 %@ · 无需回复 %@ · 真实自动发送：关闭",
  kpi[@"today_received"]?:@0,kpi[@"pending_reply"]?:@0,kpi[@"urgent"]?:@0,kpi[@"pending_review"]?:@0,kpi[@"handled"]?:@0,kpi[@"no_reply"]?:@0];
 [inboxTable reloadData];
 if(inboxRows.count){
  [inboxTable selectRowIndexes:[NSIndexSet indexSetWithIndex:0] byExtendingSelection:NO];
  [self updateDetailForSelectedRow];
 }else{
  detailView.string=@"当前分类下暂无决策记录。";
 }
}
-(void)reloadShadowAndPolicy{
 NSDictionary *gp=runDecisionEngineCLI(@[@"get-policy"]);
 NSDictionary *pol=[gp[@"policy"] isKindOfClass:NSDictionary.class]?gp[@"policy"]:@{};
 NSDictionary *wh=[pol[@"work_hours"] isKindOfClass:NSDictionary.class]?pol[@"work_hours"]:@{};
 shadowEnableChk.state=([pol[@"shadow_run_enabled"] boolValue])?NSControlStateValueOn:NSControlStateValueOff;
 workHoursChk.state=([wh[@"enabled"] boolValue])?NSControlStateValueOn:NSControlStateValueOff;
 vacationChk.state=([wh[@"vacation_mode"] boolValue])?NSControlStateValueOn:NSControlStateValueOff;
 meetingChk.state=([wh[@"meeting_mode"] boolValue])?NSControlStateValueOn:NSControlStateValueOff;
 burstWaitField.stringValue=[NSString stringWithFormat:@"%@",pol[@"burst_wait_sec"]?:@5];

 NSDictionary *sr=runDecisionEngineCLI(@[@"shadow-report",@"--days",@"1"]);
 if([sr[@"ok"] boolValue]){
  shadowReportView.string=[NSString stringWithFormat:
   @"=== 自动回复模拟运行日报（近 %@ 天 · 纯模拟，零真实发送）===\n"
   @"分析来信批次：%@\n"
   @"判断无需回复：%@\n"
   @"低风险处理候选：%@\n"
   @"需本人审核：%@\n"
   @"强制高风险拦截：%@\n"
   @"人工回复/接管撤销：%@\n"
   @"用户反馈修正：%@\n"
   @"估算节省模型调用：%@ 次（估算值）\n"
   @"真实自动发送开关：关闭（已发送 0 次）\n\n说明：%@",
   sr[@"window_days"]?:@1,sr[@"analyzed_count"]?:@0,sr[@"no_reply_count"]?:@0,
   sr[@"low_risk_candidate_count"]?:@0,sr[@"manual_review_count"]?:@0,sr[@"forced_blocked_count"]?:@0,
   sr[@"revoked_by_human_count"]?:@0,sr[@"user_corrected_count"]?:@0,sr[@"estimated_model_calls_saved"]?:@0,
   sr[@"note"]?:@""];
 }
}
-(void)saveGlobalDecisionPolicy:(id)sender{
 NSDictionary *patch=@{
  @"shadow_run_enabled":@(shadowEnableChk.state==NSControlStateValueOn),
  @"burst_wait_sec":@(MAX(1,burstWaitField.integerValue?:5)),
  @"work_hours":@{
   @"enabled":@(workHoursChk.state==NSControlStateValueOn),
   @"vacation_mode":@(vacationChk.state==NSControlStateValueOn),
   @"meeting_mode":@(meetingChk.state==NSControlStateValueOn)
  }
 };
 NSData *jd=[NSJSONSerialization dataWithJSONObject:patch options:0 error:nil];
 NSString *js=[[NSString alloc]initWithData:jd encoding:NSUTF8StringEncoding]?:@"{}";
 NSDictionary *r=runDecisionEngineCLI(@[@"save-policy",@"--scope",@"global",@"--json",js]);
 policyStatusLbl.stringValue=[r[@"ok"] boolValue]?@"已保存全局决策与工作时间策略（真实自动发送仍锁定关闭）":(r[@"error"]?:@"保存失败");
 [self reloadShadowAndPolicy];
}
-(NSDictionary*)selectedItem{
 NSInteger r=inboxTable.selectedRow;
 return (r>=0&&r<(NSInteger)inboxRows.count)?inboxRows[r]:nil;
}
-(void)updateDetailForSelectedRow{
 NSDictionary *it=[self selectedItem];
 if(!it){detailView.string=@"未选择决策记录。";return;}
 NSArray *teids=[it[@"trigger_event_ids"] isKindOfClass:NSArray.class]?it[@"trigger_event_ids"]:@[];
 NSMutableString *s=[NSMutableString string];
 [s appendFormat:@"联系人：%@ · 会话：%@（%@）\n",it[@"contact_name"]?:@"",it[@"room_title"]?:@"",[it[@"room_kind"] isEqual:@"group"]?@"群聊":@"私聊"];
 [s appendFormat:@"当前状态：%@ · 优先级：%@ · 风险：%@\n",it[@"decision_status_label"]?:@"",it[@"priority_label"]?:@"",it[@"risk_label"]?:@""];
 [s appendFormat:@"合并消息数：%lu 条 · 事项类型：%@ · 是否可自动模拟：%@\n",(unsigned long)teids.count,it[@"primary_msg_type_label"]?:@"",[it[@"auto_reply_candidate"] boolValue]?@"候选（需会话授权）":@"需人工处理"];
 [s appendFormat:@"消息时间/创建：%@ · 建议时机：%@\n",it[@"created_at"]?:@"",it[@"suggested_action_time"]?:@"now"];
 [s appendFormat:@"\n【对方消息摘要】\n%@\n",it[@"latest_summary"]?:@""];
 [s appendFormat:@"\n【AI 理解与判断原因】\n%@\n",it[@"explanation_zh"]?:@""];
 [s appendFormat:@"\n【建议操作】\n%@\n",it[@"suggested_next_step"]?:@""];
 NSArray *risks=[it[@"risks"] isKindOfClass:NSArray.class]?it[@"risks"]:@[];
 if(risks.count){
  [s appendString:@"\n【风险与阻断明细】\n"];
  for(NSDictionary *rk in risks)[s appendFormat:@"- [%@] %@\n",rk[@"risk_level"]?:@"",rk[@"reason_zh"]?:@""];
 }
 NSDictionary *sh=[it[@"shadow_result"] isKindOfClass:NSArray.class]?@{}:([it[@"shadow_result"] isKindOfClass:NSDictionary.class]?it[@"shadow_result"]:@{});
 if([sh[@"enabled"] boolValue]){
  [s appendFormat:@"\n【模拟执行评估（绝不真实发送）】\n%@\n",sh[@"reason"]?:@""];
 }
 detailView.string=s;
}
-(void)actDraft:(id)sender{
 NSDictionary *it=[self selectedItem];if(!it)return;
 NSArray *eids=[it[@"trigger_event_ids"] isKindOfClass:NSArray.class]?it[@"trigger_event_ids"]:@[];
 if(self.onRequestBoundDraft&&[it[@"room_id"] isKindOfClass:NSNumber.class]){
  self.onRequestBoundDraft(it[@"room_id"],it[@"decision_id"],it[@"person_id"],eids);
 }else if(self.onRequestDraft&&[it[@"room_id"] isKindOfClass:NSNumber.class]){
  self.onRequestDraft(it[@"room_id"]);
 }
}
-(void)actSimulateExec:(id)sender{
 NSDictionary *it=[self selectedItem];if(!it||![it[@"room_id"] isKindOfClass:NSNumber.class])return;
 NSArray *eids=[it[@"trigger_event_ids"] isKindOfClass:NSArray.class]?it[@"trigger_event_ids"]:@[];
 NSMutableArray *es=[NSMutableArray array];
 for(id x in eids)[es addObject:[x stringValue]];
 NSDictionary *r=runReplyExecutionCLI(@[@"simulate-decision",@"--room-id",[it[@"room_id"] stringValue],@"--event-ids",[es componentsJoinedByString:@","]]);
 if([r[@"state"] isEqual:@"COUNTDOWN"]){
  statusFooterLbl.stringValue=[NSString stringWithFormat:@"已进入模拟执行倒计时（剩余 %@ 秒，可在控制中心取消或急停 · 真实发送 0 次）",r[@"countdown_remaining_sec"]?:@10];
 }else{
  statusFooterLbl.stringValue=[NSString stringWithFormat:@"模拟执行结果：%@（真实发送 0 次）",r[@"state"]?:(r[@"error"]?:@"已完成")];
 }
 if(self.onMutated)self.onMutated();
}
-(void)actOpenExecRecords:(id)sender{
 if(self.onOpenExecutionRecords)self.onOpenExecutionRecords();
}
-(BOOL)saveWindowScreenshotToPath:(NSString*)pngPath{
 [self.win displayIfNeeded];
 NSView *cv=self.win.contentView;if(!cv)return NO;
 NSBitmapImageRep *rep=[cv bitmapImageRepForCachingDisplayInRect:cv.bounds];if(!rep)return NO;
 [cv cacheDisplayInRect:cv.bounds toBitmapImageRep:rep];
 NSData *png=[rep representationUsingType:NSBitmapImageFileTypePNG properties:@{}];
 return png&&[png writeToFile:pngPath atomically:YES];
}
-(void)actJump:(id)sender{
 NSDictionary *it=[self selectedItem];if(!it)return;
 NSArray *eids=[it[@"trigger_event_ids"] isKindOfClass:NSArray.class]?it[@"trigger_event_ids"]:@[];
 NSNumber *eid=eids.count?eids.lastObject:nil;
 if(self.onJumpToRoom&&[it[@"room_id"] isKindOfClass:NSNumber.class])self.onJumpToRoom(it[@"room_id"],eid);
}
-(void)actNoReply:(id)sender{
 NSDictionary *it=[self selectedItem];if(!it)return;
 runDecisionEngineCLI(@[@"action",@"--id",[it[@"decision_id"] stringValue],@"--op",@"mark_no_reply"]);
 statusFooterLbl.stringValue=@"已标记无需回复";
 [self reloadInbox];if(self.onMutated)self.onMutated();
}
-(void)actSnooze:(id)sender{
 NSDictionary *it=[self selectedItem];if(!it)return;
 runDecisionEngineCLI(@[@"action",@"--id",[it[@"decision_id"] stringValue],@"--op",@"snooze",@"--snooze",@"30"]);
 statusFooterLbl.stringValue=@"已设置 30 分钟后提醒";
 [self reloadInbox];
}
-(void)actTakeover:(id)sender{
 NSDictionary *it=[self selectedItem];if(!it)return;
 runDecisionEngineCLI(@[@"takeover",@"--scope",@"room",@"--scope-id",[it[@"room_id"] stringValue],@"--mode",@"15m"]);
 statusFooterLbl.stringValue=@"已启动本人接管（15分钟），接管期间继续保存消息但不主动生成建议";
 [self reloadInbox];if(self.onMutated)self.onMutated();
}
-(void)actRecompute:(id)sender{
 NSDictionary *it=[self selectedItem];if(!it)return;
 runDecisionEngineCLI(@[@"action",@"--id",[it[@"decision_id"] stringValue],@"--op",@"recompute"]);
 statusFooterLbl.stringValue=@"已重新计算决策建议";
 [self reloadInbox];if(self.onMutated)self.onMutated();
}
-(void)actFeedbackWrong:(id)sender{
 NSDictionary *it=[self selectedItem];if(!it)return;
 runDecisionEngineCLI(@[@"feedback",@"--type",@"wrong_decision",@"--decision",[it[@"decision_id"] stringValue],@"--note",@"工作台用户标记判断有误"]);
 statusFooterLbl.stringValue=@"已记录决策修正反馈（不降低高风险强制拦截规则）";
 [self reloadShadowAndPolicy];
}
-(NSInteger)numberOfRowsInTableView:(NSTableView*)tv{return inboxRows.count;}
-(id)tableView:(NSTableView*)tv objectValueForTableColumn:(NSTableColumn*)col row:(NSInteger)row{
 NSDictionary *it=inboxRows[row];
 NSString *cid=col.identifier;
 if([cid isEqual:@"contact"])return it[@"contact_name"]?:@"";
 if([cid isEqual:@"room"])return it[@"room_title"]?:@"";
 if([cid isEqual:@"prio"])return it[@"priority_level"]?:@"";
 if([cid isEqual:@"risk"])return it[@"risk_level"]?:@"";
 if([cid isEqual:@"status"])return it[@"decision_status_label"]?:@"";
 return it[@"latest_summary"]?:@"";
}
-(void)tableViewSelectionDidChange:(NSNotification*)n{[self updateDetailForSelectedRow];}

-(BOOL)runDecisionInboxSmokeTest{
 [self reloadAll:nil];
 BOOL okLoad=(inboxRows.count>=1&&[kpiLbl.stringValue containsString:@"真实自动发送：关闭"]);
 BOOL okDetail=(detailView.string.length>20);
 // Test bucket filter
 [bucketPop selectItemAtIndex:1];[self reloadInbox];
 [bucketPop selectItemAtIndex:0];[self reloadInbox];
 // Test mark_no_reply + undo + takeover + feedback + shadow report
 NSDictionary *first=[self selectedItem];
 BOOL okAct=NO;
 if(first&&first[@"decision_id"]){
  NSDictionary *r1=runDecisionEngineCLI(@[@"action",@"--id",[first[@"decision_id"] stringValue],@"--op",@"mark_no_reply"]);
  NSDictionary *r2=runDecisionEngineCLI(@[@"action",@"--id",[first[@"decision_id"] stringValue],@"--op",@"undo"]);
  NSDictionary *r3=runDecisionEngineCLI(@[@"feedback",@"--type",@"wrong_decision",@"--decision",[first[@"decision_id"] stringValue]]);
  NSDictionary *r4=runDecisionEngineCLI(@[@"shadow-report",@"--days",@"1"]);
  okAct=([r1[@"ok"] boolValue]&&[r2[@"ok"] boolValue]&&[r3[@"ok"] boolValue]&&[r4[@"ok"] boolValue]&&![r4[@"real_auto_send_enabled"] boolValue]&&[r4[@"real_messages_sent"] integerValue]==0);
 }
 [self saveGlobalDecisionPolicy:nil];
 BOOL allOK=okLoad&&okDetail&&okAct;
 printf("decision_inbox_smoke okLoad=%d okDetail=%d okAct=%d rows=%lu\n",okLoad,okDetail,okAct,(unsigned long)inboxRows.count);fflush(stdout);
 return allOK;
}
@end
