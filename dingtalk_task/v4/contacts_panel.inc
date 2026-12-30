// Phase 3 Round 1: Native Cocoa Contacts Management Window integrated into 信笺助手.app
// Single source of truth: delegates all DB reads/mutations to v4/contacts.py (SQLite transactional + history_version bump).

static NSString *contactsDBPath(void){
 return resolveWorkbenchDBPath();
}

static NSString *contactsScriptPath(void){
 return xjRuntimePath(@"contacts.py");
}

static NSString *contactsPythonPath(void){
 for(NSString *cand in @[(NSProcessInfo.processInfo.environment[@"REPLYPILOT_PYTHON"] ?: @""),@"/opt/homebrew/bin/python3",@"/usr/local/bin/python3",@"/usr/bin/python3"]){
  if([NSFileManager.defaultManager isExecutableFileAtPath:cand])return cand;
 }
 return @"/usr/bin/python3";
}

static NSDictionary *runContactsCLI(NSArray<NSString*> *subArgs){
 NSString *dbp=contactsDBPath();
 if(!dbp.length)return @{@"ok":@NO,@"error":@"未选择活动账号，请先在「账号管理中心」选择或核实账号"};
 NSString *script=contactsScriptPath();
 if(![NSFileManager.defaultManager isReadableFileAtPath:script])return @{@"ok":@NO,@"error":[@"找不到 contacts.py: " stringByAppendingString:script]};
 NSTask *task=[NSTask new];
 task.executableURL=[NSURL fileURLWithPath:contactsPythonPath()];
 NSMutableArray *args=[NSMutableArray arrayWithObjects:@"-B",script,@"--db",dbp,nil];
 [args addObjectsFromArray:subArgs];
 task.arguments=args;
 NSPipe *outPipe=[NSPipe pipe],*errPipe=[NSPipe pipe];
 task.standardOutput=outPipe;task.standardError=errPipe;
 NSError *err=nil;
 if(![task launchAndReturnError:&err])return @{@"ok":@NO,@"error":err.localizedDescription?:@"无法启动 python3"};
 // P1: Drain stdout & stderr concurrently to prevent classic pipe-buffer deadlock + enforce 12s timeout!
 __block NSData *outData=nil,*errData=nil;
 dispatch_group_t grp=dispatch_group_create();
 dispatch_queue_t ioq=dispatch_get_global_queue(QOS_CLASS_USER_INITIATED,0);
 dispatch_group_async(grp,ioq,^{outData=[outPipe.fileHandleForReading readDataToEndOfFile];});
 dispatch_group_async(grp,ioq,^{errData=[errPipe.fileHandleForReading readDataToEndOfFile];});
 long timedOut=dispatch_group_wait(grp,dispatch_time(DISPATCH_TIME_NOW,(int64_t)(12*NSEC_PER_SEC)));
 if(timedOut!=0){
  if(task.isRunning)[task terminate];
  return @{@"ok":@NO,@"error":@"联系人后台操作超时，请稍后重试"};
 }
 [task waitUntilExit];
 if(outData.length){
  NSDictionary *parsed=[NSJSONSerialization JSONObjectWithData:outData options:0 error:nil];
  if([parsed isKindOfClass:NSDictionary.class])return parsed;
 }
 NSString *es=[[NSString alloc]initWithData:errData encoding:NSUTF8StringEncoding]?:@"未知错误";
 return @{@"ok":@NO,@"error":trim(es)};
}

static NSString *xjContactsStr(id v){
 return [v isKindOfClass:NSString.class]?(NSString*)v:@"";
}

static NSString *statusLabelCN(NSString *st){
 NSString *s=xjContactsStr(st);
 NSDictionary *m=@{@"self":@"本人",@"bot":@"机器人",@"confirmed":@"已确认",@"system_linked":@"系统关联",@"suspected":@"疑似",@"unverified":@"待确认",@"merged":@"已归档"};
 return m[s]?:(s.length?s:@"待确认");
}

@interface ContactsPanelController:NSObject<NSTableViewDataSource,NSTableViewDelegate,NSSearchFieldDelegate>
@property (nonatomic,strong) NSWindow *win;
@property (nonatomic,copy) void (^onMutated)(void);
-(void)showPanel;
-(void)showPanelForPerson:(NSNumber*)personID;
-(void)showUnassignedTab;
-(void)reloadAll;
-(BOOL)runSmokeTest;
-(BOOL)runUnassignedRecoveryUITest;
@end

@implementation ContactsPanelController {
 NSSearchField *searchBox;
 NSPopUpButton *filterPop;
 NSTableView *contactTable,*idTable,*candTable,*opsTable,*unassignedTable;
 NSTabView *tabs;
 NSTabViewItem *unassignedTab;
 NSTextField *detailHeader,*detailMeta,*summaryText,*barStatus;
 NSTextField *fRemark,*fOrg,*fDept,*fTitle,*fTags;
 NSComboBox *fRelation;
 NSButton *fStarred;
 NSTextView *fNotes,*msgSamplesView;
 NSArray *contacts,*identities,*candidates,*operations,*unassignedList;
 NSDictionary *currentDetail;
 NSNumber *selectedPersonID;
 BOOL recoveryBusy;
}

-(instancetype)init{
 if(!(self=[super init]))return nil;
 contacts=@[];identities=@[];candidates=@[];operations=@[];unassignedList=@[];
 [self buildWindow];
 return self;
}

-(NSButton*)mkBtn:(NSString*)title action:(SEL)sel x:(int)x y:(int)y w:(int)w h:(int)h parent:(NSView*)p{
 NSButton *b=[NSButton buttonWithTitle:title target:self action:sel];
 b.frame=NSMakeRect(x,y,w,h);[p addSubview:b];return b;
}

-(NSTextField*)mkField:(NSView*)p label:(NSString*)lbl x:(int)x y:(int)y lw:(int)lw fw:(int)fw ph:(NSString*)ph{
 NSTextField *l=[NSTextField labelWithString:lbl];l.frame=NSMakeRect(x,y+3,lw,18);l.font=[NSFont systemFontOfSize:12];l.textColor=[NSColor secondaryLabelColor];[p addSubview:l];
 NSTextField *f=[[NSTextField alloc]initWithFrame:NSMakeRect(x+lw+6,y,fw,24)];f.placeholderString=ph?:@"";f.font=[NSFont systemFontOfSize:13];[p addSubview:f];return f;
}

