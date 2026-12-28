// Phase 4 Round 1 (Build 4017 / P0-02): Formal AI Service Settings Center
// Native macOS Light/Dark panel inside 信笺助手.app — single unified WandAPI config,
// secure macOS Keychain management (ZERO plaintext display/export), searchable model list,
// non-blocking connection testing, budget & desensitization controls, and isolated acceptance sandbox.

@interface AISettingsController:NSObject<NSTableViewDataSource,NSTableViewDelegate>
@property (nonatomic,strong) NSWindow *win;
@property (nonatomic,copy) void (^onConfigChanged)(void);
@property (nonatomic,strong) NSDictionary *lastConfig;
@property (nonatomic,strong) NSDictionary *lastCost;
-(void)showPanel;
-(void)reloadFromUnifiedConfig;
-(NSDictionary*)prepareOneClickSandboxEnvToPath:(NSString*)outPath;
-(void)prepareAcceptanceSandbox:(id)sender;
-(BOOL)runSettingsSmokeTest;
@end

@implementation AISettingsController {
 NSTextField *providerLbl,*baseURLField,*modelField,*keyStatusLbl,*availLbl,*lastConnLbl,*usageLbl,*budgetField,*footerLbl;
 NSSecureTextField *newKeyField;
 NSButton *desensChk,*testBtn,*fetchModelsBtn,*saveKeyBtn,*clearKeyBtn,*grantBgKeychainBtn,*saveCfgBtn,*diagBtn,*sandboxBtn;
 NSSearchField *modelSearch;
 NSTableView *modelTable;
 NSArray<NSString*> *allModels,*filteredModels;
 BOOL busyNet;
}

-(instancetype)init{
 if(!(self=[super init]))return nil;
 allModels=@[];filteredModels=@[];
 [self buildWindow];
 return self;
}

