// Phase 4 Round 4 (Build 4026 · P1-02, P1-04, P1-05):
// Native macOS Auto-Reply Control Center, 3-Tier Authorization, Strategy Limits,
// Global Emergency Stop, and Execution Records / Step-by-Step Timeline.
// Calls v4/reply_execution.py (SIMULATION-ONLY, ZERO real sends, ZERO real DingTalk input writes).

static NSString *backgroundOpsScriptPath(void){
 NSString *env=NSProcessInfo.processInfo.environment[@"XINJIAN_V4_DIR"];
 if(env.length)return [env stringByAppendingPathComponent:@"background_ops.py"];
 NSString *fixed=[NSHomeDirectory() stringByAppendingPathComponent:@"Library/Application Support/ReplyPilot/v4/background_ops.py"];
 if([NSFileManager.defaultManager isReadableFileAtPath:fixed])return fixed;
 return [[NSBundle.mainBundle.bundlePath stringByDeletingLastPathComponent] stringByAppendingPathComponent:@"background_ops.py"];
}

static NSDictionary *runBackgroundOpsCLI(NSArray<NSString*> *subArgs){
 NSString *script=backgroundOpsScriptPath();
 if(![NSFileManager.defaultManager isReadableFileAtPath:script]){
  return @{@"ok":@NO,@"error_code":@"bg_ops_script_missing",@"error":[@"找不到后台能力管理器 background_ops.py: " stringByAppendingString:script]};
 }
 NSString *dbp=contactsDBPath();
 if(!dbp.length||![NSFileManager.defaultManager isReadableFileAtPath:dbp]){
  return @{@"ok":@NO,@"error_code":@"db_unavailable",@"error":@"统一数据库不可访问，已安全暂停后台能力设置"};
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
  return @{@"ok":@NO,@"error_code":@"timeout",@"error":@"后台能力管理器响应超时"};
 }
 [task waitUntilExit];
 if(outData.length){
  NSDictionary *parsed=[NSJSONSerialization JSONObjectWithData:outData options:0 error:nil];
  if([parsed isKindOfClass:NSDictionary.class])return parsed;
 }
 NSString *es=[[NSString alloc]initWithData:errData encoding:NSUTF8StringEncoding]?:@"未知错误";
 return @{@"ok":@NO,@"error_code":@"cli_failed",@"error":trim(es)};
}

static NSString *realSendScriptPath(void){
 NSString *env=NSProcessInfo.processInfo.environment[@"XINJIAN_V4_DIR"];
 if(env.length)return [env stringByAppendingPathComponent:@"real_send_executor.py"];
 NSString *fixed=[NSHomeDirectory() stringByAppendingPathComponent:@"Library/Application Support/ReplyPilot/v4/real_send_executor.py"];
 if([NSFileManager.defaultManager isReadableFileAtPath:fixed])return fixed;
 return [[NSBundle.mainBundle.bundlePath stringByDeletingLastPathComponent] stringByAppendingPathComponent:@"real_send_executor.py"];
}

