// Phase 3 Round 3: Unified AI Context Inspector & Settings Panel (macOS Light/Dark native)
// Local read-only assembly via v4/ai_context.py (ZERO external AI calls until user explicitly confirms).

static NSString *aiContextScriptPath(void){
 NSString *env=NSProcessInfo.processInfo.environment[@"XINJIAN_V4_DIR"];
 if(env.length){
  NSString *p=[env stringByAppendingPathComponent:@"ai_context.py"];
  if([NSFileManager.defaultManager isReadableFileAtPath:p])return p;
  // When XINJIAN_V4_DIR is explicitly set (e.g. failure testing), do NOT silently fall back to fixed path!
  return p;
 }
 NSString *fixed=[NSHomeDirectory() stringByAppendingPathComponent:@"Library/Application Support/ReplyPilot/v4/ai_context.py"];
 if([NSFileManager.defaultManager isReadableFileAtPath:fixed])return fixed;
 return [[NSBundle.mainBundle.bundlePath stringByDeletingLastPathComponent] stringByAppendingPathComponent:@"ai_context.py"];
}

static NSDictionary *runAIContextCLI(NSArray<NSString*> *subArgs){
 NSString *script=aiContextScriptPath();
 if(![NSFileManager.defaultManager isReadableFileAtPath:script])return @{@"ok":@NO,@"error_code":@"engine_script_missing",@"error":[@"找不到统一上下文引擎 ai_context.py: " stringByAppendingString:script]};
 NSString *dbp=contactsDBPath();
 if(!dbp.length||![NSFileManager.defaultManager isReadableFileAtPath:dbp]){
  return @{@"ok":@NO,@"error_code":@"db_unavailable",@"error":@"统一数据库不可访问或外置磁盘已断开，已停止构建上下文（禁止创建空白库）"};
 }
 NSTask *task=[NSTask new];
 task.executableURL=[NSURL fileURLWithPath:contactsPythonPath()];
 NSMutableArray *args=[NSMutableArray arrayWithObjects:@"-B",script,@"--db",dbp,nil];
 [args addObjectsFromArray:subArgs];
 task.arguments=args;
 NSPipe *outPipe=[NSPipe pipe],*errPipe=[NSPipe pipe];
 task.standardOutput=outPipe;task.standardError=errPipe;
 NSError *err=nil;
 if(![task launchAndReturnError:&err])return @{@"ok":@NO,@"error_code":@"engine_launch_failed",@"error":err.localizedDescription?:@"无法启动 python3"};
 __block NSData *outData=nil,*errData=nil;
 dispatch_group_t grp=dispatch_group_create();
 dispatch_queue_t ioq=dispatch_get_global_queue(QOS_CLASS_USER_INITIATED,0);
 dispatch_group_async(grp,ioq,^{outData=[outPipe.fileHandleForReading readDataToEndOfFile];});
 dispatch_group_async(grp,ioq,^{errData=[errPipe.fileHandleForReading readDataToEndOfFile];});
 int timeoutSec=12;
 NSString *tEnv=NSProcessInfo.processInfo.environment[@"XINJIAN_AI_TIMEOUT_SEC"];
 if(tEnv.length&&[tEnv intValue]>0)timeoutSec=[tEnv intValue];
 if(dispatch_group_wait(grp,dispatch_time(DISPATCH_TIME_NOW,(int64_t)(timeoutSec*NSEC_PER_SEC)))!=0){
  if(task.isRunning)[task terminate];
  return @{@"ok":@NO,@"error_code":@"engine_timeout",@"error":@"统一上下文引擎超时，已阻断模型请求并保留原草稿"};
 }
 [task waitUntilExit];
 if(outData.length){
  NSDictionary *parsed=[NSJSONSerialization JSONObjectWithData:outData options:0 error:nil];
  if([parsed isKindOfClass:NSDictionary.class])return parsed;
  return @{@"ok":@NO,@"error_code":@"engine_invalid_json",@"error":@"上下文引擎返回非有效 JSON，已阻断模型请求"};
 }
 NSString *es=[[NSString alloc]initWithData:errData encoding:NSUTF8StringEncoding]?:@"未知错误";
 return @{@"ok":@NO,@"error_code":@"engine_failed",@"error":trim(es)};
}

@protocol AIPanelJumpDelegate<NSObject>
-(void)aiPanelRequestJumpToRoomID:(NSNumber*)roomID eventID:(NSNumber*)eventID;
@end

@interface AIPanelController:NSObject<NSTableViewDataSource,NSTableViewDelegate>
@property (nonatomic,strong) NSWindow *win;
@property (nonatomic,strong) NSDictionary *lastBundle;
@property (nonatomic,copy) NSArray *previewArgs;
@property (nonatomic,copy) NSString *previewForm;
@property (nonatomic,weak) id<AIPanelJumpDelegate> jumpDelegate;
-(void)showForRoomID:(NSNumber*)roomID personID:(NSNumber*)personID mode:(NSString*)mode depth:(NSInteger)depth timeRange:(NSString*)timeRange crossRoom:(BOOL)crossRoom desensitize:(BOOL)desensitize roleStyle:(NSString*)roleStyle filterPersonID:(NSNumber*)filterPersonID filterIdentityID:(NSNumber*)filterIdentityID;
-(void)reloadBundle;
-(NSDictionary*)currentOptionsSnapshot;
-(NSNumber*)currentRoomID;
-(NSArray<NSNumber*>*)currentExcludedEventIDs;
-(NSString*)currentExcludedEventIDsCSV;
-(BOOL)captureScreenshotToPath:(NSString*)pngPath;
-(BOOL)runPanelSmokeTestWithRoomID:(NSNumber*)roomID personID:(NSNumber*)personID;
@end

