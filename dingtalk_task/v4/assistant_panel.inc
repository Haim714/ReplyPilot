// Phase 4 Round 1 (Build 4017): Native macOS Right-Pane AI Work Assistant & Unified Keychain Bridge
// Calls v4/ai_assistant.py for unified WandAPI config, context preview, continuous incoming batch merging,
// structured message analysis, editable reply drafts, and desensitized cost/risk diagnostics.
// STRICT SECURITY INVARIANTS:
// - Keys stay inside macOS Keychain (app.replypilot.desktop.WandAPI / api.wandapi.com) and are passed
//   to child Python ONLY via private anonymous stdin pipe (--api-key-stdin), NEVER via CLI argv or disk!
// - Drafts stay local inside workbench; ZERO auto-writing into DingTalk & ZERO auto-send!

static NSString *aiAssistantScriptPath(void){
 NSString *env=NSProcessInfo.processInfo.environment[@"XINJIAN_V4_DIR"];
 if(env.length)return [env stringByAppendingPathComponent:@"ai_assistant.py"];
 NSString *fixed=[NSHomeDirectory() stringByAppendingPathComponent:@"Library/Application Support/ReplyPilot/v4/ai_assistant.py"];
 if([NSFileManager.defaultManager isReadableFileAtPath:fixed])return fixed;
 return [[NSBundle.mainBundle.bundlePath stringByDeletingLastPathComponent] stringByAppendingPathComponent:@"ai_assistant.py"];
}

static NSString *xjKeychainStatusOnly(void){
 NSDictionary *env=NSProcessInfo.processInfo.environment;
 if([env[@"XINJIAN_API_KEY"] length])return @"configured";
 if([env[@"XINJIAN_NO_KEYCHAIN"] isEqual:@"1"])return @"key_missing";
 NSMutableDictionary *q=item().mutableCopy;
 q[(__bridge id)kSecReturnAttributes]=@YES;
 CFTypeRef attrs=NULL;
 OSStatus st=SecItemCopyMatching((__bridge CFDictionaryRef)q,&attrs);
 if(attrs)CFRelease(attrs);
 if(st==errSecSuccess)return @"configured";
 if(st==errSecItemNotFound)return @"key_missing";
 return @"keychain_confirmation_required";
}

static NSString *xjLoadWandAPIKey(NSString **outStatus){
 NSDictionary *env=NSProcessInfo.processInfo.environment;
 NSString *ek=trim(env[@"XINJIAN_API_KEY"]?:@"");
 if(ek.length){if(outStatus)*outStatus=@"configured";return ek;}
 if([env[@"XINJIAN_NO_KEYCHAIN"] isEqual:@"1"]){if(outStatus)*outStatus=@"key_missing";return nil;}
 NSMutableDictionary *q=item().mutableCopy;
 q[(__bridge id)kSecReturnData]=@YES;
 CFTypeRef data=NULL;
 OSStatus st=SecItemCopyMatching((__bridge CFDictionaryRef)q,&data);
 if(st==errSecSuccess&&data){
  NSString *s=[[NSString alloc]initWithData:CFBridgingRelease(data) encoding:NSUTF8StringEncoding];
  s=trim(s?:@"");
  if(s.length){if(outStatus)*outStatus=@"configured";return s;}
  if(outStatus)*outStatus=@"key_missing";return nil;
 }
 if(data)CFRelease(data);
 if(st==errSecItemNotFound){if(outStatus)*outStatus=@"key_missing";return nil;}
 if(outStatus)*outStatus=@"keychain_confirmation_required";
 return nil;
}

static NSString *xjWandDraftBinaryPath(void){
 NSString *env=NSProcessInfo.processInfo.environment[@"XINJIAN_V4_DIR"];
 if(env.length)return [env stringByAppendingPathComponent:@"WandDraft"];
 NSString *fixed=[NSHomeDirectory() stringByAppendingPathComponent:@"Library/Application Support/ReplyPilot/v4/WandDraft"];
 if([NSFileManager.defaultManager isExecutableFileAtPath:fixed])return fixed;
 return [[NSBundle.mainBundle.bundlePath stringByDeletingLastPathComponent] stringByAppendingPathComponent:@"WandDraft"];
}

static NSString *xjRunWandDraftControl(NSArray<NSString*> *args, NSString *stdinLine){
 NSString *wd=xjWandDraftBinaryPath();
 if(!wd.length||![NSFileManager.defaultManager isExecutableFileAtPath:wd])return @"missing_helper";
 NSTask *t=[NSTask new];
 t.executableURL=[NSURL fileURLWithPath:wd];
 t.arguments=args;
 NSPipe *inP=[NSPipe pipe],*outP=[NSPipe pipe];
 t.standardInput=inP;t.standardOutput=outP;t.standardError=NSFileHandle.fileHandleWithNullDevice;
 if(![t launchAndReturnError:nil])return @"launch_failed";
 @try{
  if(stdinLine.length){
   NSData *d=[[stdinLine stringByAppendingString:@"\n"] dataUsingEncoding:NSUTF8StringEncoding];
   [inP.fileHandleForWriting writeData:d];
  }
  [inP.fileHandleForWriting closeFile];
 }@catch(NSException *e){}
 NSData *outD=[outP.fileHandleForReading readDataToEndOfFile];
 [t waitUntilExit];
 NSString *s=[[NSString alloc]initWithData:outD encoding:NSUTF8StringEncoding];
 return trim(s?:@"");
}