static NSDictionary *runRealSendCLI(NSArray<NSString*> *subArgs){
 NSString *script=realSendScriptPath();
 if(![NSFileManager.defaultManager isReadableFileAtPath:script]){
  return @{@"ok":@NO,@"error_code":@"real_send_script_missing",@"error":[@"找不到真实发送管理器 real_send_executor.py: " stringByAppendingString:script]};
 }
 NSString *dbp=contactsDBPath();
 if(!dbp.length||![NSFileManager.defaultManager isReadableFileAtPath:dbp]){
  return @{@"ok":@NO,@"error_code":@"db_unavailable",@"error":@"统一数据库不可访问或外置磁盘已断开，已安全暂停发送管理"};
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
 if(dispatch_group_wait(grp,dispatch_time(DISPATCH_TIME_NOW,(int64_t)(20*NSEC_PER_SEC)))!=0){
  if(task.isRunning)[task terminate];
  return @{@"ok":@NO,@"error_code":@"timeout",@"error":@"真实发送管理器响应超时"};
 }
 [task waitUntilExit];
 if(outData.length){
  NSDictionary *parsed=[NSJSONSerialization JSONObjectWithData:outData options:0 error:nil];
  if([parsed isKindOfClass:NSDictionary.class])return parsed;
  return @{@"ok":@NO,@"error_code":@"invalid_json",@"error":@"真实发送管理器返回非有效 JSON"};
 }
 NSString *es=[[NSString alloc]initWithData:errData encoding:NSUTF8StringEncoding]?:@"未知错误";
 return @{@"ok":@NO,@"error_code":@"cli_failed",@"error":trim(es)};
}

static NSString *replyExecutionScriptPath(void){
 NSString *env=NSProcessInfo.processInfo.environment[@"XINJIAN_V4_DIR"];
 if(env.length)return [env stringByAppendingPathComponent:@"reply_execution.py"];
 NSString *fixed=[NSHomeDirectory() stringByAppendingPathComponent:@"Library/Application Support/ReplyPilot/v4/reply_execution.py"];
 if([NSFileManager.defaultManager isReadableFileAtPath:fixed])return fixed;
 return [[NSBundle.mainBundle.bundlePath stringByDeletingLastPathComponent] stringByAppendingPathComponent:@"reply_execution.py"];
}

static NSDictionary *runReplyExecutionCLI(NSArray<NSString*> *subArgs){
 NSString *script=replyExecutionScriptPath();
 if(![NSFileManager.defaultManager isReadableFileAtPath:script]){
  return @{@"ok":@NO,@"error_code":@"exec_script_missing",@"error":[@"找不到执行管理器 reply_execution.py: " stringByAppendingString:script]};
 }
 NSString *dbp=contactsDBPath();
 if(!dbp.length||![NSFileManager.defaultManager isReadableFileAtPath:dbp]){
  return @{@"ok":@NO,@"error_code":@"db_unavailable",@"error":@"统一数据库不可访问或外置磁盘已断开，已安全暂停执行管理"};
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
  return @{@"ok":@NO,@"error_code":@"timeout",@"error":@"执行管理器响应超时"};
 }
 [task waitUntilExit];
 if(outData.length){
  NSDictionary *parsed=[NSJSONSerialization JSONObjectWithData:outData options:0 error:nil];
  if([parsed isKindOfClass:NSDictionary.class])return parsed;
  return @{@"ok":@NO,@"error_code":@"invalid_json",@"error":@"执行管理器返回非有效 JSON"};
 }
 NSString *es=[[NSString alloc]initWithData:errData encoding:NSUTF8StringEncoding]?:@"未知错误";
 return @{@"ok":@NO,@"error_code":@"cli_failed",@"error":trim(es)};
}

@interface AutoReplyControlCenterController:NSObject<NSTableViewDataSource,NSTableViewDelegate>
@property (nonatomic,strong) NSWindow *win;
@property (nonatomic,copy) void (^onMutated)(void);
-(void)showPanel;
-(void)showPendingReviewsTab;
-(void)showExecutionRecordsTab;
-(void)reloadAll:(id)sender;
-(NSDictionary*)triggerEmergencyStopFromExternal;
-(BOOL)runAutoReplyControlCenterSmokeTest;
-(BOOL)saveWindowScreenshotToPath:(NSString*)pngPath;
@end

@implementation AutoReplyControlCenterController {
 NSPopUpButton *dmPeer,*dmMode,*dmDuration,*dmStyle,*dmHours,*dmGap,*dmReviews;
 NSTextField *dmFrom,*dmTo,*dmStatus,*dmService,*dmNotice,*dmExample;
 NSButton *dmStart,*dmHandled,*dmModelBtn;
 NSInteger dmTick;
 NSSegmentedControl *tabSeg;
 NSPopUpButton *advTabPop;
 NSTabView *tabs;
 // Tab 7: Unified Pending Special Messages ("待我处理")
 NSArray<NSDictionary*> *pendingReviewCards;
 NSTableView *pendingReviewTable;
 NSTextField *prTitleLbl,*prReasonLbl,*prStatusLbl;
 NSTextView *prIncomingView,*prReplyView;
 NSButton *prSendBtn,*prDismissBtn,*prOpenDtBtn;
 BOOL prSending;
 // Tab 8: User-Customizable Risk Library ("风险词库")
 NSArray<NSDictionary*> *riskRulesList;
 NSTableView *riskRulesTable;
 NSTextField *riskCatTitleLbl,*riskCatDescLbl,*riskSaveStatusLbl,*riskTestInput,*riskTestResultLbl;
 NSButton *riskEnableChk,*riskSaveBtn,*riskResetBtn,*riskTestBtn;
 NSTextView *riskKeywordsView;
 NSButton *emergencyBtn,*refreshBtn;
 NSTextField *bannerLbl,*footerLbl;
 // Tab 0: Status & Global Mode
 NSTextView *statusSummaryView;
 NSPopUpButton *globalModePop;
 NSTextField *modeFeedbackLbl;
 // Tab 1: Room & Contact Authorization
 NSSearchField *authSearch;
 NSTableView *roomAuthTable,*contactAuthTable;
 NSArray<NSDictionary*> *allRooms,*filteredRooms,*allContacts,*filteredContacts;
 NSPopUpButton *roomModePop,*contactRolePop;
 NSTextField *authStatusLbl;
 NSDictionary<NSString*,NSPopUpButton*> *roleModePops;
 NSPopUpButton *contactMode;
 NSButton *roleApply,*roleModel,*batchClassifyBtn;
 NSDictionary *modeOverrides,*categoryModes,*contactDetails,*groupDetails;
 NSTextField *roleState;
 NSDictionary *roleLabels;
 // Tab 2: Strategy, TTL, Rate Limits & Budget
 NSPopUpButton *ttlPop,*ctxModePop,*tonePop;
 NSTextField *countdownField,*burstField,*minIntField,*grp10mField,*hourMaxField,*dayMaxField,*dailyCallsField,*dailyBudgetField,*stratStatusLbl;
 NSButton *allowGroupChk,*groupAtOnlyChk,*crossRoomChk;
 // Tab 3: Execution Records & Timeline
 NSPopUpButton *taskStatePop;
 NSTableView *tasksTable;
 NSArray<NSDictionary*> *taskRows;
 NSTextView *timelineView;
 BOOL emergencyActive;
 // Live 1-second COUNTDOWN visibility & one-click cancel/takeover (Build 4028)
 NSTimer *liveTimer;
 NSButton *quickCancelCdBtn,*quickTakeoverCdBtn;
 NSString *activeCountdownTaskID;
 NSInteger activeCountdownRoomID;
 double activeCountdownUntilTS;
 NSString *lastLiveSignature;
 // Tab 4: Phase 5 Round 1 Real-Send Management Center (Build 4031 · P1-02)
 NSTextView *realSendSummaryView;
 NSButton *toggleManualRealBtn,*realSendStopBtn,*toggleRoomRealAuthBtn,*reconcileUnknownBtn;
 NSPopUpButton *realSendRoomPop;
 NSArray<NSDictionary*> *realSendRooms,*realSendReceipts;
 BOOL manualRealEnabled,realEmergencyActive;
 // Tab 5: Phase 5 Round 2 Zero-Interference Background Ops & Multi-Channel Panel (Build 4032 · P1-01, P1-02)
 NSPopUpButton *bgModePop,*bgIdlePop,*bgScopePop;
 NSButton *bgAllowUnreadChk,*bgAllowActivateChk,*bgAllowMouseChk,*bgAllowClipboardChk;
 NSTextView *bgOpsSummaryView;
}

-(instancetype)init{
 if(!(self=[super init]))return nil;
 allRooms=@[];filteredRooms=@[];allContacts=@[];filteredContacts=@[];taskRows=@[];
 [self buildWindow];
 return self;
}

-(void)buildWindow{
 self.win=[[NSWindow alloc]initWithContentRect:NSMakeRect(0,0,1000,660)
                                     styleMask:NSWindowStyleMaskTitled|NSWindowStyleMaskClosable|NSWindowStyleMaskResizable
                                       backing:NSBackingStoreBuffered defer:NO];
 self.win.minSize=NSMakeSize(960,640);
 self.win.title=@"信笺助手";
 self.win.releasedWhenClosed=NO;
 ThemedView *root=[[ThemedView alloc]initWithFrame:NSMakeRect(0,0,1000,660)];
 root.wantsLayer=YES;root.bgColor=xjBgWindow();
 self.win.contentView=root;

 // Clean 4-Tab Minimalist Navigation (no bloated dev tabs in top bar)
 tabSeg=[NSSegmentedControl segmentedControlWithLabels:@[@"自动回复",@"待确认",@"风险词库",@"设置"] trackingMode:NSSegmentSwitchTrackingSelectOne target:self action:@selector(tabChanged:)];
 tabSeg.selectedSegment=0;
 tabSeg.frame=NSMakeRect(20,614,380,28);tabSeg.autoresizingMask=NSViewMinYMargin;
 [root addSubview:tabSeg];

 advTabPop=[[NSPopUpButton alloc]initWithFrame:NSMakeRect(412,614,158,28) pullsDown:NO];
 [advTabPop addItemsWithTitles:@[@"常规设置",@"运行总览",@"执行记录",@"发送管理",@"后台诊断",@"单人时段"]];
 advTabPop.target=self;advTabPop.action=@selector(advTabChanged:);
 advTabPop.hidden=YES;advTabPop.autoresizingMask=NSViewMinYMargin;
 [root addSubview:advTabPop];

 emergencyBtn=[NSButton buttonWithTitle:@"暂停自动回复" target:self action:@selector(toggleEmergencyStop:)];
 emergencyBtn.bezelStyle=NSBezelStyleRounded;
 emergencyBtn.wantsLayer=YES;
 emergencyBtn.layer.backgroundColor=NSColor.systemRedColor.CGColor;
 emergencyBtn.layer.cornerRadius=7;
 emergencyBtn.contentTintColor=NSColor.whiteColor;
 emergencyBtn.font=[NSFont boldSystemFontOfSize:12];
 emergencyBtn.frame=NSMakeRect(814,614,122,28);emergencyBtn.autoresizingMask=NSViewMinXMargin|NSViewMinYMargin;
 [root addSubview:emergencyBtn];

 refreshBtn=[NSButton buttonWithTitle:@"↻" target:self action:@selector(reloadAll:)];
 refreshBtn.toolTip=@"刷新状态";
 refreshBtn.frame=NSMakeRect(944,614,36,28);refreshBtn.autoresizingMask=NSViewMinXMargin|NSViewMinYMargin;
 [root addSubview:refreshBtn];

 bannerLbl=[NSTextField labelWithString:@"● 后台运行中 · 正在核验服务状态…"];
 bannerLbl.font=[NSFont systemFontOfSize:12 weight:NSFontWeightMedium];
 bannerLbl.textColor=xjTextSecondary();
 bannerLbl.frame=NSMakeRect(22,584,740,20);bannerLbl.autoresizingMask=NSViewWidthSizable|NSViewMinYMargin;
 [root addSubview:bannerLbl];

 quickCancelCdBtn=[NSButton buttonWithTitle:@"取消倒计时" target:self action:@selector(quickCancelCountdown:)];
 quickCancelCdBtn.bezelStyle=NSBezelStyleRounded;
 quickCancelCdBtn.wantsLayer=YES;quickCancelCdBtn.layer.backgroundColor=NSColor.systemOrangeColor.CGColor;
 quickCancelCdBtn.layer.cornerRadius=5;quickCancelCdBtn.contentTintColor=NSColor.whiteColor;
 quickCancelCdBtn.font=[NSFont boldSystemFontOfSize:11.5];
 quickCancelCdBtn.frame=NSMakeRect(770,582,100,24);quickCancelCdBtn.autoresizingMask=NSViewMinXMargin|NSViewMinYMargin;
 quickCancelCdBtn.hidden=YES;
 [root addSubview:quickCancelCdBtn];

 quickTakeoverCdBtn=[NSButton buttonWithTitle:@"暂停15分" target:self action:@selector(quickTakeoverCountdown:)];
 quickTakeoverCdBtn.bezelStyle=NSBezelStyleRounded;
 quickTakeoverCdBtn.font=[NSFont systemFontOfSize:11.5 weight:NSFontWeightSemibold];
 quickTakeoverCdBtn.frame=NSMakeRect(876,582,104,24);quickTakeoverCdBtn.autoresizingMask=NSViewMinXMargin|NSViewMinYMargin;
 quickTakeoverCdBtn.hidden=YES;
 [root addSubview:quickTakeoverCdBtn];

 tabs=[[NSTabView alloc]initWithFrame:NSMakeRect(20,28,960,548)];
 tabs.tabViewType=NSNoTabsNoBorder;tabs.autoresizingMask=NSViewWidthSizable|NSViewHeightSizable;
 [root addSubview:tabs];

 // ── Tab 0: Runtime Status & Global Mode ──
 NSTabViewItem *t0=[[NSTabViewItem alloc]initWithIdentifier:@"overview"];
 NSView *v0=[[NSView alloc]initWithFrame:NSMakeRect(0,0,1000,560)];
 NSTextField *ml=[NSTextField labelWithString:@"全局运行模式："];ml.frame=NSMakeRect(0,524,106,20);ml.autoresizingMask=NSViewMinYMargin;[v0 addSubview:ml];
 globalModePop=[[NSPopUpButton alloc]initWithFrame:NSMakeRect(110,520,310,26) pullsDown:NO];
 [globalModePop addItemsWithTitles:@[
  @"仅监听（只读取、保存与整理）",
  @"智能建议（仅分析是否需要回复）",
  @"自动生成草稿（仅起草不执行）",
  @"人工审核发送（必须用户确认）",
  @"自动回复模拟运行（指定范围低风险模拟）",
  @"暂停全部处理（停止生成与执行）",
  @"正式自动回复（本轮未开放 · 锁定关闭）"
 ]];
 [[globalModePop itemAtIndex:6] setEnabled:NO];
 globalModePop.autoresizingMask=NSViewMinYMargin;[v0 addSubview:globalModePop];

 NSButton *saveModeBtn=[NSButton buttonWithTitle:@"保存运行模式" target:self action:@selector(saveGlobalMode:)];
 saveModeBtn.frame=NSMakeRect(432,520,120,26);saveModeBtn.autoresizingMask=NSViewMinYMargin;[v0 addSubview:saveModeBtn];

 NSButton *bgTickBtn=[NSButton buttonWithTitle:@"立即运行本地模拟巡检" target:self action:@selector(runExecBgTick:)];
 bgTickBtn.frame=NSMakeRect(562,520,172,26);bgTickBtn.autoresizingMask=NSViewMinYMargin;[v0 addSubview:bgTickBtn];

 modeFeedbackLbl=[NSTextField labelWithString:@"安全边界：模拟执行与真实执行严格区分，本轮绝不向真实钉钉输入框写入任何内容。"];
 modeFeedbackLbl.font=[NSFont systemFontOfSize:11.5];modeFeedbackLbl.textColor=xjTextSecondary();
 modeFeedbackLbl.frame=NSMakeRect(0,492,1000,18);modeFeedbackLbl.autoresizingMask=NSViewWidthSizable|NSViewMinYMargin;[v0 addSubview:modeFeedbackLbl];

 NSScrollView *osv=[[NSScrollView alloc]initWithFrame:NSMakeRect(0,10,1000,474)];
 osv.hasVerticalScroller=YES;osv.borderType=NSBezelBorder;osv.autoresizingMask=NSViewWidthSizable|NSViewHeightSizable;
 statusSummaryView=[[NSTextView alloc]initWithFrame:osv.bounds];
 statusSummaryView.editable=NO;statusSummaryView.font=[NSFont monospacedSystemFontOfSize:12.5 weight:NSFontWeightRegular];
 osv.documentView=statusSummaryView;[v0 addSubview:osv];
 t0.view=v0;[tabs addTabViewItem:t0];

 // ── Tab 1: Clean Minimalist Auto-Reply Permissions (1-Row Group Defaults + Private / Group Cards) ──
 NSTabViewItem *t1=[[NSTabViewItem alloc]initWithIdentifier:@"auth"];
 NSView *v1=[[NSView alloc]initWithFrame:NSMakeRect(0,0,960,548)];

 NSView *bar=[[NSView alloc]initWithFrame:NSMakeRect(0,492,960,52)];
 bar.autoresizingMask=NSViewWidthSizable|NSViewMinYMargin;bar.wantsLayer=YES;bar.layer.cornerRadius=10;
 bar.layer.borderWidth=1;bar.layer.borderColor=xjBorderColor().CGColor;
 bar.layer.backgroundColor=[NSColor.systemTealColor colorWithAlphaComponent:0.06].CGColor;[v1 addSubview:bar];
 NSArray *modes=@[@"关闭",@"仅监听",@"人工审核",@"自动回复"];
 NSMutableDictionary *pops=[NSMutableDictionary dictionary];
 NSPopUpButton *(^addCat)(NSString*,CGFloat,CGFloat,CGFloat,BOOL)=^NSPopUpButton*(NSString *name,CGFloat x,CGFloat y,CGFloat lw,BOOL visible){
  NSPopUpButton *p=[[NSPopUpButton alloc]initWithFrame:NSMakeRect(x+lw,y,88,26) pullsDown:NO];
  [p addItemsWithTitles:modes];p.font=[NSFont systemFontOfSize:12];
  if(visible){
   NSTextField *tl=[NSTextField labelWithString:name];tl.font=[NSFont systemFontOfSize:12 weight:NSFontWeightSemibold];
   tl.frame=NSMakeRect(x,y+4,lw,18);[bar addSubview:tl];
   [bar addSubview:p];
  }
  pops[name]=p;return p;
 };
 addCat(@"同事",14,13,34,YES);
 addCat(@"普通",146,13,34,YES);
 // Map "普通" visually to backend key "普通联系人"
 pops[@"普通联系人"]=pops[@"普通"]; [pops removeObjectForKey:@"普通"];
 addCat(@"客户",278,13,34,YES);
 addCat(@"领导",410,13,34,YES);
 // Keep extended categories bound in backend map without cluttering the everyday bar
 addCat(@"重要联系人",0,0,0,NO);
 addCat(@"供应商",0,0,0,NO);
 addCat(@"合作伙伴",0,0,0,NO);
 addCat(@"特别关注",0,0,0,NO);
 addCat(@"陌生人",0,0,0,NO);
 addCat(@"机器人",0,0,0,NO);
 addCat(@"禁止回复",0,0,0,NO);

 roleApply=[NSButton buttonWithTitle:@"保存分组" target:self action:@selector(applyRoles:)];
 roleApply.frame=NSMakeRect(546,11,92,30);roleApply.bezelColor=NSColor.systemTealColor;[bar addSubview:roleApply];
 batchClassifyBtn=[NSButton buttonWithTitle:@"未分组归普通" target:self action:@selector(batchClassifyOrdinary:)];
 batchClassifyBtn.frame=NSMakeRect(646,11,120,30);[bar addSubview:batchClassifyBtn];
 roleState=[NSTextField labelWithString:@""];roleState.font=[NSFont systemFontOfSize:11.5 weight:NSFontWeightMedium];
 roleState.textColor=xjTextSecondary();roleState.frame=NSMakeRect(774,17,174,18);roleState.alignment=NSTextAlignmentRight;roleState.autoresizingMask=NSViewMinXMargin;[bar addSubview:roleState];
 roleModel=[NSButton buttonWithTitle:@"解锁钥匙串" target:self action:@selector(authorizeRoleModel:)];
 roleModel.frame=NSMakeRect(844,11,104,30);roleModel.autoresizingMask=NSViewMinXMargin;roleModel.bezelColor=NSColor.systemBlueColor;roleModel.hidden=YES;[bar addSubview:roleModel];
 roleModePops=[pops copy];

 authSearch=[[NSSearchField alloc]initWithFrame:NSMakeRect(0,456,230,24)];
 authSearch.placeholderString=@"搜索联系人或群聊";authSearch.target=self;authSearch.action=@selector(filterAuthTables:);
 authSearch.autoresizingMask=NSViewMinYMargin;[v1 addSubview:authSearch];

 authStatusLbl=[NSTextField labelWithString:@"低风险直接自动发送；高风险自动填进钉钉不发送并弹窗提醒。"];
 authStatusLbl.font=[NSFont systemFontOfSize:11.5];authStatusLbl.textColor=xjTextSecondary();
 authStatusLbl.frame=NSMakeRect(242,459,718,18);authStatusLbl.autoresizingMask=NSViewWidthSizable|NSViewMinYMargin;[v1 addSubview:authStatusLbl];

 // Left Card: Private Contacts ONLY
 NSTextField *cl=[NSTextField labelWithString:@"私聊联系人"];cl.font=[NSFont boldSystemFontOfSize:13];cl.frame=NSMakeRect(2,428,200,20);cl.autoresizingMask=NSViewMinYMargin;[v1 addSubview:cl];
 NSScrollView *csv=[[NSScrollView alloc]initWithFrame:NSMakeRect(0,48,576,374)];
 csv.hasVerticalScroller=YES;csv.borderType=NSBezelBorder;csv.autoresizingMask=NSViewHeightSizable;
 contactAuthTable=[[NSTableView alloc]initWithFrame:csv.bounds];contactAuthTable.usesAlternatingRowBackgroundColors=YES;contactAuthTable.rowHeight=30;
 contactAuthTable.allowsMultipleSelection=YES;
 for(NSArray *sp in @[@[@"name",@"联系人",@106],@[@"role",@"分组",@76],@[@"cfg",@"模式",@138],@[@"auto",@"当前状态",@240]]){
  NSTableColumn *tc=[[NSTableColumn alloc]initWithIdentifier:sp[0]];tc.title=sp[1];tc.width=[sp[2] doubleValue];[contactAuthTable addTableColumn:tc];
 }
 contactAuthTable.delegate=self;contactAuthTable.dataSource=self;csv.documentView=contactAuthTable;[v1 addSubview:csv];

 contactRolePop=[[NSPopUpButton alloc]initWithFrame:NSMakeRect(0,10,110,28) pullsDown:NO];
 [contactRolePop addItemsWithTitles:@[@"普通联系人",@"同事",@"客户",@"领导",@"重要联系人",@"供应商",@"合作伙伴",@"特别关注",@"陌生人",@"机器人",@"禁止回复",@"仅人工处理"]];
 [v1 addSubview:contactRolePop];
 contactMode=[[NSPopUpButton alloc]initWithFrame:NSMakeRect(114,10,112,28) pullsDown:NO];
 [contactMode addItemWithTitle:@"跟随分组默认"];[contactMode addItemsWithTitles:modes];[v1 addSubview:contactMode];
 NSButton *saveContactAuthBtn=[NSButton buttonWithTitle:@"保存" target:self action:@selector(saveSelectedContactAuth:)];
 saveContactAuthBtn.frame=NSMakeRect(230,10,58,28);saveContactAuthBtn.bezelColor=NSColor.systemTealColor;[v1 addSubview:saveContactAuthBtn];
 NSButton *batchAssignBtn=[NSButton buttonWithTitle:@"批量改分组" target:self action:@selector(batchAssignSelectedContacts:)];
 batchAssignBtn.frame=NSMakeRect(296,10,94,28);batchAssignBtn.toolTip=@"按住 ⌘ 或 ⇧ 多选左侧联系人后，一键批量调整分组与授权";[v1 addSubview:batchAssignBtn];
 NSButton *batchPauseBtn=[NSButton buttonWithTitle:@"批量暂停" target:self action:@selector(batchPauseSelectedContacts:)];
 batchPauseBtn.frame=NSMakeRect(394,10,86,28);batchPauseBtn.toolTip=@"批量暂停所选联系人的自动回复（保留分组与授权）";[v1 addSubview:batchPauseBtn];
 NSButton *batchResumeBtn=[NSButton buttonWithTitle:@"批量恢复" target:self action:@selector(batchResumeSelectedContacts:)];
 batchResumeBtn.frame=NSMakeRect(484,10,86,28);batchResumeBtn.toolTip=@"批量恢复所选暂停联系人的自动回复（不恢复已禁止联系人）";[v1 addSubview:batchResumeBtn];

 // Right Card: Group Chats ONLY
 NSTextField *rl=[NSTextField labelWithString:@"群聊"];rl.font=[NSFont boldSystemFontOfSize:13];rl.frame=NSMakeRect(596,428,200,20);rl.autoresizingMask=NSViewMinYMargin;[v1 addSubview:rl];
 NSScrollView *rsv=[[NSScrollView alloc]initWithFrame:NSMakeRect(594,48,366,374)];
 rsv.hasVerticalScroller=YES;rsv.borderType=NSBezelBorder;rsv.autoresizingMask=NSViewWidthSizable|NSViewHeightSizable;
 roomAuthTable=[[NSTableView alloc]initWithFrame:rsv.bounds];roomAuthTable.usesAlternatingRowBackgroundColors=YES;roomAuthTable.rowHeight=30;
 for(NSArray *sp in @[@[@"title",@"群聊名称",@186],@[@"mode",@"自动回复状态",@164]]){
  NSTableColumn *tc=[[NSTableColumn alloc]initWithIdentifier:sp[0]];tc.title=sp[1];tc.width=[sp[2] doubleValue];[roomAuthTable addTableColumn:tc];
 }
 roomAuthTable.delegate=self;roomAuthTable.dataSource=self;rsv.documentView=roomAuthTable;[v1 addSubview:rsv];

 roomModePop=[[NSPopUpButton alloc]initWithFrame:NSMakeRect(594,10,200,28) pullsDown:NO];
 [roomModePop addItemsWithTitles:@[@"自动回复（仅 @我 时）",@"自动回复（群内低风险）",@"人工审核（填入钉钉不发）",@"仅记录不回复",@"关闭（不回复）",@"禁止 AI 读取",@"临时暂停"]];
 [v1 addSubview:roomModePop];
 NSButton *saveRoomAuthBtn=[NSButton buttonWithTitle:@"保存" target:self action:@selector(saveSelectedRoomAuth:)];
 saveRoomAuthBtn.frame=NSMakeRect(804,10,82,28);saveRoomAuthBtn.bezelColor=NSColor.systemTealColor;[v1 addSubview:saveRoomAuthBtn];
 t1.view=v1;[tabs addTabViewItem:t1];

 // ── Tab 2: Strategy, TTL, Rate Limits & AI Budget ──
 NSTabViewItem *t2=[[NSTabViewItem alloc]initWithIdentifier:@"strategy"];
 NSView *v2=[[NSView alloc]initWithFrame:NSMakeRect(0,0,1000,560)];
 CGFloat y=514;
 NSTextField *(^mkLbl)(NSString*,CGFloat,CGFloat,CGFloat) = ^(NSString *s,CGFloat x,CGFloat yy,CGFloat ww){
  NSTextField *l=[NSTextField labelWithString:s];l.frame=NSMakeRect(x,yy,ww,20);[v2 addSubview:l];return l;
 };
 NSTextField *(^mkFld)(NSString*,CGFloat,CGFloat,CGFloat) = ^(NSString *s,CGFloat x,CGFloat yy,CGFloat ww){
  NSTextField *f=[[NSTextField alloc]initWithFrame:NSMakeRect(x,yy-2,ww,24)];f.stringValue=s;[v2 addSubview:f];return f;
 };
 mkLbl(@"自动回复有效期：",0,y,130);
 ttlPop=[[NSPopUpButton alloc]initWithFrame:NSMakeRect(136,y-3,150,26) pullsDown:NO];
 [ttlPop addItemsWithTitles:@[@"1 分钟 (60s)",@"3 分钟 (180s)",@"5 分钟 (300s · 默认)",@"10 分钟 (600s)",@"15 分钟 (900s)",@"30 分钟 (1800s)"]];
 [ttlPop selectItemAtIndex:2];[v2 addSubview:ttlPop];

 mkLbl(@"执行前倒计时(秒)：",320,y,136);countdownField=mkFld(@"10",460,y,70);
 mkLbl(@"连续消息等待(秒)：",560,y,136);burstField=mkFld(@"5",700,y,70);

 y-=42;
 mkLbl(@"同会话最短间隔(秒)：",0,y,140);minIntField=mkFld(@"60",144,y,70);
 mkLbl(@"私聊 10 分钟内不限次数",240,y,212);
 mkLbl(@"单群10分上限：",460,y,110);grp10mField=mkFld(@"2",574,y,60);
 mkLbl(@"全局每小时上限：",660,y,120);hourMaxField=mkFld(@"20",784,y,60);

 y-=42;
 mkLbl(@"全局每日上限：",0,y,110);dayMaxField=mkFld(@"100",144,y,70);
 mkLbl(@"每日AI最大调用：",240,y,126);dailyCallsField=mkFld(@"100",370,y,70);
 mkLbl(@"每日AI预算(USD)：",460,y,130);dailyBudgetField=mkFld(@"5.0",594,y,70);

 y-=42;
 mkLbl(@"默认上下文范围：",0,y,126);
 ctxModePop=[[NSPopUpButton alloc]initWithFrame:NSMakeRect(136,y-3,170,26) pullsDown:NO];
 [ctxModePop addItemsWithTitles:@[@"仅本次来信",@"最近10条",@"最近20条",@"最近50条"]];[ctxModePop selectItemAtIndex:1];[v2 addSubview:ctxModePop];
 mkLbl(@"回复语气：",330,y,80);
 tonePop=[[NSPopUpButton alloc]initWithFrame:NSMakeRect(416,y-3,160,26) pullsDown:NO];
 [tonePop addItemsWithTitles:@[@"自然稳重",@"简短干练",@"礼貌正式",@"温和友好"]];[v2 addSubview:tonePop];

 y-=42;
 allowGroupChk=[NSButton checkboxWithTitle:@"允许群聊纳入自动回复评估" target:nil action:nil];allowGroupChk.frame=NSMakeRect(0,y,220,22);allowGroupChk.state=NSControlStateValueOn;[v2 addSubview:allowGroupChk];
 groupAtOnlyChk=[NSButton checkboxWithTitle:@"群聊仅处理 @本人 消息" target:nil action:nil];groupAtOnlyChk.frame=NSMakeRect(240,y,220,22);groupAtOnlyChk.state=NSControlStateValueOn;[v2 addSubview:groupAtOnlyChk];
 crossRoomChk=[NSButton checkboxWithTitle:@"允许跨会话上下文分析（默认关闭）" target:nil action:nil];crossRoomChk.frame=NSMakeRect(480,y,280,22);[v2 addSubview:crossRoomChk];

 y-=48;
 NSButton *saveStratBtn=[NSButton buttonWithTitle:@"保存时间、限频与成本策略" target:self action:@selector(saveStrategyLimits:)];
 saveStratBtn.frame=NSMakeRect(0,y,210,30);[v2 addSubview:saveStratBtn];
 stratStatusLbl=[NSTextField labelWithString:@"提示：限频记录持久化保存，重启程序不会重置；价格未知时如实显示不伪造。"];
 stratStatusLbl.font=[NSFont systemFontOfSize:11.5];stratStatusLbl.textColor=xjTextSecondary();
 stratStatusLbl.frame=NSMakeRect(224,y+5,760,20);[v2 addSubview:stratStatusLbl];
 t2.view=v2;[tabs addTabViewItem:t2];

 // ── Tab 3: Execution Records & Step Timeline (P1-04) ──
 NSTabViewItem *t3=[[NSTabViewItem alloc]initWithIdentifier:@"records"];
 NSView *v3=[[NSView alloc]initWithFrame:NSMakeRect(0,0,1000,560)];
 NSTextField *tl=[NSTextField labelWithString:@"状态筛选："];tl.frame=NSMakeRect(0,526,74,20);[v3 addSubview:tl];
 taskStatePop=[[NSPopUpButton alloc]initWithFrame:NSMakeRect(76,522,190,26) pullsDown:NO];
 [taskStatePop addItemsWithTitles:@[@"全部任务",@"倒计时中",@"模拟执行完成",@"等待人工审核",@"已阻断",@"已取消",@"已过期",@"用户人工接管",@"执行结果未知"]];
 taskStatePop.target=self;taskStatePop.action=@selector(reloadTasks:);[v3 addSubview:taskStatePop];

 NSButton *cancelTaskBtn=[NSButton buttonWithTitle:@"取消选中任务" target:self action:@selector(cancelSelectedTask:)];
 cancelTaskBtn.frame=NSMakeRect(280,522,118,26);[v3 addSubview:cancelTaskBtn];
 NSButton *exportDiagBtn=[NSButton buttonWithTitle:@"查看脱敏诊断" target:self action:@selector(showDesensitizedDiag:)];
 exportDiagBtn.frame=NSMakeRect(408,522,118,26);[v3 addSubview:exportDiagBtn];

 NSScrollView *tsv=[[NSScrollView alloc]initWithFrame:NSMakeRect(0,10,560,504)];
 tsv.hasVerticalScroller=YES;tsv.borderType=NSBezelBorder;tsv.autoresizingMask=NSViewHeightSizable;
 tasksTable=[[NSTableView alloc]initWithFrame:tsv.bounds];tasksTable.usesAlternatingRowBackgroundColors=YES;tasksTable.rowHeight=24;
 for(NSArray *sp in @[@[@"tid",@"任务编号",@140],@[@"room",@"会话",@116],@[@"contact",@"联系人",@80],@[@"risk",@"风险",@46],@[@"state",@"状态",@110],@[@"mode",@"通道",@54]]){
  NSTableColumn *tc=[[NSTableColumn alloc]initWithIdentifier:sp[0]];tc.title=sp[1];tc.width=[sp[2] doubleValue];[tasksTable addTableColumn:tc];
 }
 tasksTable.delegate=self;tasksTable.dataSource=self;tsv.documentView=tasksTable;[v3 addSubview:tsv];

 NSScrollView *tlsv=[[NSScrollView alloc]initWithFrame:NSMakeRect(574,10,426,504)];
 tlsv.hasVerticalScroller=YES;tlsv.borderType=NSBezelBorder;tlsv.autoresizingMask=NSViewWidthSizable|NSViewHeightSizable;
 timelineView=[[NSTextView alloc]initWithFrame:tlsv.bounds];
 timelineView.editable=NO;timelineView.font=[NSFont monospacedSystemFontOfSize:12 weight:NSFontWeightRegular];
 timelineView.string=@"请选择一条执行任务查看完整分步处理时间轴与原因解释。";
 tlsv.documentView=timelineView;[v3 addSubview:tlsv];
 t3.view=v3;[tabs addTabViewItem:t3];

 // ── Tab 4: Phase 5 Round 1 Real-Send Management Center (Build 4031 · P1-02) ──
 NSTabViewItem *t4=[[NSTabViewItem alloc]initWithIdentifier:@"real_send"];
 NSView *v4=[[NSView alloc]initWithFrame:NSMakeRect(0,0,1000,560)];
 toggleManualRealBtn=[NSButton buttonWithTitle:@"开启人工确认真实发送" target:self action:@selector(toggleManualRealSend:)];
 toggleManualRealBtn.frame=NSMakeRect(0,522,172,26);[v4 addSubview:toggleManualRealBtn];
 realSendRoomPop=[[NSPopUpButton alloc]initWithFrame:NSMakeRect(182,522,260,26) pullsDown:NO];
 [v4 addSubview:realSendRoomPop];
 toggleRoomRealAuthBtn=[NSButton buttonWithTitle:@"授权/撤销该会话真实发送" target:self action:@selector(toggleSelectedRoomRealAuth:)];
 toggleRoomRealAuthBtn.frame=NSMakeRect(450,522,180,26);[v4 addSubview:toggleRoomRealAuthBtn];
 reconcileUnknownBtn=[NSButton buttonWithTitle:@"核对结果未知回执" target:self action:@selector(reconcileLatestUnknown:)];
 reconcileUnknownBtn.frame=NSMakeRect(638,522,140,26);[v4 addSubview:reconcileUnknownBtn];
 realSendStopBtn=[NSButton buttonWithTitle:@"紧急停止真实发送" target:self action:@selector(toggleRealSendEmergencyStop:)];
 realSendStopBtn.bezelStyle=NSBezelStyleRounded;realSendStopBtn.wantsLayer=YES;
 realSendStopBtn.layer.backgroundColor=NSColor.systemRedColor.CGColor;realSendStopBtn.layer.cornerRadius=6;
 realSendStopBtn.contentTintColor=NSColor.whiteColor;realSendStopBtn.font=[NSFont boldSystemFontOfSize:12];
 realSendStopBtn.frame=NSMakeRect(838,522,162,26);[v4 addSubview:realSendStopBtn];

 NSScrollView *rsmv=[[NSScrollView alloc]initWithFrame:NSMakeRect(0,10,1000,502)];
 rsmv.hasVerticalScroller=YES;rsmv.borderType=NSBezelBorder;rsmv.autoresizingMask=NSViewWidthSizable|NSViewHeightSizable;
 realSendSummaryView=[[NSTextView alloc]initWithFrame:rsmv.bounds];
 realSendSummaryView.editable=NO;realSendSummaryView.font=[NSFont monospacedSystemFontOfSize:12.5 weight:NSFontWeightRegular];
 realSendSummaryView.string=@"正在加载第五阶段第一轮发送管理状态……";
 rsmv.documentView=realSendSummaryView;[v4 addSubview:rsmv];
 t4.view=v4;[tabs addTabViewItem:t4];

 // ── Tab 5: Phase 5 Round 2 Zero-Interference Background Ops & Multi-Channel Panel (Build 4032 · P1-01, P1-02) ──
 NSTabViewItem *t5=[[NSTabViewItem alloc]initWithIdentifier:@"bgops"];
 NSView *v5=[[NSView alloc]initWithFrame:NSMakeRect(0,0,1000,560)];
 NSTextField *bml=[NSTextField labelWithString:@"后台模式："];bml.frame=NSMakeRect(0,526,72,20);[v5 addSubview:bml];
 bgModePop=[[NSPopUpButton alloc]initWithFrame:NSMakeRect(74,522,226,26) pullsDown:NO];
 [bgModePop addItemsWithTitles:@[
  @"零干扰后台模式（默认）",
  @"用户空闲后台模式",
  @"前台协助模式",
  @"仅监听与建议模式"
 ]];
 [v5 addSubview:bgModePop];

 NSTextField *bil=[NSTextField labelWithString:@"空闲阈值："];bil.frame=NSMakeRect(308,526,70,20);[v5 addSubview:bil];
 bgIdlePop=[[NSPopUpButton alloc]initWithFrame:NSMakeRect(378,522,92,26) pullsDown:NO];
 [bgIdlePop addItemsWithTitles:@[@"30 秒",@"60 秒",@"180 秒",@"300 秒"]];
 [bgIdlePop selectItemAtIndex:1];
 [v5 addSubview:bgIdlePop];

 NSTextField *bsl=[NSTextField labelWithString:@"历史补录："];bsl.frame=NSMakeRect(478,526,70,20);[v5 addSubview:bsl];
 bgScopePop=[[NSPopUpButton alloc]initWithFrame:NSMakeRect(548,522,190,26) pullsDown:NO];
 [bgScopePop addItemsWithTitles:@[
  @"仅采集新消息",
  @"自动补录最近 10 条",
  @"自动补录最近 30 条",
  @"自动补录最近 50 条",
  @"自动补录最近 100 条",
  @"按联系人重要度智能补录"
 ]];
 [bgScopePop selectItemAtIndex:5];
 [v5 addSubview:bgScopePop];

 NSButton *saveBgBtn=[NSButton buttonWithTitle:@"保存后台策略" target:self action:@selector(saveBackgroundOpsPolicy:)];
 saveBgBtn.frame=NSMakeRect(746,522,112,26);[v5 addSubview:saveBgBtn];
 NSButton *probeBgBtn=[NSButton buttonWithTitle:@"只读探测能力" target:self action:@selector(probeBackgroundCapabilities:)];
 probeBgBtn.frame=NSMakeRect(866,522,134,26);[v5 addSubview:probeBgBtn];

 bgAllowUnreadChk=[NSButton checkboxWithTitle:@"允许改变未读状态（默认关闭）" target:nil action:nil];
 bgAllowUnreadChk.frame=NSMakeRect(0,492,228,22);[v5 addSubview:bgAllowUnreadChk];
 bgAllowActivateChk=[NSButton checkboxWithTitle:@"允许激活钉钉窗口（默认关闭）" target:nil action:nil];
 bgAllowActivateChk.frame=NSMakeRect(236,492,228,22);[v5 addSubview:bgAllowActivateChk];
 bgAllowMouseChk=[NSButton checkboxWithTitle:@"允许移动鼠标点击（默认关闭）" target:nil action:nil];
 bgAllowMouseChk.frame=NSMakeRect(472,492,228,22);[v5 addSubview:bgAllowMouseChk];
 bgAllowClipboardChk=[NSButton checkboxWithTitle:@"允许使用剪贴板（默认关闭）" target:nil action:nil];
 bgAllowClipboardChk.frame=NSMakeRect(708,492,220,22);[v5 addSubview:bgAllowClipboardChk];

 NSButton *quickZeroBtn=[NSButton buttonWithTitle:@"一键开启零干扰后台代看" target:self action:@selector(enableZeroInterferenceAutoView:)];
 quickZeroBtn.bezelStyle=NSBezelStyleRounded;quickZeroBtn.wantsLayer=YES;
 quickZeroBtn.layer.backgroundColor=NSColor.systemBlueColor.CGColor;quickZeroBtn.layer.cornerRadius=5;
 quickZeroBtn.contentTintColor=NSColor.whiteColor;quickZeroBtn.font=[NSFont boldSystemFontOfSize:11.5];
 quickZeroBtn.frame=NSMakeRect(0,460,186,24);[v5 addSubview:quickZeroBtn];
 NSButton *ackReadsBtn=[NSButton buttonWithTitle:@"标为已查阅代读清单" target:self action:@selector(ackAssistantReads:)];
 ackReadsBtn.frame=NSMakeRect(196,460,154,24);[v5 addSubview:ackReadsBtn];

 NSButton *draftOn=[NSButton buttonWithTitle:@"开启后台 GPT 草稿…" target:self action:@selector(toggleInboxDrafts:)];
 draftOn.tag=1;draftOn.frame=NSMakeRect(365,460,175,24);[v5 addSubview:draftOn];
 NSButton *draftOff=[NSButton buttonWithTitle:@"关闭后台草稿" target:self action:@selector(toggleInboxDrafts:)];
 draftOff.tag=0;draftOff.frame=NSMakeRect(545,460,132,24);[v5 addSubview:draftOff];
 NSButton *refreshInbox=[NSButton buttonWithTitle:@"刷新代读与草稿" target:self action:@selector(refreshInbox:)];
 refreshInbox.frame=NSMakeRect(685,460,148,24);[v5 addSubview:refreshInbox];

 NSScrollView *bgsv=[[NSScrollView alloc]initWithFrame:NSMakeRect(0,10,1000,442)];
 bgsv.hasVerticalScroller=YES;bgsv.borderType=NSBezelBorder;bgsv.autoresizingMask=NSViewWidthSizable|NSViewHeightSizable;
 bgOpsSummaryView=[[NSTextView alloc]initWithFrame:bgsv.bounds];
 bgOpsSummaryView.editable=NO;bgOpsSummaryView.font=[NSFont monospacedSystemFontOfSize:12.5 weight:NSFontWeightRegular];
 bgOpsSummaryView.string=@"正在加载零干扰后台能力、通知通道与多会话队列状态……";
 bgsv.documentView=bgOpsSummaryView;[v5 addSubview:bgsv];
 t5.view=v5;[tabs addTabViewItem:t5];[self buildDM];[self buildPendingReviewsTab];[self buildRiskLibraryTab];

 footerLbl=[NSTextField labelWithString:@""];
 footerLbl.font=[NSFont systemFontOfSize:11];footerLbl.textColor=xjTextSecondary();
 footerLbl.frame=NSMakeRect(22,6,956,16);footerLbl.autoresizingMask=NSViewWidthSizable;
 [root addSubview:footerLbl];
}

-(void)ensureLiveTimer{
 if(liveTimer)return;
 __weak typeof(self) wself=self;
 liveTimer=[NSTimer scheduledTimerWithTimeInterval:1.0 repeats:YES block:^(NSTimer * _Nonnull t){
  __strong typeof(wself) ss=wself;
  if(!ss||!ss.win.isVisible)return;
  [ss liveCountdownPollTick];
 }];
}
-(void)liveCountdownPollTick{
 NSInteger curTab=[self activeInternalTabIndex];
 if(curTab==1){if(++dmTick%5==0){[self loadRoleSettings:NO];[self reloadPendingReviewsSilent];}return;}
 if(curTab==7){if(++dmTick%5==0)[self reloadPendingReviews:NO];return;}
 if(curTab==8){if(++dmTick%5==0)[self reloadPendingReviewsSilent];return;}
 if(curTab==6){if(++dmTick%5==0)[self dmLoad:NO];return;}
 NSDictionary *r=runReplyExecutionCLI(@[@"list-tasks",@"--state",@"all",@"--limit",@"30"]);
 if(![r[@"ok"] boolValue])return;
 NSArray *rows=[r[@"tasks"] isKindOfClass:NSArray.class]?r[@"tasks"]:@[];
 NSDictionary *cdTask=nil;
 NSMutableString *sig=[NSMutableString string];
 for(NSDictionary *t in rows){
  [sig appendFormat:@"%@:%@:%@;",t[@"task_id"]?:@"",t[@"state"]?:@"",t[@"updated_at"]?:@""];
  if(!cdTask&&[t[@"state"] isEqual:@"COUNTDOWN"])cdTask=t;
 }
 BOOL changed=(![sig isEqualToString:(lastLiveSignature?:@"")]);
 lastLiveSignature=[sig copy];
 [self updateActiveCountdownBanner:cdTask];
 if(changed){
  [self reloadAll:nil];
  [self updateActiveCountdownBanner:cdTask];
 }else if(cdTask){
  [tasksTable reloadData];
 }
}
-(void)updateActiveCountdownBanner:(NSDictionary*)cdTask{
 if(cdTask){
  activeCountdownTaskID=cdTask[@"task_id"]?:@"";
  activeCountdownRoomID=[cdTask[@"room_id"] integerValue];
  activeCountdownUntilTS=[cdTask[@"countdown_until_ts"] doubleValue];
  double rem=MAX(0.0, activeCountdownUntilTS-[[NSDate date] timeIntervalSince1970]);
  bannerLbl.textColor=NSColor.systemOrangeColor;
  bannerLbl.stringValue=[NSString stringWithFormat:@"⏱ 正在执行前倒计时：还剩 %.0f 秒 · 会话「%@」· %@（真实自动发送：锁定关闭）",
   ceil(rem), cdTask[@"room_title"]?:@"", activeCountdownTaskID];
  quickCancelCdBtn.hidden=NO;
  quickTakeoverCdBtn.hidden=NO;
 }else{
  activeCountdownTaskID=nil;
  activeCountdownRoomID=0;
  activeCountdownUntilTS=0;
  bannerLbl.textColor=xjTextPrimary();
  quickCancelCdBtn.hidden=YES;
  quickTakeoverCdBtn.hidden=YES;
 }
}
-(void)quickCancelCountdown:(id)sender{
 if(!activeCountdownTaskID.length)return;
 NSDictionary *r=runReplyExecutionCLI(@[@"cancel-task",@"--task-id",activeCountdownTaskID,@"--reason",@"用户在工作台倒计时条立即取消"]);
 footerLbl.stringValue=[r[@"ok"] boolValue]?@"已立即取消倒计时任务并保留草稿与记录（0 提交）":(r[@"error"]?:@"取消失败");
 [self reloadAll:nil];
}
-(void)quickTakeoverCountdown:(id)sender{
 if(activeCountdownRoomID<=0)return;
 NSDictionary *r=runReplyExecutionCLI(@[@"takeover",@"--room-id",[NSString stringWithFormat:@"%ld",(long)activeCountdownRoomID],@"--mode",@"15m",@"--reason",@"用户在工作台倒计时条手动接管暂停15分钟"]);
 footerLbl.stringValue=[r[@"ok"] boolValue]?@"已手动接管当前会话并暂停自动处理 15 分钟（倒计时任务已取消）":(r[@"error"]?:@"接管失败");
 [self reloadAll:nil];
}
-(NSInteger)activeInternalTabIndex{
 NSInteger seg=tabSeg.selectedSegment;
 if(seg==0)return 1; // 自动回复
 if(seg==1)return 7; // 待确认
 if(seg==2)return 8; // 风险词库
 // seg==3: 设置（0=常规设置 -> tab 2; 1..5=高级诊断子页）
 NSArray *setMap=@[@2,@0,@3,@4,@5,@6];
 NSInteger ai=MAX(0,MIN((NSInteger)setMap.count-1,advTabPop.indexOfSelectedItem));
 return [setMap[ai] integerValue];
}
-(void)advTabChanged:(id)sender{
 [self tabChanged:sender];
}
-(void)showPanel{
 tabSeg.selectedSegment=0;[self tabChanged:nil];
 [self ensureLiveTimer];
 [self.win makeKeyAndOrderFront:nil];
}
-(void)showPendingReviewsTab{
 tabSeg.selectedSegment=1;[self tabChanged:nil];
 [self ensureLiveTimer];
 [self.win makeKeyAndOrderFront:nil];
}
-(void)showExecutionRecordsTab{
 tabSeg.selectedSegment=3;
 [advTabPop selectItemAtIndex:2];
 [self tabChanged:nil];
 [self ensureLiveTimer];
 [self.win makeKeyAndOrderFront:nil];
}
-(void)tabChanged:(id)sender{
 advTabPop.hidden=(tabSeg.selectedSegment!=3);
 NSInteger idx=[self activeInternalTabIndex];
 [tabs selectTabViewItemAtIndex:idx];
 if(idx==3)[self reloadTasks:nil];
 if(idx==7)[self reloadPendingReviews:YES];
 else if(idx==8)[self reloadRiskLibrary:YES];
 else if(idx==6)[self dmLoad:YES];
 else [self reloadAll:nil];
}
-(void)updateEmergencyButtonAppearance{
 if(emergencyActive){
  emergencyBtn.title=@"已暂停 · 恢复";
  emergencyBtn.layer.backgroundColor=[NSColor colorWithRed:0.69 green:0.0 blue:0.12 alpha:1.0].CGColor;
 }else{
  emergencyBtn.title=@"暂停自动回复";
  emergencyBtn.layer.backgroundColor=NSColor.systemRedColor.CGColor;
 }
}
-(NSDictionary*)triggerEmergencyStopFromExternal{
 // P1-01 (Build 4027): STRICTLY check backend ok before showing success or mutating UI state!
 [self dmCall:@{@"action":@"stopAll"}];
 NSDictionary *r=runReplyExecutionCLI(@[@"emergency-stop",@"--reason",@"主工作台顶部紧急停止"]);
 if([r[@"ok"] boolValue]){
  emergencyActive=YES;
  [self updateEmergencyButtonAppearance];
  footerLbl.stringValue=[NSString stringWithFormat:@"全局紧急停止已激活：已取消 %@ 条未提交任务，保留全部草稿与监听。",r[@"cancelled_count"]?:@0];
  [self reloadAll:nil];
  if(self.onMutated)self.onMutated();
  return r;
 }
 NSString *errMsg=r[@"error"]?:@"未知错误（无法确认急停写入成功）";
 footerLbl.stringValue=[NSString stringWithFormat:@"⚠ 紧急停止操作失败（状态未确认变更）：%@",errMsg];
 [self reloadAll:nil];
 return r?:@{@"ok":@NO,@"error_code":@"cli_nil",@"error":errMsg};
}
-(void)toggleEmergencyStop:(id)sender{
 // P1-01 (Build 4027): Never falsely flip emergencyActive or display success when CLI/DB fails!
 if(emergencyActive){
  NSDictionary *r=runReplyExecutionCLI(@[@"clear-emergency-stop"]);
  if([r[@"ok"] boolValue]){
   emergencyActive=NO;
   footerLbl.stringValue=@"已解除全局紧急停止（仍保持模拟运行，真实发送锁定关闭）。";
  }else{
   footerLbl.stringValue=[NSString stringWithFormat:@"⚠ 解除紧急停止失败（仍维持原状态）：%@",r[@"error"]?:@"未知错误"];
  }
 }else{
  [self dmCall:@{@"action":@"stopAll"}];
 NSDictionary *r=runReplyExecutionCLI(@[@"emergency-stop",@"--reason",@"控制中心点击紧急停止"]);
  if([r[@"ok"] boolValue]){
   emergencyActive=YES;
   footerLbl.stringValue=[NSString stringWithFormat:@"已激活全局紧急停止：立即取消 %@ 条未提交任务，保留原草稿与历史记录。",r[@"cancelled_count"]?:@0];
  }else{
   footerLbl.stringValue=[NSString stringWithFormat:@"⚠ 紧急停止操作失败（未确认激活）：%@",r[@"error"]?:@"未知错误"];
  }
 }
 [self updateEmergencyButtonAppearance];
 [self reloadAll:nil];
 if(self.onMutated)self.onMutated();
}

-(void)reloadAll:(id)sender{
 NSInteger curIdx=[self activeInternalTabIndex];
 if(curIdx==6&&sender){[self dmLoad:YES];return;}
 if(curIdx==7&&sender){[self reloadPendingReviews:YES];return;}
 NSDictionary *st=runReplyExecutionCLI(@[@"status"]);
 if([st[@"ok"] boolValue]){
  emergencyActive=[st[@"emergency_stop_active"] boolValue];
  [self updateEmergencyButtonAppearance];
  NSString *gmode=st[@"global_mode"]?:@"scoped_auto_reply";
  NSArray *gCodes=@[@"listen_only",@"smart_suggest",@"auto_draft",@"manual_review_send",@"scoped_auto_reply",@"paused_all"];
  NSUInteger gi=[gCodes indexOfObject:gmode];
  if(gi!=NSNotFound)[globalModePop selectItemAtIndex:(NSInteger)gi];

  if(emergencyActive){
   bannerLbl.textColor=NSColor.systemRedColor;
   bannerLbl.stringValue=@"⏸ 已暂停全部自动回复（点击右上角「恢复」重新开启）";
  }else{
   bannerLbl.textColor=xjTextSecondary();
   NSDictionary *dmOv0=[st[@"dm_runtime_overview"] isKindOfClass:NSDictionary.class]?st[@"dm_runtime_overview"]:@{};
   NSDictionary *dmSum0=[dmOv0[@"summary"] isKindOfClass:NSDictionary.class]?dmOv0[@"summary"]:@{};
   bannerLbl.stringValue=[NSString stringWithFormat:@"● 监听：%@  ·  GPT：%@  ·  自动回复已开启：%@ 人  ·  待确认：%@ 条",
    dmSum0[@"listener_service"]?:@"运行中",
    dmSum0[@"gpt_service"]?:@"就绪",
    dmSum0[@"configured_auto_count"]?:@0,
    dmSum0[@"pending_review_count"]?:@0];
  }

  NSDictionary *gp=st[@"global_policy"]?:@{};
  NSDictionary *rl=gp[@"rate_limits"]?:@{};
  NSDictionary *cl=gp[@"cost_limits"]?:@{};
  NSDictionary *wh=st[@"work_hours_state"]?:@{};
  NSDictionary *cs=st[@"cost_simulated"]?:@{};
  NSDictionary *cr=st[@"cost_real"]?:@{};

  NSDictionary *pg=st[@"pending_gap_summary"]?:@{};
  NSString *cdStr=st[@"active_countdown_remaining_sec"]&&st[@"active_countdown_remaining_sec"]!=NSNull.null
   ?[NSString stringWithFormat:@"进行中（剩余 %.0f 秒 · %@）",[st[@"active_countdown_remaining_sec"] doubleValue],st[@"active_countdown_task_id"]?:@""]
   :@"当前无进行中的倒计时任务";
  NSDictionary *dmOv=[st[@"dm_runtime_overview"] isKindOfClass:NSDictionary.class]?st[@"dm_runtime_overview"]:@{};
  NSDictionary *dmSum=[dmOv[@"summary"] isKindOfClass:NSDictionary.class]?dmOv[@"summary"]:@{};
  NSArray *dmBlks=[dmOv[@"blockers"] isKindOfClass:NSArray.class]?dmOv[@"blockers"]:@[];
  NSMutableString *dmHead=[NSMutableString stringWithFormat:
   @"=== 实时执行总览（区分：已设置模式 / 已授予权限 / 当前执行状态）===\n"
   @"监听服务：%@\n"
   @"GPT 服务：%@%@\n"
   @"已配置自动回复：%@ 人\n"
   @"实际可自动回复：%@ 人\n"
   @"暂停自动回复：%@ 人\n"
   @"待人工审核：%@ 条（历史已归档：%@ 条）\n"
   @"同步异常：%@ 个会话\n",
   dmSum[@"listener_service"]?:@"核验中",
   dmSum[@"gpt_service"]?:@"未就绪", [dmSum[@"gpt_remembered"] boolValue]?@"（已记住长期授权）":@"",
   dmSum[@"configured_auto_count"]?:@0, dmSum[@"actual_auto_count"]?:@0,
   dmSum[@"paused_auto_count"]?:@0, dmSum[@"pending_review_count"]?:@0,
   dmSum[@"archived_historical_review_count"]?:@0, dmSum[@"sync_error_rooms"]?:@0];
  if(dmBlks.count){
   [dmHead appendString:@"\n--- 当前真实阻断诊断（原因 / 发生时间 / 最近恢复 / 是否需用户操作）---\n"];
   for(NSDictionary *bk in dmBlks){
    [dmHead appendFormat:@"- 会话 #%@：%@ | 发生：%@ | 最近恢复：%@ | %@%@\n",
     bk[@"room_id"]?:@0, bk[@"reason"]?:@"",
     [bk[@"occurred_at"] length]?bk[@"occurred_at"]:@"-",
     [bk[@"last_recovery_at"] length]?bk[@"last_recovery_at"]:@"-",
     [bk[@"user_action_required"] boolValue]?@"需要用户操作":@"后台自动核验",
     [bk[@"action_hint"] length]?[@"：" stringByAppendingString:bk[@"action_hint"]]:@""];
   }
  }
  [dmHead appendString:@"\n"];

  statusSummaryView.string=[dmHead stringByAppendingFormat:
   @"=== 自动回复控制中心运行总览（信笺助手 4.0 Build %@ · 规则 %@）===\n\n"
   @"后台监听状态：%@\n"
   @"当前账号核验：%@\n"
   @"当前会话核验：%@\n"
   @"聊天底部核验：%@\n"
   @"输入框安全状态：%@\n"
   @"草稿生成许可：%@\n"
   @"自动执行许可：%@\n"
   @"是否需要人工审核：%@\n"
   @"倒计时状态：%@\n"
   @"执行通道模式：%@\n"
   @"AI 服务状态：%@\n"
   @"全局紧急停止：%@%@\n"
   @"当前工作时间状态：%@（%@）\n\n"
   @"--- 授权与任务队列实时统计 ---\n"
   @"已授权模拟自动回复会话：%@ / %@\n"
   @"等待 / 倒计时任务数：%@ · 正在生成：%@ · 等待人工审核：%@\n"
   @"已阻断高风险：%@ · 模拟执行完成：%@ · 已取消 / 人工接管：%@\n"
   @"待定位数据：%@ 批 · 实时同步缺口：%@ 项 · 历史隔离缺口：%@ 项\n\n"
   @"--- AI 调用与预算统计（模拟与真实严格分离）---\n"
   @"模拟调用次数（今日 / 30日）：%@ / %@（费用 $0.00）\n"
   @"真实付费调用（今日 / 30日）：%@ / %@（每日上限 %@ · 价格状态：%@）\n",
   st[@"build_version"]?:@"4047", st[@"compat_rule_version"]?:@"dingtalk-ax-v4.34",
   st[@"listener_status_zh"]?:(st[@"listener_state"]?:@"未知"),
   st[@"account_status_zh"]?:@"需要人工确认：无法核实当前登录账号",
   st[@"session_status_zh"]?:@"未确认当前聊天会话",
   st[@"bottom_status_zh"]?:@"已暂停自动执行：无法确认当前位于聊天底部",
   st[@"input_status_zh"]?:@"已暂停自动执行：输入框状态无法确认",
   st[@"draft_status_zh"]?:@"未确认",
   st[@"auto_exec_status_zh"]?:@"未开放",
   [st[@"require_manual_review_now"] boolValue]?@"是（当前存在未满足项或待核实项）":@"否（满足低风险模拟条件）",
   cdStr,
   st[@"simulation_mode_zh"]?:@"模拟运行模式（真实自动发送锁定关闭）",
   st[@"ai_service_mode"]?:@"",
   emergencyActive?@"已激活":@"未激活",
   emergencyActive?[NSString stringWithFormat:@"（%@）",st[@"emergency_stop_reason"]?:@""]:@"",
   [wh[@"in_work_hours"] boolValue]?@"工作时段":@"非工作/免打扰时段", wh[@"reason"]?:@"正常",
   st[@"authorized_room_count"]?:@0, st[@"total_room_count"]?:@0,
   st[@"waiting_task_count"]?:@0, st[@"generating_task_count"]?:@0, st[@"review_task_count"]?:@0,
   st[@"blocked_task_count"]?:@0, st[@"simulated_task_count"]?:@0, st[@"cancelled_task_count"]?:@0,
   pg[@"pending_total"]?:@0, pg[@"current_tail_gap_count"]?:@0, pg[@"historical_gap_count"]?:@0,
   cs[@"daily_calls"]?:@0, cs[@"monthly_calls"]?:@0,
   cr[@"daily_calls"]?:@0, cr[@"monthly_calls"]?:@0, cl[@"daily_max_calls"]?:@100, cr[@"price_status"]?:@"unknown_not_fabricated"];

  // Populate strategy controls
  NSInteger ttlSec=[gp[@"auto_reply_ttl_sec"] integerValue]?:300;
  NSArray *ttlVals=@[@60,@180,@300,@600,@900,@1800];
  NSUInteger ti=[ttlVals indexOfObject:@(ttlSec)];
  if(ti!=NSNotFound)[ttlPop selectItemAtIndex:(NSInteger)ti];
  countdownField.stringValue=[NSString stringWithFormat:@"%ld",(long)([gp[@"countdown_sec"] integerValue]?:10)];
  burstField.stringValue=[NSString stringWithFormat:@"%ld",(long)([gp[@"burst_wait_sec"] integerValue]?:5)];
  minIntField.stringValue=[NSString stringWithFormat:@"%ld",(long)([rl[@"room_min_interval_sec"] integerValue]?:60)];
  grp10mField.stringValue=[NSString stringWithFormat:@"%ld",(long)([rl[@"group_10m_max"] integerValue]?:2)];
  hourMaxField.stringValue=[NSString stringWithFormat:@"%ld",(long)([rl[@"global_hour_max"] integerValue]?:20)];
  dayMaxField.stringValue=[NSString stringWithFormat:@"%ld",(long)([rl[@"global_day_max"] integerValue]?:100)];
  dailyCallsField.stringValue=[NSString stringWithFormat:@"%ld",(long)([cl[@"daily_max_calls"] integerValue]?:100)];
  dailyBudgetField.stringValue=[NSString stringWithFormat:@"%.1f",[cl[@"daily_budget_usd"] doubleValue]?:5.0];
  allowGroupChk.state=[gp[@"allow_group_processing"] boolValue]?NSControlStateValueOn:NSControlStateValueOff;
  groupAtOnlyChk.state=[gp[@"group_only_when_at_self"] boolValue]?NSControlStateValueOn:NSControlStateValueOff;
  crossRoomChk.state=[gp[@"allow_cross_room_context"] boolValue]?NSControlStateValueOn:NSControlStateValueOff;
  // P0-06 (Build 4027): Also restore persisted context_mode and reply_tone in UI controls!
  NSArray *ctxCodes=@[@"current_only",@"recent_10",@"recent_20",@"recent_50"];
  NSUInteger ci=[ctxCodes indexOfObject:(gp[@"context_mode"]?:@"recent_10")];
  if(ci!=NSNotFound)[ctxModePop selectItemAtIndex:(NSInteger)ci];
  NSString *rtone=gp[@"reply_tone"]?:@"自然稳重";
  if([tonePop indexOfItemWithTitle:rtone]>=0)[tonePop selectItemWithTitle:rtone];

  allRooms=[st[@"rooms"] isKindOfClass:NSArray.class]?st[@"rooms"]:@[];
  allContacts=[st[@"contacts"] isKindOfClass:NSArray.class]?st[@"contacts"]:@[];
  [self filterAuthTables:nil];
 }
 [self reloadTasks:nil];
 [self reloadRealSendManagement];
 [self reloadBackgroundOpsPanel];
 if([self activeInternalTabIndex]==1)[self loadRoleSettings:YES];
 [self reloadPendingReviewsSilent];
}

// ── Tab 7: Unified Pending Special Messages ("待我处理") ──
-(void)buildPendingReviewsTab{
 pendingReviewCards=@[];
 NSTabViewItem *t7=[[NSTabViewItem alloc]initWithIdentifier:@"pending_reviews"];
 NSView *v7=[[NSView alloc]initWithFrame:NSMakeRect(0,0,960,548)];

 NSTextField *hdr=[NSTextField labelWithString:@"高风险或设为「人工审核」的来信会自动生成回复并填入钉钉（不发送），确认后在钉钉回车发送即可。"];
 hdr.font=[NSFont systemFontOfSize:12 weight:NSFontWeightMedium];hdr.textColor=xjTextSecondary();hdr.frame=NSMakeRect(0,522,950,20);hdr.autoresizingMask=NSViewMinYMargin;[v7 addSubview:hdr];

 NSScrollView *lsv=[[NSScrollView alloc]initWithFrame:NSMakeRect(0,8,314,506)];
 lsv.hasVerticalScroller=YES;lsv.borderType=NSBezelBorder;lsv.autoresizingMask=NSViewHeightSizable;
 pendingReviewTable=[[NSTableView alloc]initWithFrame:lsv.bounds];
 pendingReviewTable.usesAlternatingRowBackgroundColors=YES;pendingReviewTable.rowHeight=30;
 for(NSArray *sp in @[@[@"title",@"联系人",@82],@[@"reason",@"原因",@132],@[@"time",@"时间",@92]]){
  NSTableColumn *tc=[[NSTableColumn alloc]initWithIdentifier:sp[0]];tc.title=sp[1];tc.width=[sp[2] doubleValue];[pendingReviewTable addTableColumn:tc];
 }
 pendingReviewTable.delegate=self;pendingReviewTable.dataSource=self;lsv.documentView=pendingReviewTable;[v7 addSubview:lsv];

 NSView *card=[[NSView alloc]initWithFrame:NSMakeRect(330,8,630,506)];
 card.autoresizingMask=NSViewWidthSizable|NSViewHeightSizable;
 card.wantsLayer=YES;card.layer.cornerRadius=10;card.layer.borderWidth=1;card.layer.borderColor=xjBorderColor().CGColor;
 [v7 addSubview:card];

 prTitleLbl=[NSTextField labelWithString:@"✓ 当前没有需要您确认的特殊消息，您可以安心办公。"];
 prTitleLbl.font=[NSFont boldSystemFontOfSize:16];prTitleLbl.frame=NSMakeRect(18,464,594,24);prTitleLbl.autoresizingMask=NSViewWidthSizable|NSViewMinYMargin;[card addSubview:prTitleLbl];

 prReasonLbl=[NSTextField labelWithString:@"当人工审核联系人来信，或自动回复遇到金额/合同/承诺/隐私消息时，会在这里和桌面右上角弹窗提醒您。"];
 prReasonLbl.font=[NSFont systemFontOfSize:12.5 weight:NSFontWeightMedium];prReasonLbl.textColor=NSColor.systemOrangeColor;
 prReasonLbl.frame=NSMakeRect(18,438,594,20);prReasonLbl.autoresizingMask=NSViewWidthSizable|NSViewMinYMargin;[card addSubview:prReasonLbl];

 NSTextField *inL=[NSTextField labelWithString:@"对方来信原文："];inL.font=[NSFont systemFontOfSize:12 weight:NSFontWeightSemibold];
 inL.textColor=xjTextSecondary();inL.frame=NSMakeRect(18,408,200,18);inL.autoresizingMask=NSViewMinYMargin;[card addSubview:inL];

 NSScrollView *isv=[[NSScrollView alloc]initWithFrame:NSMakeRect(18,268,594,134)];
 isv.hasVerticalScroller=YES;isv.borderType=NSBezelBorder;isv.autoresizingMask=NSViewWidthSizable|NSViewMinYMargin;
 prIncomingView=[[NSTextView alloc]initWithFrame:isv.bounds];prIncomingView.editable=NO;
 prIncomingView.font=[NSFont systemFontOfSize:13.5];prIncomingView.textContainerInset=NSMakeSize(8,8);
 isv.documentView=prIncomingView;[card addSubview:isv];

 NSTextField *rpL=[NSTextField labelWithString:@"AI 建议回复（已自动填入钉钉输入框，未发送）："];rpL.font=[NSFont systemFontOfSize:12 weight:NSFontWeightSemibold];
 rpL.textColor=xjTextSecondary();rpL.frame=NSMakeRect(18,238,420,18);rpL.autoresizingMask=NSViewMinYMargin;[card addSubview:rpL];

 NSScrollView *rsv=[[NSScrollView alloc]initWithFrame:NSMakeRect(18,92,594,140)];
 rsv.hasVerticalScroller=YES;rsv.borderType=NSBezelBorder;rsv.autoresizingMask=NSViewWidthSizable|NSViewHeightSizable;
 prReplyView=[[NSTextView alloc]initWithFrame:rsv.bounds];prReplyView.editable=YES;prReplyView.richText=NO;
 prReplyView.font=[NSFont systemFontOfSize:14];prReplyView.textContainerInset=NSMakeSize(8,8);
 rsv.documentView=prReplyView;[card addSubview:rsv];

 prStatusLbl=[NSTextField labelWithString:@""];prStatusLbl.font=[NSFont systemFontOfSize:12];prStatusLbl.textColor=xjTextSecondary();
 prStatusLbl.frame=NSMakeRect(18,58,594,24);prStatusLbl.autoresizingMask=NSViewWidthSizable;[card addSubview:prStatusLbl];

 prDismissBtn=[NSButton buttonWithTitle:@"已处理" target:self action:@selector(dismissSelectedReview:)];
 prDismissBtn.frame=NSMakeRect(18,14,96,34);[card addSubview:prDismissBtn];
 prOpenDtBtn=[NSButton buttonWithTitle:@"去钉钉确认发送" target:self action:@selector(fillSelectedReviewToDingTalk:)];
 prOpenDtBtn.bezelColor=NSColor.systemTealColor;prOpenDtBtn.frame=NSMakeRect(442,14,170,34);prOpenDtBtn.autoresizingMask=NSViewMinXMargin;[card addSubview:prOpenDtBtn];
 prSendBtn=[NSButton buttonWithTitle:@"确认发送" target:self action:@selector(sendSelectedReviewReply:)];
 prSendBtn.hidden=YES;

 t7.view=v7;[tabs addTabViewItem:t7];
}

// ── Tab 8: User-Customizable Risk Library ("风险词库") ──
-(void)buildRiskLibraryTab{
 riskRulesList=@[];
 NSTabViewItem *t8=[[NSTabViewItem alloc]initWithIdentifier:@"risk_library"];
 NSView *v8=[[NSView alloc]initWithFrame:NSMakeRect(0,0,960,548)];

 NSTextField *hdr=[NSTextField labelWithString:@"低风险直接自动发送；命中以下启用中的高风险分类时，自动填入钉钉（不发送）并弹窗由您确认。"];
 hdr.font=[NSFont systemFontOfSize:12 weight:NSFontWeightMedium];hdr.textColor=xjTextSecondary();hdr.frame=NSMakeRect(0,522,950,20);hdr.autoresizingMask=NSViewWidthSizable|NSViewMinYMargin;[v8 addSubview:hdr];

 NSScrollView *lsv=[[NSScrollView alloc]initWithFrame:NSMakeRect(0,88,354,426)];
 lsv.hasVerticalScroller=YES;lsv.borderType=NSBezelBorder;lsv.autoresizingMask=NSViewHeightSizable;
 riskRulesTable=[[NSTableView alloc]initWithFrame:lsv.bounds];
 riskRulesTable.usesAlternatingRowBackgroundColors=YES;riskRulesTable.rowHeight=30;
 for(NSArray *sp in @[@[@"enabled",@"状态",@56],@[@"label",@"风险分类",@130],@[@"count",@"词数",@48],@[@"action",@"动作",@106]]){
  NSTableColumn *tc=[[NSTableColumn alloc]initWithIdentifier:sp[0]];tc.title=sp[1];tc.width=[sp[2] doubleValue];[riskRulesTable addTableColumn:tc];
 }
 riskRulesTable.delegate=self;riskRulesTable.dataSource=self;lsv.documentView=riskRulesTable;[v8 addSubview:lsv];

 NSView *card=[[NSView alloc]initWithFrame:NSMakeRect(370,88,590,426)];
 card.autoresizingMask=NSViewWidthSizable|NSViewHeightSizable;
 card.wantsLayer=YES;card.layer.cornerRadius=10;card.layer.borderWidth=1;card.layer.borderColor=xjBorderColor().CGColor;
 [v8 addSubview:card];

 riskCatTitleLbl=[NSTextField labelWithString:@"请在左侧选择风险分类"];
 riskCatTitleLbl.font=[NSFont boldSystemFontOfSize:15.5];riskCatTitleLbl.frame=NSMakeRect(18,386,554,24);riskCatTitleLbl.autoresizingMask=NSViewWidthSizable|NSViewMinYMargin;[card addSubview:riskCatTitleLbl];

 riskCatDescLbl=[NSTextField labelWithString:@"您可开关任意分类或增删关键词，保存后无需重启立即对所有私聊和群聊生效。"];
 riskCatDescLbl.font=[NSFont systemFontOfSize:12];riskCatDescLbl.textColor=xjTextSecondary();
 riskCatDescLbl.frame=NSMakeRect(18,360,554,20);riskCatDescLbl.autoresizingMask=NSViewWidthSizable|NSViewMinYMargin;[card addSubview:riskCatDescLbl];

 riskEnableChk=[NSButton checkboxWithTitle:@"启用此分类（关闭后该分类词不再触发拦截）" target:nil action:nil];
 riskEnableChk.frame=NSMakeRect(18,328,420,22);riskEnableChk.autoresizingMask=NSViewMinYMargin;[card addSubview:riskEnableChk];

 NSTextField *kwL=[NSTextField labelWithString:@"关键词列表（用中文逗号、英文逗号、分号或换行分隔，不区分英文大小写）："];
 kwL.font=[NSFont systemFontOfSize:12 weight:NSFontWeightSemibold];kwL.textColor=xjTextSecondary();
 kwL.frame=NSMakeRect(18,298,554,18);kwL.autoresizingMask=NSViewMinYMargin;[card addSubview:kwL];

 NSScrollView *ksv=[[NSScrollView alloc]initWithFrame:NSMakeRect(18,92,554,200)];
 ksv.hasVerticalScroller=YES;ksv.borderType=NSBezelBorder;ksv.autoresizingMask=NSViewWidthSizable|NSViewHeightSizable;
 riskKeywordsView=[[NSTextView alloc]initWithFrame:ksv.bounds];
 riskKeywordsView.editable=YES;riskKeywordsView.richText=NO;
 riskKeywordsView.font=[NSFont systemFontOfSize:13.5];riskKeywordsView.textContainerInset=NSMakeSize(8,8);
 ksv.documentView=riskKeywordsView;[card addSubview:ksv];

 riskSaveStatusLbl=[NSTextField labelWithString:@""];
 riskSaveStatusLbl.font=[NSFont systemFontOfSize:12];riskSaveStatusLbl.textColor=xjTextSecondary();
 riskSaveStatusLbl.frame=NSMakeRect(18,58,554,22);riskSaveStatusLbl.autoresizingMask=NSViewWidthSizable;[card addSubview:riskSaveStatusLbl];

 riskResetBtn=[NSButton buttonWithTitle:@"恢复默认词库" target:self action:@selector(resetRiskLibraryDefaults:)];
 riskResetBtn.frame=NSMakeRect(18,14,126,32);[card addSubview:riskResetBtn];

 riskSaveBtn=[NSButton buttonWithTitle:@"保存此分类" target:self action:@selector(saveSelectedRiskRule:)];
 riskSaveBtn.bezelColor=NSColor.systemTealColor;
 riskSaveBtn.frame=NSMakeRect(446,14,126,32);riskSaveBtn.autoresizingMask=NSViewMinXMargin;[card addSubview:riskSaveBtn];

 NSView *testBox=[[NSView alloc]initWithFrame:NSMakeRect(0,6,960,72)];
 testBox.autoresizingMask=NSViewWidthSizable;
 testBox.wantsLayer=YES;testBox.layer.cornerRadius=8;testBox.layer.borderWidth=1;testBox.layer.borderColor=xjBorderColor().CGColor;
 [v8 addSubview:testBox];

 NSTextField *tLbl=[NSTextField labelWithString:@"实时规则测试："];
 tLbl.font=[NSFont boldSystemFontOfSize:12.5];tLbl.frame=NSMakeRect(14,41,104,18);[testBox addSubview:tLbl];

 riskTestInput=[NSTextField textFieldWithString:@""];
 riskTestInput.placeholderString=@"输入一句模拟来信（如：明天帮我转5000元 / 今晚有空吗），点击右侧按钮验证判定效果";
 riskTestInput.frame=NSMakeRect(118,38,712,24);riskTestInput.autoresizingMask=NSViewWidthSizable;[testBox addSubview:riskTestInput];

 riskTestBtn=[NSButton buttonWithTitle:@"测试判定" target:self action:@selector(testRiskLibraryText:)];
 riskTestBtn.frame=NSMakeRect(842,36,104,28);riskTestBtn.autoresizingMask=NSViewMinXMargin;[testBox addSubview:riskTestBtn];

 riskTestResultLbl=[NSTextField labelWithString:@"输入任意消息后点「测试判定」，立即查看按当前词库会自动发送还是弹窗确认。"];
 riskTestResultLbl.font=[NSFont systemFontOfSize:12 weight:NSFontWeightMedium];riskTestResultLbl.textColor=xjTextSecondary();
 riskTestResultLbl.frame=NSMakeRect(14,10,932,20);riskTestResultLbl.autoresizingMask=NSViewWidthSizable;[testBox addSubview:riskTestResultLbl];

 t8.view=v8;[tabs addTabViewItem:t8];
}
-(void)reloadRiskLibrary:(BOOL)resetSelection{
 NSDictionary *r=[self dmCall:@{@"action":@"riskLibraryGet"}];
 NSArray *arr=[r[@"rules"] isKindOfClass:NSArray.class]?r[@"rules"]:@[];
 riskRulesList=arr;
 [riskRulesTable reloadData];
 if(riskRulesList.count){
  NSInteger sel=riskRulesTable.selectedRow;
  if(resetSelection||sel<0||sel>=(NSInteger)riskRulesList.count){
   [riskRulesTable selectRowIndexes:[NSIndexSet indexSetWithIndex:0] byExtendingSelection:NO];
  }
  [self renderSelectedRiskRule];
 }
}
-(void)renderSelectedRiskRule{
 NSInteger row=riskRulesTable.selectedRow;
 if(row<0||row>=(NSInteger)riskRulesList.count)return;
 NSDictionary *it=riskRulesList[row];
 riskCatTitleLbl.stringValue=[NSString stringWithFormat:@"%@  ·  %@",it[@"label"]?:@"",it[@"action_zh"]?:@""];
 riskCatDescLbl.stringValue=it[@"description"]?:@"";
 riskEnableChk.state=[it[@"enabled"] boolValue]?NSControlStateValueOn:NSControlStateValueOff;
 riskKeywordsView.string=it[@"keywords_text"]?:@"";
}
-(void)saveSelectedRiskRule:(id)sender{
 NSInteger row=riskRulesTable.selectedRow;
 if(row<0||row>=(NSInteger)riskRulesList.count)return;
 NSDictionary *it=riskRulesList[row];
 NSDictionary *r=[self dmCall:@{
  @"action":@"riskLibrarySave",
  @"category":it[@"category"]?:@"",
  @"enabled":@(riskEnableChk.state==NSControlStateValueOn),
  @"keywords_text":riskKeywordsView.string?:@""
 }];
 riskSaveStatusLbl.textColor=[r[@"ok"] boolValue]?NSColor.systemGreenColor:NSColor.systemOrangeColor;
 riskSaveStatusLbl.stringValue=r[@"message"]?:([r[@"ok"] boolValue]?@"已保存，立即生效。":@"保存失败");
 [self reloadRiskLibrary:NO];
}
-(void)resetRiskLibraryDefaults:(id)sender{
 NSAlert *a=[NSAlert new];
 a.messageText=@"恢复默认风险词库？";
 a.informativeText=@"将重置全部 7 个分类的关键词并重新启用默认高风险拦截，您的自定义关键词将被清空。";
 [a addButtonWithTitle:@"取消"];[a addButtonWithTitle:@"确认恢复"];
 if([a runModal]!=NSAlertSecondButtonReturn)return;
 NSDictionary *r=[self dmCall:@{@"action":@"riskLibraryReset"}];
 riskSaveStatusLbl.textColor=[r[@"ok"] boolValue]?NSColor.systemGreenColor:NSColor.systemOrangeColor;
 riskSaveStatusLbl.stringValue=r[@"message"]?:@"已恢复默认词库";
 [self reloadRiskLibrary:NO];
}
-(void)testRiskLibraryText:(id)sender{
 NSString *txt=[riskTestInput.stringValue stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
 if(!txt.length){riskTestResultLbl.textColor=xjTextSecondary();riskTestResultLbl.stringValue=@"请先输入一句测试消息。";return;}
 NSDictionary *r=[self dmCall:@{@"action":@"riskLibraryTest",@"text":txt}];
 BOOL isHigh=[r[@"is_high_risk"] boolValue];
 riskTestResultLbl.textColor=isHigh?NSColor.systemOrangeColor:NSColor.systemGreenColor;
 riskTestResultLbl.stringValue=r[@"verdict_zh"]?:(r[@"message"]?:@"测试完成");
}
-(void)reloadPendingReviewsSilent{
 NSDictionary *r=[self dmCall:@{@"action":@"pendingReviews"}];
 NSArray *arr=[r[@"cards"] isKindOfClass:NSArray.class]?r[@"cards"]:@[];
 pendingReviewCards=arr;
 [tabSeg setLabel:(arr.count?[NSString stringWithFormat:@"待确认 (%lu)",(unsigned long)arr.count]:@"待确认") forSegment:1];
}
-(void)reloadPendingReviews:(BOOL)resetSelection{
 [self reloadPendingReviewsSilent];
 [pendingReviewTable reloadData];
 if(pendingReviewCards.count){
  NSInteger sel=pendingReviewTable.selectedRow;
  if(resetSelection||sel<0||sel>=(NSInteger)pendingReviewCards.count){
   [pendingReviewTable selectRowIndexes:[NSIndexSet indexSetWithIndex:0] byExtendingSelection:NO];
  }
  [self renderSelectedPendingReview];
 }else{
  prTitleLbl.stringValue=@"✓ 当前没有需要您确认的特殊消息，您可以安心办公。";
  prReasonLbl.stringValue=@"当人工审核联系人来信，或遇到金额/合同/承诺/隐私等风险消息时，会自动弹窗并出现在这里。";
  prIncomingView.string=@"";prReplyView.string=@"";prStatusLbl.stringValue=@"";
  prSendBtn.enabled=prDismissBtn.enabled=prOpenDtBtn.enabled=NO;
 }
}
-(void)renderSelectedPendingReview{
 NSInteger row=pendingReviewTable.selectedRow;
 if(row<0||row>=(NSInteger)pendingReviewCards.count)return;
 NSDictionary *c=pendingReviewCards[row];
 prTitleLbl.stringValue=[NSString stringWithFormat:@"%@  ·  %@",c[@"title"]?:@"联系人",c[@"stamp_str"]?:@""];
 prReasonLbl.stringValue=c[@"reason_zh"]?:@"需要您人工确认";
 prIncomingView.string=c[@"incoming_text"]?:@"";
 prReplyView.string=c[@"suggested_reply"]?:@"";
 BOOL conf=[c[@"is_confidential"] boolValue];
 BOOL filled=[c[@"filled_in_dingtalk"] boolValue];
 prOpenDtBtn.title=conf?@"打开钉钉亲自回":(filled?@"去钉钉查看（已填入）":@"填入钉钉（不发送）");
 prSendBtn.title=conf?@"前往钉钉回复":@"确认发送";
 prSendBtn.hidden=conf;
 prSendBtn.enabled=prDismissBtn.enabled=prOpenDtBtn.enabled=YES;
 prStatusLbl.textColor=filled?NSColor.systemGreenColor:xjTextSecondary();
 prStatusLbl.stringValue=conf
  ?@"涉及敏感/隐私信息，请点「打开钉钉亲自回」亲自核对处理。"
  :(filled?@"✓ 建议回复已提前填入钉钉输入框（未发送），请切到钉钉核对后回车发送。"
          :@"点「填入钉钉（不发送）」写入输入框供您审核，不会自动发送。");
}
-(void)openDingTalkFromReview:(id)sender{
 NSArray *apps=[NSRunningApplication runningApplicationsWithBundleIdentifier:@"com.alibaba.DingTalkMac"];
 if(apps.firstObject)[apps.firstObject activateWithOptions:0];
}
-(void)fillSelectedReviewToDingTalk:(id)sender{
 NSInteger row=pendingReviewTable.selectedRow;
 if(prSending||row<0||row>=(NSInteger)pendingReviewCards.count)return;
 NSDictionary *c=pendingReviewCards[row];
 if([c[@"is_confidential"] boolValue] || [c[@"filled_in_dingtalk"] boolValue]){[self openDingTalkFromReview:nil];return;}
 NSString *body=[prReplyView.string stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
 if(!body.length){prStatusLbl.stringValue=@"回复内容不能为空。";return;}
 prSending=YES;prOpenDtBtn.enabled=prSendBtn.enabled=prDismissBtn.enabled=NO;
 prStatusLbl.textColor=xjTextSecondary();prStatusLbl.stringValue=@"正在填入钉钉输入框（不会发送）…";
 NSString *sel=[c[@"selection"] description]?:@"";
 dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED,0),^{
  NSDictionary *res=[self dmCall:@{@"action":@"fillReviewDraft",@"selection":sel,@"body":body}];
  dispatch_async(dispatch_get_main_queue(),^{
   self->prSending=NO;self->prOpenDtBtn.enabled=self->prSendBtn.enabled=self->prDismissBtn.enabled=YES;
   if([res[@"filled"] boolValue]){
    self->prStatusLbl.textColor=NSColor.systemGreenColor;
    self->prStatusLbl.stringValue=[NSString stringWithFormat:@"✓ %@",res[@"message"]?:@"已填入钉钉输入框（未发送）"];
    [self openDingTalkFromReview:nil];
    [self reloadPendingReviews:NO];
   }else{
    if([res[@"need_switch_chat"] boolValue]||[res[@"occupied"] boolValue]){
     if(body.length&&[res[@"need_switch_chat"] boolValue]){
      NSPasteboard *pb=[NSPasteboard generalPasteboard];[pb clearContents];[pb setString:body forType:NSPasteboardTypeString];
     }
     [self openDingTalkFromReview:nil];
    }
    self->prStatusLbl.textColor=NSColor.systemOrangeColor;
    self->prStatusLbl.stringValue=res[@"message"]?:@"未能自动填入，已为您打开钉钉。";
   }
  });
 });
}
-(void)dismissSelectedReview:(id)sender{
 NSInteger row=pendingReviewTable.selectedRow;
 if(prSending||row<0||row>=(NSInteger)pendingReviewCards.count)return;
 NSDictionary *c=pendingReviewCards[row];
 NSDictionary *r=[self dmCall:@{@"action":@"handled",@"tail":c[@"selection"]?:@""}];
 prStatusLbl.stringValue=r[@"message"]?:@"已标记处理";
 [self reloadPendingReviews:YES];
 if(self.onMutated)self.onMutated();
}
-(void)sendSelectedReviewReply:(id)sender{
 NSInteger row=pendingReviewTable.selectedRow;
 if(prSending||row<0||row>=(NSInteger)pendingReviewCards.count)return;
 NSDictionary *c=pendingReviewCards[row];
 if([c[@"is_confidential"] boolValue] || [c[@"filled_in_dingtalk"] boolValue]){[self openDingTalkFromReview:nil];return;}
 NSString *body=[prReplyView.string stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
 if(!body.length){prStatusLbl.stringValue=@"回复内容不能为空。";return;}
 prSending=YES;prSendBtn.enabled=prDismissBtn.enabled=NO;
 prStatusLbl.textColor=xjTextSecondary();prStatusLbl.stringValue=@"正在核实钉钉聊天并发送…";
 NSString *sel=[c[@"selection"] description]?:@"";
 dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED,0),^{
  NSDictionary *res=[self dmCall:@{@"action":@"sendReviewReply",@"selection":sel,@"body":body}];
  dispatch_async(dispatch_get_main_queue(),^{
   self->prSending=NO;self->prSendBtn.enabled=self->prDismissBtn.enabled=YES;
   if([res[@"sent"] boolValue]){
    self->prStatusLbl.textColor=NSColor.systemGreenColor;
    self->prStatusLbl.stringValue=[NSString stringWithFormat:@"✓ %@",res[@"message"]?:@"已发送并归档"];
    [self reloadPendingReviews:YES];
    if(self.onMutated)self.onMutated();
   }else{
    if([res[@"need_switch_chat"] boolValue]){
     NSPasteboard *pb=[NSPasteboard generalPasteboard];[pb clearContents];[pb setString:body forType:NSPasteboardTypeString];
     [self openDingTalkFromReview:nil];
    }
    self->prStatusLbl.textColor=NSColor.systemOrangeColor;
    self->prStatusLbl.stringValue=res[@"message"]?:@"暂未发送，请核对钉钉窗口。";
   }
  });
 });
}