-(void)buildWindow{
 self.win=[[NSWindow alloc]initWithContentRect:NSMakeRect(0,0,660,640)
                                     styleMask:NSWindowStyleMaskTitled|NSWindowStyleMaskClosable|NSWindowStyleMaskResizable
                                       backing:NSBackingStoreBuffered defer:NO];
 self.win.minSize=NSMakeSize(600,580);
 self.win.title=@"AI 服务设置中心（统一 WandAPI 配置 · Build 4025）";
 self.win.releasedWhenClosed=NO;
 ThemedView *root=[[ThemedView alloc]initWithFrame:NSMakeRect(0,0,660,640)];
 root.wantsLayer=YES;root.bgColor=xjBgWindow();
 self.win.contentView=root;

 CGFloat y=600;
 NSTextField *hdr=[NSTextField labelWithString:@"WandAPI 云端服务与费用控制（工作台与 AI 助手共享唯一配置）"];
 hdr.font=[NSFont boldSystemFontOfSize:14];hdr.textColor=xjTextPrimary();
 hdr.frame=NSMakeRect(20,y,620,22);hdr.autoresizingMask=NSViewWidthSizable|NSViewMinYMargin;[root addSubview:hdr];

 y-=30;
 [self addRowLabel:@"服务商：" y:y parent:root];
 providerLbl=[NSTextField labelWithString:@"WandAPI"];
 providerLbl.font=[NSFont systemFontOfSize:13 weight:NSFontWeightMedium];providerLbl.textColor=xjTextPrimary();
 providerLbl.frame=NSMakeRect(120,y,200,20);providerLbl.autoresizingMask=NSViewMinYMargin;[root addSubview:providerLbl];

 availLbl=[NSTextField labelWithString:@"模型可用性：未检测"];
 availLbl.font=[NSFont systemFontOfSize:12 weight:NSFontWeightMedium];availLbl.textColor=xjTextSecondary();
 availLbl.frame=NSMakeRect(340,y,300,20);availLbl.autoresizingMask=NSViewMinXMargin|NSViewMinYMargin;[root addSubview:availLbl];

 y-=32;
 [self addRowLabel:@"接口地址：" y:y parent:root];
 baseURLField=[NSTextField textFieldWithString:@"https://api.wandapi.com/v1"];
 baseURLField.frame=NSMakeRect(120,y-2,520,24);baseURLField.autoresizingMask=NSViewWidthSizable|NSViewMinYMargin;[root addSubview:baseURLField];

 y-=32;
 [self addRowLabel:@"当前模型：" y:y parent:root];
 modelField=[NSTextField textFieldWithString:@"gpt-6.3-astra"];
 modelField.frame=NSMakeRect(120,y-2,280,24);modelField.autoresizingMask=NSViewWidthSizable|NSViewMinYMargin;[root addSubview:modelField];

 testBtn=[NSButton buttonWithTitle:@"测试连接" target:self action:@selector(testConnection:)];
 testBtn.frame=NSMakeRect(408,y-4,104,28);testBtn.autoresizingMask=NSViewMinXMargin|NSViewMinYMargin;[root addSubview:testBtn];

 fetchModelsBtn=[NSButton buttonWithTitle:@"获取模型列表" target:self action:@selector(fetchModels:)];
 fetchModelsBtn.frame=NSMakeRect(518,y-4,122,28);fetchModelsBtn.autoresizingMask=NSViewMinXMargin|NSViewMinYMargin;[root addSubview:fetchModelsBtn];

 y-=32;
 [self addRowLabel:@"API 密钥：" y:y parent:root];
 keyStatusLbl=[NSTextField labelWithString:@"检测中…"];
 keyStatusLbl.font=[NSFont systemFontOfSize:12 weight:NSFontWeightMedium];keyStatusLbl.textColor=xjTextPrimary();
 keyStatusLbl.frame=NSMakeRect(120,y,350,20);keyStatusLbl.autoresizingMask=NSViewWidthSizable|NSViewMinYMargin;[root addSubview:keyStatusLbl];
 grantBgKeychainBtn=[NSButton buttonWithTitle:@"授权后台长期读取" target:self action:@selector(grantBackgroundKeychainTrust:)];
 grantBgKeychainBtn.frame=NSMakeRect(480,y-4,160,28);grantBgKeychainBtn.autoresizingMask=NSViewMinXMargin|NSViewMinYMargin;[root addSubview:grantBgKeychainBtn];

 y-=30;
 [self addRowLabel:@"更新密钥：" y:y parent:root];
 newKeyField=[NSSecureTextField new];newKeyField.placeholderString=@"仅在需要更换时粘贴新密钥（绝不明文显示或记录）";
 newKeyField.frame=NSMakeRect(120,y-2,320,24);newKeyField.autoresizingMask=NSViewWidthSizable|NSViewMinYMargin;[root addSubview:newKeyField];

 saveKeyBtn=[NSButton buttonWithTitle:@"安全更新密钥" target:self action:@selector(saveKeyToKeychain:)];
 saveKeyBtn.frame=NSMakeRect(448,y-4,108,28);saveKeyBtn.autoresizingMask=NSViewMinXMargin|NSViewMinYMargin;[root addSubview:saveKeyBtn];

 clearKeyBtn=[NSButton buttonWithTitle:@"清除密钥" target:self action:@selector(clearKeyFromKeychain:)];
 clearKeyBtn.frame=NSMakeRect(560,y-4,80,28);clearKeyBtn.autoresizingMask=NSViewMinXMargin|NSViewMinYMargin;[root addSubview:clearKeyBtn];

 y-=34;
 [self addRowLabel:@"最近连接：" y:y parent:root];
 lastConnLbl=[NSTextField wrappingLabelWithString:@"尚未测试连接"];
 lastConnLbl.font=[NSFont systemFontOfSize:11.5];lastConnLbl.textColor=xjTextSecondary();
 lastConnLbl.frame=NSMakeRect(120,y-14,520,34);lastConnLbl.autoresizingMask=NSViewWidthSizable|NSViewMinYMargin;[root addSubview:lastConnLbl];

 y-=42;
 [self addRowLabel:@"今日用量：" y:y parent:root];
 usageLbl=[NSTextField labelWithString:@"真实云端 0 次 · 0 Token · ¥0.0000 | 本地模拟 0 次（免费）"];
 usageLbl.font=[NSFont systemFontOfSize:12];usageLbl.textColor=xjTextPrimary();
 usageLbl.frame=NSMakeRect(120,y,520,20);usageLbl.autoresizingMask=NSViewWidthSizable|NSViewMinYMargin;[root addSubview:usageLbl];

 y-=32;
 [self addRowLabel:@"每日预算(¥)：" y:y parent:root];
 budgetField=[NSTextField textFieldWithString:@"10"];
 budgetField.frame=NSMakeRect(120,y-2,100,24);budgetField.autoresizingMask=NSViewMinYMargin;[root addSubview:budgetField];

 desensChk=[NSButton checkboxWithTitle:@"开启外发数据自动脱敏（推荐开启，验证码/密码/密钥强制拦截）" target:nil action:NULL];
 desensChk.state=NSControlStateValueOn;
 desensChk.frame=NSMakeRect(236,y-1,404,22);desensChk.autoresizingMask=NSViewWidthSizable|NSViewMinYMargin;[root addSubview:desensChk];

 y-=36;
 [self addRowLabel:@"可选模型：" y:y parent:root];
 modelSearch=[NSSearchField new];modelSearch.placeholderString=@"搜索并点击选择模型（绝不自动切换）";
 modelSearch.target=self;modelSearch.action=@selector(filterModels:);
 modelSearch.frame=NSMakeRect(120,y-2,520,24);modelSearch.autoresizingMask=NSViewWidthSizable|NSViewMinYMargin;[root addSubview:modelSearch];

 NSScrollView *msv=[[NSScrollView alloc]initWithFrame:NSMakeRect(120,96,520,y-106)];
 msv.hasVerticalScroller=YES;msv.borderType=NSBezelBorder;msv.autoresizingMask=NSViewWidthSizable|NSViewHeightSizable;
 modelTable=[[NSTableView alloc]initWithFrame:msv.bounds];
 modelTable.usesAlternatingRowBackgroundColors=YES;modelTable.rowHeight=22;
 NSTableColumn *mc=[[NSTableColumn alloc]initWithIdentifier:@"model"];mc.title=@"点击任一模型即可填入「当前模型」（需点击保存生效）";mc.width=498;
 [modelTable addTableColumn:mc];
 modelTable.dataSource=self;modelTable.delegate=self;
 msv.documentView=modelTable;[root addSubview:msv];

 saveCfgBtn=[NSButton buttonWithTitle:@"保存配置" target:self action:@selector(saveConfig:)];
 saveCfgBtn.bezelColor=NSColor.controlAccentColor;
 saveCfgBtn.frame=NSMakeRect(20,52,110,30);[root addSubview:saveCfgBtn];

 diagBtn=[NSButton buttonWithTitle:@"查看脱敏错误诊断" target:self action:@selector(showDesensitizedDiagnostics:)];
 diagBtn.frame=NSMakeRect(138,52,148,30);[root addSubview:diagBtn];

 sandboxBtn=[NSButton buttonWithTitle:@"一键启动真实 GPT 隔离验收" target:self action:@selector(prepareAcceptanceSandbox:)];
 sandboxBtn.frame=NSMakeRect(294,52,200,30);[root addSubview:sandboxBtn];

 footerLbl=[NSTextField labelWithString:@"密钥仅存 macOS 钥匙串（app.replypilot.desktop.WandAPI），不入库、不落盘、不通过命令行参数传递。"];
 footerLbl.font=[NSFont systemFontOfSize:11];footerLbl.textColor=xjTextSecondary();
 footerLbl.frame=NSMakeRect(20,18,620,20);footerLbl.autoresizingMask=NSViewWidthSizable;[root addSubview:footerLbl];
}