static BOOL xjProbeWandDraftSilentRestore(NSString **outStatus){
 NSString *wd=xjWandDraftBinaryPath();
 if(!wd.length||![NSFileManager.defaultManager isExecutableFileAtPath:wd]){
  if(outStatus)*outStatus=@"missing_helper";
  return NO;
 }
 NSTask *t=[NSTask new];
 t.executableURL=[NSURL fileURLWithPath:wd];
 t.arguments=@[@"253402300799",@"restore"];
 NSPipe *inP=[NSPipe pipe],*outP=[NSPipe pipe];
 t.standardInput=inP;t.standardOutput=outP;t.standardError=NSFileHandle.fileHandleWithNullDevice;
 if(![t launchAndReturnError:nil]){
  if(outStatus)*outStatus=@"launch_failed";
  return NO;
 }
 // Close stdin after reading the first status line so WandDraft exits cleanly right after ready!
 __block NSString *firstLine=@"";
 dispatch_semaphore_t sem=dispatch_semaphore_create(0);
 dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED,0),^{
  NSMutableData *acc=[NSMutableData data];
  NSFileHandle *fh=outP.fileHandleForReading;
  while(acc.length<256){
   NSData *ch=[fh availableData];
   if(!ch.length)break;
   [acc appendData:ch];
   NSString *cur=[[NSString alloc]initWithData:acc encoding:NSUTF8StringEncoding];
   if([cur containsString:@"\n"]){
    firstLine=trim([[cur componentsSeparatedByString:@"\n"] firstObject]?:@"");
    break;
   }
  }
  dispatch_semaphore_signal(sem);
 });
 dispatch_semaphore_wait(sem,dispatch_time(DISPATCH_TIME_NOW,(int64_t)(4*NSEC_PER_SEC)));
 @try{[inP.fileHandleForWriting closeFile];}@catch(NSException *e){}
 if(t.isRunning)[t terminate];
 [t waitUntilExit];
 if(outStatus)*outStatus=firstLine.length?firstLine:@"timeout";
 return [firstLine isEqual:@"ready"];
}

static OSStatus xjSaveWandAPIKey(NSString *secret){
 NSString *k=trim(secret?:@"");
 if(!k.length)return errSecParam;
 NSData *data=[k dataUsingEncoding:NSUTF8StringEncoding];
 NSMutableDictionary *q=item().mutableCopy;
 q[(__bridge id)kSecValueData]=data;
 SecItemDelete((__bridge CFDictionaryRef)item());
 OSStatus s=SecItemAdd((__bridge CFDictionaryRef)q,NULL);
 if(s==errSecDuplicateItem){
  NSDictionary *val=@{(__bridge id)kSecValueData:data};
  s=SecItemUpdate((__bridge CFDictionaryRef)item(),(__bridge CFDictionaryRef)val);
 }
 // Also store in WandDraft's own Keychain partition (app.replypilot.desktop.WandAPI.bg) via private stdin pipe
 // so macOS allows silent background restore across restarts/app rebuilds with ZERO prompts!
 if(s==errSecSuccess){
  xjRunWandDraftControl(@[@"store"], k);
 }
 return s;
}

static OSStatus xjGrantWandDraftKeychainAccess(NSString **outMsg){
 NSString *ks=nil;
 NSString *secret=xjLoadWandAPIKey(&ks);
 if(!secret.length){
  if(outMsg)*outMsg=[ks isEqual:@"keychain_confirmation_required"]
   ?@"请先在 macOS 钥匙串窗口允许读取现有密钥，再完成后台长期授权绑定。"
   :@"钥匙串中尚未配置 WandAPI 密钥，请先在下方输入并安全保存密钥。";
  return errSecAuthFailed;
 }
 NSString *stRes=xjRunWandDraftControl(@[@"store"], secret);
 if(![stRes isEqual:@"stored"]){
  if(outMsg)*outMsg=[NSString stringWithFormat:@"绑定后台专属钥匙串失败（%@），请确认钥匙串未锁定。",stRes?:@"unknown"];
  return errSecAuthFailed;
 }
 NSString *probeSt=nil;
 BOOL silentOk=xjProbeWandDraftSilentRestore(&probeSt);
 if(!silentOk){
  if(outMsg)*outMsg=[NSString stringWithFormat:@"已写入后台钥匙串，但静默恢复校验返回 %@。",probeSt?:@"unknown"];
  return errSecAuthFailed;
 }
 if(outMsg)*outMsg=@"✓ 已完成后台长期钥匙串绑定且静默恢复验证通过（ready），重启/更新工作台均不再弹窗！";
 return errSecSuccess;
}

