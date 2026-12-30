// Phase 8: Native macOS Multi-Account Management Center (AccountManagerController)
// Single source of truth: delegates all registry, storage, switch, stop & backup ops to account_ui_bridge.py.

static NSString *accountBridgeScriptPath(void){
 return xjRuntimePath(@"account_ui_bridge.py");
}

static NSDictionary *runAccountBridgeAction(NSDictionary *payload){
 NSString *script=accountBridgeScriptPath();
 if(![NSFileManager.defaultManager isReadableFileAtPath:script]){
  return @{@"ok":@NO,@"error_code":@"bridge_unavailable",@"error":[@"找不到 account_ui_bridge.py: " stringByAppendingString:script]};
 }
 NSTask *task=[NSTask new];
 task.executableURL=[NSURL fileURLWithPath:contactsPythonPath()];
 NSMutableArray *args=[NSMutableArray arrayWithObjects:@"-B",script,nil];
 NSString *envRoot=NSProcessInfo.processInfo.environment[@"XINJIAN_DATA_ROOT"];
 if(envRoot.length)[args addObjectsFromArray:@[@"--base-root",envRoot]];
 task.arguments=args;
 NSPipe *inPipe=[NSPipe pipe],*outPipe=[NSPipe pipe],*errPipe=[NSPipe pipe];
 task.standardInput=inPipe;task.standardOutput=outPipe;task.standardError=errPipe;
 NSError *err=nil;
 if(![task launchAndReturnError:&err]){
  return @{@"ok":@NO,@"error_code":@"bridge_unavailable",@"error":err.localizedDescription?:@"无法启动账号管理桥接器"};
 }
 NSData *reqData=[NSJSONSerialization dataWithJSONObject:(payload?:@{@"action":@"status"}) options:0 error:nil];
 @try{
  if(reqData.length)[inPipe.fileHandleForWriting writeData:reqData];
  [inPipe.fileHandleForWriting closeFile];
 }@catch(NSException *e){}
 __block NSData *outData=nil,*errData=nil;
 dispatch_group_t grp=dispatch_group_create();
 dispatch_queue_t ioq=dispatch_get_global_queue(QOS_CLASS_USER_INITIATED,0);
 dispatch_group_async(grp,ioq,^{outData=[outPipe.fileHandleForReading readDataToEndOfFile];});
 dispatch_group_async(grp,ioq,^{errData=[errPipe.fileHandleForReading readDataToEndOfFile];});
 long timedOut=dispatch_group_wait(grp,dispatch_time(DISPATCH_TIME_NOW,(int64_t)(15*NSEC_PER_SEC)));
 if(timedOut!=0){
  if(task.isRunning)[task terminate];
  return @{@"ok":@NO,@"error_code":@"timeout",@"error":@"账号管理桥接器调用超时，操作结果未确认"};
 }
 [task waitUntilExit];
 if(outData.length){
  NSDictionary *parsed=[NSJSONSerialization JSONObjectWithData:outData options:0 error:nil];
  if([parsed isKindOfClass:NSDictionary.class])return parsed;
 }
 NSString *es=[[NSString alloc]initWithData:errData encoding:NSUTF8StringEncoding]?:@"未知错误";
 return @{@"ok":@NO,@"error_code":@"bridge_invalid_response",@"error":[es stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet]};
}