-(void)addRowLabel:(NSString*)t y:(CGFloat)y parent:(NSView*)p{
 NSTextField *l=[NSTextField labelWithString:t];
 l.font=[NSFont systemFontOfSize:12];l.textColor=xjTextSecondary();l.alignment=NSTextAlignmentRight;
 l.frame=NSMakeRect(16,y,96,20);l.autoresizingMask=NSViewMinYMargin;[p addSubview:l];
}

-(void)showPanel{
 [self reloadFromUnifiedConfig];
 [self.win center];
 [self.win makeKeyAndOrderFront:nil];
}

-(void)reloadFromUnifiedConfig{
 NSString *ks=xjKeychainStatusOnly();
 NSDictionary *res=runAIAssistantCLI(@[@"get-config",@"--key-status",ks]);
 if(![res[@"ok"] boolValue]){
  footerLbl.stringValue=[@"读取统一配置失败：" stringByAppendingString:res[@"error"]?:@"未知错误"];
  return;
 }
 NSDictionary *cfg=[res[@"config"] isKindOfClass:NSDictionary.class]?res[@"config"]:@{};
 NSDictionary *cs=[res[@"cost"] isKindOfClass:NSDictionary.class]?res[@"cost"]:@{};
 self.lastConfig=cfg;self.lastCost=cs;
 providerLbl.stringValue=cfg[@"provider"]?:@"WandAPI";
 baseURLField.stringValue=cfg[@"base_url"]?:@"https://api.wandapi.com/v1";
 modelField.stringValue=cfg[@"model"]?:@"gpt-6.3-astra";
 keyStatusLbl.stringValue=cfg[@"key_status_label"]?:@"未配置";
 keyStatusLbl.textColor=[cfg[@"has_key"] boolValue]?xjDynColor(0x16803c,0x4ade80):xjDynColor(0xc16b36,0xf0a05f);
 NSString *av=cfg[@"model_availability_label"]?:@"未检测";
 availLbl.stringValue=[@"模型可用性：" stringByAppendingString:av];
 availLbl.textColor=[cfg[@"model_availability"] isEqual:@"available"]?xjDynColor(0x16803c,0x4ade80):([cfg[@"model_availability"] isEqual:@"unavailable"]?xjDynColor(0xc16b36,0xf0a05f):xjTextSecondary());
 NSDictionary *lc=[cfg[@"last_connection"] isKindOfClass:NSDictionary.class]?cfg[@"last_connection"]:@{};
 if([lc[@"checked_at"] length]){
  lastConnLbl.stringValue=[NSString stringWithFormat:@"%@ · %@（%@）",lc[@"checked_at"],lc[@"message"]?:@"",lc[@"error_code"]?:@""];
 }else{
  lastConnLbl.stringValue=@"尚未测试连接（点击「测试连接」验证当前模型可用性）";
 }
 usageLbl.stringValue=[NSString stringWithFormat:@"☁ 真实云端：%@ 次 · %@ Token · %@  |  🧪 本地模拟：%@ 次（免费）",
  cs[@"daily_calls"]?:@0,cs[@"daily_tokens"]?:@0,cs[@"daily_cost_display"]?:@"¥0.0000",cs[@"mock_daily_calls"]?:@0];
 budgetField.stringValue=[NSString stringWithFormat:@"%@",cfg[@"daily_budget_cny"]?:@10];
 desensChk.state=[cfg[@"desensitize"] boolValue]?NSControlStateValueOn:NSControlStateValueOff;
 NSArray *am=[cfg[@"available_models"] isKindOfClass:NSArray.class]?cfg[@"available_models"]:@[];
 allModels=am;
 [self filterModels:nil];
}