static OSStatus xjDeleteWandAPIKey(void){
 OSStatus s=SecItemDelete((__bridge CFDictionaryRef)item());
 xjRunWandDraftControl(@[@"clear"], nil);
 return (s==errSecItemNotFound)?errSecSuccess:s;
}

static NSDictionary *runAIAssistantCLIEx(NSArray<NSString*> *subArgs,NSString *stdinSecret,int timeoutSec,NSTask * __strong *activeTaskOut){
 NSString *script=aiAssistantScriptPath();
 if(![NSFileManager.defaultManager isReadableFileAtPath:script]){
  return @{@"ok":@NO,@"error_code":@"assistant_script_missing",@"error":[@"找不到 AI 工作助手模块 ai_assistant.py: " stringByAppendingString:script]};
 }
 NSString *dbp=contactsDBPath();
 BOOL needsDB=!(subArgs.count&&[@[@"test-connection",@"list-models",@"prepare-acceptance-sandbox"] containsObject:subArgs[0]]);
 if(needsDB&&(!dbp.length||![NSFileManager.defaultManager isReadableFileAtPath:dbp])){
  return @{@"ok":@NO,@"error_code":@"db_unavailable",@"error":@"统一数据库不可访问或外置磁盘已断开，已停止操作"};
 }
 NSTask *task=[NSTask new];
 task.executableURL=[NSURL fileURLWithPath:contactsPythonPath()];
 NSMutableArray *args=[NSMutableArray arrayWithObjects:@"-B",script,nil];
 if(dbp.length){[args addObject:@"--db"];[args addObject:dbp];}
 [args addObjectsFromArray:subArgs];
 if(stdinSecret.length&&![args containsObject:@"--api-key-stdin"])[args addObject:@"--api-key-stdin"];
 task.arguments=args;
 NSPipe *outPipe=[NSPipe pipe],*errPipe=[NSPipe pipe],*inPipe=nil;
 task.standardOutput=outPipe;task.standardError=errPipe;
 if(stdinSecret.length){inPipe=[NSPipe pipe];task.standardInput=inPipe;}
 if(activeTaskOut)*activeTaskOut=task;
 NSError *err=nil;
 if(![task launchAndReturnError:&err]){
  if(activeTaskOut)*activeTaskOut=nil;
  return @{@"ok":@NO,@"error_code":@"launch_failed",@"error":err.localizedDescription?:@"无法启动 python3"};
 }
 if(inPipe){
  NSData *kd=[stdinSecret dataUsingEncoding:NSUTF8StringEncoding];
  @try{[inPipe.fileHandleForWriting writeData:kd];[inPipe.fileHandleForWriting closeFile];}@catch(NSException *ex){}
 }
 __block NSData *outData=nil,*errData=nil;
 dispatch_group_t grp=dispatch_group_create();
 dispatch_queue_t ioq=dispatch_get_global_queue(QOS_CLASS_USER_INITIATED,0);
 dispatch_group_async(grp,ioq,^{outData=[outPipe.fileHandleForReading readDataToEndOfFile];});
 dispatch_group_async(grp,ioq,^{errData=[errPipe.fileHandleForReading readDataToEndOfFile];});
 int waitS=timeoutSec>0?timeoutSec:20;
 if(dispatch_group_wait(grp,dispatch_time(DISPATCH_TIME_NOW,(int64_t)(waitS*NSEC_PER_SEC)))!=0){
  if(task.isRunning)[task terminate];
  if(activeTaskOut)*activeTaskOut=nil;
  return @{@"ok":@NO,@"error_code":@"timeout_outcome_unknown",@"error":@"请求超时且无法确认服务端是否已处理或计费，已停止请求且绝不自动重试，原草稿已保留"};
 }
 [task waitUntilExit];
 if(activeTaskOut)*activeTaskOut=nil;
 if(task.terminationReason==NSTaskTerminationReasonUncaughtSignal){
  return @{@"ok":@NO,@"error_code":@"cancelled",@"error":@"已取消本次生成，原草稿已保留"};
 }
 if(outData.length){
  NSDictionary *parsed=[NSJSONSerialization JSONObjectWithData:outData options:0 error:nil];
  if([parsed isKindOfClass:NSDictionary.class])return parsed;
  return @{@"ok":@NO,@"error_code":@"invalid_json",@"error":@"AI 助手返回非有效 JSON"};
 }
 NSString *es=[[NSString alloc]initWithData:errData encoding:NSUTF8StringEncoding]?:@"未知错误";
 return @{@"ok":@NO,@"error_code":@"cli_failed",@"error":trim(es)};
}

static NSDictionary *runAIAssistantCLI(NSArray<NSString*> *subArgs){
 return runAIAssistantCLIEx(subArgs,nil,20,nil);
}
