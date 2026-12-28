// Phase 4 Round 2 (Build 4019 · P1-02 & P1-03):
// Native macOS Long-Term Memory Manager & Memory/Style Learning Settings Center
// Calls v4/memory_engine.py (strictly local, ZERO background cloud charges, ZERO raw DB IDs in user labels).

static NSString *memoryEngineScriptPath(void){
 NSString *env=NSProcessInfo.processInfo.environment[@"XINJIAN_V4_DIR"];
 if(env.length)return [env stringByAppendingPathComponent:@"memory_engine.py"];
 NSString *fixed=[NSHomeDirectory() stringByAppendingPathComponent:@"Library/Application Support/ReplyPilot/v4/memory_engine.py"];
 if([NSFileManager.defaultManager isReadableFileAtPath:fixed])return fixed;
 return [[NSBundle.mainBundle.bundlePath stringByDeletingLastPathComponent] stringByAppendingPathComponent:@"memory_engine.py"];
}

static NSDictionary *runMemoryEngineCLI(NSArray<NSString*> *subArgs){
 NSString *script=memoryEngineScriptPath();
 if(![NSFileManager.defaultManager isReadableFileAtPath:script]){
  return @{@"ok":@NO,@"error_code":@"memory_script_missing",@"error":[@"找不到长期记忆引擎 memory_engine.py: " stringByAppendingString:script]};
 }
 NSString *dbp=contactsDBPath();
 if(!dbp.length||![NSFileManager.defaultManager isReadableFileAtPath:dbp]){
  return @{@"ok":@NO,@"error_code":@"db_unavailable",@"error":@"统一数据库不可访问或外置磁盘已断开，已安全暂停记忆操作"};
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
  return @{@"ok":@NO,@"error_code":@"timeout",@"error":@"长期记忆引擎响应超时"};
 }
 [task waitUntilExit];
 if(outData.length){
  NSDictionary *parsed=[NSJSONSerialization JSONObjectWithData:outData options:0 error:nil];
  if([parsed isKindOfClass:NSDictionary.class])return parsed;
  return @{@"ok":@NO,@"error_code":@"invalid_json",@"error":@"长期记忆引擎返回非有效 JSON"};
 }
 NSString *es=[[NSString alloc]initWithData:errData encoding:NSUTF8StringEncoding]?:@"未知错误";
 return @{@"ok":@NO,@"error_code":@"cli_failed",@"error":trim(es)};
}

@interface MemoryCenterController:NSObject<NSTableViewDataSource,NSTableViewDelegate>
@property (nonatomic,strong) NSWindow *win;
@property (nonatomic,copy) void (^onMutated)(void);
@property (nonatomic,strong) NSNumber *scopePersonID;
@property (nonatomic,copy) NSString *scopePersonName;
-(void)showForPersonID:(NSNumber*)personID personName:(NSString*)name tabIndex:(NSInteger)tabIdx;
-(void)reloadAll;
-(BOOL)runMemoryCenterSmokeTestForPersonID:(NSNumber*)personID;
@end

@implementation MemoryCenterController {
 NSSegmentedControl *tabSeg;
 NSTabView *tabs;
 // Tab 0: Memory Management
 NSSearchField *searchField;
 NSPopUpButton *statusFilterPop,*typeFilterPop;
 NSTableView *memTable;
 NSArray<NSDictionary*> *memRows;
 NSTextField *memFooterLbl;
 // Tab 1: Memory & Style Settings
 NSTextField *scopeLbl;
 NSButton *memEnabledChk,*extractHistChk,*styleLearnChk,*crossRoomChk,*groupBgChk,*allowCloudChk,*reqConfirmChk,*neverPersonChk;
 NSPopUpButton *retentionPop;
 NSTextField *maxMemField,*tokenLimitField,*settingsStatusLbl;
}

-(instancetype)init{
 if(!(self=[super init]))return nil;
 memRows=@[];
 [self buildWindow];
 return self;
}