-(void)reloadBackgroundOpsPanel{
 NSDictionary *st=runBackgroundOpsCLI(@[@"status"]);
 if(![st[@"ok"] boolValue]){
  bgOpsSummaryView.string=[NSString stringWithFormat:@"后台能力与多通道状态读取失败：%@",st[@"error"]?:@"未知错误"];
  return;
 }
 NSDictionary *pol=st[@"policy"]?:@{};
 NSArray *mCodes=@[@"zero_interference",@"user_idle",@"foreground_assisted",@"listen_suggest_only"];
 NSUInteger mi=[mCodes indexOfObject:(pol[@"background_mode"]?:@"zero_interference")];
 if(mi!=NSNotFound)[bgModePop selectItemAtIndex:(NSInteger)mi];
 NSArray *iVals=@[@30,@60,@180,@300];
 NSUInteger ii=[iVals indexOfObject:@([pol[@"idle_threshold_sec"] integerValue]?:60)];
 if(ii!=NSNotFound)[bgIdlePop selectItemAtIndex:(NSInteger)ii];
 NSArray *sCodes=@[@"new_only",@"recent_10",@"recent_30",@"recent_50",@"recent_100",@"smart"];
 NSUInteger si=[sCodes indexOfObject:(pol[@"history_backfill_scope"]?:@"smart")];
 if(si!=NSNotFound)[bgScopePop selectItemAtIndex:(NSInteger)si];
 bgAllowUnreadChk.state=[pol[@"allow_change_unread"] boolValue]?NSControlStateValueOn:NSControlStateValueOff;
 bgAllowActivateChk.state=[pol[@"allow_activate_dingtalk"] boolValue]?NSControlStateValueOn:NSControlStateValueOff;
 bgAllowMouseChk.state=[pol[@"allow_move_mouse"] boolValue]?NSControlStateValueOn:NSControlStateValueOff;
 bgAllowClipboardChk.state=[pol[@"allow_use_clipboard"] boolValue]?NSControlStateValueOn:NSControlStateValueOff;

 NSDictionary *caps=st[@"capabilities"]?:@{};
 NSDictionary *q=st[@"queue"]?:@{};
 NSDictionary *nf=st[@"notifications"]?:@{};
 NSMutableString *txt=[NSMutableString stringWithFormat:
  @"=== 后台零干扰能力、系统通知与多会话队列（信笺助手 4.0 Build %@）===\n"
  @"当前工作模式：%@ · 后台 GPT 草稿：%@（仅建议，不发送）\n"
  @"空闲阈值：%@ 秒 · 历史补录范围：%@\n"
  @"4项干扰保护开关：改未读=%@ · 激活钉钉=%@ · 移鼠标=%@ · 剪贴板=%@\n\n"
  @"--- 后台能力真实探测表（绝不虚报，支持与不支持诚实区分）---\n",
  st[@"build_version"]?:@"4047",
  pol[@"background_mode_zh"]?:@"", [st[@"cloud_drafts_enabled"] boolValue]?@"已授权":@"关闭",
  pol[@"idle_threshold_sec"]?:@60,
  pol[@"history_backfill_scope_zh"]?:@"",
  [pol[@"allow_change_unread"] boolValue]?@"允许":@"禁止",
  [pol[@"allow_activate_dingtalk"] boolValue]?@"允许":@"禁止",
  [pol[@"allow_move_mouse"] boolValue]?@"允许":@"禁止",
  [pol[@"allow_use_clipboard"] boolValue]?@"允许":@"禁止"];
 for(NSString *k in @[@"supports_background_read",@"supports_background_select",@"supports_background_scroll",@"supports_background_write",@"supports_background_send"]){
  NSDictionary *c=caps[k]?:@{};
  [txt appendFormat:@"- %@：%@（窗口态=%@）\n  说明：%@\n",
   c[@"label_zh"]?:k, c[@"status_zh"]?:@"等待实机验证", c[@"window_mode_7"]?:@"unknown", c[@"detail_zh"]?:@""];
 }
 [txt appendFormat:
  @"\n--- 4通道独立消息发现与融合统计（通知绝不直接触发真实发送）---\n"
  @"钉钉系统通知记录：%@ 条 · 待补正文/候选：%@ 条 · 已融合归并：%@ 条 · 歧义隔离：%@ 条\n\n"
  @"--- 多会话单窗口串行队列统计 ---\n"
  @"排队中：%@ · 执行中：%@ · 已完成：%@ · 已诚实降级：%@ · 用户活跃暂停：%@\n",
  nf[@"total_dingtalk_notifications"]?:@0,
  nf[@"pending_candidates"]?:@0,
  nf[@"merged_candidates"]?:@0,
  nf[@"ambiguous_candidates"]?:@0,
  q[@"queued"]?:@0, q[@"running"]?:@0, q[@"done"]?:@0, q[@"degraded"]?:@0, q[@"paused"]?:@0];
 NSArray *arows=[st[@"assistant_reads"] isKindOfClass:NSArray.class]?st[@"assistant_reads"]:@[];
 [txt appendFormat:@"\n--- 助手已后台代读 · 待你处理清单（共 %lu 条，防钉钉红点清除后遗漏）---\n",(unsigned long)arows.count];
 if(!arows.count){
  [txt appendString:@"暂无待查阅的后台代读记录。\n"];
 }else{
  NSDictionary *labels=@{@"pending_analysis":@"等待分析",@"waiting_batch":@"等待连续消息",@"draft_ready":@"草稿已生成，请审核",
    @"awaiting_cloud_consent":@"未授权云端草稿",@"policy_blocked":@"策略禁止生成",@"saved_only":@"仅保存",
    @"no_draft_needed":@"无需回复或仅作历史",@"read_incomplete":@"未确认完整保存，请打开核对",
    @"restore_failed":@"原页面未确认恢复，请检查钉钉",@"switch_uncertain":@"切换结果未知，请检查未读",
    @"keychain_confirmation_required":@"请在 AI 服务设置里确认钥匙串访问，未请求 GPT",
    @"draft_failed":@"生成失败，未重试",@"stale_or_incomplete":@"消息已变化或不完整",@"manual_review":@"请本人处理",
    @"draft_stale":@"草稿已过期",@"generating":@"正在生成草稿",@"interrupted_check_manually":@"生成中断，请核对"};
  for(NSDictionary *ar in arows){
   NSString *label=labels[ar[@"gpt_status"]?:@""]?:@"请人工核查";
   [txt appendFormat:@"[%@]  %@  ·  原未读 %@ 条  ·  已核实新增 %@ 条  ·  %@\n",
    ar[@"created_at"]?:@"", ar[@"room_title"]?:@"",ar[@"unread_before"]?:@0,ar[@"new_events_fetched"]?:@0,label];
  }
 }
 // Display drafts directly from the local database, not via the diagnostic CLI.
 sqlite3 *inboxDB=NULL;
 NSString *inboxPath=contactsDBPath();
 if(inboxPath.length && sqlite3_open_v2(inboxPath.fileSystemRepresentation,&inboxDB,SQLITE_OPEN_READONLY,NULL)==SQLITE_OK){
  const char *sql="SELECT c.title,coalesce(nullif(d.edited_text,''),d.original_text) "
    "FROM inbox_draft_jobs j JOIN ai_reply_drafts d ON d.id=j.draft_id AND d.room_id=j.room "
    "JOIN conversations c ON c.id=j.room JOIN message_decisions m ON m.id=j.decision_id AND m.room_id=j.room "
    "WHERE j.status='draft_ready' AND d.is_mock=0 AND d.validity_state='valid' AND m.validity_state='valid' "
    "AND j.tail=(SELECT id FROM context_events WHERE room=j.room AND position IS NOT NULL ORDER BY position DESC,id DESC LIMIT 1) "
    "ORDER BY j.created DESC LIMIT 10";
  sqlite3_stmt *rows=NULL;
  if(sqlite3_prepare_v2(inboxDB,sql,-1,&rows,NULL)==SQLITE_OK){
   NSMutableString *drafts=[NSMutableString string];
   while(sqlite3_step(rows)==SQLITE_ROW){
    const unsigned char *name=sqlite3_column_text(rows,0),*body=sqlite3_column_text(rows,1);
    if(name&&body)[drafts appendFormat:@"%s\n%s\n\n",name,body];
   }
   if(drafts.length)[txt insertString:[@"待审核的 GPT 草稿 · 未发送\n\n" stringByAppendingString:drafts] atIndex:0];
  }
  sqlite3_finalize(rows);
 }
 if(inboxDB)sqlite3_close(inboxDB);
 bgOpsSummaryView.string=txt;
}