static NSDictionary *classifyGlobalStopResult(NSDictionary *res){
 // P1-02: Strictly distinguish success, partial_failure, complete_failure, timeout, and bridge_unavailable.
 // NEVER report global stop succeeded unless global_stop_active is explicitly confirmed true!
 if(![res isKindOfClass:NSDictionary.class]){
  return @{@"outcome":@"bridge_unavailable",@"title":@"全局急停执行失败（桥接器不可用）",@"info":@"未收到账号管理桥接器响应，全局急停未确认生效，请立即检查系统状态。"};
 }
 NSString *ec=[res[@"error_code"] isKindOfClass:NSString.class]?res[@"error_code"]:@"";
 NSString *errMsg=[res[@"error"] isKindOfClass:NSString.class]?res[@"error"]:@"";
 if([ec isEqualToString:@"bridge_unavailable"]||[ec isEqualToString:@"bridge_invalid_response"]||[ec isEqualToString:@"bridge_launch_failed"]){
  return @{@"outcome":@"bridge_unavailable",@"title":@"全局急停执行失败（桥接器不可用）",@"info":errMsg.length?errMsg:@"账号管理桥接器不可用，全局急停未确认生效。"};
 }
 if([ec isEqualToString:@"timeout"]){
  return @{@"outcome":@"timeout",@"title":@"全局急停调用超时（未确认生效）",@"info":errMsg.length?errMsg:@"桥接器响应超时，请点击「刷新状态」确认全局急停是否已生效。"};
 }
 BOOL flagActive=[res[@"global_stop_active"] boolValue];
 NSDictionary *st=[res[@"status"] isKindOfClass:NSDictionary.class]?res[@"status"]:nil;
 BOOL persistedActive=st?([st[@"global_emergency_stop"] isKindOfClass:NSDictionary.class]&&[st[@"global_emergency_stop"][@"active"] boolValue]):flagActive;
 BOOL stopConfirmed=(flagActive&&persistedActive);
 if(!stopConfirmed){
  return @{@"outcome":@"complete_failure",@"title":@"全局急停执行失败（未确认生效）",@"info":errMsg.length?errMsg:@"未能确认全局紧急停止标志写入成功，请检查外接盘 数据盘 与账号注册库后重试。"};
 }
 if([res[@"partial_failure"] boolValue]||![res[@"ok"] boolValue]){
  NSInteger pcnt=[res[@"pending_cleanup_count"] integerValue];
  return @{@"outcome":@"partial_failure",@"title":@"全局急停已激活（存在待清理库）",@"info":[NSString stringWithFormat:@"全局急停标志已确认生效，但有 %ld 个账号数据库暂不可访问未能完成授权清理，恢复后需先完成清理补偿。",(long)pcnt]};
 }
 return @{@"outcome":@"success",@"title":@"全局急停已激活",@"info":@"全局急停已确认生效，全部账号已暂停并撤销待用授权。"};
}

@interface AccountManagerController : NSObject<NSTableViewDataSource,NSTableViewDelegate>
@property (nonatomic, copy) void (^onAccountContextChanged)(NSDictionary *statusSnap);
@property (nonatomic, strong) NSDictionary *lastStatus;
-(void)showPanel;
-(void)refreshStatus;
-(NSPanel*)panelWindow;
-(NSArray<NSDictionary*>*)currentAccounts;
-(BOOL)verifyControlsReady;
@end

