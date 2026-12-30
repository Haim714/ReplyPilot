// Private chat controls live in the existing control center, not a script window.
-(NSDictionary *)dmCall:(NSDictionary *)request{
 NSString *dbp=contactsDBPath();
 if(!dbp.length)return @{@"ok":@NO,@"message":@"未选择活动账号，请先在「账号管理中心」选择或核实账号。"};
 NSString *script=[[replyExecutionScriptPath() stringByDeletingLastPathComponent] stringByAppendingPathComponent:@"desk_rules.py"];
 NSTask *t=[NSTask new];t.executableURL=[NSURL fileURLWithPath:contactsPythonPath()];
 t.arguments=@[@"-B",script,dbp];NSPipe *input=NSPipe.pipe,*output=NSPipe.pipe;
 t.standardInput=input;t.standardOutput=output;t.standardError=NSFileHandle.fileHandleWithNullDevice;
 NSDictionary *failure=@{@"ok":@NO,@"message":@"未读取到设置，请检查 数据盘 磁盘和监听服务。"};
 if(![t launchAndReturnError:nil])return failure;
 @try{
  [input.fileHandleForWriting writeData:[NSJSONSerialization dataWithJSONObject:request options:0 error:nil]];
  [input.fileHandleForWriting closeFile];NSData *data=[output.fileHandleForReading readDataToEndOfFile];
  NSDictionary *r=[NSJSONSerialization JSONObjectWithData:data options:0 error:nil];
  return [r isKindOfClass:NSDictionary.class]?r:failure;
 }@catch(NSException *e){return failure;}
}
-(void)buildDM{
 NSTabViewItem *item=[[NSTabViewItem alloc]initWithIdentifier:@"personal"];
 NSView *v=[[NSView alloc]initWithFrame:NSMakeRect(0,0,1000,560)];item.view=v;[tabs addTabViewItem:item];
 NSTextField *(^label)(NSString*,CGFloat,CGFloat,CGFloat,BOOL)=^NSTextField*(NSString *text,CGFloat x,CGFloat y,CGFloat w,BOOL head){
  NSTextField *f=[NSTextField labelWithString:text];f.frame=NSMakeRect(x,y,w,25);f.textColor=head?xjTextPrimary():xjTextSecondary();
  f.font=head?[NSFont boldSystemFontOfSize:17]:[NSFont systemFontOfSize:13];[v addSubview:f];return f;};
 NSPopUpButton *(^pop)(NSArray*,CGFloat,CGFloat,CGFloat)=^NSPopUpButton*(NSArray *names,CGFloat x,CGFloat y,CGFloat w){
  NSPopUpButton *p=[[NSPopUpButton alloc]initWithFrame:NSMakeRect(x,y,w,28) pullsDown:NO];[p addItemsWithTitles:names];[v addSubview:p];return p;};
 NSButton *(^btn)(NSString*,NSInteger,CGFloat,CGFloat,CGFloat)=^NSButton*(NSString *text,NSInteger tag,CGFloat x,CGFloat y,CGFloat w){
  NSButton *b=[NSButton buttonWithTitle:text target:self action:@selector(dmAction:)];b.frame=NSMakeRect(x,y,w,32);b.tag=tag;[v addSubview:b];return b;};
 label(@"钉钉私聊自动回复",18,508,235,YES);dmService=label(@"正在核对监听与授权…",18,472,640,NO);
 dmStart=btn(@"开启监听与登录启动",1,665,497,165);btn(@"停止监听与自启",2,838,497,148);
 for(NSNumber *y in @[@462,@143]){NSBox *line=[NSBox new];line.boxType=NSBoxSeparator;line.frame=NSMakeRect(18,y.doubleValue,965,1);[v addSubview:line];}
 label(@"目标私聊",18,407,95,NO);dmPeer=pop(@[],120,410,360);dmPeer.target=self;dmPeer.action=@selector(dmSelect:);
 dmStatus=label(@"",500,405,480,NO);dmStatus.textColor=NSColor.systemTealColor;
 label(@"回复方式",18,352,95,NO);dmMode=pop(@[@"关闭 · 停止此私聊同步",@"仅监听 · 本地记录，不生成草稿",@"人工审核 · 填入钉钉后提醒",@"自动回复 · 风险消息转人工"],120,355,360);
 label(@"授权时长",505,352,95,NO);dmDuration=pop(@[@"10 分钟",@"30 分钟",@"60 分钟",@"2 小时（120 分钟）",@"4 小时（240 分钟）",@"持续开启，直到手动关闭"],598,355,384);
 label(@"回复风格",18,301,95,NO);dmStyle=pop(@[@"自然日常",@"简短直接",@"正式商务",@"礼貌客气",@"专业严谨"],120,304,165);
 dmGap=pop(@[@"合并等待 5 秒",@"合并等待 8 秒",@"合并等待 12 秒",@"合并等待 15 秒"],295,304,185);
 label(@"回复时段",505,301,90,NO);dmHours=pop(@[@"全天",@"自定义"],598,304,132);
 dmFrom=[NSTextField textFieldWithString:@"09:00"];dmTo=[NSTextField textFieldWithString:@"18:00"];
 dmFrom.frame=NSMakeRect(750,306,94,24);dmTo.frame=NSMakeRect(887,306,94,24);[v addSubview:dmFrom];[v addSubview:dmTo];label(@"至",855,300,30,NO);
 for(NSPopUpButton *p in @[dmHours,dmMode,dmStyle]){p.target=self;p.action=@selector(dmOptions:);}
 dmExample=label(@"",18,255,950,NO);
 label(@"仅处理授权后的新消息。群聊不继承权限；金额、合同、隐私与承诺转人工。全局限制和紧急停止优先。",18,223,960,NO);
 btn(@"撤销此人发送授权",3,14,165,168);NSButton *stop=btn(@"停止全部自动发送",4,186,165,167);stop.contentTintColor=NSColor.systemRedColor;
 dmModelBtn=btn(@"解锁钥匙串",5,664,165,127);dmModelBtn.hidden=YES;NSButton *save=btn(@"保存此人规则",6,804,165,180);save.bezelColor=NSColor.systemTealColor;
 label(@"人工审核",18,96,170,YES);label(@"请在钉钉核实原文；标记已处理不会发送或重试。",190,94,780,NO);
 dmReviews=pop(@[],14,52,775);dmHandled=btn(@"标为已处理",7,805,50,178);
 dmNotice=label(@"",18,9,960,NO);dmNotice.textColor=NSColor.systemOrangeColor;
}
-(void)dmOptions:(id)sender{
 BOOL enabled=dmMode.indexOfSelectedItem==3;dmHours.enabled=dmDuration.enabled=enabled;
 dmFrom.enabled=dmTo.enabled=enabled&&dmHours.indexOfSelectedItem==1;
 dmExample.stringValue=[@"示例    对方：在吗？      →      " stringByAppendingString:@[@"什么事呀？",@"请说。",@"您好，请问有什么事？",@"您好，您请说。",@"请问具体是什么事？"][MAX(0,dmStyle.indexOfSelectedItem)]];
}
-(void)dmSelect:(id)sender{
 NSDictionary *p=dmPeer.selectedItem.representedObject;dmStatus.stringValue=p[@"status"]?:@"暂无已识别私聊";
 if(!p)return;
 NSUInteger modeIndex=[@[@"off",@"listen",@"draft",@"natural"] indexOfObject:p[@"mode"]];
 [dmMode selectItemAtIndex:modeIndex==NSNotFound?1:modeIndex];
 [dmStyle selectItemAtIndex:[@[@"natural",@"concise",@"formal",@"polite",@"rigorous"] indexOfObject:p[@"style"]]];
 [dmGap selectItemAtIndex:[@[@5,@8,@12,@15] indexOfObject:p[@"gap"]]];
 [dmDuration selectItemAtIndex:[p[@"persistent"] boolValue]||![p[@"active"] boolValue]?5:2];BOOL limited=[p[@"start"] length]>0;
 [dmHours selectItemAtIndex:limited?1:0];dmFrom.stringValue=limited?p[@"start"]:@"09:00";dmTo.stringValue=limited?p[@"end"]:@"18:00";
 [self dmOptions:nil];if(sender)dmNotice.stringValue=@"";
}
-(void)dmLoad:(BOOL)reset{
 NSDictionary *r=[self dmCall:@{@"action":@"status"}];
 if(![r[@"ok"] boolValue]){dmService.stringValue=r[@"message"];dmStatus.stringValue=@"状态未核实";return;}
 dmService.stringValue=r[@"header"];
 bannerLbl.stringValue=r[@"summary"][@"header_text"]?:@"真实私聊回复  ·  只对明确授权的联系人生效  ·  不回复历史消息";
 dmModelBtn.hidden=[r[@"gpt_ready"] boolValue] || ![r[@"gpt_needs_keychain"] boolValue];
 dmStart.enabled=![r[@"registered"] boolValue]||![r[@"healthy"] boolValue];
 NSNumber *previous=[dmPeer.selectedItem.representedObject objectForKey:@"room"];
 if(reset)[dmPeer removeAllItems];
 for(NSDictionary *p in r[@"contacts"]){
  if(reset){[dmPeer addItemWithTitle:[NSString stringWithFormat:@"%@   ·   #%@",p[@"title"],p[@"room"]]];dmPeer.lastItem.representedObject=p;}
  if([p[@"room"] isEqual:previous]){if(reset)[dmPeer selectItem:dmPeer.lastItem];else dmStatus.stringValue=p[@"status"];}
 }
 if(reset)[self dmSelect:nil];
 NSNumber *prev=dmReviews.selectedItem.representedObject;[dmReviews removeAllItems];
 for(NSDictionary *x in r[@"reviews"]){[dmReviews addItemWithTitle:x[@"label"]];dmReviews.lastItem.representedObject=x[@"tail"];if([prev isEqual:x[@"tail"]])[dmReviews selectItem:dmReviews.lastItem];}
 dmHandled.enabled=dmReviews.enabled=dmReviews.numberOfItems>0;if(!dmHandled.enabled)[dmReviews addItemWithTitle:@"暂无待审核消息"];
}
-(void)dmAction:(NSButton *)b{
 NSDictionary *p=dmPeer.selectedItem.representedObject;
 if(!p&&(b.tag==3||b.tag==5||b.tag==6)){dmNotice.stringValue=@"请选择目标联系人。";return;}
 NSMutableDictionary *q=[(p?:@{}) mutableCopy];q[@"action"]=@[@"status",@"start",@"stop",@"revoke",@"stopAll",@"model",@"save",@"handled"][b.tag];
 if(b.tag==7){if(!dmReviews.selectedItem.representedObject)return;q[@"tail"]=dmReviews.selectedItem.representedObject;}
 if(b.tag==6){
  q[@"mode"]=@[@"off",@"listen",@"draft",@"natural"][dmMode.indexOfSelectedItem];q[@"duration"]=@[@10,@30,@60,@120,@240,@(-1)][dmDuration.indexOfSelectedItem];
  q[@"style"]=@[@"natural",@"concise",@"formal",@"polite",@"rigorous"][dmStyle.indexOfSelectedItem];q[@"gap"]=@[@5,@8,@12,@15][dmGap.indexOfSelectedItem];
  q[@"start"]=dmHours.indexOfSelectedItem?dmFrom.stringValue:@"";q[@"end"]=dmHours.indexOfSelectedItem?dmTo.stringValue:@"";
 }
 if(b.tag==6||b.tag==2){NSAlert *a=[NSAlert new];BOOL send=b.tag==6&&dmMode.indexOfSelectedItem==3;
  a.messageText=b.tag==2?@"停止监听和登录启动？":[NSString stringWithFormat:@"%@「%@」的%@？",send?@"允许向":@"保存",p[@"title"],send?@"真实自动发送":@"新规则"];
  a.informativeText=b.tag==2?@"同时撤销所有私聊发送授权。":(send?[NSString stringWithFormat:@"私聊 #%@  ·  %@  ·  %@  ·  %@\n允许日常和工作对话真实发送，金额、合同和承诺转人工。共用已授权的 GPT 处理新来信，可能产生费用。",p[@"room"],dmDuration.titleOfSelectedItem,dmStyle.titleOfSelectedItem,dmHours.indexOfSelectedItem?[NSString stringWithFormat:@"%@ 至 %@",q[@"start"],q[@"end"]]:@"全天"]:(dmMode.indexOfSelectedItem==2?@"撤销自动发送。新来信共用已授权的 GPT 生成审核草稿，可能产生费用，不会代发。":@"只对后续消息生效，同时撤销此人的自动发送权限。"));
  [a addButtonWithTitle:@"取消"];[a addButtonWithTitle:send?@"确认允许发送":@"确认"];if([a runModal]!=NSAlertSecondButtonReturn)return;q[@"confirm"]=@YES;}
 NSDictionary *result=[self dmCall:q];dmNotice.stringValue=result[@"message"]?:@"操作未确认";
 [self dmLoad:[result[@"ok"] boolValue]&&(b.tag==6||b.tag==3||b.tag==4)];
}
-(void)openPersonalRules:(id)sender{tabSeg.selectedSegment=3;[advTabPop selectItemAtIndex:5];[self tabChanged:nil];}