@implementation AIPanelController {
 NSNumber *curRoomID,*curPersonID,*curFilterPersonID,*curFilterIdentityID;
 NSString *curRoleStyle;
 NSPopUpButton *modePop,*depthPop,*timePop;
 NSTextField *customDepthField,*tokenBudgetField;
 NSButton *crossRoomChk,*desensitizeChk,*incSelfChk,*incLinkedSelfChk,*incUncertainTimeChk;
 NSButton *srcRoomsBtn,*excludeRowBtn,*resetExclBtn,*jumpRowBtn,*saveGlobalBtn,*saveContactBtn;
 NSSegmentedControl *tabSeg;
 NSTextField *summaryLbl,*signalsLbl,*footerLbl;
 NSTabView *tabs;
 NSTabViewItem *incTab,*excTab,*payTab;
 NSTableView *incTable,*excTable;
 NSTextView *payloadView;
 NSArray *incRows,*excRows;
 NSMutableSet<NSNumber*> *manualExcludedEventIDs;
 NSArray<NSNumber*> *selectedSourceRoomIDs;
}

-(instancetype)init{
 if(!(self=[super init]))return nil;
 incRows=@[];excRows=@[];curRoleStyle=@"客户 · 诚恳简洁";
 manualExcludedEventIDs=[NSMutableSet set];
 selectedSourceRoomIDs=nil;
 [self buildWindow];
 return self;
}

-(NSTableView*)mkTableWithCols:(NSArray<NSArray*>*)cols frame:(NSRect)fr parent:(NSView*)p{
 NSScrollView *sv=[[NSScrollView alloc]initWithFrame:fr];
 sv.hasVerticalScroller=YES;sv.borderType=NSBezelBorder;
 sv.autoresizingMask=NSViewWidthSizable|NSViewHeightSizable;
 NSTableView *tv=[[NSTableView alloc]initWithFrame:sv.bounds];
 tv.usesAlternatingRowBackgroundColors=YES;tv.rowHeight=24;
 for(NSArray *spec in cols){
  NSTableColumn *tc=[[NSTableColumn alloc]initWithIdentifier:spec[0]];
  tc.title=spec[1];tc.width=[spec[2] doubleValue];
  [tv addTableColumn:tc];
 }
 tv.delegate=self;tv.dataSource=self;
 sv.documentView=tv;[p addSubview:sv];
 return tv;
}

