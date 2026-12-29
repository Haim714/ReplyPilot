// Compile only the AX inspection utilities, not the submission entry point.
#define XJ_REVIEW_ONLY 1
#import "dingtalk_send_bridge.m"
#include <sys/file.h>
#include <fcntl.h>

static BOOL titleMatchesHeaderText(NSString *cand, NSString *title) {
    if (!cand.length || !title.length) return NO;
    if ([cand isEqual:title]) return YES;
    if ([cand hasPrefix:title]) {
        NSString *rest = [[cand substringFromIndex:title.length] stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceCharacterSet];
        if (rest.length >= 3 && (([rest hasPrefix:@"("] && [rest hasSuffix:@")"]) || ([rest hasPrefix:@"（"] && [rest hasSuffix:@"）"]))) {
            NSString *inner = [rest substringWithRange:NSMakeRange(1, rest.length - 2)];
            NSCharacterSet *nonDigits = [NSCharacterSet decimalDigitCharacterSet].invertedSet;
            if (inner.length > 0 && [inner rangeOfCharacterFromSet:nonDigits].location == NSNotFound) return YES;
        }
    }
    return NO;
}

static BOOL hasTitle(id node, NSString *title, CGRect header, int depth, int *budget) {
    if (depth>14 || --*budget<0) return NO;
    AXUIElementRef e=(__bridge AXUIElementRef)node;
    NSString *role=av(e,kAXRoleAttribute);
    if ([@[@"AXTable",@"AXRow",@"AXWebArea",@"AXTextArea",@"AXTextField",@"AXOutline"] containsObject:role]) return NO;
    if ([@[@"AXStaticText",@"AXHeading",@"AXButton"] containsObject:role]) {
        CGRect b=boxOf(e);
        if (!CGRectIsEmpty(b) && CGRectContainsPoint(header,CGPointMake(CGRectGetMidX(b),CGRectGetMidY(b))) &&
            (titleMatchesHeaderText(av(e,kAXValueAttribute),title) || titleMatchesHeaderText(av(e,kAXTitleAttribute),title))) return YES;
    }
    for(id child in av(e,kAXChildrenAttribute)) if(hasTitle(child,title,header,depth+1,budget))return YES;
    return NO;
}

@interface ReviewNotice : NSObject <NSApplicationDelegate>
@property BOOL ready;
@property int attempts;
@property(copy) NSString *key;
@property(strong) NSPanel *panel;
@end