-(void)buildWindow{
 self.win=[[NSWindow alloc]initWithContentRect:NSMakeRect(0,0,780,580)
                                     styleMask:NSWindowStyleMaskTitled|NSWindowStyleMaskClosable|NSWindowStyleMaskResizable
                                       backing:NSBackingStoreBuffered defer:NO];
 self.win.minSize=NSMakeSize(680,520);
 self.win.title=@"长期记忆管理与学习设置（Build 4025）";
 self.win.releasedWhenClosed=NO;
 ThemedView *root=[[ThemedView alloc]initWithFrame:NSMakeRect(0,0,780,580)];
 root.wantsLayer=YES;root.bgColor=xjBgWindow();
 self.win.contentView=root;

 tabSeg=[NSSegmentedControl segmentedControlWithLabels:@[@"记忆管理中心",@"记忆与学习设置"] trackingMode:NSSegmentSwitchTrackingSelectOne target:self action:@selector(tabChanged:)];
 tabSeg.selectedSegment=0;
 tabSeg.frame=NSMakeRect(20,536,280,28);tabSeg.autoresizingMask=NSViewMinYMargin;
 [root addSubview:tabSeg];

 NSButton *scanBtn=[NSButton buttonWithTitle:@"增量提取当前记忆" target:self action:@selector(runLocalExtract:)];
 scanBtn.frame=NSMakeRect(466,536,142,28);scanBtn.autoresizingMask=NSViewMinXMargin|NSViewMinYMargin;
 [root addSubview:scanBtn];

 NSButton *styleBtn=[NSButton buttonWithTitle:@"更新沟通风格" target:self action:@selector(runStyleLearn:)];
 styleBtn.frame=NSMakeRect(614,536,146,28);styleBtn.autoresizingMask=NSViewMinXMargin|NSViewMinYMargin;
 [root addSubview:styleBtn];

 tabs=[[NSTabView alloc]initWithFrame:NSMakeRect(20,16,740,510)];
 tabs.tabViewType=NSNoTabsNoBorder;
 tabs.autoresizingMask=NSViewWidthSizable|NSViewHeightSizable;
 [root addSubview:tabs];

 // Tab 0: Memory Management
 NSTabViewItem *t0=[[NSTabViewItem alloc]initWithIdentifier:@"mgr"];
 NSView *v0=[[NSView alloc]initWithFrame:NSMakeRect(0,0,740,510)];
 searchField=[NSSearchField new];searchField.placeholderString=@"搜索长期记忆内容或项目";
 searchField.target=self;searchField.action=@selector(reloadMemories);
 searchField.frame=NSMakeRect(0,478,240,24);searchField.autoresizingMask=NSViewMinYMargin;
 [v0 addSubview:searchField];

 statusFilterPop=[[NSPopUpButton alloc]initWithFrame:NSMakeRect(248,476,120,28) pullsDown:NO];
 [statusFilterPop addItemsWithTitles:@[@"全部状态",@"已确认",@"待确认",@"冲突待审",@"已过期/停用",@"已遗忘"]];
 statusFilterPop.target=self;statusFilterPop.action=@selector(reloadMemories);
 statusFilterPop.autoresizingMask=NSViewMinYMargin;[v0 addSubview:statusFilterPop];

 typeFilterPop=[[NSPopUpButton alloc]initWithFrame:NSMakeRect(374,476,130,28) pullsDown:NO];
 [typeFilterPop addItemsWithTitles:@[@"全部类型",@"已确认事实",@"待确认事实",@"项目背景",@"业务偏好",@"本人承诺",@"对方承诺",@"风险与禁忌",@"称呼习惯"]];
 typeFilterPop.target=self;typeFilterPop.action=@selector(reloadMemories);
 typeFilterPop.autoresizingMask=NSViewMinYMargin;[v0 addSubview:typeFilterPop];

 NSButton *refBtn=[NSButton buttonWithTitle:@"刷新" target:self action:@selector(reloadMemories)];
 refBtn.frame=NSMakeRect(668,476,72,28);refBtn.autoresizingMask=NSViewMinXMargin|NSViewMinYMargin;[v0 addSubview:refBtn];

 NSScrollView *sv=[[NSScrollView alloc]initWithFrame:NSMakeRect(0,68,740,400)];
 sv.hasVerticalScroller=YES;sv.borderType=NSBezelBorder;sv.autoresizingMask=NSViewWidthSizable|NSViewHeightSizable;
 memTable=[[NSTableView alloc]initWithFrame:sv.bounds];
 memTable.usesAlternatingRowBackgroundColors=YES;memTable.rowHeight=24;
 NSArray *cols=@[@[@"person",@"联系人",@100],@[@"type",@"类型",@90],@[@"status",@"状态",@76],@[@"content",@"记忆内容",@310],@[@"source",@"来源会话",@130]];
 for(NSArray *sp in cols){
  NSTableColumn *tc=[[NSTableColumn alloc]initWithIdentifier:sp[0]];
  tc.title=sp[1];tc.width=[sp[2] doubleValue];[memTable addTableColumn:tc];
 }
 memTable.delegate=self;memTable.dataSource=self;sv.documentView=memTable;[v0 addSubview:sv];

 NSButton *bConf=[NSButton buttonWithTitle:@"确认记忆" target:self action:@selector(confirmSelected:)];
 bConf.frame=NSMakeRect(0,30,86,28);[v0 addSubview:bConf];
 NSButton *bEdit=[NSButton buttonWithTitle:@"修改内容…" target:self action:@selector(editSelected:)];
 bEdit.frame=NSMakeRect(92,30,96,28);[v0 addSubview:bEdit];
 NSButton *bDis=[NSButton buttonWithTitle:@"停用" target:self action:@selector(disableSelected:)];
 bDis.frame=NSMakeRect(194,30,68,28);[v0 addSubview:bDis];
 NSButton *bFor=[NSButton buttonWithTitle:@"遗忘/删除" target:self action:@selector(forgetSelected:)];
 bFor.frame=NSMakeRect(268,30,92,28);[v0 addSubview:bFor];
 NSButton *bRes=[NSButton buttonWithTitle:@"恢复误删" target:self action:@selector(restoreSelected:)];
 bRes.frame=NSMakeRect(366,30,92,28);[v0 addSubview:bRes];

 memFooterLbl=[NSTextField labelWithString:@"遗忘或删除记忆仅移除长期记忆，绝不删除原始聊天记录；被遗忘的记忆在后续重扫中不会自动重建。"];
 memFooterLbl.font=[NSFont systemFontOfSize:11];memFooterLbl.textColor=xjTextSecondary();
 memFooterLbl.frame=NSMakeRect(0,4,740,18);memFooterLbl.autoresizingMask=NSViewWidthSizable;[v0 addSubview:memFooterLbl];
 t0.view=v0;[tabs addTabViewItem:t0];

 // Tab 1: Settings Center (Global + Per-Person)
 NSTabViewItem *t1=[[NSTabViewItem alloc]initWithIdentifier:@"prefs"];
 NSView *v1=[[NSView alloc]initWithFrame:NSMakeRect(0,0,740,510)];
 CGFloat y=476;
 scopeLbl=[NSTextField labelWithString:@"当前范围：全局默认记忆与学习设置（跨会话引用与云端批量提取默认关闭）"];
 scopeLbl.font=[NSFont boldSystemFontOfSize:13];scopeLbl.textColor=xjTextPrimary();
 scopeLbl.frame=NSMakeRect(0,y,740,22);scopeLbl.autoresizingMask=NSViewWidthSizable|NSViewMinYMargin;[v1 addSubview:scopeLbl];

 y-=34;memEnabledChk=[NSButton checkboxWithTitle:@"启用联系人长期记忆" target:nil action:NULL];memEnabledChk.frame=NSMakeRect(0,y,320,22);[v1 addSubview:memEnabledChk];
 extractHistChk=[NSButton checkboxWithTitle:@"允许从历史记录提取候选记忆（本地规则，免费）" target:nil action:NULL];extractHistChk.frame=NSMakeRect(340,y,380,22);[v1 addSubview:extractHistChk];

 y-=30;styleLearnChk=[NSButton checkboxWithTitle:@"允许自动学习本人沟通风格（仅学习本人真实发言）" target:nil action:NULL];styleLearnChk.frame=NSMakeRect(0,y,330,22);[v1 addSubview:styleLearnChk];
 reqConfirmChk=[NSButton checkboxWithTitle:@"候选记忆需经用户确认后才作为已确认事实" target:nil action:NULL];reqConfirmChk.frame=NSMakeRect(340,y,380,22);[v1 addSubview:reqConfirmChk];

 y-=34;crossRoomChk=[NSButton checkboxWithTitle:@"允许跨会话背景分析（默认关闭；私聊仍严禁自动带入群回复）" target:nil action:NULL];crossRoomChk.frame=NSMakeRect(0,y,720,22);[v1 addSubview:crossRoomChk];
 y-=28;groupBgChk=[NSButton checkboxWithTitle:@"允许引用其他群聊背景（默认关闭）" target:nil action:NULL];groupBgChk.frame=NSMakeRect(0,y,340,22);[v1 addSubview:groupBgChk];
 allowCloudChk=[NSButton checkboxWithTitle:@"允许将已授权记忆提交给云端模型（受单条权限控制）" target:nil action:NULL];allowCloudChk.frame=NSMakeRect(340,y,380,22);[v1 addSubview:allowCloudChk];

 y-=36;
 NSTextField *rl=[NSTextField labelWithString:@"默认记忆保留期限："];rl.frame=NSMakeRect(0,y+2,126,18);[v1 addSubview:rl];
 retentionPop=[[NSPopUpButton alloc]initWithFrame:NSMakeRect(130,y-2,130,26) pullsDown:NO];
 [retentionPop addItemsWithTitles:@[@"永久保留",@"30 天有效",@"90 天有效",@"自定义期限"]];
 [v1 addSubview:retentionPop];

 NSTextField *ml=[NSTextField labelWithString:@"单次最多引用记忆："];ml.frame=NSMakeRect(280,y+2,126,18);[v1 addSubview:ml];
 maxMemField=[NSTextField textFieldWithString:@"8"];maxMemField.frame=NSMakeRect(410,y,54,24);[v1 addSubview:maxMemField];

 NSTextField *tl=[NSTextField labelWithString:@"记忆 Token 上限："];tl.frame=NSMakeRect(486,y+2,116,18);[v1 addSubview:tl];
 tokenLimitField=[NSTextField textFieldWithString:@"1200"];tokenLimitField.frame=NSMakeRect(606,y,74,24);[v1 addSubview:tokenLimitField];

 y-=42;
 neverPersonChk=[NSButton checkboxWithTitle:@"该联系人永久不参与长期记忆与沟通习惯学习（仅联系人级生效）" target:nil action:NULL];
 neverPersonChk.frame=NSMakeRect(0,y,600,22);[v1 addSubview:neverPersonChk];

 y-=46;
 NSButton *saveGlobalBtn=[NSButton buttonWithTitle:@"保存为全局设置" target:self action:@selector(saveGlobalPrefs:)];
 saveGlobalBtn.bezelColor=NSColor.controlAccentColor;saveGlobalBtn.frame=NSMakeRect(0,y,140,30);[v1 addSubview:saveGlobalBtn];

 NSButton *savePersonBtn=[NSButton buttonWithTitle:@"保存为当前联系人设置" target:self action:@selector(savePersonPrefs:)];
 savePersonBtn.frame=NSMakeRect(150,y,170,30);[v1 addSubview:savePersonBtn];

 NSButton *clearPersonBtn=[NSButton buttonWithTitle:@"清除当前联系人记忆与风格" target:self action:@selector(clearPersonMemory:)];
 clearPersonBtn.frame=NSMakeRect(330,y,196,30);[v1 addSubview:clearPersonBtn];

 y-=36;
 settingsStatusLbl=[NSTextField wrappingLabelWithString:@"安全边界：云端批量提取默认关闭，不会在后台产生收费请求；私聊信息默认不进入群聊回复。"];
 settingsStatusLbl.font=[NSFont systemFontOfSize:11.5];settingsStatusLbl.textColor=xjTextSecondary();
 settingsStatusLbl.frame=NSMakeRect(0,y-20,740,42);settingsStatusLbl.autoresizingMask=NSViewWidthSizable;[v1 addSubview:settingsStatusLbl];
 t1.view=v1;[tabs addTabViewItem:t1];
}