-(void)buildWindow{
 self.win=[[NSWindow alloc]initWithContentRect:NSMakeRect(0,0,960,670)
                                     styleMask:NSWindowStyleMaskTitled|NSWindowStyleMaskClosable|NSWindowStyleMaskResizable
                                       backing:NSBackingStoreBuffered defer:NO];
 self.win.minSize=NSMakeSize(820,560);
 self.win.title=@"AI 联合分析与上下文审核（本地只读预览 · Build 4025）";
 self.win.releasedWhenClosed=NO;
 ThemedView *root=[[ThemedView alloc]initWithFrame:NSMakeRect(0,0,960,670)];
 root.wantsLayer=YES;root.bgColor=xjBgCanvas();
 self.win.contentView=root;

 // Row 1: Mode, Depth, Custom Depth, Time Range, Token Budget, Reload
 modePop=[[NSPopUpButton alloc]initWithFrame:NSMakeRect(16,628,192,28) pullsDown:NO];
 [modePop addItemsWithTitles:@[@"对外回复起草",@"跨会话联合分析（只读）",@"仅当前来信",@"当前会话分析",@"当前成员分析"]];
 modePop.target=self;modePop.action=@selector(controlsChanged:);
 modePop.autoresizingMask=NSViewMinYMargin;[root addSubview:modePop];

 depthPop=[[NSPopUpButton alloc]initWithFrame:NSMakeRect(216,628,118,28) pullsDown:NO];
 [depthPop addItemsWithTitles:@[@"0条(仅来信)",@"近 3 条",@"近 5 条",@"近 10 条",@"近 20 条",@"近 50 条",@"近 100 条",@"自定义条数"]];
 depthPop.target=self;depthPop.action=@selector(depthPopChanged:);
 depthPop.autoresizingMask=NSViewMinYMargin;[root addSubview:depthPop];

 customDepthField=[NSTextField textFieldWithString:@""];
 customDepthField.placeholderString=@"自定义";
 customDepthField.frame=NSMakeRect(340,630,62,24);
 customDepthField.target=self;customDepthField.action=@selector(controlsChanged:);
 customDepthField.autoresizingMask=NSViewMinYMargin;[root addSubview:customDepthField];

 timePop=[[NSPopUpButton alloc]initWithFrame:NSMakeRect(410,628,108,28) pullsDown:NO];
 [timePop addItemsWithTitles:@[@"不限时间",@"今天",@"近 7 天",@"近 30 天",@"近 90 天"]];
 timePop.target=self;timePop.action=@selector(controlsChanged:);
 timePop.autoresizingMask=NSViewMinYMargin;[root addSubview:timePop];

 NSTextField *tbLbl=[NSTextField labelWithString:@"Token上限:"];
 tbLbl.font=[NSFont systemFontOfSize:11];tbLbl.textColor=xjTextSecondary();
 tbLbl.frame=NSMakeRect(526,634,62,16);tbLbl.autoresizingMask=NSViewMinYMargin;[root addSubview:tbLbl];

 tokenBudgetField=[NSTextField textFieldWithString:@"4000"];
 tokenBudgetField.frame=NSMakeRect(590,630,64,24);
 tokenBudgetField.target=self;tokenBudgetField.action=@selector(controlsChanged:);
 tokenBudgetField.autoresizingMask=NSViewMinYMargin;[root addSubview:tokenBudgetField];

 srcRoomsBtn=[NSButton buttonWithTitle:@"来源会话…" target:self action:@selector(pickSourceRooms:)];
 srcRoomsBtn.frame=NSMakeRect(662,628,92,28);srcRoomsBtn.autoresizingMask=NSViewMinYMargin;[root addSubview:srcRoomsBtn];

 NSButton *refBtn=[NSButton buttonWithTitle:@"重新检索" target:self action:@selector(controlsChanged:)];
 refBtn.frame=NSMakeRect(850,628,94,28);refBtn.autoresizingMask=NSViewMinXMargin|NSViewMinYMargin;[root addSubview:refBtn];

 // Row 2: Fine-grained P1-05 privacy & self/time controls + Save Prefs
 crossRoomChk=[NSButton checkboxWithTitle:@"跨会话检索" target:self action:@selector(controlsChanged:)];
 crossRoomChk.frame=NSMakeRect(16,598,92,22);crossRoomChk.autoresizingMask=NSViewMinYMargin;[root addSubview:crossRoomChk];

 desensitizeChk=[NSButton checkboxWithTitle:@"脱敏发送" target:self action:@selector(controlsChanged:)];
 desensitizeChk.state=NSControlStateValueOn;
 desensitizeChk.frame=NSMakeRect(112,598,82,22);desensitizeChk.autoresizingMask=NSViewMinYMargin;[root addSubview:desensitizeChk];

 incSelfChk=[NSButton checkboxWithTitle:@"含本人消息" target:self action:@selector(controlsChanged:)];
 incSelfChk.state=NSControlStateValueOn;
 incSelfChk.frame=NSMakeRect(198,598,92,22);incSelfChk.autoresizingMask=NSViewMinYMargin;[root addSubview:incSelfChk];

 incLinkedSelfChk=[NSButton checkboxWithTitle:@"含关联本人回复" target:self action:@selector(controlsChanged:)];
 incLinkedSelfChk.state=NSControlStateValueOn;
 incLinkedSelfChk.frame=NSMakeRect(294,598,118,22);incLinkedSelfChk.autoresizingMask=NSViewMinYMargin;[root addSubview:incLinkedSelfChk];

 incUncertainTimeChk=[NSButton checkboxWithTitle:@"时间不确定也纳入" target:self action:@selector(controlsChanged:)];
 incUncertainTimeChk.state=NSControlStateValueOff;
 incUncertainTimeChk.frame=NSMakeRect(416,598,132,22);incUncertainTimeChk.autoresizingMask=NSViewMinYMargin;[root addSubview:incUncertainTimeChk];

 saveGlobalBtn=[NSButton buttonWithTitle:@"存为全局默认" target:self action:@selector(saveGlobalPrefs:)];
 saveGlobalBtn.frame=NSMakeRect(710,596,108,26);saveGlobalBtn.autoresizingMask=NSViewMinXMargin|NSViewMinYMargin;[root addSubview:saveGlobalBtn];

 saveContactBtn=[NSButton buttonWithTitle:@"存为联系人配置" target:self action:@selector(saveContactPrefs:)];
 saveContactBtn.frame=NSMakeRect(824,596,120,26);saveContactBtn.autoresizingMask=NSViewMinXMargin|NSViewMinYMargin;[root addSubview:saveContactBtn];

 summaryLbl=[NSTextField labelWithString:@""];
 summaryLbl.font=[NSFont systemFontOfSize:12 weight:NSFontWeightMedium];summaryLbl.textColor=xjTextPrimary();
 summaryLbl.frame=NSMakeRect(16,568,928,20);summaryLbl.autoresizingMask=NSViewWidthSizable|NSViewMinYMargin;[root addSubview:summaryLbl];

 signalsLbl=[NSTextField wrappingLabelWithString:@""];
 signalsLbl.font=[NSFont systemFontOfSize:11];signalsLbl.textColor=xjDynColor(0xc16b36,0xf0a05f);
 signalsLbl.frame=NSMakeRect(16,522,928,44);signalsLbl.autoresizingMask=NSViewWidthSizable|NSViewMinYMargin;[root addSubview:signalsLbl];

 tabSeg=[NSSegmentedControl segmentedControlWithLabels:@[@"实际入选内容 (0)",@"排除内容及原因 (0)",@"最终脱敏请求预览"] trackingMode:NSSegmentSwitchTrackingSelectOne target:self action:@selector(tabSegChanged:)];
 tabSeg.selectedSegment=0;
 tabSeg.frame=NSMakeRect(16,488,520,28);tabSeg.autoresizingMask=NSViewMinYMargin;[root addSubview:tabSeg];

 // Row actions for selected included item: exclude single message / restore / jump to original room
 excludeRowBtn=[NSButton buttonWithTitle:@"取消引用选中行" target:self action:@selector(excludeSelectedRow:)];
 excludeRowBtn.frame=NSMakeRect(548,488,122,28);excludeRowBtn.autoresizingMask=NSViewMinXMargin|NSViewMinYMargin;[root addSubview:excludeRowBtn];

 resetExclBtn=[NSButton buttonWithTitle:@"恢复排除" target:self action:@selector(resetManualExclusions:)];
 resetExclBtn.frame=NSMakeRect(676,488,88,28);resetExclBtn.autoresizingMask=NSViewMinXMargin|NSViewMinYMargin;[root addSubview:resetExclBtn];

 jumpRowBtn=[NSButton buttonWithTitle:@"跳转原会话位置 →" target:self action:@selector(jumpToSelectedRow:)];
 jumpRowBtn.frame=NSMakeRect(770,488,174,28);jumpRowBtn.autoresizingMask=NSViewMinXMargin|NSViewMinYMargin;[root addSubview:jumpRowBtn];

 tabs=[[NSTabView alloc]initWithFrame:NSMakeRect(16,42,928,440)];
 tabs.tabViewType=NSNoTabsNoBorder;
 tabs.autoresizingMask=NSViewWidthSizable|NSViewHeightSizable;[root addSubview:tabs];

 incTab=[[NSTabViewItem alloc]initWithIdentifier:@"inc"];incTab.label=@"实际入选内容 (0)";
 NSView *vInc=[[NSView alloc]initWithFrame:NSMakeRect(0,0,928,440)];
 incTable=[self mkTableWithCols:@[@[@"room",@"来源会话",@130],@[@"who",@"发言人",@90],@[@"time",@"时间/可信度",@115],@[@"body",@"脱敏后内容",@380],@[@"reason",@"入选依据",@195]] frame:NSMakeRect(0,0,928,440) parent:vInc];
 incTab.view=vInc;[tabs addTabViewItem:incTab];

 excTab=[[NSTabViewItem alloc]initWithIdentifier:@"exc"];excTab.label=@"排除内容及原因 (0)";
 NSView *vExc=[[NSView alloc]initWithFrame:NSMakeRect(0,0,928,440)];
 excTable=[self mkTableWithCols:@[@[@"room",@"来源会话",@130],@[@"who",@"发言人",@90],@[@"time",@"时间",@85],@[@"preview",@"脱敏摘要",@300],@[@"reason",@"排除原因",@305]] frame:NSMakeRect(0,0,928,440) parent:vExc];
 excTab.view=vExc;[tabs addTabViewItem:excTab];

 payTab=[[NSTabViewItem alloc]initWithIdentifier:@"pay"];payTab.label=@"最终脱敏请求预览";
 NSView *vPay=[[NSView alloc]initWithFrame:NSMakeRect(0,0,928,440)];
 NSScrollView *ps=[NSTextView scrollableTextView];ps.frame=NSMakeRect(0,0,928,440);ps.autoresizingMask=NSViewWidthSizable|NSViewHeightSizable;
 payloadView=ps.documentView;payloadView.editable=NO;payloadView.font=[NSFont monospacedSystemFontOfSize:12 weight:NSFontWeightRegular];
 [vPay addSubview:ps];payTab.view=vPay;[tabs addTabViewItem:payTab];

 footerLbl=[NSTextField labelWithString:@"本地只读审核不联网；验证码/密码/密钥强制拦截；群回复严禁引入私聊及其他群；所有预览与生成共享统一任务快照。"];
 footerLbl.font=[NSFont systemFontOfSize:11];footerLbl.textColor=xjTextSecondary();
 footerLbl.frame=NSMakeRect(16,14,928,18);footerLbl.autoresizingMask=NSViewWidthSizable;[root addSubview:footerLbl];
}