@implementation ReviewNotice
- (void)record:(NSString *)state {
    // WindowServer evidence only, never chat text or contact details.
    NSDictionary *info=@{@"state":state,@"pid":@(getpid()),@"window":@(self.panel.windowNumber),
                         @"at":@(NSDate.date.timeIntervalSince1970)};
    NSString *path=[NSTemporaryDirectory() stringByAppendingPathComponent:[self.key stringByAppendingString:@".json"]];
    [[NSJSONSerialization dataWithJSONObject:info options:0 error:NULL] writeToFile:path atomically:YES];
}
- (void)dismiss:(id)sender {
    [self record:@"dismissed"];
    [self.panel orderOut:nil];
    [NSApp terminate:nil];
}
- (void)openDingTalk:(id)sender {
    NSArray *apps=[NSRunningApplication runningApplicationsWithBundleIdentifier:@"com.alibaba.DingTalkMac"];
    NSRunningApplication *app=apps.firstObject;
    if(apps.count==1 && (app.active || [app activateWithOptions:0])) [self dismiss:sender];
    else [self record:@"open_failed"];
}
- (void)verify {
    BOOL found=NO;
    NSArray *windows=CFBridgingRelease(CGWindowListCopyWindowInfo(kCGWindowListOptionOnScreenOnly,kCGNullWindowID));
    for(NSDictionary *w in windows) {
        if([w[(id)kCGWindowOwnerPID] intValue]==getpid() &&
           [w[(id)kCGWindowNumber] integerValue]==self.panel.windowNumber && [w[(id)kCGWindowAlpha] doubleValue]>0) {
            found=YES;break;
        }
    }
    if(found && (self.panel.occlusionState & NSWindowOcclusionStateVisible)) [self record:@"onscreen"];
    else if(++self.attempts<4) [self present:nil];
    else [self record:@"unconfirmed"];
}
- (void)present:(NSNotification *)note {
    if(note) self.attempts=0;
    NSScreen *target=NSScreen.mainScreen;
    for(NSScreen *s in NSScreen.screens) if(NSPointInRect(NSEvent.mouseLocation,s.frame)){target=s;break;}
    NSRect f=target.visibleFrame;
    [self.panel setFrameTopLeftPoint:NSMakePoint(NSMaxX(f)-408,NSMaxY(f)-(self.ready?22:202))];
    [self.panel orderFrontRegardless];
    [NSObject cancelPreviousPerformRequestsWithTarget:self selector:@selector(verify) object:nil];
    [self performSelector:@selector(verify) withObject:nil afterDelay:0.4];
}
- (void)applicationDidFinishLaunching:(NSNotification *)note {
    NSPanel *p=[[NSPanel alloc] initWithContentRect:NSMakeRect(0,0,386,162)
        styleMask:NSWindowStyleMaskNonactivatingPanel|NSWindowStyleMaskBorderless backing:NSBackingStoreBuffered defer:NO];
    self.panel=p;
    p.level=NSStatusWindowLevel; p.hidesOnDeactivate=NO; p.opaque=NO; p.backgroundColor=NSColor.clearColor;
    p.collectionBehavior=NSWindowCollectionBehaviorCanJoinAllSpaces|NSWindowCollectionBehaviorFullScreenAuxiliary|
                         NSWindowCollectionBehaviorStationary|NSWindowCollectionBehaviorIgnoresCycle;
    p.hasShadow=YES; p.movableByWindowBackground=YES; p.becomesKeyOnlyIfNeeded=YES;
    p.contentView.wantsLayer=YES; p.contentView.layer.cornerRadius=16;
    p.contentView.layer.backgroundColor=NSColor.windowBackgroundColor.CGColor;
    p.contentView.layer.borderWidth=1; p.contentView.layer.borderColor=NSColor.separatorColor.CGColor;
    NSTextField *brand=[NSTextField labelWithString:@"信笺助手   /   钉钉"];
    brand.frame=NSMakeRect(20,122,340,20);brand.textColor=NSColor.systemTealColor;
    brand.font=[NSFont systemFontOfSize:13 weight:NSFontWeightSemibold];[p.contentView addSubview:brand];
    NSTextField *head=[NSTextField labelWithString:self.ready?@"已生成草稿，请人工审核":@"已保留你在钉钉的输入"];
    head.frame=NSMakeRect(20,89,350,28);head.font=[NSFont boldSystemFontOfSize:19];[p.contentView addSubview:head];
    NSTextField *detail=[NSTextField labelWithString:self.ready?@"请在钉钉核对聊天对象和草稿，确认后手动发送。":@"输入框已有内容，未填入新草稿，也未发送。"];
    detail.frame=NSMakeRect(20,62,350,22);detail.textColor=NSColor.secondaryLabelColor;[p.contentView addSubview:detail];
    NSButton *close=[NSButton buttonWithTitle:@"关闭提醒" target:self action:@selector(dismiss:)];
    NSButton *open=[NSButton buttonWithTitle:@"打开钉钉" target:self action:@selector(openDingTalk:)];
    close.frame=NSMakeRect(156,13,104,34);open.frame=NSMakeRect(265,13,104,34);
    open.bezelColor=NSColor.systemTealColor;[p.contentView addSubview:close];[p.contentView addSubview:open];
    [[NSDistributedNotificationCenter defaultCenter] addObserver:self selector:@selector(present:) name:self.key object:nil
        suspensionBehavior:NSNotificationSuspensionBehaviorDeliverImmediately];
    [NSNotificationCenter.defaultCenter addObserver:self selector:@selector(present:) name:NSApplicationDidChangeScreenParametersNotification object:nil];
    [self present:note];
}
@end

static void notice(BOOL ready) {
    NSString *key=ready?@"app.replypilot.desktop.review.ready":@"app.replypilot.desktop.review.occupied";
    NSString *path=[NSTemporaryDirectory() stringByAppendingPathComponent:[key stringByAppendingString:@".lock"]];
    int fd=open(path.fileSystemRepresentation,O_CREAT|O_RDWR|O_NOFOLLOW|O_CLOEXEC,0600);
    if(fd>=0 && flock(fd,LOCK_EX|LOCK_NB)!=0 && errno==EWOULDBLOCK){
        [[NSDistributedNotificationCenter defaultCenter] postNotificationName:key object:nil userInfo:nil deliverImmediately:YES];
        close(fd);return;
    }
    [NSApplication sharedApplication]; [NSApp setActivationPolicy:NSApplicationActivationPolicyAccessory];
    __attribute__((objc_precise_lifetime)) ReviewNotice *delegate=[ReviewNotice new];
    delegate.ready=ready;delegate.key=key;NSApp.delegate=delegate;
    [NSApp run];
    if(fd>=0)close(fd);
}