-(void)filterModels:(id)sender{
 NSString *kw=trim(modelSearch.stringValue?:@"").lowercaseString;
 if(!kw.length)filteredModels=allModels;
 else {
  NSMutableArray *out=[NSMutableArray array];
  for(NSString *m in allModels)if([m.lowercaseString containsString:kw])[out addObject:m];
  filteredModels=out;
 }
 [modelTable reloadData];
}

-(void)saveKeyToKeychain:(id)sender{
 NSString *nk=trim(newKeyField.stringValue?:@"");
 if(!nk.length){footerLbl.stringValue=@"请先在「更新密钥」框内输入有效密钥";return;}
 if([nk rangeOfCharacterFromSet:NSCharacterSet.whitespaceAndNewlineCharacterSet].location!=NSNotFound){
  footerLbl.stringValue=@"密钥包含空白字符，请核对后重试";return;
 }
 OSStatus st=xjSaveWandAPIKey(nk);
 newKeyField.stringValue=@"";
 if(st!=errSecSuccess){
  footerLbl.stringValue=[NSString stringWithFormat:@"写入钥匙串失败（OSStatus=%d），请确认钥匙串访问授权",(int)st];
  return;
 }
 footerLbl.stringValue=@"已安全保存至 macOS 钥匙串（绝不明文入库或展示），可点击「测试连接」验证。";
 [self reloadFromUnifiedConfig];
 if(self.onConfigChanged)self.onConfigChanged();
}