-(NSString*)selectedModeCode{
 NSArray *modes=@[@"reply_draft",@"joint_analysis",@"current_only",@"room_analysis",@"member_analysis"];
 NSInteger i=modePop.indexOfSelectedItem;
 return (i>=0&&i<(NSInteger)modes.count)?modes[i]:@"reply_draft";
}

-(NSInteger)selectedDepthValue{
 NSArray *vals=@[@0,@3,@5,@10,@20,@50,@100];
 NSInteger i=depthPop.indexOfSelectedItem;
 if(i==(NSInteger)vals.count){
  NSInteger cv=[customDepthField.stringValue integerValue];
  return MAX(0,MIN(500,cv));
 }
 return (i>=0&&i<(NSInteger)vals.count)?[vals[i] integerValue]:0;
}

-(NSString*)selectedTimeRangeCode{
 NSArray *codes=@[@"all",@"today",@"7d",@"30d",@"90d"];
 NSInteger i=timePop.indexOfSelectedItem;
 return (i>=0&&i<(NSInteger)codes.count)?codes[i]:@"all";
}

-(NSInteger)selectedTokenBudget{
 NSInteger b=[tokenBudgetField.stringValue integerValue];
 return (b>=256&&b<=64000)?b:4000;
}

-(NSDictionary*)currentOptionsSnapshot{
 NSMutableDictionary *d=[NSMutableDictionary dictionaryWithDictionary:@{
  @"mode":[self selectedModeCode],
  @"depth":@([self selectedDepthValue]),
  @"time_range":[self selectedTimeRangeCode],
  @"cross_room":@(crossRoomChk.state==NSControlStateValueOn),
  @"desensitize":@(desensitizeChk.state==NSControlStateValueOn),
  @"include_self_messages":@(incSelfChk.state==NSControlStateValueOn),
  @"include_linked_self":@(incLinkedSelfChk.state==NSControlStateValueOn),
  @"include_uncertain_time":@(incUncertainTimeChk.state==NSControlStateValueOn),
  @"token_budget":@([self selectedTokenBudget]),
 }];
 if(selectedSourceRoomIDs)d[@"source_room_ids"]=selectedSourceRoomIDs;
 if(manualExcludedEventIDs.count)d[@"exclude_event_ids"]=manualExcludedEventIDs.allObjects;
 return d;
}
-(NSNumber*)currentRoomID{return curRoomID;}
-(NSArray<NSNumber*>*)currentExcludedEventIDs{return manualExcludedEventIDs.allObjects;}
-(NSString*)currentExcludedEventIDsCSV{
 if(!manualExcludedEventIDs.count)return @"";
 NSMutableArray *ss=[NSMutableArray array];
 for(NSNumber *n in [manualExcludedEventIDs.allObjects sortedArrayUsingSelector:@selector(compare:)])[ss addObject:n.stringValue];
 return [ss componentsJoinedByString:@","];
}