@implementation AccountManagerController {
 NSPanel *panel;
 NSTextField *bannerLbl,*detailLbl;
 NSTableView *acctTable;
 NSArray<NSDictionary*> *accounts;
 NSButton *switchBtn,*newBtn,*pauseBtn,*restrictBtn,*archiveBtn,*backupBtn,*restoreBtn,*globalStopBtn,*clearStopBtn,*refreshBtn,*bindIdentityBtn;
}

 -(void)ensurePanel{
 if(panel)return;
 panel=[[NSPanel alloc] initWithContentRect:NSMakeRect(0,0,820,520)
                                 styleMask:NSWindowStyleMaskTitled|NSWindowStyleMaskClosable|NSWindowStyleMaskResizable
                                   backing:NSBackingStoreBuffered defer:NO];
 panel.title=@"信笺助手 4.1 · 多账号管理中心（物理隔离）";
 panel.minSize=NSMakeSize(720,440);
 panel.releasedWhenClosed=NO;
 panel.backgroundColor=xjBgWindow();
 ThemedView *root=[[ThemedView alloc] initWithFrame:NSMakeRect(0,0,820,520)];
 root.wantsLayer=YES;root.bgColor=xjBgWindow();
 panel.contentView=root;

 bannerLbl=[NSTextField labelWithString:@"正在读取账号档案状态…"];
 bannerLbl.font=[NSFont boldSystemFontOfSize:13];
 bannerLbl.textColor=xjTextPrimary();
 bannerLbl.frame=NSMakeRect(16,478,788,24);
 bannerLbl.autoresizingMask=NSViewWidthSizable|NSViewMinYMargin;
 [root addSubview:bannerLbl];

 detailLbl=[NSTextField labelWithString:@"每个账号拥有独立物理 SQLite 数据库，聊天记录、联系人、长期记忆与授权严禁串用。"];
 detailLbl.font=[NSFont systemFontOfSize:11];
 detailLbl.textColor=xjTextSecondary();
 detailLbl.frame=NSMakeRect(16,456,788,18);
 detailLbl.autoresizingMask=NSViewWidthSizable|NSViewMinYMargin;
 [root addSubview:detailLbl];

 NSScrollView *sv=[[NSScrollView alloc] initWithFrame:NSMakeRect(16,102,788,344)];
 sv.hasVerticalScroller=YES;sv.borderType=NSBezelBorder;
 sv.autoresizingMask=NSViewWidthSizable|NSViewHeightSizable;
 acctTable=[[NSTableView alloc] initWithFrame:sv.bounds];
 acctTable.dataSource=self;acctTable.delegate=self;
 acctTable.usesAlternatingRowBackgroundColors=YES;
 acctTable.rowHeight=26;
 NSArray *cols=@[
  @[@"name",@"账号名称",@150],
  @[@"platform",@"平台",@70],
  @[@"status",@"运行状态",@140],
  @[@"identity",@"身份核验",@120],
  @[@"stats",@"数据摘要（会话/消息）",@140],
  @[@"flags",@"安全标记",@140],
 ];
 for(NSArray *c in cols){
  NSTableColumn *tc=[[NSTableColumn alloc] initWithIdentifier:c[0]];
  tc.title=c[1];tc.width=[c[2] doubleValue];
  [acctTable addTableColumn:tc];
 }
 sv.documentView=acctTable;
 [root addSubview:sv];

 // Row 1 action buttons: Account lifecycle
 newBtn=[NSButton buttonWithTitle:@"新建账号…" target:self action:@selector(onCreateAccount:)];
 newBtn.frame=NSMakeRect(16,58,104,28);newBtn.autoresizingMask=NSViewMaxYMargin;
 [root addSubview:newBtn];

 switchBtn=[NSButton buttonWithTitle:@"切换至此账号" target:self action:@selector(onSwitchAccount:)];
 switchBtn.bezelStyle=NSBezelStyleRounded;switchBtn.frame=NSMakeRect(128,58,118,28);switchBtn.autoresizingMask=NSViewMaxYMargin;
 [root addSubview:switchBtn];

 pauseBtn=[NSButton buttonWithTitle:@"暂停账号" target:self action:@selector(onPauseAccount:)];
 pauseBtn.frame=NSMakeRect(254,58,92,28);pauseBtn.autoresizingMask=NSViewMaxYMargin;
 [root addSubview:pauseBtn];

 restrictBtn=[NSButton buttonWithTitle:@"标记受限" target:self action:@selector(onMarkRestricted:)];
 restrictBtn.frame=NSMakeRect(354,58,92,28);restrictBtn.autoresizingMask=NSViewMaxYMargin;
 [root addSubview:restrictBtn];

 archiveBtn=[NSButton buttonWithTitle:@"归档账号" target:self action:@selector(onArchiveAccount:)];
 archiveBtn.frame=NSMakeRect(454,58,92,28);archiveBtn.autoresizingMask=NSViewMaxYMargin;
 [root addSubview:archiveBtn];

 backupBtn=[NSButton buttonWithTitle:@"单账号备份" target:self action:@selector(onBackupAccount:)];
 backupBtn.frame=NSMakeRect(554,58,104,28);backupBtn.autoresizingMask=NSViewMaxYMargin;
 [root addSubview:backupBtn];

 restoreBtn=[NSButton buttonWithTitle:@"恢复备份…" target:self action:@selector(onRestoreAccount:)];
 restoreBtn.frame=NSMakeRect(666,58,104,28);restoreBtn.autoresizingMask=NSViewMaxYMargin;
 [root addSubview:restoreBtn];

 // Row 2 action buttons: Global safety stop & refresh
 globalStopBtn=[NSButton buttonWithTitle:@"全局紧急停止" target:self action:@selector(onGlobalStop:)];
 globalStopBtn.frame=NSMakeRect(16,18,124,28);globalStopBtn.autoresizingMask=NSViewMaxYMargin;
 [root addSubview:globalStopBtn];

 clearStopBtn=[NSButton buttonWithTitle:@"核实清理并解除急停" target:self action:@selector(onClearGlobalStop:)];
 clearStopBtn.frame=NSMakeRect(148,18,162,28);clearStopBtn.autoresizingMask=NSViewMaxYMargin;
 [root addSubview:clearStopBtn];

 bindIdentityBtn=[NSButton buttonWithTitle:@"采集/绑定平台身份" target:self action:@selector(onBindIdentity:)];
 bindIdentityBtn.frame=NSMakeRect(324,18,172,28);bindIdentityBtn.autoresizingMask=NSViewMaxYMargin;
 bindIdentityBtn.toolTip=@"只读采集钉钉个人资料中的平台稳定身份标识，显式绑定到所选账号档案";
 [root addSubview:bindIdentityBtn];

 refreshBtn=[NSButton buttonWithTitle:@"刷新状态" target:self action:@selector(onRefresh:)];
 refreshBtn.frame=NSMakeRect(712,18,92,28);refreshBtn.autoresizingMask=NSViewMinXMargin|NSViewMaxYMargin;
 [root addSubview:refreshBtn];
}