-(void)clearKeyFromKeychain:(id)sender{
 OSStatus st=xjDeleteWandAPIKey();
 newKeyField.stringValue=@"";
 footerLbl.stringValue=(st==errSecSuccess)?@"已从 macOS 钥匙串清除 WandAPI 密钥":@"清除密钥失败";
 [self reloadFromUnifiedConfig];
 if(self.onConfigChanged)self.onConfigChanged();
}

-(void)grantBackgroundKeychainTrust:(id)sender{
 NSString *msg=nil;
 OSStatus st=xjGrantWandDraftKeychainAccess(&msg);
 footerLbl.stringValue=msg?:@"处理完成";
 if(st==errSecSuccess){
  // Ask background worker to verify silent restore immediately!
  dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED,0),^{
   NSString *script=[[aiAssistantScriptPath() stringByDeletingLastPathComponent] stringByAppendingPathComponent:@"desk_rules.py"];
   NSTask *t=[NSTask new];t.executableURL=[NSURL fileURLWithPath:contactsPythonPath()];
   t.arguments=@[@"-B",script,contactsDBPath()];
   NSPipe *inP=[NSPipe pipe],*outP=[NSPipe pipe];
   t.standardInput=inP;t.standardOutput=outP;t.standardError=NSFileHandle.fileHandleWithNullDevice;
   if([t launchAndReturnError:nil]){
    @try{
     NSData *j=[NSJSONSerialization dataWithJSONObject:@{@"action":@"roleModel",@"force_reverify":@YES} options:0 error:nil];
     [inP.fileHandleForWriting writeData:j];[inP.fileHandleForWriting closeFile];
     [outP.fileHandleForReading readDataToEndOfFile];
    }@catch(NSException *e){}
   }
   dispatch_async(dispatch_get_main_queue(),^{
    [self reloadFromUnifiedConfig];
    if(self.onConfigChanged)self.onConfigChanged();
   });
  });
 }
}