-(void)refreshInbox:(id)sender{[self reloadBackgroundOpsPanel];}

-(void)toggleInboxDrafts:(NSButton *)sender{
 BOOL enable=sender.tag==1;
 if(enable){
  NSAlert *a=[NSAlert new];
  a.messageText=@"允许自动生成私聊回复草稿？";
  a.informativeText=@"仅针对开启后的新私聊。通过现有 WandAPI 模型分析脱敏后的消息及本会话上下文，可能产生费用；群聊和身份不明的消息不自动生成。草稿不会发送。关闭后不再发起新请求，已发出的请求可能仍计费。";
  [a addButtonWithTitle:@"取消"];[a addButtonWithTitle:@"同意并开启"];
  if([a runModal]!=NSAlertSecondButtonReturn)return;
 }
 NSDictionary *r=runBackgroundOpsCLI(@[@"inbox-drafts",enable?@"enable":@"disable"]);
 footerLbl.stringValue=[r[@"ok"] boolValue]?(enable?@"已允许新私聊生成 GPT 草稿，不发送。":@"后台 GPT 草稿已关闭。"):(r[@"error"]?:@"设置未保存");
 [self reloadBackgroundOpsPanel];
}

-(void)enableZeroInterferenceAutoView:(id)sender{
 NSAlert *a=[NSAlert new];
 a.alertStyle=NSAlertStyleInformational;
 a.messageText=@"开启「零干扰后台多联系人自动代看」？";
 a.informativeText=@"请让钉钉停留在普通聊天底部，可被其他应用覆盖。确认窗口、聊天对象和输入框状态后才尝试代读和切回；用户接管、窗口不可读或无法安全切换时暂停。\n\n注意：后台查看未读会话会清除钉钉上的红点，信笺助手将在本页「助手已后台代读清单」为您保留待处理记录。真实发送开关仍保持关闭。";
 [a addButtonWithTitle:@"确认开启"];
 [a addButtonWithTitle:@"取消"];
 if([a runModal]!=NSAlertFirstButtonReturn)return;
 NSDictionary *patch=@{
  @"background_mode":@"zero_interference",
  @"allow_change_unread":@YES,
  @"allow_activate_dingtalk":@NO,
  @"allow_move_mouse":@NO,
  @"allow_use_clipboard":@NO
 };
 NSData *jd=[NSJSONSerialization dataWithJSONObject:patch options:0 error:nil];
 NSString *js=[[NSString alloc]initWithData:jd encoding:NSUTF8StringEncoding];
 NSDictionary *r=runBackgroundOpsCLI(@[@"set-config",@"--json",js]);
 footerLbl.stringValue=[r[@"ok"] boolValue]?@"已开启零干扰后台自动代看（0 抢焦点/0 移鼠/保留代读清单）。":[@"开启失败：" stringByAppendingString:r[@"error"]?:@"未知错误"];
 [self reloadBackgroundOpsPanel];
}