-(void)showForPersonID:(NSNumber*)personID personName:(NSString*)name tabIndex:(NSInteger)tabIdx{
 self.scopePersonID=personID;
 self.scopePersonName=name?:@"";
 tabSeg.selectedSegment=(tabIdx==1)?1:0;
 [tabs selectTabViewItemAtIndex:tabSeg.selectedSegment];
 [self reloadAll];
 [self.win center];[self.win makeKeyAndOrderFront:nil];
}

-(void)tabChanged:(id)sender{
 [tabs selectTabViewItemAtIndex:tabSeg.selectedSegment];
}

-(void)reloadAll{
 [self reloadMemories];
 [self reloadPrefs];
}

-(void)reloadMemories{
 NSMutableArray *args=[NSMutableArray arrayWithObject:@"list-memories"];
 if(self.scopePersonID){[args addObject:@"--person"];[args addObject:self.scopePersonID.stringValue];}
 NSArray *stCodes=@[@"",@"confirmed",@"pending_confirm",@"conflict",@"disabled",@"forgotten"];
 NSInteger si=statusFilterPop.indexOfSelectedItem;
 if(si>0&&si<(NSInteger)stCodes.count){[args addObject:@"--status"];[args addObject:stCodes[si]];}
 NSArray *tpCodes=@[@"",@"confirmed_fact",@"pending_fact",@"project_context",@"business_preference",@"self_commitment",@"peer_commitment",@"risk_taboo",@"salutation"];
 NSInteger ti=typeFilterPop.indexOfSelectedItem;
 if(ti>0&&ti<(NSInteger)tpCodes.count){[args addObject:@"--type"];[args addObject:tpCodes[ti]];}
 NSString *q=trim(searchField.stringValue);
 if(q.length){[args addObject:@"--search"];[args addObject:q];}
 NSDictionary *res=runMemoryEngineCLI(args);
 memRows=([res[@"ok"] boolValue]&&[res[@"memories"] isKindOfClass:NSArray.class])?res[@"memories"]:@[];
 [memTable reloadData];
 memFooterLbl.stringValue=[NSString stringWithFormat:@"共展示 %lu 条记忆（遗忘/删除绝不影响原始聊天记录）",(unsigned long)memRows.count];
}

