#import <Cocoa/Cocoa.h>
#import <Security/Security.h>
#import <LocalAuthentication/LocalAuthentication.h>
#include <unistd.h>
#include <sys/stat.h>

// Private pipes to the listener. Only status codes and model responses go back.
@interface DraftTransport : NSObject <NSURLSessionTaskDelegate>
@end
@implementation DraftTransport
-(void)URLSession:(NSURLSession *)session task:(NSURLSessionTask *)task
 willPerformHTTPRedirection:(NSHTTPURLResponse *)response newRequest:(NSURLRequest *)request
 completionHandler:(void (^)(NSURLRequest *))completionHandler { completionHandler(nil); }
@end

static void report(NSString *status) {
    printf("%s\n",status.UTF8String); fflush(stdout);
}

static NSAlert *panel(NSString *title,NSString *message) {
    NSAlert *alert=[NSAlert new];
    alert.messageText=title;
    alert.informativeText=message;
    alert.window.level=NSFloatingWindowLevel;
    alert.window.collectionBehavior=NSWindowCollectionBehaviorMoveToActiveSpace;
    return alert;
}

static BOOL validPayload(NSData *body) {
    if (!body.length || body.length>524288) return NO;
    NSDictionary *obj=[NSJSONSerialization JSONObjectWithData:body options:0 error:nil];
    if (![obj isKindOfClass:NSDictionary.class] || ![obj[@"model"] isEqual:@"gpt-6.3-astra"]) return NO;
    NSArray *messages=obj[@"messages"];
    if (![messages isKindOfClass:NSArray.class] || messages.count!=2) return NO;
    for (int i=0;i<2;i++) {
        NSDictionary *m=messages[i];
        if (![m isKindOfClass:NSDictionary.class] || ![m[@"role"] isEqual:i?@"user":@"system"]
            || ![m[@"content"] isKindOfClass:NSString.class]) return NO;
    }
    return YES;
}

static void sendDraft(NSURLSession *session, NSString *key, NSData *body) {
    NSURL *url=[NSURL URLWithString:@"https://api.wandapi.com/v1/chat/completions"];
    NSMutableURLRequest *req=[NSMutableURLRequest requestWithURL:url];
    req.HTTPMethod=@"POST";req.HTTPBody=body;req.timeoutInterval=35;
    [req setValue:@"application/json" forHTTPHeaderField:@"Content-Type"];
    [req setValue:[@"Bearer " stringByAppendingString:key] forHTTPHeaderField:@"Authorization"];
    dispatch_semaphore_t done=dispatch_semaphore_create(0);
    NSURLSessionDataTask *job=[session dataTaskWithRequest:req completionHandler:^(NSData *data,NSURLResponse *r,NSError *err){
        NSInteger code=[(NSHTTPURLResponse *)r statusCode];
        if (err || !code) report(@"unknown");
        else if (code!=200) report([NSString stringWithFormat:@"http:%ld",(long)code]);
        else if (!data.length || data.length>1048576 || [data rangeOfData:[key dataUsingEncoding:NSUTF8StringEncoding]
                   options:0 range:NSMakeRange(0,data.length)].location!=NSNotFound) report(@"invalid");
        else report([@"ok:" stringByAppendingString:[data base64EncodedStringWithOptions:0]]);
        dispatch_semaphore_signal(done);
    }];
    [job resume];
    if (dispatch_semaphore_wait(done,dispatch_time(DISPATCH_TIME_NOW,38*NSEC_PER_SEC))) _exit(4);
}

static void flushAppUI(void) {
    if (!NSApp) return;
    [NSApp hide:nil];
    NSDate *until = [NSDate dateWithTimeIntervalSinceNow:0.12];
    NSEvent *ev = nil;
    while ((ev = [NSApp nextEventMatchingMask:NSEventMaskAny untilDate:until inMode:NSDefaultRunLoopMode dequeue:YES])) {
        [NSApp sendEvent:ev];
    }
    [NSApp updateWindows];
}