-(void)ackAssistantReads:(id)sender{
 NSDictionary *r=runBackgroundOpsCLI(@[@"ack-assistant-reads"]);
 footerLbl.stringValue=[r[@"ok"] boolValue]?[NSString stringWithFormat:@"已标记 %@ 条后台代读记录为已查阅。",r[@"acknowledged_count"]?:@0]:@"标记失败";
 [self reloadBackgroundOpsPanel];
}

-(void)saveBackgroundOpsPolicy:(id)sender{
 NSArray *mCodes=@[@"zero_interference",@"user_idle",@"foreground_assisted",@"listen_suggest_only"];
 NSArray *iVals=@[@30,@60,@180,@300];
 NSArray *sCodes=@[@"new_only",@"recent_10",@"recent_30",@"recent_50",@"recent_100",@"smart"];
 NSString *bm=(bgModePop.indexOfSelectedItem>=0&&bgModePop.indexOfSelectedItem<(NSInteger)mCodes.count)?mCodes[bgModePop.indexOfSelectedItem]:@"zero_interference";
 NSNumber *idle=(bgIdlePop.indexOfSelectedItem>=0&&bgIdlePop.indexOfSelectedItem<(NSInteger)iVals.count)?iVals[bgIdlePop.indexOfSelectedItem]:@60;
 NSString *sc=(bgScopePop.indexOfSelectedItem>=0&&bgScopePop.indexOfSelectedItem<(NSInteger)sCodes.count)?sCodes[bgScopePop.indexOfSelectedItem]:@"smart";
 NSDictionary *patch=@{
  @"background_mode":bm,
  @"idle_threshold_sec":idle,
  @"history_backfill_scope":sc,
  @"allow_change_unread":@(bgAllowUnreadChk.state==NSControlStateValueOn),
  @"allow_activate_dingtalk":@(bgAllowActivateChk.state==NSControlStateValueOn),
  @"allow_move_mouse":@(bgAllowMouseChk.state==NSControlStateValueOn),
  @"allow_use_clipboard":@(bgAllowClipboardChk.state==NSControlStateValueOn)
 };
 NSData *jd=[NSJSONSerialization dataWithJSONObject:patch options:0 error:nil];
 NSString *js=[[NSString alloc]initWithData:jd encoding:NSUTF8StringEncoding];
 NSDictionary *r=runBackgroundOpsCLI(@[@"set-config",@"--json",js]);
 footerLbl.stringValue=[r[@"ok"] boolValue]?@"已保存后台零干扰工作模式与保护开关。":[@"保存失败：" stringByAppendingString:r[@"error"]?:@"未知错误"];
 [self reloadBackgroundOpsPanel];
}