-(void)reloadPrefs{
 NSMutableArray *args=[NSMutableArray arrayWithObject:@"get-prefs"];
 if(self.scopePersonID){[args addObject:@"--person"];[args addObject:self.scopePersonID.stringValue];}
 NSDictionary *res=runMemoryEngineCLI(args);
 NSDictionary *p=[res[@"preferences"] isKindOfClass:NSDictionary.class]?res[@"preferences"]:@{};
 scopeLbl.stringValue=self.scopePersonID?[NSString stringWithFormat:@"当前范围：联系人「%@」（也可保存为全局默认）",self.scopePersonName.length?self.scopePersonName:@"当前联系人"]:@"当前范围：全局默认记忆与学习设置";
 memEnabledChk.state=[p[@"memory_enabled"] boolValue]?NSControlStateValueOn:NSControlStateValueOff;
 extractHistChk.state=[p[@"extract_from_history"] boolValue]?NSControlStateValueOn:NSControlStateValueOff;
 styleLearnChk.state=[p[@"style_learning_enabled"] boolValue]?NSControlStateValueOn:NSControlStateValueOff;
 crossRoomChk.state=[p[@"cross_room_analysis_enabled"] boolValue]?NSControlStateValueOn:NSControlStateValueOff;
 groupBgChk.state=[p[@"group_background_enabled"] boolValue]?NSControlStateValueOn:NSControlStateValueOff;
 allowCloudChk.state=[p[@"allow_cloud_memory"] boolValue]?NSControlStateValueOn:NSControlStateValueOff;
 reqConfirmChk.state=[p[@"require_confirm_before_save"] boolValue]?NSControlStateValueOn:NSControlStateValueOff;
 neverPersonChk.state=[p[@"never_remember_person"] boolValue]?NSControlStateValueOn:NSControlStateValueOff;
 neverPersonChk.enabled=(self.scopePersonID!=nil);
 NSString *rp=[p[@"default_retention_policy"] isKindOfClass:NSString.class]?p[@"default_retention_policy"]:@"permanent";
 NSInteger rIdx=[@[@"permanent",@"30d",@"90d",@"custom"] indexOfObject:rp];
 [retentionPop selectItemAtIndex:(rIdx==NSNotFound?0:rIdx)];
 maxMemField.stringValue=[NSString stringWithFormat:@"%@",p[@"max_memories_in_context"]?:@8];
 tokenLimitField.stringValue=[NSString stringWithFormat:@"%@",p[@"memory_token_limit"]?:@1200];
}