-(void)buildWindow{
 _win=[[NSWindow alloc]initWithContentRect:NSMakeRect(0,0,1020,660)
   styleMask:NSWindowStyleMaskTitled|NSWindowStyleMaskClosable|NSWindowStyleMaskMiniaturizable
   backing:NSBackingStoreBuffered defer:NO];
 _win.title=@"联系人管理中心 · 信笺助手 4.0";
 _win.releasedWhenClosed=NO;
 _win.appearance=[NSAppearance appearanceNamed:NSAppearanceNameAqua];
 _win.backgroundColor=NSColor.whiteColor;
 NSView *root=_win.contentView;

 // Left column: search + filter + contact list
 searchBox=[[NSSearchField alloc]initWithFrame:NSMakeRect(14,616,292,28)];
 searchBox.placeholderString=@"搜索姓名、备注、公司、标签";
 searchBox.target=self;searchBox.action=@selector(reloadAll);searchBox.delegate=self;
 [root addSubview:searchBox];

 filterPop=[[NSPopUpButton alloc]initWithFrame:NSMakeRect(14,580,292,28) pullsDown:NO];
 [filterPop addItemsWithTitles:@[@"全部联系人",@"仅收藏 ★",@"仅真人",@"仅机器人",@"待确认/疑似"]];
 filterPop.target=self;filterPop.action=@selector(reloadAll);
 [root addSubview:filterPop];

 NSScrollView *cScroll=[[NSScrollView alloc]initWithFrame:NSMakeRect(14,56,292,516)];
 cScroll.hasVerticalScroller=YES;cScroll.borderType=NSBezelBorder;
 contactTable=[[NSTableView alloc]initWithFrame:cScroll.bounds];
 contactTable.headerView=nil;contactTable.rowHeight=62;contactTable.dataSource=self;contactTable.delegate=self;
 NSTableColumn *cCol=[[NSTableColumn alloc]initWithIdentifier:@"contact"];cCol.width=272;[contactTable addTableColumn:cCol];
 cScroll.documentView=contactTable;[root addSubview:cScroll];

 [self mkBtn:@"刷新" action:@selector(reloadAll) x:14 y:14 w:88 h:30 parent:root];
 [self mkBtn:@"设置我的组织…" action:@selector(editMyOrg:) x:110 y:14 w:196 h:30 parent:root];

 // Divider
 NSView *div=[[NSView alloc]initWithFrame:NSMakeRect(318,46,1,602)];div.wantsLayer=YES;div.layer.backgroundColor=[NSColor colorWithWhite:0.88 alpha:1].CGColor;[root addSubview:div];

 // Right pane: TabView
 tabs=[[NSTabView alloc]initWithFrame:NSMakeRect(330,48,676,598)];
 [root addSubview:tabs];

 // --- Tab 1: Contact detail & edit ---
 NSTabViewItem *t1=[[NSTabViewItem alloc]initWithIdentifier:@"detail"];t1.label=@"联系人资料";
 NSView *v1=[[NSView alloc]initWithFrame:NSMakeRect(0,0,660,556)];t1.view=v1;
 detailHeader=[NSTextField labelWithString:@"请选择左侧联系人"];
 detailHeader.frame=NSMakeRect(14,518,630,26);detailHeader.font=[NSFont boldSystemFontOfSize:17];[v1 addSubview:detailHeader];
 detailMeta=[NSTextField wrappingLabelWithString:@""];
 detailMeta.frame=NSMakeRect(14,474,630,40);detailMeta.font=[NSFont systemFontOfSize:12];detailMeta.textColor=[NSColor secondaryLabelColor];[v1 addSubview:detailMeta];

 fRemark=[self mkField:v1 label:@"备注名" x:14 y:434 lw:68 fw:220 ph:@"自定义备注名（不被采集覆盖）"];
 fOrg=[self mkField:v1 label:@"公司/组织" x:320 y:434 lw:68 fw:248 ph:@"完整公司名称"];
 fDept=[self mkField:v1 label:@"部门" x:14 y:398 lw:68 fw:220 ph:@"所在部门"];
 fTitle=[self mkField:v1 label:@"职位" x:320 y:398 lw:68 fw:248 ph:@"职位/角色"];

 NSTextField *relLbl=[NSTextField labelWithString:@"关系分类"];relLbl.frame=NSMakeRect(14,365,68,18);relLbl.font=[NSFont systemFontOfSize:12];relLbl.textColor=[NSColor secondaryLabelColor];[v1 addSubview:relLbl];
 fRelation=[[NSComboBox alloc]initWithFrame:NSMakeRect(88,362,220,25)];
 [fRelation addItemsWithObjectValues:@[@"本人",@"同事",@"领导",@"客户",@"供应商",@"合作伙伴",@"外部联系人",@"机器人",@"未确认联系人",@"其他"]];
 [v1 addSubview:fRelation];

 fStarred=[NSButton checkboxWithTitle:@"收藏联系人 ★" target:nil action:NULL];
 fStarred.frame=NSMakeRect(326,363,160,24);[v1 addSubview:fStarred];

 fTags=[self mkField:v1 label:@"自定义标签" x:14 y:326 lw:68 fw:554 ph:@"多个标签用逗号分隔，例如：重点客户, 报价联系人"];

 NSTextField *noteLbl=[NSTextField labelWithString:@"个人备注"];noteLbl.frame=NSMakeRect(14,298,68,18);noteLbl.font=[NSFont systemFontOfSize:12];noteLbl.textColor=[NSColor secondaryLabelColor];[v1 addSubview:noteLbl];
 NSScrollView *nScroll=[NSTextView scrollableTextView];nScroll.frame=NSMakeRect(88,224,554,90);nScroll.borderType=NSBezelBorder;nScroll.hasVerticalScroller=YES;
 fNotes=nScroll.documentView;fNotes.richText=NO;fNotes.font=[NSFont systemFontOfSize:13];[v1 addSubview:nScroll];

 NSButton *saveBtn=[self mkBtn:@"保存联系人资料" action:@selector(saveProfile:) x:88 y:184 w:156 h:32 parent:v1];
 saveBtn.bezelColor=[NSColor systemBlueColor];

 summaryText=[NSTextField wrappingLabelWithString:@""];
 summaryText.frame=NSMakeRect(14,14,628,158);summaryText.font=[NSFont systemFontOfSize:12];summaryText.selectable=YES;
 summaryText.backgroundColor=[NSColor colorWithWhite:0.97 alpha:1];summaryText.drawsBackground=YES;[v1 addSubview:summaryText];
 [tabs addTabViewItem:t1];

 // --- Tab 2: Source identities, split, and cross-session messages ---
 NSTabViewItem *t2=[[NSTabViewItem alloc]initWithIdentifier:@"identities"];t2.label=@"来源身份与消息";
 NSView *v2=[[NSView alloc]initWithFrame:NSMakeRect(0,0,660,556)];t2.view=v2;
 NSTextField *idHdr=[NSTextField labelWithString:@"该人员在不同会话中的来源身份（拆分仅移动所选单个身份，不影响同群其他人）"];
 idHdr.frame=NSMakeRect(12,526,636,20);idHdr.font=[NSFont boldSystemFontOfSize:12];[v2 addSubview:idHdr];

 NSScrollView *idScroll=[[NSScrollView alloc]initWithFrame:NSMakeRect(12,354,636,166)];
 idScroll.hasVerticalScroller=YES;idScroll.borderType=NSBezelBorder;
 idTable=[[NSTableView alloc]initWithFrame:idScroll.bounds];
 idTable.headerView=nil;idTable.rowHeight=44;idTable.dataSource=self;idTable.delegate=self;
 NSTableColumn *idCol=[[NSTableColumn alloc]initWithIdentifier:@"ident"];idCol.width=616;[idTable addTableColumn:idCol];
 idScroll.documentView=idTable;[v2 addSubview:idScroll];

 [self mkBtn:@"拆分为新联系人" action:@selector(splitNew:) x:12 y:314 w:130 h:30 parent:v2];
 [self mkBtn:@"移入其他联系人…" action:@selector(splitMove:) x:148 y:314 w:140 h:30 parent:v2];
 [self mkBtn:@"退回待确认" action:@selector(splitUnassign:) x:294 y:314 w:108 h:30 parent:v2];
 [self mkBtn:@"恢复自动识别" action:@selector(restoreAutoLink:) x:408 y:314 w:118 h:30 parent:v2];

 NSTextField *msgHdr=[NSTextField labelWithString:@"跨会话有效历史消息样例（只读，保留原始会话来源）"];
 msgHdr.frame=NSMakeRect(12,286,636,20);msgHdr.font=[NSFont boldSystemFontOfSize:12];[v2 addSubview:msgHdr];
 NSScrollView *mScroll=[NSTextView scrollableTextView];mScroll.frame=NSMakeRect(12,12,636,268);mScroll.borderType=NSBezelBorder;mScroll.hasVerticalScroller=YES;
 msgSamplesView=mScroll.documentView;msgSamplesView.editable=NO;msgSamplesView.font=[NSFont systemFontOfSize:12];[v2 addSubview:mScroll];
 [tabs addTabViewItem:t2];

 // --- Tab 3: Candidates, manual merge, and operation log + undo ---
 NSTabViewItem *t3=[[NSTabViewItem alloc]initWithIdentifier:@"identity_ops"];t3.label=@"合并拆分与操作记录";
 NSView *v3=[[NSView alloc]initWithFrame:NSMakeRect(0,0,660,556)];t3.view=v3;
 NSTextField *candHdr=[NSTextField labelWithString:@"疑似重复联系人候选（需人工确认，不会强行自动合并）"];
 candHdr.frame=NSMakeRect(12,526,636,20);candHdr.font=[NSFont boldSystemFontOfSize:12];[v3 addSubview:candHdr];

 NSScrollView *candScroll=[[NSScrollView alloc]initWithFrame:NSMakeRect(12,354,636,166)];
 candScroll.hasVerticalScroller=YES;candScroll.borderType=NSBezelBorder;
 candTable=[[NSTableView alloc]initWithFrame:candScroll.bounds];
 candTable.headerView=nil;candTable.rowHeight=64;candTable.dataSource=self;candTable.delegate=self;
 NSTableColumn *candCol=[[NSTableColumn alloc]initWithIdentifier:@"cand"];candCol.width=616;[candTable addTableColumn:candCol];
 candScroll.documentView=candTable;[v3 addSubview:candScroll];

 [self mkBtn:@"确认合并（是同一人）" action:@selector(confirmMergeCandidate:) x:12 y:314 w:168 h:30 parent:v3];
 [self mkBtn:@"确认不是同一人" action:@selector(rejectMergeCandidate:) x:188 y:314 w:136 h:30 parent:v3];
 [self mkBtn:@"手动合并任意两人…" action:@selector(manualMergeDialog:) x:332 y:314 w:160 h:30 parent:v3];

 NSTextField *opsHdr=[NSTextField labelWithString:@"身份操作历史记录（合并/拆分/拒绝/撤销，支持安全撤销）"];
 opsHdr.frame=NSMakeRect(12,284,636,20);opsHdr.font=[NSFont boldSystemFontOfSize:12];[v3 addSubview:opsHdr];
 NSScrollView *opsScroll=[[NSScrollView alloc]initWithFrame:NSMakeRect(12,50,636,228)];
 opsScroll.hasVerticalScroller=YES;opsScroll.borderType=NSBezelBorder;
 opsTable=[[NSTableView alloc]initWithFrame:opsScroll.bounds];
 opsTable.headerView=nil;opsTable.rowHeight=40;opsTable.dataSource=self;opsTable.delegate=self;
 NSTableColumn *opsCol=[[NSTableColumn alloc]initWithIdentifier:@"ops"];opsCol.width=616;[opsTable addTableColumn:opsCol];
 opsScroll.documentView=opsTable;[v3 addSubview:opsScroll];

 [self mkBtn:@"撤销选中操作" action:@selector(undoSelectedOp:) x:12 y:12 w:140 h:30 parent:v3];
 [tabs addTabViewItem:t3];

 // --- Tab 4: Independent Unassigned / Pending Review Identities (Fix 02) ---
 unassignedTab=[[NSTabViewItem alloc]initWithIdentifier:@"unassigned"];unassignedTab.label=@"待确认身份";
 NSView *v4=[[NSView alloc]initWithFrame:NSMakeRect(0,0,660,556)];unassignedTab.view=v4;
 NSTextField *uHdr=[NSTextField labelWithString:@"未归属任何联系人的来源身份（含手动退回待确认，独立于已确认联系人，重启后保留）"];
 uHdr.frame=NSMakeRect(12,526,636,20);uHdr.font=[NSFont boldSystemFontOfSize:12];[v4 addSubview:uHdr];

 NSScrollView *uScroll=[[NSScrollView alloc]initWithFrame:NSMakeRect(12,62,636,456)];
 uScroll.hasVerticalScroller=YES;uScroll.borderType=NSBezelBorder;
 unassignedTable=[[NSTableView alloc]initWithFrame:uScroll.bounds];
 unassignedTable.headerView=nil;unassignedTable.rowHeight=54;unassignedTable.dataSource=self;unassignedTable.delegate=self;
 NSTableColumn *uCol=[[NSTableColumn alloc]initWithIdentifier:@"unassigned"];uCol.width=616;[unassignedTable addTableColumn:uCol];
 uScroll.documentView=unassignedTable;[v4 addSubview:uScroll];

 [self mkBtn:@"恢复自动识别" action:@selector(restoreUnassignedAuto:) x:12 y:18 w:126 h:30 parent:v4];
 [self mkBtn:@"关联已有联系人…" action:@selector(assignUnassignedToPerson:) x:146 y:18 w:148 h:30 parent:v4];
 [self mkBtn:@"创建新联系人" action:@selector(createPersonFromUnassigned:) x:302 y:18 w:126 h:30 parent:v4];
 [self mkBtn:@"撤销上次解除" action:@selector(undoUnassignedOp:) x:436 y:18 w:126 h:30 parent:v4];
 [tabs addTabViewItem:unassignedTab];

 // Bottom status bar
 barStatus=[NSTextField labelWithString:@"就绪"];
 barStatus.frame=NSMakeRect(330,14,676,22);barStatus.font=[NSFont systemFontOfSize:12];barStatus.textColor=[NSColor secondaryLabelColor];
 [root addSubview:barStatus];
}