-(void)depthPopChanged:(id)sender{
 if(depthPop.indexOfSelectedItem==7&&!customDepthField.stringValue.length)customDepthField.stringValue=@"15";
 [self reloadBundle];
}

-(void)showForRoomID:(NSNumber*)roomID personID:(NSNumber*)personID mode:(NSString*)mode depth:(NSInteger)depth timeRange:(NSString*)timeRange crossRoom:(BOOL)crossRoom desensitize:(BOOL)desensitize roleStyle:(NSString*)roleStyle filterPersonID:(NSNumber*)filterPersonID filterIdentityID:(NSNumber*)filterIdentityID{
 curRoomID=roomID;curPersonID=personID;curFilterPersonID=filterPersonID;curFilterIdentityID=filterIdentityID;
 curRoleStyle=roleStyle.length?roleStyle:@"客户 · 诚恳简洁";
 [manualExcludedEventIDs removeAllObjects];
 selectedSourceRoomIDs=nil;

 // Load persisted preferences if available (global -> contact override)
 NSMutableArray *pArgs=[NSMutableArray arrayWithObject:@"get-prefs"];
 if(personID){[pArgs addObject:@"--person"];[pArgs addObject:personID.stringValue];}
 NSDictionary *pr=runAIContextCLI(pArgs);
 NSDictionary *cfg=[pr[@"ok"] boolValue]&&[pr[@"config"] isKindOfClass:NSDictionary.class]?pr[@"config"]:nil;
 if(cfg){
  incSelfChk.state=[cfg[@"include_self_messages"] respondsToSelector:@selector(boolValue)]?([cfg[@"include_self_messages"] boolValue]?NSControlStateValueOn:NSControlStateValueOff):NSControlStateValueOn;
  incLinkedSelfChk.state=[cfg[@"include_linked_self"] respondsToSelector:@selector(boolValue)]?([cfg[@"include_linked_self"] boolValue]?NSControlStateValueOn:NSControlStateValueOff):NSControlStateValueOn;
  incUncertainTimeChk.state=[cfg[@"include_uncertain_time"] boolValue]?NSControlStateValueOn:NSControlStateValueOff;
  if([cfg[@"token_budget"] integerValue]>=256)tokenBudgetField.stringValue=[cfg[@"token_budget"] stringValue];
 }

 NSArray *modes=@[@"reply_draft",@"joint_analysis",@"current_only",@"room_analysis",@"member_analysis"];
 NSUInteger mi=[modes indexOfObject:(mode?:@"reply_draft")];
 [modePop selectItemAtIndex:(mi==NSNotFound?0:mi)];

 NSArray *dvals=@[@0,@3,@5,@10,@20,@50,@100];
 NSUInteger di=[dvals indexOfObject:@(depth)];
 if(di==NSNotFound){[depthPop selectItemAtIndex:7];customDepthField.stringValue=@(depth).stringValue;}
 else {[depthPop selectItemAtIndex:di];customDepthField.stringValue=@"";}

 NSArray *tcodes=@[@"all",@"today",@"7d",@"30d",@"90d"];
 NSUInteger ti=[tcodes indexOfObject:(timeRange?:@"all")];
 [timePop selectItemAtIndex:(ti==NSNotFound?0:ti)];

 crossRoomChk.state=crossRoom?NSControlStateValueOn:NSControlStateValueOff;
 desensitizeChk.state=desensitize?NSControlStateValueOn:NSControlStateValueOff;
 saveContactBtn.enabled=(personID!=nil);
 [self reloadBundle];
 [self.win center];
 [self.win makeKeyAndOrderFront:nil];
}

-(void)tabSegChanged:(id)sender{
 NSInteger i=tabSeg.selectedSegment;
 if(i>=0&&i<3)[tabs selectTabViewItemAtIndex:i];
}
-(void)controlsChanged:(id)sender{[self reloadBundle];}