-(BOOL)persistCurrentFormConfig{
 NSString *bu=trim(baseURLField.stringValue?:@"");
 NSString *mo=trim(modelField.stringValue?:@"");
 double bd=[budgetField.stringValue doubleValue];
 NSDictionary *patch=@{
  @"base_url":bu,
  @"model":mo,
  @"daily_budget_cny":@(MAX(0.0,bd)),
  @"desensitize":@(desensChk.state==NSControlStateValueOn),
 };
 NSData *jd=[NSJSONSerialization dataWithJSONObject:patch options:0 error:nil];
 NSString *js=[[NSString alloc]initWithData:jd encoding:NSUTF8StringEncoding]?:@"{}";
 NSDictionary *res=runAIAssistantCLI(@[@"save-config",@"--config-json",js]);
 if(![res[@"ok"] boolValue]){
  footerLbl.stringValue=[@"保存失败：" stringByAppendingString:res[@"error"]?:@"未知错误"];
  return NO;
 }
 [NSUserDefaults.standardUserDefaults setObject:mo forKey:@"model"];
 [self reloadFromUnifiedConfig];
 footerLbl.stringValue=[NSString stringWithFormat:@"配置已保存并立即生效：%@ · 模型 %@",self.lastConfig[@"base_url"]?:bu,self.lastConfig[@"model"]?:mo];
 if(self.onConfigChanged)self.onConfigChanged();
 return YES;
}

-(void)saveConfig:(id)sender{[self persistCurrentFormConfig];}

-(void)testConnection:(id)sender{
 if(busyNet)return;
 NSString *bu=trim(baseURLField.stringValue?:@"");
 NSString *mo=trim(modelField.stringValue?:@"");
 NSString *ks=nil;
 NSString *secret=xjLoadWandAPIKey(&ks);
 if(!secret.length){
  footerLbl.stringValue=[ks isEqual:@"keychain_confirmation_required"]?@"钥匙串需要用户确认授权，请点击允许或在上方重新保存密钥":@"尚未配置 API 密钥，请先在上方安全保存密钥";
  lastConnLbl.stringValue=footerLbl.stringValue;
  return;
 }
 busyNet=YES;testBtn.enabled=NO;fetchModelsBtn.enabled=NO;
 footerLbl.stringValue=[NSString stringWithFormat:@"正在测试连接与模型 %@ 可用性…",mo];
 dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED,0),^{
  NSDictionary *res=runAIAssistantCLIEx(@[@"test-connection",@"--model",mo,@"--base-url",bu],secret,15,nil);
  dispatch_async(dispatch_get_main_queue(),^{
   self->busyNet=NO;self->testBtn.enabled=YES;self->fetchModelsBtn.enabled=YES;
   [self reloadFromUnifiedConfig];
   if([res[@"ok"] boolValue]){
    self->footerLbl.stringValue=res[@"message"]?:@"连接成功，模型可用";
   }else{
    self->footerLbl.stringValue=[NSString stringWithFormat:@"连接未通过 [%@]：%@",res[@"error_code"]?:@"error",res[@"error"]?:@"未知错误"];
   }
   if(self.onConfigChanged)self.onConfigChanged();
  });
 });
}

-(void)fetchModels:(id)sender{
 if(busyNet)return;
 NSString *bu=trim(baseURLField.stringValue?:@"");
 NSString *ks=nil;
 NSString *secret=xjLoadWandAPIKey(&ks);
 if(!secret.length){
  footerLbl.stringValue=[ks isEqual:@"keychain_confirmation_required"]?@"钥匙串需要用户确认授权":@"尚未配置 API 密钥，无法获取模型列表";
  return;
 }
 busyNet=YES;testBtn.enabled=NO;fetchModelsBtn.enabled=NO;
 footerLbl.stringValue=@"正在从 WandAPI 获取可用模型列表…";
 dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED,0),^{
  NSDictionary *res=runAIAssistantCLIEx(@[@"list-models",@"--base-url",bu],secret,15,nil);
  dispatch_async(dispatch_get_main_queue(),^{
   self->busyNet=NO;self->testBtn.enabled=YES;self->fetchModelsBtn.enabled=YES;
   if([res[@"ok"] boolValue]){
    self->allModels=[res[@"models"] isKindOfClass:NSArray.class]?res[@"models"]:@[];
    [self filterModels:nil];
    self->footerLbl.stringValue=[NSString stringWithFormat:@"已获取 %lu 个可用模型（点击列表可切换，绝不自动更改）",(unsigned long)self->allModels.count];
   }else{
    self->footerLbl.stringValue=[NSString stringWithFormat:@"获取模型列表失败 [%@]：%@",res[@"error_code"]?:@"error",res[@"error"]?:@"未知错误"];
   }
  });
 });
}