-(void)showPanel{
 [self reloadAll];
 [_win center];
 [_win makeKeyAndOrderFront:nil];
 [NSApp activateIgnoringOtherApps:YES];
}

-(void)showPanelForPerson:(NSNumber*)personID{
 if(personID)selectedPersonID=personID;
 [self reloadAll];
 [tabs selectTabViewItemAtIndex:0];
 [_win center];
 [_win makeKeyAndOrderFront:nil];
 [NSApp activateIgnoringOtherApps:YES];
}

-(void)showUnassignedTab{
 [self reloadAll];
 [tabs selectTabViewItem:unassignedTab];
 [_win center];
 [_win makeKeyAndOrderFront:nil];
 [NSApp activateIgnoringOtherApps:YES];
}

-(void)controlTextDidChange:(NSNotification*)note{
 if(note.object==searchBox)[self reloadAll];
}

-(NSString*)currentFilterCode{
 NSArray *codes=@[@"all",@"starred",@"human",@"bot",@"unverified"];
 NSInteger idx=filterPop.indexOfSelectedItem;
 return (idx>=0&&idx<codes.count)?codes[idx]:@"all";
}

-(void)applyPanelState:(NSDictionary*)res{
 if(![res[@"ok"] boolValue]){barStatus.stringValue=[@"读取联系人失败：" stringByAppendingString:res[@"error"]?:@""];return;}
 contacts=[res[@"contacts"] isKindOfClass:NSArray.class]?res[@"contacts"]:@[];
 candidates=[res[@"candidates"] isKindOfClass:NSArray.class]?res[@"candidates"]:@[];
 operations=[res[@"operations"] isKindOfClass:NSArray.class]?res[@"operations"]:@[];
 unassignedList=[res[@"unassigned"] isKindOfClass:NSArray.class]?res[@"unassigned"]:@[];
 [contactTable reloadData];
 [candTable reloadData];
 [opsTable reloadData];
 [unassignedTable reloadData];
 unassignedTab.label=unassignedList.count?[NSString stringWithFormat:@"待确认身份 (%lu)",(unsigned long)unassignedList.count]:@"待确认身份";

 NSInteger selIdx=-1;
 if(selectedPersonID){
  for(NSInteger i=0;i<(NSInteger)contacts.count;i++){if([contacts[i][@"person_id"] isEqual:selectedPersonID]){selIdx=i;break;}}
 }
 if(selIdx<0&&contacts.count>0)selIdx=0;
 if(selIdx>=0){
  selectedPersonID=contacts[selIdx][@"person_id"];
  [contactTable selectRowIndexes:[NSIndexSet indexSetWithIndex:selIdx] byExtendingSelection:NO];
  NSDictionary *det=[res[@"detail"] isKindOfClass:NSDictionary.class]?res[@"detail"]:nil;
  if(det&&[det[@"person_id"] isEqual:selectedPersonID]){[self applyDetailDict:det];}
  else {[self loadDetailForPerson:selectedPersonID];}
 }else{
  selectedPersonID=nil;currentDetail=nil;identities=@[];[idTable reloadData];
  detailHeader.stringValue=@"无匹配联系人";detailMeta.stringValue=@"";summaryText.stringValue=@"";msgSamplesView.string=@"";
 }
 NSString *myOrg=[res[@"my_org"] isKindOfClass:NSString.class]?res[@"my_org"]:@"";
 barStatus.stringValue=[NSString stringWithFormat:@"共 %lu 位联系人 · 待确认身份 %lu 个 · 疑似候选 %lu 组 · 操作记录 %lu 条%@",
  (unsigned long)contacts.count,(unsigned long)unassignedList.count,(unsigned long)candidates.count,(unsigned long)operations.count,
  myOrg.length?[@" · 我的组织：" stringByAppendingString:myOrg]:@""];
}