-(void)probeBackgroundCapabilities:(id)sender{
 footerLbl.stringValue=@"正在只读探测钉钉后台零干扰能力（绝不抢焦点/不点击/不写入）……";
 NSDictionary *r=runBackgroundOpsCLI(@[@"probe-capabilities"]);
 if([r[@"caller_not_listener_host"] boolValue] && [r[@"message"] length]){
  footerLbl.stringValue=r[@"message"];
 }else{
  footerLbl.stringValue=[r[@"ok"] boolValue]?@"已完成只读能力探测并更新能力状态表。":[@"只读探测返回受限状态：" stringByAppendingString:(r[@"probe"][@"reason"]?:(r[@"error"]?:@"窗口不可访问"))];
 }
 [self reloadBackgroundOpsPanel];
}

-(void)reloadRealSendManagement{
 NSDictionary *rs=runRealSendCLI(@[@"status"]);
 if(![rs[@"ok"] boolValue]){
  realSendSummaryView.string=[NSString stringWithFormat:@"发送管理状态读取失败：%@",rs[@"error"]?:@"未知错误"];
  return;
 }
 manualRealEnabled=[rs[@"real_manual_send_enabled"] boolValue];
 realEmergencyActive=[rs[@"real_send_emergency_stop"] boolValue];
 realSendRooms=[rs[@"rooms"] isKindOfClass:NSArray.class]?rs[@"rooms"]:@[];
 realSendReceipts=[rs[@"receipts"] isKindOfClass:NSArray.class]?rs[@"receipts"]:@[];
 toggleManualRealBtn.title=manualRealEnabled?@"关闭人工确认真实发送":@"开启人工确认真实发送";
 realSendStopBtn.title=realEmergencyActive?@"解除真实发送急停":@"紧急停止真实发送";
 realSendStopBtn.layer.backgroundColor=(realEmergencyActive?NSColor.systemOrangeColor:NSColor.systemRedColor).CGColor;

 NSInteger prevIdx=realSendRoomPop.indexOfSelectedItem;
 [realSendRoomPop removeAllItems];
 for(NSDictionary *rm in realSendRooms){
  NSString *tag=[rm[@"real_send_authorized"] boolValue]?@"【已授权真实发送】":@"【未授权】";
  NSString *kind=[rm[@"kind"] isEqual:@"group"]?@"群聊":@"私聊";
  [realSendRoomPop addItemWithTitle:[NSString stringWithFormat:@"#%@ %@ (%@) %@",rm[@"room_id"],rm[@"title"]?:@"",kind,tag]];
 }
 if(prevIdx>=0&&prevIdx<(NSInteger)realSendRoomPop.numberOfItems)[realSendRoomPop selectItemAtIndex:prevIdx];

 NSMutableString *txt=[NSMutableString stringWithFormat:
  @"信笺助手 4.0 · Build %@ · %@\n"
  @"======================================================================\n"
  @"真实人工确认发送：%@\n"
  @"真实自动发送：关闭（第一轮锁定关闭）\n"
  @"当前模拟模式：已开启\n"
  @"真实发送紧急停止：%@%@\n"
  @"已授权真实发送会话数：%lu（模拟授权绝不自动继承）\n\n"
  @"今日真实发送：%@\n"
  @"今日模拟执行：%@\n"
  @"待人工确认：%@\n"
  @"发送结果未知：%@\n"
  @"今日 AI 费用：%@\n\n"
  @"--- 最近真实/模拟发送回执记录 ---\n",
  rs[@"build_version"]?:@"4047", rs[@"phase_label"]?:@"第五阶段专项整改（Build 4047）",
  manualRealEnabled?@"已开启（每次仍需二次确认目标与完整正文）":@"关闭（等待授权）",
  realEmergencyActive?@"已激活":@"未激活",
  realEmergencyActive?[NSString stringWithFormat:@"（%@）",rs[@"real_send_emergency_reason"]?:@""]:@"",
  (unsigned long)[rs[@"real_send_authorized_rooms"] count],
  rs[@"today_real_sent"]?:@0, rs[@"today_simulated"]?:@0,
  rs[@"pending_manual_confirm"]?:@0, rs[@"outcome_unknown_count"]?:@0,
  rs[@"today_ai_cost_zh"]?:@"¥0.00"];
 if(!realSendReceipts.count){
  [txt appendString:@"暂无真实发送回执记录。\n"];
 }else{
  for(NSDictionary *rc in realSendReceipts){
   [txt appendFormat:@"[%@] %@ | %@ | 会话 #%@ %@ | %@ | event=%@ | %@\n",
    rc[@"created_at"]?:@"", [rc[@"is_simulated"] boolValue]?@"模拟":@"真实",
    rc[@"receipt_id"]?:@"", rc[@"room_id"]?:@0, rc[@"room_title"]?:@"",
    rc[@"final_status_label"]?:(rc[@"final_status"]?:@""),
    rc[@"self_event_id"]&&rc[@"self_event_id"]!=NSNull.null?rc[@"self_event_id"]:@"-",
    rc[@"status_detail_zh"]?:@""];
  }
 }
 realSendSummaryView.string=txt;
}

-(void)toggleManualRealSend:(id)sender{
 NSDictionary *patch=@{@"real_manual_send_enabled":@(!manualRealEnabled)};
 NSData *jd=[NSJSONSerialization dataWithJSONObject:patch options:0 error:nil];
 NSString *js=[[NSString alloc]initWithData:jd encoding:NSUTF8StringEncoding];
 NSDictionary *r=runRealSendCLI(@[@"set-config",@"--json",js]);
 if(![r[@"ok"] boolValue]){modeFeedbackLbl.stringValue=[@"切换失败：" stringByAppendingString:r[@"error"]?:@"未知错误"];}
 [self reloadRealSendManagement];
}

-(void)toggleSelectedRoomRealAuth:(id)sender{
 NSInteger idx=realSendRoomPop.indexOfSelectedItem;
 if(idx<0||idx>=(NSInteger)realSendRooms.count)return;
 NSDictionary *rm=realSendRooms[idx];
 NSInteger rid=[rm[@"room_id"] integerValue];
 NSMutableArray *arr=[NSMutableArray array];
 BOOL existed=NO;
 for(NSDictionary *x in realSendRooms){
  if([x[@"real_send_authorized"] boolValue]){
   if([x[@"room_id"] integerValue]==rid)existed=YES;
   else [arr addObject:x[@"room_id"]];
  }
 }
 if(!existed)[arr addObject:@(rid)];
 NSDictionary *patch=@{@"real_send_authorized_rooms":arr};
 NSData *jd=[NSJSONSerialization dataWithJSONObject:patch options:0 error:nil];
 NSString *js=[[NSString alloc]initWithData:jd encoding:NSUTF8StringEncoding];
 runRealSendCLI(@[@"set-config",@"--json",js]);
 [self reloadRealSendManagement];
}

-(void)toggleRealSendEmergencyStop:(id)sender{
 NSDictionary *r=realEmergencyActive
  ?runRealSendCLI(@[@"clear-emergency-stop"])
  :runRealSendCLI(@[@"emergency-stop",@"--reason",@"用户点击发送管理紧急停止真实发送"]);
 if(![r[@"ok"] boolValue]){modeFeedbackLbl.stringValue=[@"急停操作失败：" stringByAppendingString:r[@"error"]?:@"未知错误"];}
 [self reloadAll:nil];
}

-(void)reconcileLatestUnknown:(id)sender{
 for(NSDictionary *rc in realSendReceipts){
  if([rc[@"final_status"] isEqual:@"OUTCOME_UNKNOWN"]){
   runRealSendCLI(@[@"reconcile",@"--receipt-id",rc[@"receipt_id"]?:@""]);
   [self reloadRealSendManagement];
   return;
  }
 }
}

-(void)filterAuthTables:(id)sender{
 NSString *q=trim(authSearch.stringValue).lowercaseString;
 NSMutableArray *fr=[NSMutableArray array],*fc=[NSMutableArray array];
 for(NSDictionary *r in allRooms){
  // Right table strictly shows GROUP chats only (private DMs belong exclusively in the left table)
  if(![r[@"room_kind"] isEqual:@"group"])continue;
  if(!q.length){[fr addObject:r];continue;}
  NSString *t=[(r[@"title"]?:@"") lowercaseString];
  if([t containsString:q])[fr addObject:r];
 }
 BOOL hasDetails=(contactDetails.count>0);
 for(NSDictionary *c in allContacts){
  NSString *pidKey=[c[@"person_id"] stringValue];
  NSDictionary *cd=contactDetails[pidKey];
  // Hide bots and group-only people without a private chat from the DM permissions table!
  if(hasDetails && (!cd || cd[@"room_id"]==nil || cd[@"room_id"]==NSNull.null))continue;
  if(!q.length){[fc addObject:c];continue;}
  NSString *t=[[NSString stringWithFormat:@"%@ %@ %@",c[@"name"]?:@"",c[@"organization"]?:@"",c[@"role"]?:@""] lowercaseString];
  if([t containsString:q])[fc addObject:c];
 }
 filteredRooms=fr;filteredContacts=fc;
 [roomAuthTable reloadData];[contactAuthTable reloadData];
}

-(void)saveGlobalMode:(id)sender{
 NSArray *gCodes=@[@"listen_only",@"smart_suggest",@"auto_draft",@"manual_review_send",@"scoped_auto_reply",@"paused_all"];
 NSInteger idx=globalModePop.indexOfSelectedItem;
 if(idx<0||idx>=(NSInteger)gCodes.count)return;
 NSData *jd=[NSJSONSerialization dataWithJSONObject:@{@"global_mode":gCodes[idx]} options:0 error:nil];
 NSString *js=[[NSString alloc]initWithData:jd encoding:NSUTF8StringEncoding]?:@"{}";
 NSDictionary *r=runReplyExecutionCLI(@[@"set-global-policy",@"--json",js]);
 modeFeedbackLbl.stringValue=[r[@"ok"] boolValue]?@"已保存全局运行模式（重启后保持一致，真实发送仍锁定关闭）":(r[@"error"]?:@"保存失败");
 [self reloadAll:nil];
}

-(void)runExecBgTick:(id)sender{
 NSDictionary *r=runReplyExecutionCLI(@[@"bg-tick"]);
 modeFeedbackLbl.stringValue=[r[@"ok"] boolValue]?[NSString stringWithFormat:@"本地模拟巡检完成：新建 %@ · 模拟完成 %@ · 过期 %@（真实发送 0 次）",r[@"created_this_tick"]?:@0,r[@"simulated_this_tick"]?:@0,r[@"expired_this_tick"]?:@0]:(r[@"error"]?:@"巡检失败");
 [self reloadAll:nil];
}