-(void)excludeSelectedRow:(id)sender{
 NSInteger r=incTable.selectedRow;
 if(r<0||r>=(NSInteger)incRows.count)return;
 NSNumber *eid=incRows[r][@"event_id"];
 if([eid isKindOfClass:NSNumber.class]){[manualExcludedEventIDs addObject:eid];[self reloadBundle];}
}
-(void)resetManualExclusions:(id)sender{
 [manualExcludedEventIDs removeAllObjects];
 selectedSourceRoomIDs=nil;
 [self reloadBundle];
}
-(void)jumpToSelectedRow:(id)sender{
 NSInteger tabIdx=tabSeg.selectedSegment;
 NSArray *arr=(tabIdx==1)?excRows:incRows;
 NSTableView *tv=(tabIdx==1)?excTable:incTable;
 NSInteger r=tv.selectedRow;
 if(r<0||r>=(NSInteger)arr.count)return;
 NSNumber *rid=arr[r][@"room_id"],*eid=arr[r][@"event_id"];
 if(rid&&eid&&[self.jumpDelegate respondsToSelector:@selector(aiPanelRequestJumpToRoomID:eventID:)]){
  [self.jumpDelegate aiPanelRequestJumpToRoomID:rid eventID:eid];
 }
}
-(void)pickSourceRooms:(id)sender{
 NSDictionary *res=runContactsCLI(@[@"list-rooms"]);
 NSArray *rooms=[res[@"ok"] boolValue]&&[res[@"rooms"] isKindOfClass:NSArray.class]?res[@"rooms"]:@[];
 if(!rooms.count)return;
 NSAlert *a=[NSAlert new];
 a.messageText=@"手动勾选允许参考的来源会话";
 a.informativeText=@"仅在已核实联系人且当前模式允许跨会话时生效；群聊对外回复始终强制隔离。";
 NSScrollView *sv=[[NSScrollView alloc]initWithFrame:NSMakeRect(0,0,360,220)];
 sv.hasVerticalScroller=YES;
 NSView *doc=[[NSView alloc]initWithFrame:NSMakeRect(0,0,340,MAX(220,rooms.count*24+12))];
 NSMutableArray<NSButton*> *chks=[NSMutableArray array];
 CGFloat y=doc.frame.size.height-28;
 for(NSDictionary *rm in rooms){
  NSNumber *rid=rm[@"room_id"]?:rm[@"id"];
  NSString *t=[NSString stringWithFormat:@"[%@] %@ (#%@)",rm[@"kind"]?:@"会话",rm[@"title"]?:@"",rid];
  NSButton *cb=[NSButton checkboxWithTitle:t target:nil action:NULL];
  cb.tag=[rid integerValue];
  cb.state=(!selectedSourceRoomIDs||[selectedSourceRoomIDs containsObject:rid])?NSControlStateValueOn:NSControlStateValueOff;
  cb.frame=NSMakeRect(8,y,324,20);
  [doc addSubview:cb];[chks addObject:cb];y-=24;
 }
 sv.documentView=doc;a.accessoryView=sv;
 [a addButtonWithTitle:@"应用范围"];[a addButtonWithTitle:@"全部允许"];[a addButtonWithTitle:@"取消"];
 NSModalResponse resp=[a runModal];
 if(resp==NSAlertFirstButtonReturn){
  NSMutableArray *picked=[NSMutableArray array];
  for(NSButton *cb in chks)if(cb.state==NSControlStateValueOn)[picked addObject:@(cb.tag)];
  selectedSourceRoomIDs=picked;
  [self reloadBundle];
 }else if(resp==NSAlertSecondButtonReturn){
  selectedSourceRoomIDs=nil;
  [self reloadBundle];
 }
}
-(void)savePrefsForPerson:(NSNumber*)pid{
 NSDictionary *snap=[self currentOptionsSnapshot];
 NSData *jd=[NSJSONSerialization dataWithJSONObject:snap options:0 error:nil];
 NSString *js=[[NSString alloc]initWithData:jd encoding:NSUTF8StringEncoding]?:@"{}";
 NSMutableArray *args=[NSMutableArray arrayWithObjects:@"save-prefs",@"--config-json",js,nil];
 if(pid){[args addObject:@"--person"];[args addObject:pid.stringValue];}
 NSDictionary *res=runAIContextCLI(args);
 footerLbl.stringValue=[res[@"ok"] boolValue]?(pid?@"已保存该联系人独立上下文配置（重启持久化）":@"已保存全局默认上下文配置（重启持久化）"):[@"保存配置失败：" stringByAppendingString:res[@"error"]?:@""];
}
-(void)saveGlobalPrefs:(id)sender{[self savePrefsForPerson:nil];}
-(void)saveContactPrefs:(id)sender{if(curPersonID)[self savePrefsForPerson:curPersonID];}