-(NSDictionary*)collectPrefsPatchIncludingPersonOnly:(BOOL)incPerson{
 NSArray *rps=@[@"permanent",@"30d",@"90d",@"custom"];
 NSInteger ri=retentionPop.indexOfSelectedItem;
 NSString *rp=(ri>=0&&ri<(NSInteger)rps.count)?rps[ri]:@"permanent";
 NSMutableDictionary *d=[NSMutableDictionary dictionaryWithDictionary:@{
  @"memory_enabled":@(memEnabledChk.state==NSControlStateValueOn),
  @"extract_from_history":@(extractHistChk.state==NSControlStateValueOn),
  @"style_learning_enabled":@(styleLearnChk.state==NSControlStateValueOn),
  @"cross_room_analysis_enabled":@(crossRoomChk.state==NSControlStateValueOn),
  @"group_background_enabled":@(groupBgChk.state==NSControlStateValueOn),
  @"allow_cloud_memory":@(allowCloudChk.state==NSControlStateValueOn),
  @"require_confirm_before_save":@(reqConfirmChk.state==NSControlStateValueOn),
  @"default_retention_policy":rp,
  @"max_memories_in_context":@(MAX(0,[maxMemField.stringValue integerValue])),
  @"memory_token_limit":@(MAX(200,[tokenLimitField.stringValue integerValue])),
 }];
 if(incPerson)d[@"never_remember_person"]=@(neverPersonChk.state==NSControlStateValueOn);
 return d;
}