-(void)saveSelectedRoomAuth:(id)sender{
 NSInteger row=roomAuthTable.selectedRow;
 if(row<0||row>=(NSInteger)filteredRooms.count){authStatusLbl.stringValue=@"请先在右侧选择一个群聊或会话";return;}
 NSDictionary *rm=filteredRooms[row];
 NSString *ridStr=[rm[@"room_id"] stringValue];
 NSInteger mi=roomModePop.indexOfSelectedItem;
 if([rm[@"room_kind"] isEqual:@"group"]){
  NSArray *gCodes=@[@"at_auto",@"all_auto",@"draft",@"listen",@"off",@"forbid_ai",@"temp_paused"];
  if(mi<0||mi>=(NSInteger)gCodes.count)return;
  NSString *code=gCodes[mi];
  if([code isEqual:@"forbid_ai"]||[code isEqual:@"temp_paused"]){
   [self dmCall:@{@"action":@"saveGroupRule",@"room":rm[@"room_id"],@"mode":@"off"}];
   NSDictionary *r=runReplyExecutionCLI(@[@"set-room-policy",@"--room-id",ridStr,@"--mode",code]);
   authStatusLbl.stringValue=[r[@"ok"] boolValue]?[NSString stringWithFormat:@"已保存群聊「%@」：%@",rm[@"title"]?:@"",roomModePop.titleOfSelectedItem?:@""]:(r[@"error"]?:@"保存失败");
  }else{
   NSDictionary *r=[self dmCall:@{@"action":@"saveGroupRule",@"room":rm[@"room_id"],@"mode":code}];
   authStatusLbl.stringValue=r[@"message"]?:([r[@"ok"] boolValue]?@"已保存群聊设置":@"保存失败");
  }
 }else{
  NSArray *dCodes=@[@"inherit_global",@"listen_only",@"forbid_ai",@"require_manual_review",@"never_auto_reply",@"temp_paused"];
  if(mi<0||mi>=(NSInteger)dCodes.count)return;
  NSDictionary *r=runReplyExecutionCLI(@[@"set-room-policy",@"--room-id",ridStr,@"--mode",dCodes[mi]]);
  authStatusLbl.stringValue=[r[@"ok"] boolValue]?[NSString stringWithFormat:@"已保存私聊「%@」限制：%@",rm[@"title"]?:@"",roomModePop.titleOfSelectedItem?:@""]:(r[@"error"]?:@"保存失败");
 }
 [self reloadAll:nil];
}

-(void)takeoverSelectedRoom15m:(id)sender{
 NSInteger row=roomAuthTable.selectedRow;
 if(row<0||row>=(NSInteger)filteredRooms.count){authStatusLbl.stringValue=@"请先在右侧选择一个群聊";return;}
 NSDictionary *rm=filteredRooms[row];
 NSDictionary *r=runReplyExecutionCLI(@[@"takeover",@"--room-id",[rm[@"room_id"] stringValue],@"--mode",@"15m"]);
 authStatusLbl.stringValue=[r[@"ok"] boolValue]?[NSString stringWithFormat:@"已对群聊「%@」暂停自动回复 15 分钟",rm[@"title"]?:@""]:(r[@"error"]?:@"暂停失败");
 [self reloadAll:nil];
}

-(void)takeoverSelectedContact15m:(id)sender{
 NSInteger row=contactAuthTable.selectedRow;
 if(row<0||row>=(NSInteger)filteredContacts.count){authStatusLbl.stringValue=@"请先在左侧选择一个私聊联系人";return;}
 NSDictionary *ct=filteredContacts[row];
 NSDictionary *cd=contactDetails[[ct[@"person_id"] stringValue]];
 id rid=cd[@"room_id"];
 if(!rid || rid==NSNull.null){authStatusLbl.stringValue=@"该联系人暂无对应私聊会话";return;}
 NSDictionary *r=runReplyExecutionCLI(@[@"takeover",@"--room-id",[rid stringValue],@"--mode",@"15m"]);
 authStatusLbl.stringValue=[r[@"ok"] boolValue]?[NSString stringWithFormat:@"已对私聊「%@」暂停自动回复 15 分钟",ct[@"name"]?:@""]:(r[@"error"]?:@"暂停失败");
 [self reloadAll:nil];
}

-(NSArray<NSDictionary*>*)selectedAuthContacts{
 NSMutableArray<NSDictionary*> *sel=[NSMutableArray array];
 NSIndexSet *idxs=contactAuthTable.selectedRowIndexes;
 [idxs enumerateIndexesUsingBlock:^(NSUInteger idx, BOOL *stop){
  if(idx<filteredContacts.count)[sel addObject:filteredContacts[idx]];
 }];
 return sel;
}
-(void)batchAssignSelectedContacts:(id)sender{
 NSArray<NSDictionary*> *sel=[self selectedAuthContacts];
 if(!sel.count){authStatusLbl.stringValue=@"请先在左侧选择联系人（按住 ⌘ 或 ⇧ 可多选）";return;}
 NSMutableArray *pids=[NSMutableArray array];
 NSMutableArray *names=[NSMutableArray array];
 for(NSDictionary *c in sel){
  if(c[@"person_id"])[pids addObject:c[@"person_id"]];
  [names addObject:c[@"name"]?:@"未命名"];
 }
 NSAlert *a=[NSAlert new];
 a.messageText=[NSString stringWithFormat:@"批量修改 %lu 位联系人的分组与授权？",(unsigned long)sel.count];
 a.informativeText=[NSString stringWithFormat:@"已选联系人：%@\n\n修改将在同一事务内原子生效（禁止回复或受限联系人会自动跳过）。",[names componentsJoinedByString:@"、"]];
 NSView *acc=[[NSView alloc]initWithFrame:NSMakeRect(0,0,430,68)];
 NSTextField *rl=[NSTextField labelWithString:@"目标分组："];rl.font=[NSFont systemFontOfSize:12 weight:NSFontWeightMedium];rl.frame=NSMakeRect(0,40,76,20);[acc addSubview:rl];
 NSPopUpButton *rpop=[[NSPopUpButton alloc]initWithFrame:NSMakeRect(78,36,352,26) pullsDown:NO];
 [rpop addItemsWithTitles:@[@"普通联系人",@"同事",@"客户",@"领导",@"重要联系人",@"供应商",@"合作伙伴",@"特别关注",@"陌生人",@"机器人",@"禁止回复"]];
 if(contactRolePop.titleOfSelectedItem && [rpop indexOfItemWithTitle:contactRolePop.titleOfSelectedItem]>=0){
  [rpop selectItemWithTitle:contactRolePop.titleOfSelectedItem];
 }
 [acc addSubview:rpop];
 NSTextField *dl=[NSTextField labelWithString:@"授权时长："];dl.font=[NSFont systemFontOfSize:12 weight:NSFontWeightMedium];dl.frame=NSMakeRect(0,8,76,20);[acc addSubview:dl];
 NSPopUpButton *dpop=[[NSPopUpButton alloc]initWithFrame:NSMakeRect(78,4,352,26) pullsDown:NO];
 [dpop addItemsWithTitles:@[
  @"长期有效（重启后自动保持授权与后台恢复）",
  @"仅本次有效 · 10 分钟（重启不自动恢复）",
  @"仅本次有效 · 30 分钟（重启不自动恢复）",
  @"仅本次有效 · 60 分钟（重启不自动恢复）",
  @"仅本次有效 · 2 小时（120 分钟，重启不自动恢复）",
  @"仅本次有效 · 4 小时（240 分钟，重启不自动恢复）"
 ]];
 [acc addSubview:dpop];
 a.accessoryView=acc;
 [a addButtonWithTitle:@"取消"];[a addButtonWithTitle:@"确认批量修改"];
 if([a runModal]!=NSAlertSecondButtonReturn)return;
 NSArray<NSNumber*> *durMins=@[@0,@10,@30,@60,@120,@240];
 NSInteger di=MAX(0,MIN((NSInteger)durMins.count-1,dpop.indexOfSelectedItem));
 NSMutableDictionary *req=[@{
  @"action":@"batchAssignContacts",
  @"person_ids":pids,
  @"role":rpop.titleOfSelectedItem?:@"普通联系人",
  @"modes":(categoryModes?:[self collectAllCategoryModes]),
  @"confirm":@YES,
  @"enable_gpt_confirmed":@YES,
  @"grant_duration":(di==0?@"persistent":@"once")
 } mutableCopy];
 if(di>0)req[@"minutes"]=durMins[di];
 NSDictionary *r=[self dmCall:req];
 if([r[@"ok"] boolValue])[self reloadAll:nil];
 authStatusLbl.stringValue=r[@"message"]?:([r[@"ok"] boolValue]?@"已批量修改联系人分组":@"批量修改失败");
}
-(void)batchPauseSelectedContacts:(id)sender{
 [self runBatchPauseForSelected:YES];
}
-(void)batchResumeSelectedContacts:(id)sender{
 [self runBatchPauseForSelected:NO];
}
-(void)runBatchPauseForSelected:(BOOL)paused{
 NSArray<NSDictionary*> *sel=[self selectedAuthContacts];
 if(!sel.count){authStatusLbl.stringValue=@"请先在左侧选择联系人（按住 ⌘ 或 ⇧ 可多选）";return;}
 NSMutableArray *pids=[NSMutableArray array];
 NSMutableArray *names=[NSMutableArray array];
 for(NSDictionary *c in sel){
  if(c[@"person_id"])[pids addObject:c[@"person_id"]];
  [names addObject:c[@"name"]?:@"未命名"];
 }
 NSAlert *a=[NSAlert new];
 a.messageText=[NSString stringWithFormat:@"确认批量%@ %lu 位联系人的自动回复？",paused?@"暂停":@"恢复",(unsigned long)sel.count];
 a.informativeText=[NSString stringWithFormat:@"已选联系人：%@\n\n%@",
  [names componentsJoinedByString:@"、"],
  paused?@"暂停后不再向这些联系人自动发送消息，原有分组与长期授权完整保留，随时可恢复。":@"将恢复所选暂停联系人的原分组/授权状态（已禁止或永不自动回复的联系人不会被误恢复）。"];
 [a addButtonWithTitle:@"取消"];[a addButtonWithTitle:paused?@"确认批量暂停":@"确认批量恢复"];
 if([a runModal]!=NSAlertSecondButtonReturn)return;
 NSDictionary *r=[self dmCall:@{@"action":@"batchPauseContacts",@"person_ids":pids,@"paused":@(paused)}];
 if([r[@"ok"] boolValue])[self reloadAll:nil];
 authStatusLbl.stringValue=r[@"message"]?:([r[@"ok"] boolValue]?(paused?@"已批量暂停":@"已批量恢复"):@"批量操作失败");
}
-(void)saveSelectedContactAuth:(id)sender{
 NSInteger row=contactAuthTable.selectedRow;
 if(row<0||row>=(NSInteger)filteredContacts.count){authStatusLbl.stringValue=@"请先选择一个联系人";return;}
 NSDictionary *ct=filteredContacts[row];
 NSString *role=contactRolePop.titleOfSelectedItem?:@"普通联系人";
 [self saveRolesWithContact:@{@"person":ct[@"person_id"],@"name":ct[@"name"]?:@"",@"role":role,@"mode":@[@"inherit",@"off",@"listen",@"draft",@"natural"][contactMode.indexOfSelectedItem]}];
}

-(NSDictionary*)collectAllCategoryModes{
 NSArray *codes=@[@"off",@"listen",@"draft",@"natural"];
 NSMutableDictionary *modes=[NSMutableDictionary dictionary];
 for(NSString *role in roleModePops){
  NSPopUpButton *pop=roleModePops[role];
  NSInteger idx=MAX(0,MIN((NSInteger)codes.count-1,pop.indexOfSelectedItem));
  modes[role]=codes[idx];
 }
 return modes;
}
-(void)loadRoleSettings:(BOOL)reset{
 NSDictionary *r=[self dmCall:@{@"action":@"modesStatus"}];
 NSDictionary *gr=[self dmCall:@{@"action":@"groupRulesStatus"}];
 groupDetails=[gr[@"groups"] isKindOfClass:NSDictionary.class]?gr[@"groups"]:@{};
 roleApply.enabled=[r[@"ok"] boolValue];roleLabels=r[@"labels"]?:@{};
 contactDetails=[r[@"contact_details"] isKindOfClass:NSDictionary.class]?r[@"contact_details"]:@{};
 if(!roleApply.enabled){roleState.stringValue=@"权限状态未读取，请刷新";return;}
 modeOverrides=r[@"overrides"]?:@{};
 categoryModes=[r[@"extended_modes"] isKindOfClass:NSDictionary.class]?r[@"extended_modes"]:([r[@"modes"] isKindOfClass:NSDictionary.class]?r[@"modes"]:@{});
 if(reset){
  NSArray *codes=@[@"off",@"listen",@"draft",@"natural"];
  for(NSString *role in roleModePops){
   NSPopUpButton *pop=roleModePops[role];
   NSString *defCode=[role isEqual:@"禁止回复"]?@"off":@"listen";
   NSUInteger idx=[codes indexOfObject:(categoryModes[role]?:defCode)];
   [pop selectItemAtIndex:idx==NSNotFound?1:idx];
  }
 }
 NSDictionary *sm=[r[@"summary"] isKindOfClass:NSDictionary.class]?r[@"summary"]:@{};
 BOOL gptReady=[r[@"gpt_ready"] boolValue];
 BOOL gptRestoring=[r[@"gpt_restoring"] boolValue];
 BOOL needsKeychain=[r[@"gpt_needs_keychain"] boolValue];
 // P0-01 (Build 4049): ALWAYS expose visible manual unlock entry whenever GPT is not ready and either
 // Keychain confirmation is required, restore timed out, or background is not actively restoring!
 BOOL showUnlock=(!gptReady && (needsKeychain || !gptRestoring));
 roleModel.hidden=!showUnlock;
 roleState.hidden=showUnlock;
 NSInteger uncls=[r[@"unclassified_count"] integerValue];
 batchClassifyBtn.title=uncls>0?[NSString stringWithFormat:@"未分组归普通 (%ld)",(long)uncls]:@"全部已分组";
 batchClassifyBtn.enabled=(uncls>0);
 roleState.stringValue=gptReady?@"✓ GPT 已就绪":(needsKeychain?@"需要解锁钥匙串（请选「始终允许」）":@"正在恢复 GPT…");
 bannerLbl.stringValue=emergencyActive?@"⏸ 已暂停全部自动回复（点击右上角「恢复」重新开启）":(sm[@"header_text"]?:@"● 后台运行中");
 NSDictionary *vd=[self dmCall:@{@"action":@"versionDetails"}];
 footerLbl.stringValue=([vd isKindOfClass:NSDictionary.class]&&[vd[@"summary_zh"] length])?vd[@"summary_zh"]:@"v4.0";
 [self filterAuthTables:nil];
}
-(void)batchClassifyOrdinary:(id)sender{
 NSDictionary *modes=[self collectAllCategoryModes];
 NSDictionary *p=[self dmCall:@{@"action":@"batchClassifyPreview",@"role":@"普通联系人",@"modes":modes}];
 if(![p[@"ok"] boolValue]){authStatusLbl.stringValue=p[@"message"]?:@"预览失败";return;}
 if([p[@"count"] integerValue]==0){authStatusLbl.stringValue=p[@"detail"]?:@"当前没有未分组的私聊联系人。";return;}
 NSAlert *a=[NSAlert new];
 a.messageText=[NSString stringWithFormat:@"将 %@ 位未分组私聊归入「普通联系人」？",p[@"count"]];
 a.informativeText=@"确认后这些联系人将按上方「普通联系人」的模式立即生效（已手动关闭的联系人不受影响）。";
 NSScrollView *sv=[[NSScrollView alloc]initWithFrame:NSMakeRect(0,0,430,130)];sv.hasVerticalScroller=YES;sv.borderType=NSBezelBorder;
 NSTextView *text=[[NSTextView alloc]initWithFrame:sv.contentView.bounds];text.editable=NO;text.font=[NSFont systemFontOfSize:13];text.string=p[@"detail"]?:@"";text.verticallyResizable=YES;text.textContainerInset=NSMakeSize(6,6);sv.documentView=text;a.accessoryView=sv;
 [a addButtonWithTitle:@"取消"];[a addButtonWithTitle:@"确认归类并生效"];
 if([a runModal]!=NSAlertSecondButtonReturn)return;
 NSDictionary *r=[self dmCall:@{@"action":@"batchClassifyApply",@"role":@"普通联系人",@"modes":modes,@"token":p[@"token"]?:@"",@"confirm":@YES,@"enable_gpt_confirmed":@YES}];
 if([r[@"ok"] boolValue])[self reloadAll:nil];
 authStatusLbl.stringValue=r[@"message"]?:@"操作未完成";
}
-(void)authorizeRoleModel:(id)sender{
 roleModel.enabled=NO;authStatusLbl.stringValue=@"请在弹出的 macOS 钥匙串窗口选「始终允许」，之后不再反复询问。";
 dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED,0),^{
  NSDictionary *r=[self dmCall:@{@"action":@"roleModel"}];
  dispatch_async(dispatch_get_main_queue(),^{self->roleModel.enabled=YES;self->authStatusLbl.stringValue=r[@"message"]?:@"请检查 GPT 状态";[self loadRoleSettings:NO];});
 });
}
-(void)applyRoles:(id)sender{[self saveRolesWithContact:nil];}
-(void)saveRolesWithContact:(NSDictionary*)contact{
 if(!roleApply.enabled){authStatusLbl.stringValue=@"权限未加载，请刷新。";return;}
 NSDictionary *modes=contact?(categoryModes?:[self collectAllCategoryModes]):[self collectAllCategoryModes];
 NSMutableDictionary *q=[@{@"action":@"unifiedAuthPreview",@"modes":modes,@"grant_duration":@"persistent"} mutableCopy];
 if(contact)q[@"edit"]=contact;
 NSDictionary *p=[self dmCall:q];
 if(![p[@"ok"] boolValue]||!p[@"token"]){authStatusLbl.stringValue=p[@"message"]?:@"统一授权预检失败";return;}
 NSMutableString *checkBuf=[NSMutableString string];
 NSArray *checks=[p[@"checks"] isKindOfClass:NSArray.class]?p[@"checks"]:@[];
 for(NSDictionary *ck in checks){
  BOOL ok=[ck[@"ok"] boolValue];
  [checkBuf appendFormat:@"%@ %@\n",ok?@"✓":@"⚠",ck[@"label"]?:@""];
 }
 if(checkBuf.length)[checkBuf appendString:@"\n"];
 [checkBuf appendString:p[@"detail"]?:@""];

 NSAlert *a=[NSAlert new];
 a.messageText=contact?[NSString stringWithFormat:@"统一授权确认 · 保存「%@」设置？",contact[@"name"]]:@"统一授权确认 · 保存联系人分组规则？";
 a.informativeText=@"确认后一次性完成身份核验、GPT 云端处理与低风险发送授权（金额/合同/隐私等高风险仍转人工审核；群聊不继承私聊权限）。";
 NSView *acc=[[NSView alloc]initWithFrame:NSMakeRect(0,0,470,214)];
 NSScrollView *sv=[[NSScrollView alloc]initWithFrame:NSMakeRect(0,36,470,178)];
 sv.hasVerticalScroller=YES;sv.borderType=NSBezelBorder;
 NSTextView *text=[[NSTextView alloc]initWithFrame:sv.contentView.bounds];
 text.editable=NO;text.font=[NSFont systemFontOfSize:12.5];text.string=checkBuf;text.verticallyResizable=YES;text.textContainerInset=NSMakeSize(6,6);
 sv.documentView=text;[acc addSubview:sv];
 NSTextField *dl=[NSTextField labelWithString:@"授权有效期："];dl.font=[NSFont systemFontOfSize:12 weight:NSFontWeightMedium];
 dl.frame=NSMakeRect(0,6,82,20);[acc addSubview:dl];
 NSPopUpButton *durPop=[[NSPopUpButton alloc]initWithFrame:NSMakeRect(84,2,386,26) pullsDown:NO];
 NSArray<NSNumber*> *durMins=@[@0,@10,@30,@60,@120,@240];
 [durPop addItemsWithTitles:@[
  @"长期有效（重启后自动保持授权与后台恢复）",
  @"仅本次有效 · 10 分钟（重启不自动恢复）",
  @"仅本次有效 · 30 分钟（重启不自动恢复）",
  @"仅本次有效 · 60 分钟（重启不自动恢复）",
  @"仅本次有效 · 2 小时（120 分钟，重启不自动恢复）",
  @"仅本次有效 · 4 小时（240 分钟，重启不自动恢复）"
 ]];
 // If editing a contact currently on a timed ('once') grant, pre-select closest matching timed duration!
 if(contact){
  NSDictionary *cd=contactDetails[[contact[@"person"] description]?:@""];
  if([cd[@"grant_status"] isEqual:@"timed"]){
   NSInteger rem=[cd[@"grant_remaining_min"] isKindOfClass:NSNumber.class]?[cd[@"grant_remaining_min"] integerValue]:60;
   NSInteger bestIdx=3; NSInteger bestDiff=99999;
   for(NSInteger di=1;di<(NSInteger)durMins.count;di++){
    NSInteger d=labs(rem-[durMins[di] integerValue]);
    if(d<bestDiff){bestDiff=d;bestIdx=di;}
   }
   [durPop selectItemAtIndex:bestIdx];
  }
 }
 [acc addSubview:durPop];
 a.accessoryView=acc;
 [a addButtonWithTitle:@"取消"];[a addButtonWithTitle:@"确认并应用"];
 if([a runModal]!=NSAlertSecondButtonReturn)return;

 NSInteger chosenIdx=MAX(0,MIN((NSInteger)durMins.count-1,durPop.indexOfSelectedItem));
 NSString *chosenDur=(chosenIdx>0)?@"once":@"persistent";
 if(chosenIdx>0){
  q[@"grant_duration"]=chosenDur;
  q[@"minutes"]=durMins[chosenIdx];
  NSDictionary *p2=[self dmCall:q];
  if(![p2[@"ok"] boolValue]||!p2[@"token"]){authStatusLbl.stringValue=p2[@"message"]?:@"刷新限时授权令牌失败";return;}
  p=p2;
 }
 q[@"action"]=@"unifiedAuthApply";
 q[@"token"]=p[@"token"];
 q[@"confirm"]=@YES;
 q[@"grant_duration"]=chosenDur;
 if(chosenIdx>0)q[@"minutes"]=durMins[chosenIdx];
 else [q removeObjectForKey:@"minutes"];
 q[@"enable_gpt_confirmed"]=@YES;
 NSDictionary *r=[self dmCall:q];
 if([r[@"ok"] boolValue]){
  [self reloadAll:nil];
  NSInteger actN=[r[@"actual_auto_count"] integerValue];
  NSInteger cfgN=[r[@"configured_auto_count"] integerValue];
  NSInteger errN=[r[@"auth_error_contacts"] integerValue];
  NSString *extra=errN>0?[NSString stringWithFormat:@"（实际运行 %ld/%ld 人 · 授权待处理 %ld 人）",(long)actN,(long)cfgN,(long)errN]:[NSString stringWithFormat:@"（实际运行 %ld/%ld 人）",(long)actN,(long)cfgN];
  authStatusLbl.stringValue=[NSString stringWithFormat:@"%@ %@",r[@"message"]?:@"已保存",extra];
 }else{
  authStatusLbl.stringValue=r[@"message"]?:@"未保存";
 }
}