-(NSArray<NSString*>*)panelStateArgs{
 NSMutableArray *args=[NSMutableArray arrayWithObjects:@"panel-state",@"--search",searchBox.stringValue?:@"",@"--filter",[self currentFilterCode],nil];
 if(selectedPersonID){[args addObject:@"--person"];[args addObject:selectedPersonID.stringValue];}
 return args;
}

-(void)reloadAll{
 // P1: Single bundled read-only CLI call (1 subprocess instead of 5, ZERO SQLite write locks!)
 NSDictionary *res=runContactsCLI([self panelStateArgs]);
 [self applyPanelState:res];
}

-(void)loadDetailForPerson:(NSNumber*)pid{
 if(!pid)return;
 selectedPersonID=pid;
 NSDictionary *res=runContactsCLI(@[@"detail",@"--person",pid.stringValue,@"--limit",@"40"]);
 if(![res[@"ok"] boolValue]||![res[@"detail"] isKindOfClass:NSDictionary.class]){
  barStatus.stringValue=[@"加载详情失败：" stringByAppendingString:res[@"error"]?:@""];return;
 }
 [self applyDetailDict:res[@"detail"]];
}

-(void)applyDetailDict:(NSDictionary*)detailDict{
 currentDetail=detailDict;
 NSString *disp=xjContactsStr(currentDetail[@"display_name"]);
 NSString *rem=xjContactsStr(currentDetail[@"remark_name"]);
 detailHeader.stringValue=rem.length?[NSString stringWithFormat:@"%@（原名：%@）",rem,disp]:disp;
 NSArray *former=[currentDetail[@"former_names"] isKindOfClass:NSArray.class]?currentDetail[@"former_names"]:@[];
 NSString *av=xjContactsStr(currentDetail[@"avatar_hash"]);
 NSString *suid=xjContactsStr(currentDetail[@"stable_user_id"]);
 detailMeta.stringValue=[NSString stringWithFormat:@"编号 #%@ · 平台 %@/%@ · 状态 %@（置信度 %@） · 头像指纹 %@ · 稳定ID %@%@",
  currentDetail[@"person_id"]?:@"-",xjContactsStr(currentDetail[@"platform"]),xjContactsStr(currentDetail[@"account_id"]),
  statusLabelCN(currentDetail[@"identity_status"]),currentDetail[@"confidence"]?:@0,
  av.length?av:@"无可靠头像",suid.length?suid:@"未暴露",
  former.count?[@" · 曾用名：" stringByAppendingString:[former componentsJoinedByString:@"、"]]:@""];

 fRemark.stringValue=rem;
 fOrg.stringValue=xjContactsStr(currentDetail[@"organization"]);
 fDept.stringValue=xjContactsStr(currentDetail[@"department"]);
 fTitle.stringValue=xjContactsStr(currentDetail[@"job_title"]);
 NSString *relStr=xjContactsStr(currentDetail[@"relation_type"]);
 fRelation.stringValue=relStr.length?relStr:@"未确认联系人";
 fStarred.state=[currentDetail[@"is_starred"] respondsToSelector:@selector(boolValue)]&&[currentDetail[@"is_starred"] boolValue]?NSControlStateValueOn:NSControlStateValueOff;
 NSArray *tags=[currentDetail[@"tags"] isKindOfClass:NSArray.class]?currentDetail[@"tags"]:@[];
 fTags.stringValue=[tags componentsJoinedByString:@", "];
 fNotes.string=xjContactsStr(currentDetail[@"notes"]);

 NSMutableString *sum=[NSMutableString string];
 NSArray *rooms=[currentDetail[@"rooms"] isKindOfClass:NSArray.class]?currentDetail[@"rooms"]:@[];
 NSArray *groups=[currentDetail[@"shared_groups"] isKindOfClass:NSArray.class]?currentDetail[@"shared_groups"]:@[];
 [sum appendFormat:@"有效历史消息：%@ 条 · 涉及会话：%lu 个 · 共同群聊：%lu 个\n",
  currentDetail[@"total_messages"]?:@0,(unsigned long)rooms.count,(unsigned long)groups.count];
 if(rooms.count){
  NSMutableArray *rp=[NSMutableArray array];
  for(NSDictionary *r in rooms)[rp addObject:[NSString stringWithFormat:@"%@(%@,%@条)",xjContactsStr(r[@"room_title"]),xjContactsStr(r[@"room_kind"]),r[@"message_count"]?:@0]];
  [sum appendFormat:@"所属会话：%@\n",[rp componentsJoinedByString:@"、"]];
 }
 if(groups.count){
  NSMutableArray *gp=[NSMutableArray array];
  for(NSDictionary *g in groups)[gp addObject:xjContactsStr(g[@"room_title"])];
  [sum appendFormat:@"共同群聊：%@\n",[gp componentsJoinedByString:@"、"]];
 }
 NSString *fsStr=xjContactsStr(currentDetail[@"first_seen"]);
 NSString *lsStr=xjContactsStr(currentDetail[@"last_seen"]);
 NSString *fmtStr=xjContactsStr(currentDetail[@"first_message_time"]);
 NSString *lmtStr=xjContactsStr(currentDetail[@"last_message_time"]);
 [sum appendFormat:@"资料来源：组织=%@ · 关系=%@ · 首次采集=%@ · 最近采集=%@\n",
  xjContactsStr(currentDetail[@"organization_source"]),xjContactsStr(currentDetail[@"relation_source"]),
  fsStr.length?fsStr:@"-",lsStr.length?lsStr:@"-"];
 [sum appendFormat:@"可信消息时间：%@ ~ %@",
  fmtStr.length?fmtStr:@"未捕获明确发送时间",
  lmtStr.length?lmtStr:@"未捕获明确发送时间"];
 summaryText.stringValue=sum;

 identities=[currentDetail[@"identities"] isKindOfClass:NSArray.class]?currentDetail[@"identities"]:@[];
 [idTable reloadData];

 NSMutableString *ms=[NSMutableString string];
 NSArray *msgs=[currentDetail[@"messages"] isKindOfClass:NSArray.class]?currentDetail[@"messages"]:@[];
 for(NSDictionary *m in msgs){
  NSString *rk=[xjContactsStr(m[@"room_kind"]) isEqual:@"group"]?@"群聊":([xjContactsStr(m[@"room_kind"]) isEqual:@"direct"]?@"私聊":@"会话");
  NSString *tmStr=xjContactsStr(m[@"sent_at"]);
  NSString *tm=tmStr.length?[NSString stringWithFormat:@" · %@",tmStr]:@"";
  [ms appendFormat:@"[%@ · %@]%@  %@\n",xjContactsStr(m[@"room_title"]),rk,tm,xjContactsStr(m[@"body"])];
 }
 msgSamplesView.string=ms.length?ms:@"暂无有效历史消息样例。";
}

-(void)notifyMutated{
 if(self.onMutated)self.onMutated();
}