-(BOOL)savePrefsForScope:(NSString*)scope scopeID:(NSNumber*)sid{
 NSDictionary *patch=[self collectPrefsPatchIncludingPersonOnly:[scope isEqual:@"person"]];
 NSData *jd=[NSJSONSerialization dataWithJSONObject:patch options:0 error:nil];
 NSString *js=[[NSString alloc]initWithData:jd encoding:NSUTF8StringEncoding]?:@"{}";
 NSDictionary *res=runMemoryEngineCLI(@[@"save-prefs",@"--scope",scope,@"--scope-id",(sid?:@0).stringValue,@"--json",js]);
 BOOL ok=[res[@"ok"] boolValue];
 settingsStatusLbl.stringValue=ok?[NSString stringWithFormat:@"已保存%@记忆与学习设置（重启后保持生效）",[scope isEqual:@"person"]?@"联系人":@"全局"]:[NSString stringWithFormat:@"保存失败：%@",res[@"error"]?:@"未知错误"];
 if(ok&&self.onMutated)self.onMutated();
 return ok;
}

-(void)saveGlobalPrefs:(id)sender{[self savePrefsForScope:@"global" scopeID:@0];}
-(void)savePersonPrefs:(id)sender{
 if(!self.scopePersonID){settingsStatusLbl.stringValue=@"请先在主界面选中一位联系人后再保存联系人级设置";return;}
 [self savePrefsForScope:@"person" scopeID:self.scopePersonID];
}
-(void)clearPersonMemory:(id)sender{
 if(!self.scopePersonID){settingsStatusLbl.stringValue=@"请先选中联系人";return;}
 NSDictionary *res=runMemoryEngineCLI(@[@"clear-person",@"--person",self.scopePersonID.stringValue]);
 settingsStatusLbl.stringValue=[res[@"ok"] boolValue]?@"已清除该联系人的长期记忆与沟通风格（原始聊天记录完好保留）":@"清除失败";
 [self reloadAll];
 if(self.onMutated)self.onMutated();
}
-(void)runLocalExtract:(id)sender{
 NSDictionary *res=runMemoryEngineCLI(@[@"extract",@"--limit",@"100"]);
 memFooterLbl.stringValue=[res[@"ok"] boolValue]?[NSString stringWithFormat:@"本地增量提取完成：新增记忆 %@ 条、待办 %@ 条（免费离线，未调用云端）",res[@"memories_created"]?:@0,res[@"work_items_created"]?:@0]:@"提取失败";
 [self reloadAll];
 if(self.onMutated)self.onMutated();
}
-(void)runStyleLearn:(id)sender{
 NSMutableArray *args=[NSMutableArray arrayWithObject:@"learn-styles"];
 if(self.scopePersonID){[args addObject:@"--person"];[args addObject:self.scopePersonID.stringValue];}
 NSDictionary *res=runMemoryEngineCLI(args);
 memFooterLbl.stringValue=[res[@"ok"] boolValue]?[NSString stringWithFormat:@"本地沟通风格统计已更新（覆盖 %@ 位联系人，已自动排除机器人/引用/重复）",res[@"persons_learned"]?:@0]:@"风格学习失败";
 if(self.onMutated)self.onMutated();
}