-(void)showPanel{
 [self ensurePanel];
 [self refreshStatus];
 [panel center];
 [panel makeKeyAndOrderFront:nil];
}
-(NSPanel*)panelWindow{return panel;}
-(NSArray<NSDictionary*>*)currentAccounts{return accounts?:@[];}
-(BOOL)verifyControlsReady{
 [self ensurePanel];
 return panel!=nil&&bannerLbl!=nil&&detailLbl!=nil&&acctTable!=nil&&
        newBtn!=nil&&switchBtn!=nil&&pauseBtn!=nil&&restrictBtn!=nil&&
        archiveBtn!=nil&&backupBtn!=nil&&restoreBtn!=nil&&
        globalStopBtn!=nil&&clearStopBtn!=nil&&bindIdentityBtn!=nil&&refreshBtn!=nil&&
        acctTable.tableColumns.count==6;
}

-(NSDictionary*)selectedAccount{
 NSInteger r=acctTable.selectedRow;
 if(r<0||r>=(NSInteger)accounts.count)return nil;
 return accounts[r];
}

-(void)applyStatusSnapshot:(NSDictionary*)st notifyParent:(BOOL)notify{
 if(![st isKindOfClass:NSDictionary.class])return;
 self.lastStatus=st;
 accounts=[st[@"accounts"] isKindOfClass:NSArray.class]?st[@"accounts"]:@[];
 bannerLbl.stringValue=st[@"banner_text"]?:@"账号状态已更新";
 NSString *lvl=st[@"banner_level"]?:@"info";
 if([lvl isEqualToString:@"danger"])bannerLbl.textColor=NSColor.systemRedColor;
 else if([lvl isEqualToString:@"warn"])bannerLbl.textColor=NSColor.systemOrangeColor;
 else if([lvl isEqualToString:@"ok"])bannerLbl.textColor=NSColor.systemGreenColor;
 else bannerLbl.textColor=NSColor.labelColor;
 NSInteger pcnt=[st[@"pending_cleanup_count"] integerValue];
 BOOL gactive=[st[@"global_emergency_stop"][@"active"] boolValue];
 detailLbl.stringValue=[NSString stringWithFormat:@"共 %lu 个隔离账号 · 全局急停：%@ · 待清理补偿：%ld · 独立物理库隔离",
                        (unsigned long)accounts.count,gactive?@"已激活":@"未激活",(long)pcnt];
 [acctTable reloadData];
 if(notify&&self.onAccountContextChanged)self.onAccountContextChanged(st);
}

-(void)refreshStatus{
 NSDictionary *st=runAccountBridgeAction(@{@"action":@"status"});
 [self applyStatusSnapshot:st notifyParent:NO];
}

-(void)onRefresh:(id)sender{[self refreshStatus];}

-(void)showMsg:(NSString*)title info:(NSString*)info{
 NSAlert *a=[NSAlert new];a.messageText=title?:@"提示";a.informativeText=info?:@"";
 [a addButtonWithTitle:@"好"];[a runModal];
}