-(void)saveProfile:(id)sender{
 if(!selectedPersonID)return;
 NSDictionary *res=runContactsCLI(@[
  @"update",@"--person",selectedPersonID.stringValue,
  @"--remark",fRemark.stringValue?:@"",
  @"--org",fOrg.stringValue?:@"",
  @"--dept",fDept.stringValue?:@"",
  @"--title",fTitle.stringValue?:@"",
  @"--relation",fRelation.stringValue?:@"未确认联系人",
  @"--tags",fTags.stringValue?:@"",
  @"--notes",fNotes.string?:@"",
  @"--starred",fStarred.state==NSControlStateValueOn?@"1":@"0"
 ]);
 if(![res[@"ok"] boolValue]){barStatus.stringValue=[@"保存失败：" stringByAppendingString:res[@"error"]?:@""];return;}
 [self reloadAll];[self notifyMutated];
 barStatus.stringValue=@"已保存联系人资料（手动修改不会被后续自动采集覆盖）";
}

-(void)editMyOrg:(id)sender{
 NSDictionary *cur=runContactsCLI(@[@"my-org"]);
 NSAlert *a=[NSAlert new];a.messageText=@"设置我的组织全称";
 a.informativeText=@"用于自动区分同事与外部联系人（仅在双方组织全称一致时标记同事，不会覆盖您手动修改的关系）。";
 NSTextField *f=[NSTextField textFieldWithString:cur[@"my_org"]?:@""];f.frame=NSMakeRect(0,0,340,26);a.accessoryView=f;
 [a addButtonWithTitle:@"保存"];[a addButtonWithTitle:@"取消"];
 if([a runModal]!=NSAlertFirstButtonReturn)return;
 NSDictionary *res=runContactsCLI(@[@"my-org",@"--set",trim(f.stringValue)]);
 if(![res[@"ok"] boolValue]){barStatus.stringValue=[@"保存失败：" stringByAppendingString:res[@"error"]?:@""];return;}
 [self reloadAll];[self notifyMutated];
 barStatus.stringValue=@"已更新我的组织并重新评估自动分类";
}

-(NSDictionary*)selectedIdentityRow{
 NSInteger r=idTable.selectedRow;
 return (r>=0&&r<identities.count)?identities[r]:nil;
}

-(void)splitNew:(id)sender{
 NSDictionary *idRow=[self selectedIdentityRow];
 if(!idRow){barStatus.stringValue=@"请先在上方列表中选择一个来源身份";return;}
 NSAlert *a=[NSAlert new];a.messageText=@"将所选来源身份拆分为新联系人？";
 a.informativeText=[NSString stringWithFormat:@"来源会话：%@ · 身份标签：%@ · 受影响消息：%@ 条。\n拆分仅移动此单个来源身份，不影响同群其他成员。",idRow[@"room_title"],idRow[@"label"],idRow[@"message_count"]];
 NSTextField *nf=[NSTextField textFieldWithString:idRow[@"label"]?:@""];nf.frame=NSMakeRect(0,0,280,26);a.accessoryView=nf;
 [a addButtonWithTitle:@"确认拆分"];[a addButtonWithTitle:@"取消"];
 if([a runModal]!=NSAlertFirstButtonReturn)return;
 NSDictionary *res=runContactsCLI(@[@"split",@"--identity",[idRow[@"identity_id"] stringValue],@"--mode",@"new_person",@"--name",trim(nf.stringValue)]);
 if(![res[@"ok"] boolValue]){barStatus.stringValue=[@"拆分失败：" stringByAppendingString:res[@"error"]?:@""];return;}
 [self reloadAll];[self notifyMutated];
 barStatus.stringValue=[NSString stringWithFormat:@"已拆分为新联系人 #%@（操作 #%@，可撤销）",res[@"result"][@"new_person_id"],res[@"result"][@"op_id"]];
}

-(void)splitMove:(id)sender{
 NSDictionary *idRow=[self selectedIdentityRow];
 if(!idRow){barStatus.stringValue=@"请先选择一个来源身份";return;}
 NSPopUpButton *pop=[[NSPopUpButton alloc]initWithFrame:NSMakeRect(0,0,300,28) pullsDown:NO];
 for(NSDictionary *c in contacts){
  if([c[@"person_id"] isEqual:selectedPersonID]||[c[@"kind"] isEqual:@"self"])continue;
  NSString *t=[NSString stringWithFormat:@"#%@ %@ (%@)",c[@"person_id"],c[@"display_name"],c[@"relation_type"]];
  NSMenuItem *it=[[NSMenuItem alloc]initWithTitle:t action:nil keyEquivalent:@""];it.representedObject=c[@"person_id"];
  [pop.menu addItem:it];
 }
 if(!pop.numberOfItems){barStatus.stringValue=@"没有可移入的其他联系人";return;}
 NSAlert *a=[NSAlert new];a.messageText=@"将来源身份移入已有联系人";
 a.informativeText=[NSString stringWithFormat:@"移动身份 #%@（%@ · %@ 条消息）至：",idRow[@"identity_id"],idRow[@"room_title"],idRow[@"message_count"]];
 a.accessoryView=pop;[a addButtonWithTitle:@"确认移入"];[a addButtonWithTitle:@"取消"];
 if([a runModal]!=NSAlertFirstButtonReturn)return;
 NSNumber *dst=pop.selectedItem.representedObject;
 NSDictionary *res=runContactsCLI(@[@"split",@"--identity",[idRow[@"identity_id"] stringValue],@"--mode",@"move_to_person",@"--target",dst.stringValue]);
 if(![res[@"ok"] boolValue]){barStatus.stringValue=[@"移入失败：" stringByAppendingString:res[@"error"]?:@""];return;}
 [self reloadAll];[self notifyMutated];
 barStatus.stringValue=[NSString stringWithFormat:@"已移入联系人 #%@（操作 #%@，可撤销）",dst,res[@"result"][@"op_id"]];
}

-(void)splitUnassign:(id)sender{
 NSDictionary *idRow=[self selectedIdentityRow];
 if(!idRow){barStatus.stringValue=@"请先选择一个来源身份";return;}
 NSAlert *a=[NSAlert new];a.messageText=@"将所选来源身份退回待确认状态？";
 a.informativeText=[NSString stringWithFormat:@"来源会话：%@ · 受影响消息：%@ 条。不会删除任何消息，后续新消息也会保持待确认，直到您手动恢复或撤销。",idRow[@"room_title"],idRow[@"message_count"]];
 [a addButtonWithTitle:@"确认退回"];[a addButtonWithTitle:@"取消"];
 if([a runModal]!=NSAlertFirstButtonReturn)return;
 NSDictionary *res=runContactsCLI(@[@"split",@"--identity",[idRow[@"identity_id"] stringValue],@"--mode",@"unassign"]);
 if(![res[@"ok"] boolValue]){barStatus.stringValue=[@"操作失败：" stringByAppendingString:res[@"error"]?:@""];return;}
 [self reloadAll];[tabs selectTabViewItem:unassignedTab];[self notifyMutated];
 barStatus.stringValue=[NSString stringWithFormat:@"已退回待确认（操作 #%@），已切至「待确认身份」页可随时恢复或撤销",res[@"result"][@"op_id"]];
}

-(NSDictionary*)selectedUnassignedRow{
 NSInteger r=unassignedTable.selectedRow;
 return (r>=0&&r<unassignedList.count)?unassignedList[r]:nil;
}