-(NSDictionary*)selectedMemoryRow{
 NSInteger r=memTable.selectedRow;
 return (r>=0&&r<(NSInteger)memRows.count)?memRows[r]:nil;
}
-(void)confirmSelected:(id)sender{
 NSDictionary *row=[self selectedMemoryRow];if(!row)return;
 runMemoryEngineCLI(@[@"confirm-memory",@"--id",[row[@"id"] stringValue]]);
 [self reloadMemories];if(self.onMutated)self.onMutated();
}
-(void)editSelected:(id)sender{
 NSDictionary *row=[self selectedMemoryRow];if(!row)return;
 NSAlert *al=[NSAlert new];al.messageText=@"修改长期记忆内容";
 NSTextField *tf=[NSTextField textFieldWithString:row[@"content"]?:@""];tf.frame=NSMakeRect(0,0,360,24);
 al.accessoryView=tf;[al addButtonWithTitle:@"保存修改"];[al addButtonWithTitle:@"取消"];
 if([al runModal]==NSAlertFirstButtonReturn&&trim(tf.stringValue).length){
  runMemoryEngineCLI(@[@"edit-memory",@"--id",[row[@"id"] stringValue],@"--content",trim(tf.stringValue)]);
  [self reloadMemories];if(self.onMutated)self.onMutated();
 }
}
-(void)disableSelected:(id)sender{
 NSDictionary *row=[self selectedMemoryRow];if(!row)return;
 runMemoryEngineCLI(@[@"forget-memory",@"--id",[row[@"id"] stringValue],@"--kind",@"disabled"]);
 [self reloadMemories];if(self.onMutated)self.onMutated();
}
-(void)forgetSelected:(id)sender{
 NSDictionary *row=[self selectedMemoryRow];if(!row)return;
 runMemoryEngineCLI(@[@"forget-memory",@"--id",[row[@"id"] stringValue],@"--kind",@"forgotten"]);
 [self reloadMemories];if(self.onMutated)self.onMutated();
}
-(void)restoreSelected:(id)sender{
 NSDictionary *row=[self selectedMemoryRow];if(!row)return;
 runMemoryEngineCLI(@[@"restore-memory",@"--id",[row[@"id"] stringValue]]);
 [self reloadMemories];if(self.onMutated)self.onMutated();
}