-(void)reloadBundle{
 NSString *mode=[self selectedModeCode];
 NSMutableArray *args=[NSMutableArray arrayWithObjects:@"assemble",@"--mode",mode,@"--depth",@([self selectedDepthValue]).stringValue,@"--time-range",[self selectedTimeRangeCode],@"--role",curRoleStyle,@"--token-budget",@([self selectedTokenBudget]).stringValue,nil];
 if(curRoomID){[args addObject:@"--room-id"];[args addObject:curRoomID.stringValue];}
 if(curPersonID){[args addObject:@"--person"];[args addObject:curPersonID.stringValue];}
 if(curFilterPersonID){[args addObject:@"--filter-person"];[args addObject:curFilterPersonID.stringValue];}
 else if(curFilterIdentityID){[args addObject:@"--filter-identity"];[args addObject:curFilterIdentityID.stringValue];}
 if(crossRoomChk.state==NSControlStateValueOn)[args addObject:@"--cross-room"];
 if(desensitizeChk.state!=NSControlStateValueOn)[args addObject:@"--no-desensitize"];
 if(incSelfChk.state!=NSControlStateValueOn)[args addObject:@"--no-self"];
 if(incLinkedSelfChk.state!=NSControlStateValueOn)[args addObject:@"--no-linked-self"];
 if(incUncertainTimeChk.state==NSControlStateValueOn)[args addObject:@"--include-uncertain-time"];
 if(selectedSourceRoomIDs){
  NSMutableArray *ss=[NSMutableArray array];for(NSNumber *n in selectedSourceRoomIDs)[ss addObject:n.stringValue];
  [args addObject:@"--source-rooms"];[args addObject:[ss componentsJoinedByString:@","]];
 }
 if(manualExcludedEventIDs.count){
  NSMutableArray *es=[NSMutableArray array];for(NSNumber *n in manualExcludedEventIDs)[es addObject:n.stringValue];
  [args addObject:@"--exclude-events"];[args addObject:[es componentsJoinedByString:@","]];
 }

 self.previewArgs=[args copy];
 NSDictionary *res=runAIContextCLI(args);
 self.lastBundle=res;
 if(![res[@"ok"] boolValue]){
  summaryLbl.stringValue=[@"上下文构建受阻（未放行外部请求）：" stringByAppendingString:res[@"error"]?:@"未知错误"];
  signalsLbl.stringValue=@"⛔ 统一上下文引擎未通过校验，禁止退回旧版逻辑，外部模型请求次数将保持为 0。";
  incRows=@[];excRows=@[];[incTable reloadData];[excTable reloadData];payloadView.string=@"";
  [tabSeg setLabel:@"实际入选内容 (0)" forSegment:0];[tabSeg setLabel:@"排除内容及原因 (0)" forSegment:1];
  return;
 }
 incRows=[res[@"included"] isKindOfClass:NSArray.class]?res[@"included"]:@[];
 excRows=[res[@"excluded"] isKindOfClass:NSArray.class]?res[@"excluded"]:@[];
 NSInteger excTotal=[res[@"excluded_total"] respondsToSelector:@selector(integerValue)]?[res[@"excluded_total"] integerValue]:(NSInteger)excRows.count;
 incTab.label=[NSString stringWithFormat:@"实际入选内容 (%lu)",(unsigned long)incRows.count];
 excTab.label=[NSString stringWithFormat:@"排除内容及原因 (%ld)",(long)excTotal];
 [tabSeg setLabel:incTab.label forSegment:0];
 [tabSeg setLabel:excTab.label forSegment:1];
 [incTable reloadData];[excTable reloadData];

 NSDictionary *rm=res[@"room"]?:@{};
 NSDictionary *ct=[res[@"contact"] isKindOfClass:NSDictionary.class]?res[@"contact"]:nil;
 NSDictionary *opts=res[@"options"]?:@{};
 NSDictionary *pl=res[@"payload"]?:@{};
 NSDictionary *gaps=rm[@"sync_gaps"]?:@{};
 BOOL isGroupReply=([mode isEqual:@"reply_draft"]&&[rm[@"kind"] isEqual:@"group"]);
 BOOL canCross=!(isGroupReply||[mode isEqual:@"current_only"]||[mode isEqual:@"room_analysis"]||[mode isEqual:@"member_analysis"]);
 crossRoomChk.enabled=canCross;
 if(!canCross)crossRoomChk.state=NSControlStateValueOff;

 NSString *ctStr=ct?[NSString stringWithFormat:@"联系人：%@（%@）",ct[@"display_name"]?:@"",[res[@"contact_verified"] boolValue]?@"已核实":@"未核实/待复核"]:@"未绑定单一联系人";
 NSString *crStr=[opts[@"cross_room_effective"] boolValue]?@"跨会话已生效":(isGroupReply?@"群回复隔离（仅本群）":@"仅当前会话");
 summaryLbl.stringValue=[NSString stringWithFormat:@"%@ · %@ · %@ · 入选 %lu / 排除 %ld · 脱敏 %@ 处 · 约 %@ Token（¥%@）",
  rm[@"title"]?:@"-",ctStr,crStr,(unsigned long)incRows.count,(long)excTotal,pl[@"redaction_count"]?:@0,pl[@"estimated_tokens"]?:@0,pl[@"estimated_cost_cny"]?:@0];

 NSDictionary *sig=res[@"signals"]?:@{};
 NSMutableArray *alerts=[NSMutableArray array];
 for(NSDictionary *c in (sig[@"conflicts"]?:@[]))if(c[@"note"])[alerts addObject:[@"⚠ " stringByAppendingString:c[@"note"]]];
 if([sig[@"self_already_answered"] boolValue])[alerts addObject:@"ℹ 本人在目标来信之后已有回复，自动发送将被禁止并提示核对"];
 for(NSDictionary *iw in (sig[@"injection_warnings"]?:@[]))if(iw[@"note"])[alerts addObject:[@"🛡 " stringByAppendingString:iw[@"note"]]];
 if([gaps[@"active_gaps"] integerValue]>0||[gaps[@"pending_batches"] integerValue]>0){
  [alerts addObject:[NSString stringWithFormat:@"⚠ 同步缺口提示：当前会话有 %@ 个缺口 / %@ 批待定位，已禁止自动发送",gaps[@"active_gaps"]?:@0,gaps[@"pending_batches"]?:@0]];
 }
 if(!alerts.count)[alerts addObject:@"✅ 未检测到报价/期限冲突、同步缺口或提示词注入；私密标记与高敏凭据已自动拦截。"];
 signalsLbl.stringValue=[alerts componentsJoinedByString:@"\n"];

 payloadView.string=[NSString stringWithFormat:@"=== SYSTEM PROMPT ===\n%@\n\n=== USER PROMPT（已脱敏 · external_safe=%@） ===\n%@",
  pl[@"system_prompt"]?:@"",[pl[@"external_safe"] boolValue]?@"YES":@"NO",pl[@"user_prompt"]?:@""];
}