-(void)onCreateAccount:(id)sender{
 NSAlert *a=[NSAlert new];
 a.messageText=@"新建独立隔离账号档案";
 a.informativeText=@"新账号将拥有独立空白数据库，真实发送与云端 AI 默认全部关闭，不继承任何其他账号的数据或授权。";
 NSTextField *tf=[[NSTextField alloc] initWithFrame:NSMakeRect(0,0,280,24)];
 tf.placeholderString=@"例如：工作钉钉账号 B";
 a.accessoryView=tf;
 [a addButtonWithTitle:@"创建"];[a addButtonWithTitle:@"取消"];
 if([a runModal]!=NSAlertFirstButtonReturn)return;
 NSString *nm=[tf.stringValue stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
 if(!nm.length){[self showMsg:@"名称不能为空" info:@"请输入账号显示名称。"];return;}
 NSDictionary *res=runAccountBridgeAction(@{@"action":@"create-account",@"display_name":nm,@"platform":@"dingtalk"});
 if(![res[@"ok"] boolValue]){[self showMsg:@"创建失败" info:res[@"error"]?:@"未知错误"];return;}
 if(res[@"status"])[self applyStatusSnapshot:res[@"status"] notifyParent:YES];
 else [self refreshStatus];
}

-(void)onBindIdentity:(id)sender{
 NSDictionary *acc=[self selectedAccount];
 if(!acc){[self showMsg:@"请先选择账号" info:@"请在列表中选择要绑定平台身份引用的账号。"];return;}
 NSDictionary *probe=runAccountBridgeAction(@{@"action":@"collect-identity-evidence"});
 if(![probe[@"ok"] boolValue]){
  [self showMsg:@"未采集到平台身份证据" info:probe[@"error"]?:@"当前钉钉可见页面未读到平台稳定身份标识，请打开钉钉个人资料中含钉钉号或用户ID的页面后重试。"];
  return;
 }
 NSDictionary *ev=[probe[@"evidence"] isKindOfClass:NSDictionary.class]?probe[@"evidence"]:nil;
 if(!ev){[self showMsg:@"证据格式无效" info:@"采集器未返回可核验的平台稳定身份证据。"];return;}
 NSString *nm=[acc[@"display_name"] isKindOfClass:NSString.class]?acc[@"display_name"]:@"该账号";
 NSString *label=[ev[@"label"] isKindOfClass:NSString.class]?ev[@"label"]:@"平台标识";
 NSString *masked=[probe[@"ref_masked"] isKindOfClass:NSString.class]?probe[@"ref_masked"]:@"";
 NSAlert *a=[NSAlert new];
 a.messageText=[NSString stringWithFormat:@"绑定当前钉钉平台身份到「%@」？",nm];
 a.informativeText=[NSString stringWithFormat:@"只读采集到 %@（摘要 %@）。\n仅记录脱敏摘要，不读取密码、验证码、Cookie 或登录令牌；绑定后账号仍为「等待平台核验（只读）」，真实发送不会自动开启，后续切换时需再次实时核验一致。\n如有需要，可在下方输入钉钉官方页面看到的钉钉号/用户ID进行交叉核验（留空则直接采用只读采集结果）。",label,masked];
 NSView *box=[[NSView alloc] initWithFrame:NSMakeRect(0,0,320,48)];
 NSTextField *tip=[NSTextField labelWithString:@"可选：钉钉号 / 用户ID（须与只读采集一致）"];
 tip.frame=NSMakeRect(0,28,320,16);tip.font=[NSFont systemFontOfSize:11];
 tip.textColor=xjTextSecondary();
 NSTextField *tf=[[NSTextField alloc] initWithFrame:NSMakeRect(0,2,320,22)];
 tf.placeholderString=@"留空则直接采用只读采集结果";
 [box addSubview:tip];[box addSubview:tf];
 a.accessoryView=box;
 [a addButtonWithTitle:@"确认绑定"];[a addButtonWithTitle:@"取消"];
 if([a runModal]!=NSAlertFirstButtonReturn)return;
 NSMutableDictionary *req=[NSMutableDictionary dictionaryWithDictionary:@{
  @"action":@"bind-platform-identity-ref",
  @"account_uuid":acc[@"account_uuid"]?:@"",
  @"evidence":ev,
  @"confirmed":@YES,
 }];
 NSString *typed=[tf.stringValue stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
 if(typed.length)req[@"expected_ref"]=typed;
 NSDictionary *res=runAccountBridgeAction(req);
 if(res[@"status"])[self applyStatusSnapshot:res[@"status"] notifyParent:YES];
 if(![res[@"ok"] boolValue]){[self showMsg:@"平台身份绑定未通过" info:res[@"error"]?:@"未知错误"];return;}
 [self showMsg:@"平台身份引用已绑定" info:[NSString stringWithFormat:@"已绑定摘要 %@，当前状态仍为只读。请点击「切换至此账号」完成实时身份核验。",res[@"ref_masked"]?:@""]];
}

-(void)onSwitchAccount:(id)sender{
 NSDictionary *acc=[self selectedAccount];
 if(!acc){[self showMsg:@"请先选择账号" info:@"请在列表中选择一个目标账号。"];return;}
 NSAlert *a=[NSAlert new];
 a.messageText=[NSString stringWithFormat:@"确认切换到账号「%@」？",acc[@"display_name"]?:@""];
 a.informativeText=@"切换将只读采集当前钉钉平台稳定身份标识用于核验，并立即撤销旧账号未使用的授权、关闭旧数据库连接、清空工作台缓存与草稿；若无法核实或身份不匹配，新账号将进入只读查阅模式且真实发送保持关闭。";
 [a addButtonWithTitle:@"确认切换"];[a addButtonWithTitle:@"取消"];
 if([a runModal]!=NSAlertFirstButtonReturn)return;
 NSDictionary *res=runAccountBridgeAction(@{
  @"action":@"switch-account",
  @"account_uuid":acc[@"account_uuid"]?:@"",
  @"confirmed":@YES,
  @"allow_unverified_readonly":@YES,
  @"allow_restricted_readonly":@YES,
 });
 if(res[@"status"])[self applyStatusSnapshot:res[@"status"] notifyParent:YES];
 if(![res[@"ok"] boolValue]){
  NSString *msg=res[@"error"]?:@"账号切换未完成，系统已进入安全暂停状态";
  NSString *probeErr=res[@"identity_probe_error"];
  if([probeErr isKindOfClass:NSString.class]&&probeErr.length){
   msg=[NSString stringWithFormat:@"%@\n平台身份采集提示：%@",msg,probeErr];
  }
  if([res[@"partial_failure"] boolValue]){
   msg=[NSString stringWithFormat:@"%@\n（待清理补偿账号：%@）",msg,res[@"pending_cleanup_count"]?:@0];
  }
  [self showMsg:@"切换已中止（安全暂停）" info:msg];
  return;
 }
}

-(void)onPauseAccount:(id)sender{
 NSDictionary *acc=[self selectedAccount];
 if(!acc){[self showMsg:@"请先选择账号" info:@"请选择要暂停的账号。"];return;}
 NSDictionary *res=runAccountBridgeAction(@{@"action":@"pause-account",@"account_uuid":acc[@"account_uuid"]?:@""});
 if(res[@"status"])[self applyStatusSnapshot:res[@"status"] notifyParent:YES];
 if(![res[@"ok"] boolValue])[self showMsg:@"暂停处理异常" info:res[@"error"]?:@"存在未完成清理，请核查数据库"];
}

-(void)onMarkRestricted:(id)sender{
 NSDictionary *acc=[self selectedAccount];
 if(!acc){[self showMsg:@"请先选择账号" info:@"请选择要标记受限的账号。"];return;}
 NSAlert *a=[NSAlert new];
 a.messageText=[NSString stringWithFormat:@"确认将账号「%@」标记为受限？",acc[@"display_name"]?:@""];
 a.informativeText=@"受限账号将冻结全部待执行任务并保留全部历史记录，绝不转移任务给其他账号，重启后也不会自动解除受限。";
 [a addButtonWithTitle:@"确认标记受限"];[a addButtonWithTitle:@"取消"];
 if([a runModal]!=NSAlertFirstButtonReturn)return;
 NSDictionary *res=runAccountBridgeAction(@{@"action":@"mark-restricted",@"account_uuid":acc[@"account_uuid"]?:@"",@"reason":@"workbench_marked_restricted"});
 if(res[@"status"])[self applyStatusSnapshot:res[@"status"] notifyParent:YES];
 if(![res[@"ok"] boolValue]){
  [self showMsg:@"已标记受限（清理部分失败）" info:[NSString stringWithFormat:@"账号已标记受限，但数据库授权清理未完成（待清理：%@），数据库恢复后需先完成清理补偿。",res[@"pending_cleanup_count"]?:@0]];
 }
}

-(void)onArchiveAccount:(id)sender{
 NSDictionary *acc=[self selectedAccount];
 if(!acc){[self showMsg:@"请先选择账号" info:@"请选择要归档的账号。"];return;}
 NSAlert *a=[NSAlert new];
 a.messageText=[NSString stringWithFormat:@"确认归档账号「%@」？",acc[@"display_name"]?:@""];
 a.informativeText=@"归档后将保留历史记录为只读档案，关闭所有发送与云端分析授权。";
 [a addButtonWithTitle:@"确认归档"];[a addButtonWithTitle:@"取消"];
 if([a runModal]!=NSAlertFirstButtonReturn)return;
 NSDictionary *res=runAccountBridgeAction(@{@"action":@"archive-account",@"account_uuid":acc[@"account_uuid"]?:@"",@"confirmed":@YES});
 if(res[@"status"])[self applyStatusSnapshot:res[@"status"] notifyParent:YES];
 if(![res[@"ok"] boolValue])[self showMsg:@"归档处理异常" info:res[@"error"]?:@"归档清理未完全完成"];
}

-(void)onBackupAccount:(id)sender{
 NSDictionary *acc=[self selectedAccount];
 if(!acc){[self showMsg:@"请先选择账号" info:@"请选择要备份的账号。"];return;}
 NSDictionary *res=runAccountBridgeAction(@{@"action":@"backup-account",@"account_uuid":acc[@"account_uuid"]?:@"",@"label":@"workbench"});
 if(![res[@"ok"] boolValue]){[self showMsg:@"备份失败" info:res[@"error"]?:@"未知错误"];return;}
 [self showMsg:@"独立备份成功" info:[NSString stringWithFormat:@"已为「%@」创建一致性独立备份：\n%@",acc[@"display_name"]?:@"",res[@"backup"][@"backup_path"]?:@""]];
}

-(void)onRestoreAccount:(id)sender{
 NSDictionary *acc=[self selectedAccount];
 if(!acc){[self showMsg:@"请先选择账号" info:@"请选择要恢复备份的账号。"];return;}
 NSDictionary *listRes=runAccountBridgeAction(@{@"action":@"list-backups",@"account_uuid":acc[@"account_uuid"]?:@""});
 NSArray *baks=[listRes[@"backups"] isKindOfClass:NSArray.class]?listRes[@"backups"]:@[];
 if(!baks.count){[self showMsg:@"暂无可用备份" info:@"该账号尚未创建独立备份。"];return;}
 NSDictionary *latest=baks.firstObject;
 NSAlert *a=[NSAlert new];
 a.messageText=[NSString stringWithFormat:@"确认恢复账号「%@」的最新备份？",acc[@"display_name"]?:@""];
 a.informativeText=[NSString stringWithFormat:@"仅恢复当前账号自己的数据库，不影响其他账号。\n备份文件：%@",latest[@"filename"]?:@""];
 [a addButtonWithTitle:@"确认恢复"];[a addButtonWithTitle:@"取消"];
 if([a runModal]!=NSAlertFirstButtonReturn)return;
 NSDictionary *res=runAccountBridgeAction(@{
  @"action":@"restore-account",
  @"account_uuid":acc[@"account_uuid"]?:@"",
  @"backup_path":latest[@"path"]?:@"",
  @"confirmed":@YES,
 });
 if(res[@"status"])[self applyStatusSnapshot:res[@"status"] notifyParent:YES];
 if(![res[@"ok"] boolValue]){[self showMsg:@"恢复失败" info:res[@"error"]?:@"未知错误"];return;}
 [self showMsg:@"恢复成功" info:@"已安全恢复当前账号独立数据库并刷新工作台缓存。"];
}

-(void)onGlobalStop:(id)sender{
 NSAlert *a=[NSAlert new];
 a.messageText=@"确认触发全局紧急停止？";
 a.informativeText=@"全局急停独立于单个账号生效，将立即停止全部账号的自动回复、云端 AI 与真实发送，切换账号或重启后依然保持生效。";
 [a addButtonWithTitle:@"立即触发全局急停"];[a addButtonWithTitle:@"取消"];
 if([a runModal]!=NSAlertFirstButtonReturn)return;
 NSDictionary *res=runAccountBridgeAction(@{@"action":@"global-stop",@"reason":@"工作台手动触发全局急停"});
 if(res[@"status"])[self applyStatusSnapshot:res[@"status"] notifyParent:YES];
 NSDictionary *cls=classifyGlobalStopResult(res);
 [self showMsg:cls[@"title"] info:cls[@"info"]];
}

-(void)onClearGlobalStop:(id)sender{
 NSDictionary *res=runAccountBridgeAction(@{@"action":@"clear-global-stop"});
 if(res[@"status"])[self applyStatusSnapshot:res[@"status"] notifyParent:YES];
 if(![res[@"ok"] boolValue]){
  [self showMsg:@"暂不允许解除全局急停" info:res[@"error"]?:@"存在未完成清理补偿的账号数据库"];
  return;
 }
 [self showMsg:@"全局急停已解除" info:@"已核实全部清理补偿完成并解除全局急停（真实发送与旧授权不会自动重新开启）。"];
}

-(NSInteger)numberOfRowsInTableView:(NSTableView*)tv{return (NSInteger)accounts.count;}
-(NSView*)tableView:(NSTableView*)tv viewForTableColumn:(NSTableColumn*)tc row:(NSInteger)row{
 NSDictionary *acc=accounts[row];
 NSString *cid=tc.identifier,*val=@"";
 if([cid isEqualToString:@"name"]){
  val=[NSString stringWithFormat:@"%@%@",[acc[@"is_active"] boolValue]?@"▶ ":@"",acc[@"display_name"]?:@""];
 }else if([cid isEqualToString:@"platform"]){
  val=acc[@"platform"]?:@"dingtalk";
 }else if([cid isEqualToString:@"status"]){
  val=acc[@"account_status_zh"]?:(acc[@"account_status"]?:@"");
 }else if([cid isEqualToString:@"identity"]){
  val=acc[@"identity_status_zh"]?:(acc[@"identity_status"]?:@"");
 }else if([cid isEqualToString:@"stats"]){
  val=[acc[@"db_exists"] boolValue]?[NSString stringWithFormat:@"%@ 会话 / %@ 消息",acc[@"rooms_count"]?:@0,acc[@"events_count"]?:@0]:@"库缺失";
 }else if([cid isEqualToString:@"flags"]){
  NSMutableArray *fs=[NSMutableArray array];
  if([acc[@"is_legacy_readonly"] boolValue])[fs addObject:@"历史只读"];
  if([acc[@"has_pending_cleanup"] boolValue])[fs addObject:@"待清理"];
  if([acc[@"is_readonly"] boolValue]&&![acc[@"is_legacy_readonly"] boolValue])[fs addObject:@"只读"];
  NSString *bindState=acc[@"identity_binding_state"];
  if([bindState isEqualToString:@"pending_verification"])[fs addObject:@"已绑身份·待核验"];
  else if([bindState isEqualToString:@"verified"])[fs addObject:@"身份已核实"];
  else if([bindState isEqualToString:@"mismatch"])[fs addObject:@"身份不匹配"];
  else if([acc[@"has_platform_ref"] boolValue])[fs addObject:@"已绑身份"];
  val=fs.count?[fs componentsJoinedByString:@" · "]:@"正常隔离";
 }
 NSTextField *tf=[tv makeViewWithIdentifier:cid owner:self];
 if(!tf){
  tf=[NSTextField labelWithString:@""];tf.identifier=cid;tf.font=[NSFont systemFontOfSize:12];
  tf.lineBreakMode=NSLineBreakByTruncatingTail;
 }
 tf.stringValue=val;
 return tf;
}
@end