static const char *prepare(NSDictionary *q, BOOL write) {
    if(!AXIsProcessTrusted())return "no_access";
    NSArray *apps=[NSRunningApplication runningApplicationsWithBundleIdentifier:@"com.alibaba.DingTalkMac"];
    NSRunningApplication *app=apps.firstObject;
    if(apps.count!=1 || app.hidden || app.processIdentifier!=[q[@"pid"] intValue])return "pid_changed";
    AXUIElementRef root=AXUIElementCreateApplication(app.processIdentifier);
    NSArray *wins=av(root,kAXWindowsAttribute);CFRelease(root);
    if(wins.count!=1)return "ambiguous_window";
    id win=wins.firstObject;AXUIElementRef w=(__bridge AXUIElementRef)win;
    CGRect box=boxOf(w);int onscreen=0,number=resolveCGWindowNumber(app.processIdentifier,box,&onscreen);
    if(!number || !onscreen || number!=[q[@"win"] intValue] || [av(w,kAXMinimizedAttribute) boolValue])return "window_changed";
    BridgeInspect s={0};AXUIElementRef comp=NULL;int budget=7000;NSString *text=@"";
    NSDictionary *nt=ntPage(win);
    if(nt){
        if(![nt[@"room"] isEqual:q[@"title"]])return "title_changed";
        if(![nt[@"nativeBottom"] boolValue])return "unsafe_composer";
        id editor=nt[@"editor"], parent=ntAttr(editor,kAXParentAttribute);
        id pane=parent?ntAttr(parent,kAXParentAttribute):nil;
        if(!pane)return "unsafe_composer";
        s.hasChatArea=1;
        inspectForComposer(editor,box,0,&budget,&s,&comp,NULL,&text);
        for(id c in children(pane))if([roleOf(c) isEqual:@"AXButton"]&&ntBox(c).origin.y>=ntBox(editor).origin.y)
            inspectForComposer(c,box,0,&budget,&s,&comp,NULL,&text);
    }else inspectForComposer(win,box,0,&budget,&s,&comp,NULL,&text);
    id holder=CFBridgingRelease(comp);comp=(__bridge AXUIElementRef)holder;
    if(!comp || budget<=0 || !s.hasChatArea || s.composerCount!=1 || !s.enabled || !s.editable || !s.verified ||
        s.sendButtonCount!=1 || !CGRectContainsRect(box,s.composerBox) || s.imeComposing)return "unsafe_composer";
    CGRect header=CGRectMake(MAX(box.origin.x,s.composerBox.origin.x-60),box.origin.y,s.composerBox.size.width+60,120);
    int left=2200;
    if(![q[@"title"] length] || !hasTitle(win,q[@"title"],header,0,&left))return "title_changed";
    NSString *now=readComposerCurrentText(comp);
    if(!s.isEmpty || !now || now.length || checkImeComposing(comp))return "occupied";
    if(app.active && CGEventSourceSecondsSinceLastEventType(kCGEventSourceStateCombinedSessionState,kCGAnyInputEventType)<2)return "busy";
    if(!write)return "ready";
    NSString *body=q[@"body"];
    if(![body isKindOfClass:NSString.class] || !body.length || body.length>1200)return "invalid";
    if(AXUIElementSetAttributeValue(comp,kAXValueAttribute,(__bridge CFTypeRef)body)!=kAXErrorSuccess)return "uncertain";
    usleep(120000);
    NSString *rb=readComposerCurrentText(comp);
    return rb && [normalizeLineBreaks(rb) isEqual:normalizeLineBreaks(body)] ? "filled":"uncertain";
}

int main(int argc,char **argv){@autoreleasepool{
    if(argc!=2)return 2;
    if(!strcmp(argv[1],"notice") || !strcmp(argv[1],"occupied")){notice(!strcmp(argv[1],"notice"));return 0;}
    if(strcmp(argv[1],"probe") && strcmp(argv[1],"fill"))return 2;
    NSDictionary *q=[NSJSONSerialization JSONObjectWithData:NSFileHandle.fileHandleWithStandardInput.readDataToEndOfFile options:0 error:nil];
    if(![q isKindOfClass:NSDictionary.class])return 2;
    puts(prepare(q,!strcmp(argv[1],"fill")));return 0;
}}