-(void)runRecoveryAction:(NSArray<NSString*>*)mutArgs interactive:(BOOL)interactive busyText:(NSString*)busyText onSuccess:(NSString*(^)(NSDictionary *res))msgBuilder{
 if(recoveryBusy){barStatus.stringValue=@"正在处理上一项恢复操作，请稍候…";return;}
 if(!interactive){
  NSDictionary *res=runContactsCLI(mutArgs);
  if(![res[@"ok"] boolValue]){barStatus.stringValue=[@"操作失败：" stringByAppendingString:res[@"error"]?:@""];return;}
  NSString *okMsg=msgBuilder(res);
  [self reloadAll];[self notifyMutated];
  barStatus.stringValue=okMsg;
  return;
 }
 recoveryBusy=YES;
 barStatus.stringValue=busyText;
 NSString *kw=searchBox.stringValue?:@"",*fk=[self currentFilterCode];
 __weak ContactsPanelController *ws=self;
 dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED,0),^{
  NSDictionary *res=runContactsCLI(mutArgs);
  NSDictionary *state=nil;
  NSNumber *nextPid=nil;
  if([res[@"ok"] boolValue]){
   id np=res[@"result"][@"person_id"]?:res[@"result"][@"new_person_id"];
   if([np isKindOfClass:NSNumber.class])nextPid=np;
   NSMutableArray *pargs=[NSMutableArray arrayWithObjects:@"panel-state",@"--search",kw,@"--filter",fk,nil];
   if(nextPid){[pargs addObject:@"--person"];[pargs addObject:nextPid.stringValue];}
   state=runContactsCLI(pargs);
  }
  dispatch_async(dispatch_get_main_queue(),^{
   ContactsPanelController *ss=ws;if(!ss)return;
   ss->recoveryBusy=NO;
   if(![res[@"ok"] boolValue]){ss->barStatus.stringValue=[@"操作失败：" stringByAppendingString:res[@"error"]?:@""];return;}
   NSString *okMsg=msgBuilder(res);
   if(nextPid)ss->selectedPersonID=nextPid;
   if(state)[ss applyPanelState:state];
   else [ss reloadAll];
   [ss notifyMutated];
   ss->barStatus.stringValue=okMsg;
  });
 });
}

-(void)restoreUnassignedAuto:(id)sender{
 NSDictionary *uRow=[self selectedUnassignedRow];
 if(!uRow){barStatus.stringValue=@"请先在「待确认身份」列表中选择一个来源身份";return;}
 [self runRecoveryAction:@[@"restore-auto",@"--identity",[uRow[@"identity_id"] stringValue]]
             interactive:(sender!=nil)
                busyText:@"正在恢复自动识别…"
               onSuccess:^NSString*(NSDictionary *res){
  if([res[@"result"][@"person_id"] isKindOfClass:NSNumber.class])self->selectedPersonID=res[@"result"][@"person_id"];
  return [NSString stringWithFormat:@"已恢复自动识别并归入联系人 #%@（操作 #%@）",res[@"result"][@"person_id"]?:@"-",res[@"result"][@"op_id"]];
 }];
}

-(void)assignUnassignedToPerson:(id)sender{
 NSDictionary *uRow=[self selectedUnassignedRow];
 if(!uRow){barStatus.stringValue=@"请先在「待确认身份」列表中选择一个来源身份";return;}
 NSPopUpButton *pop=[[NSPopUpButton alloc]initWithFrame:NSMakeRect(0,0,300,28) pullsDown:NO];
 for(NSDictionary *c in contacts){
  if([c[@"kind"] isEqual:@"self"])continue;
  NSString *t=[NSString stringWithFormat:@"#%@ %@ (%@)",c[@"person_id"],c[@"display_name"],c[@"relation_type"]];
  NSMenuItem *it=[[NSMenuItem alloc]initWithTitle:t action:nil keyEquivalent:@""];it.representedObject=c[@"person_id"];
  [pop.menu addItem:it];
 }
 if(!pop.numberOfItems){barStatus.stringValue=@"没有可关联的已有联系人";return;}
 NSAlert *a=[NSAlert new];a.messageText=@"将待确认身份关联至已有联系人";
 a.informativeText=[NSString stringWithFormat:@"来源会话：%@ · 原始姓名：%@ · 消息 %@ 条。仍执行稳定用户ID与组织冲突检查。",uRow[@"room_title"],uRow[@"display_name"],uRow[@"message_count"]];
 a.accessoryView=pop;[a addButtonWithTitle:@"确认关联"];[a addButtonWithTitle:@"取消"];
 if([a runModal]!=NSAlertFirstButtonReturn)return;
 NSNumber *dst=pop.selectedItem.representedObject;
 NSDictionary *res=runContactsCLI(@[@"split",@"--identity",[uRow[@"identity_id"] stringValue],@"--mode",@"move_to_person",@"--target",dst.stringValue,@"--reason",@"assign_from_unassigned"]);
 if(![res[@"ok"] boolValue]){barStatus.stringValue=[@"关联失败：" stringByAppendingString:res[@"error"]?:@""];return;}
 selectedPersonID=dst;[self reloadAll];[self notifyMutated];
 barStatus.stringValue=[NSString stringWithFormat:@"已关联至联系人 #%@（操作 #%@，可撤销）",dst,res[@"result"][@"op_id"]];
}

-(void)createPersonFromUnassigned:(id)sender{
 NSDictionary *uRow=[self selectedUnassignedRow];
 if(!uRow){barStatus.stringValue=@"请先在「待确认身份」列表中选择一个来源身份";return;}
 NSAlert *a=[NSAlert new];a.messageText=@"为待确认身份创建新联系人";
 a.informativeText=[NSString stringWithFormat:@"来源会话：%@ · 原始姓名：%@ · 受影响消息：%@ 条。",uRow[@"room_title"],uRow[@"display_name"],uRow[@"message_count"]];
 NSTextField *nf=[NSTextField textFieldWithString:uRow[@"display_name"]?:@""];nf.frame=NSMakeRect(0,0,280,26);a.accessoryView=nf;
 [a addButtonWithTitle:@"创建联系人"];[a addButtonWithTitle:@"取消"];
 if([a runModal]!=NSAlertFirstButtonReturn)return;
 NSDictionary *res=runContactsCLI(@[@"split",@"--identity",[uRow[@"identity_id"] stringValue],@"--mode",@"new_person",@"--name",trim(nf.stringValue),@"--reason",@"create_from_unassigned"]);
 if(![res[@"ok"] boolValue]){barStatus.stringValue=[@"创建失败：" stringByAppendingString:res[@"error"]?:@""];return;}
 if([res[@"result"][@"new_person_id"] isKindOfClass:NSNumber.class])selectedPersonID=res[@"result"][@"new_person_id"];
 [self reloadAll];[self notifyMutated];
 barStatus.stringValue=[NSString stringWithFormat:@"已创建新联系人 #%@（操作 #%@，可撤销）",res[@"result"][@"new_person_id"],res[@"result"][@"op_id"]];
}

-(void)undoUnassignedOp:(id)sender{
 NSDictionary *uRow=[self selectedUnassignedRow];
 if(!uRow){barStatus.stringValue=@"请先在「待确认身份」列表中选择一个来源身份";return;}
 id opId=uRow[@"last_unassign_op_id"];
 if(!opId||opId==NSNull.null){barStatus.stringValue=@"该身份没有可撤销的上一次解除操作，请使用「恢复自动识别」或「关联已有联系人」";return;}
 [self runRecoveryAction:@[@"undo",@"--op",[opId stringValue]]
             interactive:(sender!=nil)
                busyText:@"正在撤销上次解除操作…"
               onSuccess:^NSString*(NSDictionary *res){
  return [NSString stringWithFormat:@"已撤销解除操作 #%@，来源身份已恢复原联系人",opId];
 }];
}

-(void)restoreAutoLink:(id)sender{
 NSDictionary *idRow=[self selectedIdentityRow];
 if(!idRow){barStatus.stringValue=@"请先选择一个来源身份";return;}
 NSDictionary *res=runContactsCLI(@[@"restore-auto",@"--identity",[idRow[@"identity_id"] stringValue]]);
 if(![res[@"ok"] boolValue]){barStatus.stringValue=[@"恢复失败：" stringByAppendingString:res[@"error"]?:@""];return;}
 [self reloadAll];[self notifyMutated];
 barStatus.stringValue=[NSString stringWithFormat:@"已恢复自动识别（操作 #%@）",res[@"result"][@"op_id"]];
}