int main(int argc,const char **argv) { @autoreleasepool {
    struct stat input,output;
    if ((argc!=2 && argc!=3) || fstat(0,&input) || fstat(1,&output) || !S_ISFIFO(input.st_mode) || !S_ISFIFO(output.st_mode)) return 2;
    // Self-partitioned Keychain storage modes: WandDraft itself owns app.replypilot.desktop.WandAPI.bg
    // so macOS stamps WandDraft's own partition_id and silent background restore succeeds with ZERO prompts!
    if (argc==2 && !strcmp(argv[1],"clear")) {
        NSDictionary *dq=@{(__bridge id)kSecClass:(__bridge id)kSecClassGenericPassword,
                           (__bridge id)kSecAttrService:@"app.replypilot.desktop.WandAPI.bg",
                           (__bridge id)kSecAttrAccount:@"api.wandapi.com"};
        OSStatus st=SecItemDelete((__bridge CFDictionaryRef)dq);
        report((st==errSecSuccess || st==errSecItemNotFound)?@"cleared":[NSString stringWithFormat:@"clear_err:%d",(int)st]);
        return (st==errSecSuccess || st==errSecItemNotFound)?0:1;
    }
    if (argc==2 && !strcmp(argv[1],"store")) {
        char buf[8192];
        if (!fgets(buf,sizeof(buf),stdin)) { report(@"store_err:empty"); return 1; }
        NSString *k=[[NSString stringWithUTF8String:buf] stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
        memset(buf,0,sizeof(buf));
        if (!k.length || [k rangeOfCharacterFromSet:NSCharacterSet.controlCharacterSet].location!=NSNotFound) {
            report(@"store_err:invalid"); return 1;
        }
        NSDictionary *dq=@{(__bridge id)kSecClass:(__bridge id)kSecClassGenericPassword,
                           (__bridge id)kSecAttrService:@"app.replypilot.desktop.WandAPI.bg",
                           (__bridge id)kSecAttrAccount:@"api.wandapi.com"};
        SecItemDelete((__bridge CFDictionaryRef)dq);
        NSDictionary *aq=@{(__bridge id)kSecClass:(__bridge id)kSecClassGenericPassword,
                           (__bridge id)kSecAttrService:@"app.replypilot.desktop.WandAPI.bg",
                           (__bridge id)kSecAttrAccount:@"api.wandapi.com",
                           (__bridge id)kSecValueData:[k dataUsingEncoding:NSUTF8StringEncoding]};
        OSStatus st=SecItemAdd((__bridge CFDictionaryRef)aq,NULL);
        report(st==errSecSuccess?@"stored":[NSString stringWithFormat:@"store_err:%d",(int)st]);
        return st==errSecSuccess?0:1;
    }
    double until=atof(argv[1]);
    double remaining=until-NSDate.date.timeIntervalSince1970;
    BOOL persistent=(until==253402300799.0);
    BOOL restore=argc==3 && persistent && !strcmp(argv[2],"restore");
    BOOL direct=argc==3 && persistent && !strcmp(argv[2],"direct");
    BOOL choice=argc==3 && persistent && !strcmp(argv[2],"choice");
    BOOL preference=argc==3 && persistent && !strcmp(argv[2],"preference");
    if(argc==3 && !restore && !direct && !choice && !preference) return 2;
    BOOL remember=direct;
    if (!isfinite(remaining) || remaining<1 || (!persistent && remaining>3600)) return 2;
    pid_t listener=getppid();
    if (!persistent) alarm((unsigned)ceil(remaining));
    dispatch_source_t watch=dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER,0,0,dispatch_get_global_queue(0,0));
    dispatch_source_set_timer(watch,DISPATCH_TIME_NOW,NSEC_PER_SEC,0);
    dispatch_source_set_event_handler(watch,^{if(getppid()!=listener || NSDate.date.timeIntervalSince1970>=until) _exit(0);});
    dispatch_resume(watch);
    if(!restore && !direct) {
    [NSApplication sharedApplication];
    [NSApp setActivationPolicy:NSApplicationActivationPolicyAccessory];
    [NSApp finishLaunching];
    NSDateFormatter *fmt=[NSDateFormatter new];fmt.dateFormat=@"HH:mm:ss";
    NSString *end=[fmt stringFromDate:[NSDate dateWithTimeIntervalSince1970:until]];
    NSString *info=[NSString stringWithFormat:@"仅用于已授权测试私聊的新消息，至 %@ 失效。\n\n点击后，WandDraft 将向 macOS 请求使用钥匙串里的 WandAPI 密钥。此步骤不发消息、不调用模型，不会修改钥匙串。\n\n密码只在 macOS 系统提示中输入。",end];
    if(persistent)info=@"仅用于你在工作台持续授权的私聊新消息。直到撤销、监听重启或身份变化时停止。系统可能要求确认钥匙串访问，密码仅在 macOS 窗口中输入。此步骤不发消息。";
    if(choice || preference)info=@"仅处理当前已授权私聊的新消息，调用 GPT 可能产生费用。\n\n选择「记住此私聊」后，监听重启时会重新核实联系人，仅在 macOS 已允许访问钥匙串时自动恢复。不会另存密钥。撤销此人授权或关闭后台 GPT 草稿后失效。";
    NSAlert *a=panel(@"信笺助手 · 后台 AI 授权",info);
    [a addButtonWithTitle:(choice || preference)?@"记住此私聊":@"请求系统授权"];
    if(choice || preference)[a addButtonWithTitle:@"仅本次"];
    [a addButtonWithTitle:@"取消"];
    a.buttons[0].keyEquivalent=@"";a.buttons.lastObject.keyEquivalent=@"\033";
    [NSApp activateIgnoringOtherApps:YES];
    [a layout];[a.window center];[a.window orderFrontRegardless];
    report(a.window.visible?@"panel_visible":@"panel_unverified");
    NSModalResponse response=[a runModal];
    [a.window orderOut:nil];
    flushAppUI();
    if(preference){
        report(response==NSAlertFirstButtonReturn?@"remember":response==NSAlertSecondButtonReturn?@"once":@"cancelled");
        return 0;
    }
    if (response!=NSAlertFirstButtonReturn && !(choice && response==NSAlertSecondButtonReturn)) {report(@"cancelled");return 0;}
    remember=choice && response==NSAlertFirstButtonReturn;
    report(@"system_request");
    } else if (direct) {
    // User already confirmed enabling auto-reply/review in 「会话权限」: skip redundant NSAlert!
    report(@"system_request");
    }
    // Prefer WandDraft's own self-partitioned Keychain item (app.replypilot.desktop.WandAPI.bg) so macOS
    // allows silent background restore across restarts/updates without -25293 partition_id rejection.
    // Falls back to legacy app.replypilot.desktop.WandAPI if .bg has not been bound yet.
    LAContext *noUiCtx=nil;
    if(restore) {
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wdeprecated-declarations"
        if(SecKeychainSetUserInteractionAllowed(false)!=errSecSuccess) { report(@"unavailable:-25308");return 1; }
#pragma clang diagnostic pop
        noUiCtx=[LAContext new];noUiCtx.interactionNotAllowed=YES;
    }
    CFTypeRef result=NULL;
    OSStatus status=errSecItemNotFound;
    for (NSString *svcName in @[@"app.replypilot.desktop.WandAPI.bg", @"app.replypilot.desktop.WandAPI"]) {
        NSMutableDictionary *query=[@{(__bridge id)kSecClass:(__bridge id)kSecClassGenericPassword,
            (__bridge id)kSecAttrService:svcName,
            (__bridge id)kSecAttrAccount:@"api.wandapi.com",(__bridge id)kSecReturnData:@YES} mutableCopy];
        if (noUiCtx) query[(__bridge id)kSecUseAuthenticationContext]=noUiCtx;
        result=NULL;
        status=SecItemCopyMatching((__bridge CFDictionaryRef)query,&result);
        if (status==errSecSuccess && result) break;
        if (result) { CFRelease(result); result=NULL; }
        if (status!=errSecItemNotFound && [svcName isEqual:@"app.replypilot.desktop.WandAPI.bg"]) {
            // If .bg exists but was locked/denied, still try legacy once before reporting error
            continue;
        }
    }
    NSData *secret=CFBridgingRelease(result);
    NSString *key=secret?[[NSString alloc]initWithData:secret encoding:NSUTF8StringEncoding]:nil;
    key=[key stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
    if (status!=errSecSuccess || !key.length || [key rangeOfCharacterFromSet:NSCharacterSet.controlCharacterSet].location!=NSNotFound) {
        report([NSString stringWithFormat:@"unavailable:%d",(int)status]);
        if(restore || direct)return 1;
        NSAlert *error=panel(@"未开启后台 AI",[NSString stringWithFormat:@"macOS 钥匙串返回 %d。没有发起模型请求，也没有发送消息。",(int)status]);
        [error runModal];[error.window orderOut:nil];flushAppUI();return 1;
    }
    if(!restore && !direct)flushAppUI();
    NSURLSessionConfiguration *cfg=NSURLSessionConfiguration.ephemeralSessionConfiguration;
    cfg.URLCache=nil;cfg.URLCredentialStorage=nil;cfg.HTTPCookieStorage=nil;cfg.HTTPShouldSetCookies=NO;
    cfg.timeoutIntervalForResource=36;
    NSURLSession *session=[NSURLSession sessionWithConfiguration:cfg delegate:[DraftTransport new] delegateQueue:nil];
    report(remember?@"ready_remember":@"ready");
    char line[720000];
    while(fgets(line,sizeof(line),stdin)) { @autoreleasepool {
        size_t n=strlen(line);
        if (!n || line[n-1]!='\n' || NSDate.date.timeIntervalSince1970>=until) break;
        NSData *raw=[NSData dataWithBytes:line length:n-1];
        NSData *body=[[NSData alloc]initWithBase64EncodedData:raw options:0];
        if (!validPayload(body)) {report(@"rejected");continue;}
        sendDraft(session,key,body);
    }}
    [session invalidateAndCancel];
    return 0;
}}