-(void)showDesensitizedDiagnostics:(id)sender{
 NSString *ks=xjKeychainStatusOnly();
 NSDictionary *res=runAIAssistantCLI(@[@"ai-diagnostics",@"--key-status",ks]);
 NSData *jd=[NSJSONSerialization dataWithJSONObject:res?:@{} options:NSJSONWritingPrettyPrinted error:nil];
 NSString *txt=[[NSString alloc]initWithData:jd encoding:NSUTF8StringEncoding]?:@"{}";
 NSAlert *a=[NSAlert new];
 a.messageText=@"脱敏 AI 诊断信息（零密钥 · 零真实聊天正文）";
 NSScrollView *sv=[NSTextView scrollableTextView];sv.frame=NSMakeRect(0,0,520,300);
 NSTextView *tv=sv.documentView;tv.editable=NO;tv.font=[NSFont monospacedSystemFontOfSize:11 weight:NSFontWeightRegular];tv.string=txt;
 a.accessoryView=sv;[a addButtonWithTitle:@"关闭"];[a runModal];
}

-(NSDictionary*)prepareOneClickSandboxEnvToPath:(NSString*)outPath{
 NSString *target=outPath.length?outPath:@"/tmp/replypilot_quote_acceptance_sandbox.sqlite3";
 NSDictionary *res=runAIAssistantCLI(@[@"prepare-acceptance-sandbox",@"--out",target]);
 if(![res[@"ok"] boolValue])return res?:@{@"ok":@NO,@"error":@"沙盒准备失败"};
 NSString *exe=NSBundle.mainBundle.executablePath?:NSProcessInfo.processInfo.arguments.firstObject?:@"";
 return @{
  @"ok":@YES,
  @"db_path":res[@"db_path"]?:target,
  @"room_id":res[@"room_id"]?:@1,
  @"message_count":res[@"message_count"]?:@4,
  @"executable":exe,
  @"args":@[@"--sandbox-acceptance-mode"],
 };
}

-(void)prepareAcceptanceSandbox:(id)sender{
 NSDictionary *prep=[self prepareOneClickSandboxEnvToPath:@"/tmp/replypilot_quote_acceptance_sandbox.sqlite3"];
 if(![prep[@"ok"] boolValue]){
  NSAlert *ea=[NSAlert new];ea.messageText=@"生成隔离验收沙盒失败";ea.informativeText=prep[@"error"]?:@"未知错误";[ea addButtonWithTitle:@"关闭"];[ea runModal];
  return;
 }
 NSString *dbPath=prep[@"db_path"];
 NSAlert *a=[NSAlert new];
 a.messageText=@"一键启动真实 GPT 隔离验收窗口（零真实聊天上传）";
 a.informativeText=[NSString stringWithFormat:@"即将以独立隔离沙盒库打开新验收窗口：\n• 沙盒路径：%@\n• 仅含 4 条虚构报价对话（80份→等采购确认→改120份→下午三点前询问），绝不读取或上传任何真实工作聊天。\n• 窗口打开后，直接点击右侧「云端起草」并确认 1 次真实调用即可验收真实 GPT 草稿质量（单次请求、零自动重试、0 发送）。",dbPath];
 [a addButtonWithTitle:@"立即打开隔离验收窗口"];
 [a addButtonWithTitle:@"取消"];
 if([a runModal]!=NSAlertFirstButtonReturn)return;

 NSTask *t=[NSTask new];
 t.executableURL=[NSURL fileURLWithPath:prep[@"executable"]];
 t.arguments=prep[@"args"];
 NSMutableDictionary *env=[NSProcessInfo.processInfo.environment mutableCopy];
 env[@"XINJIAN_CONTACTS_DB"]=dbPath;
 t.environment=env;
 NSError *err=nil;
 if(![t launchAndReturnError:&err]){
  footerLbl.stringValue=[@"启动隔离验收窗口失败：" stringByAppendingString:err.localizedDescription?:@"未知错误"];
  return;
 }
 footerLbl.stringValue=@"已一键打开隔离真实 GPT 验收窗口（无需终端，零真实聊天上传）";
}