-(void)confirmMergeCandidate:(id)sender{
 NSInteger r=candTable.selectedRow;
 if(r<0||r>=candidates.count){barStatus.stringValue=@"请先选择一组疑似重复联系人";return;}
 NSDictionary *c=candidates[r],*pa=c[@"person_a"],*pb=c[@"person_b"];
 NSAlert *a=[NSAlert new];a.messageText=[NSString stringWithFormat:@"确认合并「%@」与「%@」为同一人？",pa[@"display_name"],pb[@"display_name"]];
 a.informativeText=@"合并后保留全部来源身份与历史消息，不删除原始记录，后续可在下方操作记录中撤销。";
 [a addButtonWithTitle:@"确认合并"];[a addButtonWithTitle:@"取消"];
 if([a runModal]!=NSAlertFirstButtonReturn)return;
 NSDictionary *res=runContactsCLI(@[@"merge",@"--source",[pb[@"person_id"] stringValue],@"--target",[pa[@"person_id"] stringValue]]);
 if(![res[@"ok"] boolValue]){barStatus.stringValue=[@"合并失败：" stringByAppendingString:res[@"error"]?:@""];return;}
 selectedPersonID=pa[@"person_id"];[self reloadAll];[self notifyMutated];
 barStatus.stringValue=[NSString stringWithFormat:@"已合并为 #%@（操作 #%@，可随时撤销）",pa[@"person_id"],res[@"result"][@"op_id"]];
}

-(void)rejectMergeCandidate:(id)sender{
 NSInteger r=candTable.selectedRow;
 if(r<0||r>=candidates.count){barStatus.stringValue=@"请先选择一组疑似重复联系人";return;}
 NSDictionary *c=candidates[r],*pa=c[@"person_a"],*pb=c[@"person_b"];
 NSDictionary *res=runContactsCLI(@[@"reject",@"--a",[pa[@"person_id"] stringValue],@"--b",[pb[@"person_id"] stringValue]]);
 if(![res[@"ok"] boolValue]){barStatus.stringValue=[@"操作失败：" stringByAppendingString:res[@"error"]?:@""];return;}
 [self reloadAll];[self notifyMutated];
 barStatus.stringValue=@"已确认不是同一人并保存排除关系（重启后不会再自动合并或重复提醒）";
}

-(void)manualMergeDialog:(id)sender{
 NSMutableArray *humans=[NSMutableArray array];
 for(NSDictionary *c in contacts)if([c[@"kind"] isEqual:@"human"])[humans addObject:c];
 if(humans.count<2){barStatus.stringValue=@"至少需要两位真人联系人才能手动合并";return;}
 NSView *box=[[NSView alloc]initWithFrame:NSMakeRect(0,0,340,72)];
 NSPopUpButton *pSrc=[[NSPopUpButton alloc]initWithFrame:NSMakeRect(76,38,260,26) pullsDown:NO];
 NSPopUpButton *pDst=[[NSPopUpButton alloc]initWithFrame:NSMakeRect(76,6,260,26) pullsDown:NO];
 NSTextField *l1=[NSTextField labelWithString:@"并入来源："];l1.frame=NSMakeRect(0,41,72,20);[box addSubview:l1];[box addSubview:pSrc];
 NSTextField *l2=[NSTextField labelWithString:@"保留目标："];l2.frame=NSMakeRect(0,9,72,20);[box addSubview:l2];[box addSubview:pDst];
 for(NSDictionary *h in humans){
  NSString *t=[NSString stringWithFormat:@"#%@ %@ (%@条)",h[@"person_id"],h[@"display_name"],h[@"message_count"]];
  NSMenuItem *i1=[[NSMenuItem alloc]initWithTitle:t action:nil keyEquivalent:@""];i1.representedObject=h[@"person_id"];[pSrc.menu addItem:i1];
  NSMenuItem *i2=[[NSMenuItem alloc]initWithTitle:t action:nil keyEquivalent:@""];i2.representedObject=h[@"person_id"];[pDst.menu addItem:i2];
 }
 [pSrc selectItemAtIndex:1];[pDst selectItemAtIndex:0];
 NSAlert *a=[NSAlert new];a.messageText=@"手动合并两位联系人";a.informativeText=@"来源联系人的全部身份将关联到目标联系人，原始消息与身份完整保留。";
 a.accessoryView=box;[a addButtonWithTitle:@"确认合并"];[a addButtonWithTitle:@"取消"];
 if([a runModal]!=NSAlertFirstButtonReturn)return;
 NSNumber *src=pSrc.selectedItem.representedObject,*dst=pDst.selectedItem.representedObject;
 NSDictionary *res=runContactsCLI(@[@"merge",@"--source",src.stringValue,@"--target",dst.stringValue]);
 if(![res[@"ok"] boolValue]){barStatus.stringValue=[@"合并失败：" stringByAppendingString:res[@"error"]?:@""];return;}
 selectedPersonID=dst;[self reloadAll];[self notifyMutated];
 barStatus.stringValue=[NSString stringWithFormat:@"已将 #%@ 合并至 #%@（操作 #%@，可撤销）",src,dst,res[@"result"][@"op_id"]];
}

-(void)undoSelectedOp:(id)sender{
 NSInteger r=opsTable.selectedRow;
 if(r<0||r>=operations.count){barStatus.stringValue=@"请先选择一条操作记录";return;}
 NSDictionary *op=operations[r];
 NSDictionary *res=runContactsCLI(@[@"undo",@"--op",[op[@"op_id"] stringValue]]);
 if(![res[@"ok"] boolValue]){barStatus.stringValue=[@"撤销失败：" stringByAppendingString:res[@"error"]?:@""];return;}
 [self reloadAll];[self notifyMutated];
 barStatus.stringValue=[NSString stringWithFormat:@"已撤销操作 #%@，原有人员关系已恢复且消息未丢失",op[@"op_id"]];
}

-(NSInteger)numberOfRowsInTableView:(NSTableView*)t{
 if(t==contactTable)return contacts.count;
 if(t==idTable)return identities.count;
 if(t==candTable)return candidates.count;
 if(t==opsTable)return operations.count;
 if(t==unassignedTable)return unassignedList.count;
 return 0;
}