-(NSInteger)numberOfRowsInTableView:(NSTableView*)tv{return memRows.count;}
-(NSView*)tableView:(NSTableView*)tv viewForTableColumn:(NSTableColumn*)tc row:(NSInteger)row{
 NSTextField *cell=[tv makeViewWithIdentifier:tc.identifier owner:self];
 if(!cell){cell=[NSTextField labelWithString:@""];cell.identifier=tc.identifier;cell.font=[NSFont systemFontOfSize:11.5];cell.lineBreakMode=NSLineBreakByTruncatingTail;}
 NSDictionary *r=memRows[row];
 NSString *cid=tc.identifier;
 if([cid isEqual:@"person"])cell.stringValue=[r[@"person_name"] isKindOfClass:NSString.class]?r[@"person_name"]:@"";
 else if([cid isEqual:@"type"])cell.stringValue=[r[@"memory_type_label"] isKindOfClass:NSString.class]?r[@"memory_type_label"]:@"";
 else if([cid isEqual:@"status"]){
  NSString *st=[r[@"status"] isKindOfClass:NSString.class]?r[@"status"]:@"";
  NSDictionary *m=@{@"confirmed":@"已确认",@"pending_confirm":@"待确认",@"conflict":@"待审核冲突",@"superseded":@"历史旧版",@"cancelled":@"已取消",@"completed":@"已完成",@"disabled":@"已停用",@"forgotten":@"已遗忘",@"invalidated":@"已失效",@"expired":@"已过期"};
  cell.stringValue=m[st]?:st;
 }
 else if([cid isEqual:@"content"])cell.stringValue=[r[@"content"] isKindOfClass:NSString.class]?r[@"content"]:@"";
 else cell.stringValue=[r[@"source_room_title"] isKindOfClass:NSString.class]?r[@"source_room_title"]:@"";
 return cell;
}

-(BOOL)runMemoryCenterSmokeTestForPersonID:(NSNumber*)personID{
 [self showForPersonID:personID personName:@"测试联系人" tabIndex:0];
 BOOL okLoad=(memRows.count>=1);
 [memTable selectRowIndexes:[NSIndexSet indexSetWithIndex:0] byExtendingSelection:NO];
 NSNumber *mid=memRows.count?memRows[0][@"id"]:nil;
 [self confirmSelected:nil];
 BOOL okConf=NO;
 for(NSDictionary *r in memRows)if([r[@"id"] isEqual:mid]&&[r[@"status"] isEqual:@"confirmed"])okConf=YES;
 if(memRows.count)[memTable selectRowIndexes:[NSIndexSet indexSetWithIndex:0] byExtendingSelection:NO];
 [self forgetSelected:nil];
 BOOL okForget=NO;
 for(NSDictionary *r in memRows)if([r[@"id"] isEqual:mid]&&[r[@"status"] isEqual:@"forgotten"])okForget=YES;
 if(memRows.count)[memTable selectRowIndexes:[NSIndexSet indexSetWithIndex:0] byExtendingSelection:NO];
 [self restoreSelected:nil];
 BOOL okRestore=NO;
 for(NSDictionary *r in memRows)if([r[@"id"] isEqual:mid]&&[r[@"status"] isEqual:@"confirmed"])okRestore=YES;
 maxMemField.stringValue=@"6";
 crossRoomChk.state=NSControlStateValueOff;
 BOOL okPref=[self savePrefsForScope:@"global" scopeID:@0];
 [self reloadPrefs];
 BOOL okPrefPersisted=([maxMemField.stringValue isEqual:@"6"]&&crossRoomChk.state==NSControlStateValueOff);
 printf("memory_center_smoke okLoad=%d okConf=%d okForget=%d okRestore=%d okPref=%d okPrefPersisted=%d\n",
        okLoad,okConf,okForget,okRestore,okPref,okPrefPersisted);
 fflush(stdout);
 return okLoad&&okConf&&okForget&&okRestore&&okPref&&okPrefPersisted;
}
@end