-(void)saveStrategyLimits:(id)sender{
 NSArray *ttlVals=@[@60,@180,@300,@600,@900,@1800];
 NSArray *ctxCodes=@[@"current_only",@"recent_10",@"recent_20",@"recent_50"];
 NSInteger ti=MAX(0,MIN((NSInteger)ttlVals.count-1,ttlPop.indexOfSelectedItem));
 NSInteger ci=MAX(0,MIN((NSInteger)ctxCodes.count-1,ctxModePop.indexOfSelectedItem));
 NSDictionary *patch=@{
  @"auto_reply_ttl_sec":ttlVals[ti],
  @"countdown_sec":@(MAX(1,countdownField.integerValue?:10)),
  @"burst_wait_sec":@(MAX(1,burstField.integerValue?:5)),
  @"context_mode":ctxCodes[ci],
  @"reply_tone":tonePop.titleOfSelectedItem?:@"自然稳重",
  @"allow_group_processing":@(allowGroupChk.state==NSControlStateValueOn),
  @"group_only_when_at_self":@(groupAtOnlyChk.state==NSControlStateValueOn),
  @"allow_cross_room_context":@(crossRoomChk.state==NSControlStateValueOn),
  @"rate_limits":@{
   @"room_min_interval_sec":@(MAX(5,minIntField.integerValue?:60)),
   @"group_10m_max":@(MAX(1,grp10mField.integerValue?:2)),
   @"global_hour_max":@(MAX(1,hourMaxField.integerValue?:20)),
   @"global_day_max":@(MAX(1,dayMaxField.integerValue?:100))
  },
  @"cost_limits":@{
   @"daily_max_calls":@(MAX(1,dailyCallsField.integerValue?:100)),
   @"daily_budget_usd":@(MAX(0.1,dailyBudgetField.doubleValue?:5.0))
  }
 };
 NSData *jd=[NSJSONSerialization dataWithJSONObject:patch options:0 error:nil];
 NSString *js=[[NSString alloc]initWithData:jd encoding:NSUTF8StringEncoding]?:@"{}";
 NSDictionary *r=runReplyExecutionCLI(@[@"set-global-policy",@"--json",js]);
 stratStatusLbl.stringValue=[r[@"ok"] boolValue]?@"已保存有效期、倒计时、限频与成本预算配置（持久生效）":(r[@"error"]?:@"保存失败");
 [self reloadAll:nil];
}

-(void)reloadTasks:(id)sender{
 NSArray *stCodes=@[@"all",@"COUNTDOWN",@"SIMULATED",@"REVIEW_REQUIRED",@"BLOCKED",@"CANCELLED",@"EXPIRED",@"MANUAL_TAKEOVER",@"OUTCOME_UNKNOWN"];
 NSInteger si=taskStatePop.indexOfSelectedItem;
 NSString *st=(si>=0&&si<(NSInteger)stCodes.count)?stCodes[si]:@"all";
 NSDictionary *r=runReplyExecutionCLI(@[@"list-tasks",@"--state",st,@"--limit",@"100"]);
 taskRows=[r[@"tasks"] isKindOfClass:NSArray.class]?r[@"tasks"]:@[];
 NSDictionary *cdTask=nil;
 for(NSDictionary *t in taskRows){ if([t[@"state"] isEqual:@"COUNTDOWN"]){ cdTask=t; break; } }
 [self updateActiveCountdownBanner:cdTask];
 [tasksTable reloadData];
 if(taskRows.count){
  [tasksTable selectRowIndexes:[NSIndexSet indexSetWithIndex:0] byExtendingSelection:NO];
  [self updateTimelineForSelectedTask];
 }else{
  timelineView.string=@"当前筛选条件下暂无执行记录。";
 }
}

-(void)updateTimelineForSelectedTask{
 NSInteger row=tasksTable.selectedRow;
 if(row<0||row>=(NSInteger)taskRows.count)return;
 NSDictionary *tk=taskRows[row];
 NSDictionary *r=runReplyExecutionCLI(@[@"task-timeline",@"--task-id",tk[@"task_id"]?:@""]);
 if([r[@"ok"] boolValue]){
  NSMutableString *s=[NSMutableString string];
  [s appendFormat:@"任务编号：%@\n通道标识：%@\n",tk[@"task_id"]?:@"",[tk[@"is_simulated"] boolValue]?@"【模拟执行 · 非真实发送】":@"真实"];
  [s appendFormat:@"会话：%@（%@） · 联系人：%@\n",tk[@"room_title"]?:@"",[tk[@"room_kind"] isEqual:@"group"]?@"群聊":@"私聊",tk[@"contact_name"]?:@""];
  [s appendFormat:@"当前状态：%@（%@） · 风险：%@ · 实时资格：%@\n",tk[@"state_label"]?:@"",tk[@"state"]?:@"",tk[@"risk_level"]?:@"",tk[@"eligibility_status"]?:@""];
  if([tk[@"block_reason"] isEqual:@"rate_limit_room_10m"] && [tk[@"room_kind"] isEqual:@"direct"])[s appendString:@"当时转人工原因：旧版私聊次数上限（已取消）\n"];
  else if([tk[@"block_reason"] length])[s appendFormat:@"阻断/转人工原因：%@\n",tk[@"block_reason"]];
  if([tk[@"cancel_reason"] length])[s appendFormat:@"取消原因：%@\n",tk[@"cancel_reason"]];
  if([tk[@"draft_text_safe"] length])[s appendFormat:@"\n【脱敏草稿预览】\n%@\n",tk[@"draft_text_safe"]];
  [s appendFormat:@"\n【分步执行时间轴】\n%@\n",r[@"formatted_text"]?:@""];
  timelineView.string=s;
 }
}

-(void)cancelSelectedTask:(id)sender{
 NSInteger row=tasksTable.selectedRow;
 if(row<0||row>=(NSInteger)taskRows.count)return;
 NSDictionary *tk=taskRows[row];
 NSDictionary *r=runReplyExecutionCLI(@[@"cancel-task",@"--task-id",tk[@"task_id"]?:@""]);
 footerLbl.stringValue=[r[@"ok"] boolValue]?@"已取消选中任务并保留草稿与记录":(r[@"error"]?:@"无法取消");
 [self reloadAll:nil];
}

-(void)showDesensitizedDiag:(id)sender{
 NSDictionary *r=runReplyExecutionCLI(@[@"export-diagnostics"]);
 NSData *jd=[NSJSONSerialization dataWithJSONObject:(r?:@{}) options:NSJSONWritingPrettyPrinted error:nil];
 timelineView.string=[[NSString alloc]initWithData:jd encoding:NSUTF8StringEncoding]?:@"{}";
}

-(NSInteger)numberOfRowsInTableView:(NSTableView*)tv{
 if(tv==roomAuthTable)return filteredRooms.count;
 if(tv==contactAuthTable)return filteredContacts.count;
 if(tv==pendingReviewTable)return pendingReviewCards.count;
 if(tv==riskRulesTable)return riskRulesList.count;
 return taskRows.count;
}

-(id)tableView:(NSTableView*)tv objectValueForTableColumn:(NSTableColumn*)col row:(NSInteger)row{
 NSString *cid=col.identifier;
 if(tv==riskRulesTable){
  NSDictionary *it=riskRulesList[row];
  if([cid isEqual:@"enabled"])return [it[@"enabled"] boolValue]?@"✓ 启用":@"○ 关闭";
  if([cid isEqual:@"label"])return it[@"label"]?:@"";
  if([cid isEqual:@"count"])return [NSString stringWithFormat:@"%@",it[@"keyword_count"]?:@0];
  return [it[@"kind"] isEqual:@"low_allow"]?@"低风险放行":@"填入+弹窗";
 }
 if(tv==pendingReviewTable){
  NSDictionary *c=pendingReviewCards[row];
  if([cid isEqual:@"title"])return c[@"title"]?:@"";
  if([cid isEqual:@"reason"])return c[@"reason_zh"]?:@"";
  return c[@"stamp_str"]?:@"";
 }
 if(tv==roomAuthTable){
  NSDictionary *r=filteredRooms[row];
  if([cid isEqual:@"title"])return r[@"title"]?:@"";
  if([cid isEqual:@"kind"])return [r[@"room_kind"] isEqual:@"group"]?@"群聊":@"私聊";
  if([r[@"room_kind"] isEqual:@"group"]){
   NSDictionary *gd=groupDetails[[r[@"room_id"] stringValue]];
   if(gd[@"plain_status"])return gd[@"plain_status"];
  }
  return @{@"inherit_global":@"正常（按联系人设置）",@"listen_only":@"仅记录不回复",@"forbid_ai":@"禁止 AI 读取",@"allow_draft":@"允许草稿不代发",@"require_manual_review":@"仅人工审核",@"allow_low_risk_auto_reply":@"允许低风险自动回复",@"never_auto_reply":@"永不自动回复",@"temp_paused":@"临时暂停"}[r[@"mode"]?:@"inherit_global"]?:@"正常";
 }
 if(tv==contactAuthTable){
  NSDictionary *c=filteredContacts[row];
  NSString *pidKey=[c[@"person_id"] stringValue];
  NSDictionary *cd=contactDetails[pidKey];
  if([cid isEqual:@"name"])return c[@"name"]?:@"";
  if([cid isEqual:@"role"])return [c[@"explicit"] boolValue]?c[@"role"]:@"未分组";
  if([cid isEqual:@"cfg"])return cd[@"plain_setting"]?:(cd[@"configured_mode_label"]?:@"未开启");
  return cd[@"plain_status"]?:(cd[@"live_exec_label"]?:(roleLabels[pidKey]?:@"未开启"));
 }
 NSDictionary *t=taskRows[row];
 if([cid isEqual:@"tid"])return t[@"task_id"]?:@"";
 if([cid isEqual:@"room"])return t[@"room_title"]?:@"";
 if([cid isEqual:@"contact"])return t[@"contact_name"]?:@"";
 if([cid isEqual:@"risk"])return t[@"risk_level"]?:@"";
 if([cid isEqual:@"state"]){
  if([t[@"state"] isEqual:@"COUNTDOWN"]&&t[@"countdown_until_ts"]&&t[@"countdown_until_ts"]!=NSNull.null){
   double rem=MAX(0.0,[t[@"countdown_until_ts"] doubleValue]-[[NSDate date] timeIntervalSince1970]);
   return [NSString stringWithFormat:@"倒计时中 (%.0fs)",ceil(rem)];
  }
  return t[@"state_label"]?:@"";
 }
 return [t[@"is_simulated"] boolValue]?@"模拟":@"真实";
}

 -(void)tableViewSelectionDidChange:(NSNotification*)n{
 if(n.object==contactAuthTable && contactAuthTable.selectedRowIndexes.count>1){
  authStatusLbl.stringValue=[NSString stringWithFormat:@"已多选 %lu 位联系人（可点击下方「批量改分组 / 批量暂停 / 批量恢复」，按住 ⌘/⇧ 调整选择）",(unsigned long)contactAuthTable.selectedRowIndexes.count];
 }else if(n.object==contactAuthTable && contactAuthTable.selectedRow>=0 && contactAuthTable.selectedRow<(NSInteger)filteredContacts.count){
  NSDictionary *c=filteredContacts[contactAuthTable.selectedRow];
  NSString *cRole=[c[@"explicit"] boolValue]?(c[@"role"]?:@"普通联系人"):@"普通联系人";
  if([contactRolePop indexOfItemWithTitle:cRole]>=0)[contactRolePop selectItemWithTitle:cRole];
  else [contactRolePop selectItemAtIndex:0];
  NSString *pidKey=[c[@"person_id"] stringValue];
  NSString *mode=modeOverrides[pidKey]?:@"inherit";
  NSUInteger i=[@[@"inherit",@"off",@"listen",@"draft",@"natural"] indexOfObject:mode];
  [contactMode selectItemAtIndex:i==NSNotFound?0:i];
  NSDictionary *cd=contactDetails[pidKey];
  NSDictionary *blk=[cd[@"blocker"] isKindOfClass:NSDictionary.class]?cd[@"blocker"]:nil;
  if(blk){
   authStatusLbl.stringValue=[NSString stringWithFormat:@"当前暂停原因：%@（%@）",
    blk[@"reason"]?:@"",
    [blk[@"user_action_required"] boolValue]?([blk[@"action_hint"] length]?blk[@"action_hint"]:@"需要您操作"):@"后台会自动恢复"];
  }else if(cd){
   authStatusLbl.stringValue=[NSString stringWithFormat:@"选中「%@」：%@  |  状态：%@（下方可随时改分组或单独改模式）",
    c[@"name"]?:@"", cd[@"plain_setting"]?:@"未开启", cd[@"plain_status"]?:@"-"];
  }
 }
 if(n.object==roomAuthTable && roomAuthTable.selectedRow>=0 && roomAuthTable.selectedRow<(NSInteger)filteredRooms.count){
  NSDictionary *rm=filteredRooms[roomAuthTable.selectedRow];
  [roomModePop removeAllItems];
  [roomModePop addItemsWithTitles:@[@"自动回复（仅 @我 时）",@"自动回复（群内低风险）",@"人工审核（弹窗确认）",@"仅记录不回复",@"关闭（永不自动回复）",@"禁止 AI 读取",@"临时暂停"]];
  NSDictionary *gd=groupDetails[[rm[@"room_id"] stringValue]];
  NSString *gm=gd[@"mode"]?:@"listen";
  if([rm[@"mode"] isEqual:@"forbid_ai"])gm=@"forbid_ai";
  else if([rm[@"mode"] isEqual:@"temp_paused"])gm=@"temp_paused";
  NSUInteger gi=[@[@"at_auto",@"all_auto",@"draft",@"listen",@"off",@"forbid_ai",@"temp_paused"] indexOfObject:gm];
  [roomModePop selectItemAtIndex:gi==NSNotFound?3:gi];
  authStatusLbl.stringValue=[NSString stringWithFormat:@"选中群聊「%@」：%@（右侧下方可直接开启「仅 @我」或「群内低风险」自动回复）",
   rm[@"title"]?:@"", gd[@"plain_status"]?:@"仅记录不回复"];
 }
 if(n.object==pendingReviewTable)[self renderSelectedPendingReview];
 if(n.object==riskRulesTable)[self renderSelectedRiskRule];
 if(n.object==tasksTable)[self updateTimelineForSelectedTask];
}

-(BOOL)saveWindowScreenshotToPath:(NSString*)pngPath{
 [self.win displayIfNeeded];
 NSView *cv=self.win.contentView;
 if(!cv)return NO;
 NSBitmapImageRep *rep=[cv bitmapImageRepForCachingDisplayInRect:cv.bounds];
 if(!rep)return NO;
 [cv cacheDisplayInRect:cv.bounds toBitmapImageRep:rep];
 NSData *png=[rep representationUsingType:NSBitmapImageFileTypePNG properties:@{}];
 return png&&[png writeToFile:pngPath atomically:YES];
}

#import "desk_rules.inc"
-(BOOL)runAutoReplyControlCenterSmokeTest{
 [self reloadAll:nil];
 BOOL okBanner=([bannerLbl.stringValue containsString:@"真实自动发送：锁定关闭"]);
 BOOL okOverview=(statusSummaryView.string.length>40);
 BOOL okRealLocked=(![[globalModePop itemAtIndex:6] isEnabled]);
 // Save strategy + verify reload persistence
 [ttlPop selectItemAtIndex:3]; // 10 min
 countdownField.stringValue=@"12";
 [self saveStrategyLimits:nil];
 [self reloadAll:nil];
 BOOL okPersist=([countdownField.stringValue isEqual:@"12"]&&ttlPop.indexOfSelectedItem==3);
 // Restore default 5 min / 10s
 [ttlPop selectItemAtIndex:2];countdownField.stringValue=@"10";
 [self saveStrategyLimits:nil];
 // Test emergency stop + clear
 [self toggleEmergencyStop:nil];
 BOOL okStop=emergencyActive;
 [self toggleEmergencyStop:nil];
 BOOL okClear=!emergencyActive;
 // Check execution records tab
 tabSeg.selectedSegment=3;[advTabPop selectItemAtIndex:2];[self tabChanged:nil];
 BOOL okTasks=(taskRows.count>=1&&timelineView.string.length>20);
 BOOL allOK=okBanner&&okOverview&&okRealLocked&&okPersist&&okStop&&okClear&&okTasks;
 printf("auto_reply_cc_smoke okBanner=%d okOverview=%d okRealLocked=%d okPersist=%d okStop=%d okClear=%d okTasks=%d tasks=%lu\n",
        okBanner,okOverview,okRealLocked,okPersist,okStop,okClear,okTasks,(unsigned long)taskRows.count);fflush(stdout);
 return allOK;
}
@end