-(NSView*)tableView:(NSTableView*)t viewForTableColumn:(NSTableColumn*)col row:(NSInteger)row{
 if(t==contactTable){
  NSDictionary *c=contacts[row];
  NSView *v=[[NSView alloc]initWithFrame:NSMakeRect(0,0,272,62)];
  NSString *disp=c[@"display_name"]?:@"",*rem=c[@"remark_name"]?:@"";
  NSString *title=[NSString stringWithFormat:@"%@%@",[c[@"is_starred"] boolValue]?@"★ ":@"",rem.length?[NSString stringWithFormat:@"%@ (%@)",rem,disp]:disp];
  NSTextField *t1=[NSTextField labelWithString:title];t1.frame=NSMakeRect(8,38,256,18);t1.font=[NSFont boldSystemFontOfSize:13];t1.lineBreakMode=NSLineBreakByTruncatingTail;[v addSubview:t1];
  NSString *org=c[@"organization"]?:@"";
  NSString *sub=[NSString stringWithFormat:@"%@ · %@%@",c[@"relation_type"],statusLabelCN(c[@"identity_status"]),org.length?[@" · " stringByAppendingString:org]:@""];
  NSTextField *t2=[NSTextField labelWithString:sub];t2.frame=NSMakeRect(8,20,256,16);t2.font=[NSFont systemFontOfSize:11];t2.textColor=[NSColor secondaryLabelColor];t2.lineBreakMode=NSLineBreakByTruncatingTail;[v addSubview:t2];
  NSString *meta=[NSString stringWithFormat:@"会话 %@ 个 · 有效消息 %@ 条",c[@"room_count"],c[@"message_count"]];
  NSTextField *t3=[NSTextField labelWithString:meta];t3.frame=NSMakeRect(8,3,256,15);t3.font=[NSFont systemFontOfSize:11];t3.textColor=[NSColor tertiaryLabelColor];[v addSubview:t3];
  return v;
 }
 if(t==idTable){
  NSDictionary *d=identities[row];
  NSView *v=[[NSView alloc]initWithFrame:NSMakeRect(0,0,616,44)];
  NSString *l1=[NSString stringWithFormat:@"身份 #%@ · 会话「%@」(%@) · 标签：%@ · 消息 %@ 条",d[@"identity_id"],d[@"room_title"],d[@"room_kind"],d[@"label"],d[@"message_count"]];
  NSTextField *a=[NSTextField labelWithString:l1];a.frame=NSMakeRect(6,22,604,18);a.font=[NSFont boldSystemFontOfSize:12];a.lineBreakMode=NSLineBreakByTruncatingTail;[v addSubview:a];
  NSString *revNoteStr=xjContactsStr(d[@"review_note"]);
  NSString *revNote=revNoteStr.length?[NSString stringWithFormat:@" · %@",revNoteStr]:@"";
  NSString *l2=[NSString stringWithFormat:@"关联级别：%@ (%@) · 依据：%@%@",d[@"link_level"],d[@"link_source"],d[@"evidence"],revNote];
  NSTextField *b=[NSTextField labelWithString:l2];b.frame=NSMakeRect(6,4,604,16);b.font=[NSFont systemFontOfSize:11];b.textColor=[NSColor secondaryLabelColor];b.lineBreakMode=NSLineBreakByTruncatingTail;[v addSubview:b];
  return v;
 }
 if(t==candTable){
  NSDictionary *c=candidates[row],*pa=c[@"person_a"],*pb=c[@"person_b"];
  NSView *v=[[NSView alloc]initWithFrame:NSMakeRect(0,0,616,64)];
  NSString *l1=[NSString stringWithFormat:@"#%@ %@(%@条)  ⟷  #%@ %@(%@条) · 置信度 %@",pa[@"person_id"],pa[@"display_name"],pa[@"message_count"],pb[@"person_id"],pb[@"display_name"],pb[@"message_count"],c[@"confidence"]];
  NSTextField *a=[NSTextField labelWithString:l1];a.frame=NSMakeRect(6,42,604,18);a.font=[NSFont boldSystemFontOfSize:12];[v addSubview:a];
  NSString *same=[(NSArray*)c[@"same_evidence"] componentsJoinedByString:@"、"];
  NSString *conf=[(NSArray*)c[@"conflict_evidence"] componentsJoinedByString:@"、"];
  NSString *l2=[NSString stringWithFormat:@"相同：%@ ｜ 差异：%@",same.length?same:@"无",conf.length?conf:@"无"];
  NSTextField *b=[NSTextField labelWithString:l2];b.frame=NSMakeRect(6,22,604,16);b.font=[NSFont systemFontOfSize:11];b.textColor=[NSColor secondaryLabelColor];[v addSubview:b];
  NSTextField *s=[NSTextField labelWithString:c[@"suggestion"]?:@""];s.frame=NSMakeRect(6,4,604,16);s.font=[NSFont systemFontOfSize:11];s.textColor=[NSColor systemBlueColor];[v addSubview:s];
  return v;
 }
 if(t==unassignedTable){
  NSDictionary *u=unassignedList[row];
  NSView *v=[[NSView alloc]initWithFrame:NSMakeRect(0,0,616,54)];
  NSString *l1=[NSString stringWithFormat:@"身份 #%@ · 原始姓名：%@ · 来源会话「%@」(%@) · 受影响消息 %@ 条",
   u[@"identity_id"],u[@"display_name"],u[@"room_title"],u[@"room_kind"],u[@"message_count"]];
  NSTextField *a=[NSTextField labelWithString:l1];a.frame=NSMakeRect(6,30,604,18);a.font=[NSFont boldSystemFontOfSize:12];a.lineBreakMode=NSLineBreakByTruncatingTail;[v addSubview:a];
  NSString *st=[u[@"is_manual_unassigned"] boolValue]?@"手动退回待确认":@"未归属待确认";
  NSString *opTxt=(u[@"last_unassign_op_id"]&&u[@"last_unassign_op_id"]!=NSNull.null)?[NSString stringWithFormat:@" · 上次解除 #%@",u[@"last_unassign_op_id"]]:@"";
  NSString *l2=[NSString stringWithFormat:@"状态：%@ · 解除原因：%@%@",st,u[@"unassign_reason"]?:@"-",opTxt];
  NSTextField *b=[NSTextField labelWithString:l2];b.frame=NSMakeRect(6,8,604,16);b.font=[NSFont systemFontOfSize:11];b.textColor=[NSColor secondaryLabelColor];b.lineBreakMode=NSLineBreakByTruncatingTail;[v addSubview:b];
  return v;
 }
 NSDictionary *op=operations[row];
 NSView *v=[[NSView alloc]initWithFrame:NSMakeRect(0,0,616,40)];
 NSString *l1=[NSString stringWithFormat:@"#%@ [%@] %@ · %@ → %@ · %@ · %@",op[@"op_id"],op[@"op_type"],op[@"op_time"],op[@"source_person_id"]?:@"-",op[@"target_person_id"]?:@"-",op[@"actor"],[op[@"undone"] boolValue]?@"已撤销":@"生效中"];
 NSTextField *a=[NSTextField labelWithString:l1];a.frame=NSMakeRect(6,20,604,16);a.font=[NSFont boldSystemFontOfSize:11];[v addSubview:a];
 NSTextField *b=[NSTextField labelWithString:[NSString stringWithFormat:@"依据：%@ · 影响身份：%@",op[@"evidence"],op[@"affected_identities"]]];b.frame=NSMakeRect(6,3,604,15);b.font=[NSFont systemFontOfSize:11];b.textColor=[NSColor secondaryLabelColor];[v addSubview:b];
 return v;
}

-(void)tableViewSelectionDidChange:(NSNotification*)note{
 if(note.object==contactTable){
  NSInteger r=contactTable.selectedRow;
  if(r>=0&&r<contacts.count)[self loadDetailForPerson:contacts[r][@"person_id"]];
 }
}

-(BOOL)runSmokeTest{
 [self reloadAll];
 BOOL ok=contacts.count>0&&currentDetail!=nil&&[_win.contentView subviews].count>=4;
 printf("contacts_ui_smoke contacts=%lu unassigned=%lu candidates=%lu ops=%lu ok=%d\n",(unsigned long)contacts.count,(unsigned long)unassignedList.count,(unsigned long)candidates.count,(unsigned long)operations.count,ok);
 fflush(stdout);
 return ok;
}

-(BOOL)runUnassignedRecoveryUITest{
 @try{
  [self reloadAll];
  [tabs selectTabViewItem:unassignedTab];
  NSInteger beforeCount=[self numberOfRowsInTableView:unassignedTable];
  if(beforeCount<=0){
   printf("unassigned_ui_test before=0 ok=0\n");fflush(stdout);return NO;
  }
  [unassignedTable selectRowIndexes:[NSIndexSet indexSetWithIndex:0] byExtendingSelection:NO];
  NSString *action=NSProcessInfo.processInfo.environment[@"XINJIAN_UNASSIGNED_TEST_ACTION"]?:@"restore";
  if([action isEqual:@"undo"])[self undoUnassignedOp:nil];
  else [self restoreUnassignedAuto:nil];
  NSInteger afterCount=[self numberOfRowsInTableView:unassignedTable];
  BOOL ok=(beforeCount>=1)&&(afterCount==beforeCount-1);
  printf("unassigned_ui_test action=%s before=%ld after=%ld contacts=%lu ok=%d\n",action.UTF8String,(long)beforeCount,(long)afterCount,(unsigned long)contacts.count,ok);
  fflush(stdout);
  return ok;
 }@catch(NSException *ex){
  fprintf(stderr,"UNASSIGNED_UI_EXC: %s: %s\n%s\n",ex.name.UTF8String,ex.reason.UTF8String,ex.callStackSymbols.description.UTF8String);
  fflush(stderr);
  return NO;
 }
}
@end