-(NSInteger)numberOfRowsInTableView:(NSTableView*)t{return filteredModels.count;}
-(NSView*)tableView:(NSTableView*)t viewForTableColumn:(NSTableColumn*)col row:(NSInteger)row{
 NSTextField *tf=[NSTextField labelWithString:filteredModels[row]];
 tf.font=[NSFont monospacedSystemFontOfSize:11.5 weight:NSFontWeightRegular];
 tf.textColor=xjTextPrimary();
 return tf;
}
-(void)tableViewSelectionDidChange:(NSNotification*)n{
 NSInteger r=modelTable.selectedRow;
 if(r>=0&&r<(NSInteger)filteredModels.count){
  modelField.stringValue=filteredModels[r];
  footerLbl.stringValue=[NSString stringWithFormat:@"已选择模型 %@，点击「保存配置」后立即生效",filteredModels[r]];
 }
}

-(BOOL)runSettingsSmokeTest{
 [self reloadFromUnifiedConfig];
 BOOL okLoad=([self.lastConfig[@"provider"] isEqual:@"WandAPI"]&&[self.lastConfig[@"base_url"] containsString:@"/v1"]);
 // Normalize URL with duplicate /v1 and save custom model + budget -> reload must persist!
 baseURLField.stringValue=@"https://api.wandapi.com/v1/v1/";
 modelField.stringValue=@"gpt-6.3-astra";
 budgetField.stringValue=@"18.5";
 BOOL okSave=[self persistCurrentFormConfig];
 BOOL okNorm=([self.lastConfig[@"base_url"] isEqual:@"https://api.wandapi.com/v1"]&&[self.lastConfig[@"model"] isEqual:@"gpt-6.3-astra"]&&fabs([self.lastConfig[@"daily_budget_cny"] doubleValue]-18.5)<0.01);
 // Searchable model list filtering test
 allModels=@[@"gpt-6.3-astra",@"gpt-4o-mini",@"deepseek-chat"];
 modelSearch.stringValue=@"astra";
 [self filterModels:nil];
 BOOL okSearch=(filteredModels.count==1&&[filteredModels[0] isEqual:@"gpt-6.3-astra"]);
 // P1-01 (Build 4018): One-click isolated sandbox launcher prep check (isolated /tmp path, NO child spawn!)
 NSString *sbTmp=[NSTemporaryDirectory() stringByAppendingPathComponent:@"xinjian_oneclick_smoke.sqlite3"];
 NSDictionary *sb=[self prepareOneClickSandboxEnvToPath:sbTmp];
 BOOL okSandbox=([sb[@"ok"] boolValue]&&[sb[@"message_count"] integerValue]==4&&[sb[@"args"] containsObject:@"--sandbox-acceptance-mode"]&&[NSFileManager.defaultManager isReadableFileAtPath:sb[@"db_path"]?:@""]);
 printf("ai_settings_smoke okLoad=%d okSave=%d okNorm=%d okSearch=%d sandboxPrepOK=%d\n",okLoad,okSave,okNorm,okSearch,okSandbox);fflush(stdout);
 return okLoad&&okSave&&okNorm&&okSearch&&okSandbox;
}
@end