-(NSInteger)numberOfRowsInTableView:(NSTableView*)t{return (t==incTable)?incRows.count:excRows.count;}
-(NSView*)tableView:(NSTableView*)t viewForTableColumn:(NSTableColumn*)col row:(NSInteger)row{
 NSDictionary *item=(t==incTable)?incRows[row]:excRows[row];
 NSString *cid=col.identifier,*val=@"";
 if([cid isEqual:@"room"])val=item[@"room_title"]?:@"";
 else if([cid isEqual:@"who"])val=item[@"sender_display"]?:@"";
 else if([cid isEqual:@"time"]){
  NSString *ts=item[@"sent_at"]?:@"";
  NSString *tr=item[@"time_trust"]?:@"";
  val=(t==incTable&&tr.length)?[NSString stringWithFormat:@"%@ (%@)",ts.length?ts:@"未知",tr]:ts;
 }
 else if([cid isEqual:@"body"])val=[item[@"desensitized_body"] stringByReplacingOccurrencesOfString:@"\n" withString:@" "]?:@"";
 else if([cid isEqual:@"preview"])val=item[@"preview"]?:@"";
 else if([cid isEqual:@"reason"])val=(t==incTable)?(item[@"reason"]?:@""):(item[@"reason_label"]?:@"");
 NSTextField *tf=[NSTextField labelWithString:val];
 tf.font=[NSFont systemFontOfSize:11];tf.textColor=xjTextPrimary();tf.lineBreakMode=NSLineBreakByTruncatingTail;
 return tf;
}

-(BOOL)captureScreenshotToPath:(NSString*)pngPath{
 [self.win.contentView layoutSubtreeIfNeeded];
 [self.win displayIfNeeded];
 NSRect r=self.win.contentView.bounds;
 NSBitmapImageRep *rep=[self.win.contentView bitmapImageRepForCachingDisplayInRect:r];
 [self.win.contentView cacheDisplayInRect:r toBitmapImageRep:rep];
 NSData *d=[rep representationUsingType:NSBitmapImageFileTypePNG properties:@{}];
 return [d writeToFile:pngPath atomically:YES];
}

-(BOOL)runPanelSmokeTestWithRoomID:(NSNumber*)roomID personID:(NSNumber*)personID{
 // 1) Open in joint_analysis + cross_room ON -> verify included & excluded populated, private marker NOT in payload!
 [self showForRoomID:roomID personID:personID mode:@"joint_analysis" depth:10 timeRange:@"all" crossRoom:YES desensitize:YES roleStyle:@"客户 · 诚恳简洁" filterPersonID:nil filterIdentityID:nil];
 BOOL ok1=([self.lastBundle[@"ok"] boolValue]&&[self.lastBundle[@"options"][@"cross_room_effective"] boolValue]&&incRows.count>=2&&excRows.count>=1&&![payloadView.string containsString:@"4.2万"]&&![payloadView.string containsString:@"[私密]"]);
 // 2) Toggle cross_room OFF -> falls back to current room only!
 crossRoomChk.state=NSControlStateValueOff;
 [self reloadBundle];
 BOOL ok2=([self.lastBundle[@"ok"] boolValue]&&![self.lastBundle[@"options"][@"cross_room_effective"] boolValue]);
 // 3) Switch to group reply_draft -> cross_room MUST be disabled!
 [modePop selectItemAtIndex:0];crossRoomChk.state=NSControlStateValueOn;
 [self reloadBundle];
 BOOL ok3=([self.lastBundle[@"ok"] boolValue]&&![self.lastBundle[@"options"][@"cross_room_effective"] boolValue]);
 // 4) Test preferences save & reload persistence
 [depthPop selectItemAtIndex:5]; // 50条
 [timePop selectItemAtIndex:4];  // 90d
 [self saveContactPrefs:nil];
 NSDictionary *gp=runAIContextCLI(@[@"get-prefs",@"--person",personID.stringValue]);
 BOOL ok4=([gp[@"ok"] boolValue]&&[gp[@"config"][@"depth"] integerValue]==50&&[gp[@"config"][@"time_range"] isEqual:@"90d"]);
 printf("ai_panel_smoke ok1=%d ok2=%d ok3=%d ok4=%d inc=%lu exc=%lu\n",ok1,ok2,ok3,ok4,(unsigned long)incRows.count,(unsigned long)excRows.count);fflush(stdout);
 return ok1&&ok2&&ok3&&ok4;
}
@end
