#import "storage_paths.inc"
// 信笺助手 4.0 · 特殊消息统一弹窗提醒（非抢焦点浮窗，支持直接改字确认发送）
#import <Cocoa/Cocoa.h>
#include <sys/file.h>
#include <fcntl.h>
#include <signal.h>

#include <sys/stat.h>

#define XINJIAN_POPUP_BUILD "4085"
static NSString *const kPopupRefreshNotif = @"app.replypilot.desktop.review_popup.refresh";
static NSString *const kLockFile = @"app.replypilot.desktop.review_popup.lock";
static NSString *const kMetaFile = @"/tmp/replypilot_review_popup.meta";

static BOOL isScreenLocked(void) {
    NSDictionary *d = CFBridgingRelease(CGSessionCopyCurrentDictionary());
    return [d[@"CGSSessionScreenIsLocked"] boolValue];
}

static void writePopupMeta(void) {
    struct stat st;
    long long binMtime = 0;
    NSString *exe = [NSBundle.mainBundle.executablePath stringByResolvingSymlinksInPath];
    if (exe.length && stat(exe.fileSystemRepresentation, &st) == 0) {
        binMtime = (long long)st.st_mtime;
    }
    NSDictionary *meta = @{
        @"pid": @(getpid()),
        @"build": @XINJIAN_POPUP_BUILD,
        @"binary_mtime": @(binMtime),
        @"started_at": @(time(NULL)),
    };
    NSData *j = [NSJSONSerialization dataWithJSONObject:meta options:0 error:nil];
    if (j) [j writeToFile:kMetaFile atomically:YES];
}

static NSString *v4Dir(void) {
    return [[NSBundle.mainBundle.executablePath stringByResolvingSymlinksInPath] stringByDeletingLastPathComponent];
}

static NSString *pythonPath(void) {
    for (NSString *p in @[(NSProcessInfo.processInfo.environment[@"REPLYPILOT_PYTHON"] ?: @""), @"/opt/homebrew/bin/python3", @"/usr/local/bin/python3", [NSHomeDirectory() stringByAppendingPathComponent:@".pyenv/shims/python3"], @"/usr/bin/python3"]) {
        if ([NSFileManager.defaultManager isExecutableFileAtPath:p]) return p;
    }
    return @"/usr/bin/python3";
}

static NSString *officialDBPath(void) {
    NSString *envDB = NSProcessInfo.processInfo.environment[@"XINJIAN_CONTACTS_DB"];
    if (envDB.length) return envDB;
    NSString *envRoot = NSProcessInfo.processInfo.environment[@"XINJIAN_DATA_ROOT"];
    NSString *baseRoot = envRoot.length ? envRoot : [NSHomeDirectory() stringByAppendingPathComponent:@"Library/Application Support/ReplyPilot"];
    NSString *regDB = [[baseRoot stringByAppendingPathComponent:@"账号管理"] stringByAppendingPathComponent:@"accounts.sqlite3"];
    if ([NSFileManager.defaultManager fileExistsAtPath:regDB]) {
        // Multi-account mode: resolve active account DB via account_ui_bridge.py (never fall back to legacy DB!)
        NSString *script = [v4Dir() stringByAppendingPathComponent:@"account_ui_bridge.py"];
        NSTask *t = [NSTask new];
        t.executableURL = [NSURL fileURLWithPath:pythonPath()];
        t.arguments = @[@"-B", script, @"--base-root", baseRoot, @"--action", @"status"];
        NSPipe *outP = [NSPipe pipe];
        t.standardOutput = outP;
        t.standardError = NSFileHandle.fileHandleWithNullDevice;
        if ([t launchAndReturnError:nil]) {
            NSData *d = [outP.fileHandleForReading readDataToEndOfFile];
            [t waitUntilExit];
            NSDictionary *r = d.length ? [NSJSONSerialization JSONObjectWithData:d options:0 error:nil] : nil;
            NSString *adb = [r isKindOfClass:NSDictionary.class] ? r[@"active_db_path"] : nil;
            if ([adb isKindOfClass:NSString.class] && adb.length) return adb;
        }
        return @"";
    }
    return rpDatabasePath();
}

static NSDictionary *callDeskRules(NSDictionary *payload) {
    NSString *script = [v4Dir() stringByAppendingPathComponent:@"desk_rules.py"];
    NSTask *t = [NSTask new];
    t.executableURL = [NSURL fileURLWithPath:pythonPath()];
    t.arguments = @[@"-B", script, officialDBPath()];
    NSPipe *inP = [NSPipe pipe], *outP = [NSPipe pipe];
    t.standardInput = inP;
    t.standardOutput = outP;
    t.standardError = NSFileHandle.fileHandleWithNullDevice;
    if (![t launchAndReturnError:nil]) return @{@"ok": @NO, @"message": @"无法连接信笺助手后台"};
    @try {
        NSData *j = [NSJSONSerialization dataWithJSONObject:payload options:0 error:nil];
        [inP.fileHandleForWriting writeData:j];
        [inP.fileHandleForWriting closeFile];
        NSData *d = [outP.fileHandleForReading readDataToEndOfFile];
        NSDictionary *r = [NSJSONSerialization JSONObjectWithData:d options:0 error:nil];
        return [r isKindOfClass:NSDictionary.class] ? r : @{@"ok": @NO, @"message": @"后台响应格式异常"};
    } @catch (NSException *e) {
        return @{@"ok": @NO, @"message": @"后台通信异常"};
    }
}

@interface ReviewPopupApp : NSObject <NSApplicationDelegate, NSWindowDelegate>
@property (strong) NSPanel *panel;
@property (strong) NSArray<NSDictionary*> *cards;
@property (assign) NSInteger idx;
@property (strong) NSTextField *titleLbl, *reasonLbl, *pagerLbl, *statusLbl;
@property (strong) NSTextView *incomingView, *replyView;
@property (strong) NSButton *prevBtn, *nextBtn, *dismissBtn, *openBtn, *sendBtn;
@property (assign) BOOL sending;
@property (assign) NSInteger verifyAttempts;
@property (assign) double lastCardsMtime;
@end

@implementation ReviewPopupApp

- (void)verifyOnscreen {
    if (!self.cards.count) return;
    BOOL found = NO;
    NSArray *windows = CFBridgingRelease(CGWindowListCopyWindowInfo(kCGWindowListOptionOnScreenOnly, kCGNullWindowID));
    for (NSDictionary *w in windows) {
        if ([w[(id)kCGWindowOwnerPID] intValue] == getpid() &&
            [w[(id)kCGWindowNumber] integerValue] == self.panel.windowNumber &&
            [w[(id)kCGWindowAlpha] doubleValue] > 0) {
            found = YES;
            break;
        }
    }
    if (!(found && (self.panel.occlusionState & NSWindowOcclusionStateVisible)) && ++self.verifyAttempts < 4) {
        [self positionPanel];
    }
}

- (void)positionPanel {
    NSScreen *target = NSScreen.mainScreen;
    for (NSScreen *s in NSScreen.screens) {
        if (NSPointInRect(NSEvent.mouseLocation, s.frame)) { target = s; break; }
    }
    NSRect f = target.visibleFrame;
    [self.panel setFrameTopLeftPoint:NSMakePoint(NSMaxX(f) - 462, NSMaxY(f) - 22)];
    [self.panel orderFrontRegardless];
    [NSObject cancelPreviousPerformRequestsWithTarget:self selector:@selector(verifyOnscreen) object:nil];
    [self performSelector:@selector(verifyOnscreen) withObject:nil afterDelay:0.35];
}

- (void)renderCurrent {
    if (!self.cards.count) {
        [self.panel orderOut:nil];
        [NSApp terminate:nil];
        return;
    }
    if (self.idx < 0) self.idx = 0;
    if (self.idx >= (NSInteger)self.cards.count) self.idx = (NSInteger)self.cards.count - 1;
    NSDictionary *c = self.cards[self.idx];
    self.titleLbl.stringValue = [NSString stringWithFormat:@"%@  ·  %@", c[@"title"] ?: @"联系人", c[@"stamp_str"] ?: @""];
    self.reasonLbl.stringValue = c[@"reason_zh"] ?: @"需要您人工确认";
    self.pagerLbl.stringValue = [NSString stringWithFormat:@"%ld / %lu", (long)(self.idx + 1), (unsigned long)self.cards.count];
    self.prevBtn.hidden = (self.cards.count <= 1);
    self.nextBtn.hidden = (self.cards.count <= 1);
    self.prevBtn.enabled = (self.idx > 0);
    self.nextBtn.enabled = (self.idx + 1 < (NSInteger)self.cards.count);
    self.incomingView.string = c[@"incoming_text"] ?: @"";
    self.replyView.string = c[@"suggested_reply"] ?: @"";
    BOOL isConf = [c[@"is_confidential"] boolValue];
    BOOL filled = [c[@"filled_in_dingtalk"] boolValue];
    self.openBtn.title = isConf ? @"打开钉钉" : (filled ? @"去钉钉确认发送" : @"填入钉钉(不发)");
    self.sendBtn.title = isConf ? @"前往钉钉" : @"确认发送";
    self.sendBtn.hidden = isConf;
    self.statusLbl.textColor = filled ? NSColor.systemGreenColor : NSColor.secondaryLabelColor;
    self.statusLbl.stringValue = isConf
        ? @"涉及敏感/隐私内容，请打开钉钉核实后亲自回复。"
        : (filled
            ? @"✓ 已在钉钉输入框编辑好回复（未发送），点「去钉钉确认发送」核对后按回车即可。"
            : @"点「填入钉钉(不发)」写入输入框供您审核，不会自动发送。");
}

static NSArray<NSDictionary*> *readCachedCards(void) {
    NSData *d = [NSData dataWithContentsOfFile:@"/tmp/replypilot_review_cards.json"];
    if (!d.length) return nil;
    NSDictionary *j = [NSJSONSerialization JSONObjectWithData:d options:0 error:nil];
    if ([j isKindOfClass:NSDictionary.class] && [j[@"cards"] isKindOfClass:NSArray.class]) {
        return j[@"cards"];
    }
    return nil;
}

static double cardsFileMtime(void) {
    struct stat st;
    if (stat("/tmp/replypilot_review_cards.json", &st) == 0) {
        return (double)st.st_mtimespec.tv_sec + (double)st.st_mtimespec.tv_nsec / 1e9;
    }
    return 0.0;
}

- (void)windowWillClose:(NSNotification *)note {
    [NSApp terminate:nil];
}

- (void)reloadCards:(NSNotification *)note {
    if (isScreenLocked()) {
        [self.panel orderOut:nil];
        return;
    }
    self.lastCardsMtime = cardsFileMtime();
    NSArray *arr = readCachedCards();
    if (!arr) {
        if (![NSFileManager.defaultManager fileExistsAtPath:@"/tmp/replypilot_review_cards.json"]) {
            // Cache file removed because 0 pending cards remain — verify once & exit cleanly
            NSDictionary *r = callDeskRules(@{@"action": @"pendingReviews"});
            arr = [r[@"cards"] isKindOfClass:NSArray.class] ? r[@"cards"] : @[];
        } else {
            NSDictionary *r = callDeskRules(@{@"action": @"pendingReviews"});
            arr = [r[@"cards"] isKindOfClass:NSArray.class] ? r[@"cards"] : @[];
        }
    }
    NSUInteger prevCount = self.cards.count;
    self.cards = arr;
    [self renderCurrent];
    if (self.cards.count) {
        self.verifyAttempts = 0;
        [self positionPanel];
        if (note != nil || prevCount == 0) {
            // NEVER call [NSSound play] on the main thread — macOS CoreAudio HAL can block
            // indefinitely on mach_msg and freeze AppKit before the NSPanel ever renders!
            dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY, 0), ^{
                NSTask *st = [NSTask new];
                st.executableURL = [NSURL fileURLWithPath:@"/usr/bin/afplay"];
                st.arguments = @[@"/System/Library/Sounds/Glass.aiff"];
                st.standardOutput = NSFileHandle.fileHandleWithNullDevice;
                st.standardError = NSFileHandle.fileHandleWithNullDevice;
                [st launchAndReturnError:nil];
            });
        }
    }
}

- (void)periodicCheck:(NSTimer *)t {
    if (isScreenLocked()) {
        [self.panel orderOut:nil];
        return;
    }
    if (!self.sending) {
        double mt = cardsFileMtime();
        if (mt > 0.0 && mt != self.lastCardsMtime) {
            [self reloadCards:nil];
            return;
        }
        NSArray *arr = readCachedCards();
        if (arr && arr.count == 0) {
            self.cards = @[];
            [self renderCurrent];
        } else if (!arr && ![NSFileManager.defaultManager fileExistsAtPath:@"/tmp/replypilot_review_cards.json"]) {
            self.cards = @[];
            [self renderCurrent];
        }
    }
}

- (void)prevCard:(id)sender { if (self.idx > 0) { self.idx--; [self renderCurrent]; } }
- (void)nextCard:(id)sender { if (self.idx + 1 < (NSInteger)self.cards.count) { self.idx++; [self renderCurrent]; } }

- (void)activateDingTalk {
    NSArray *apps = [NSRunningApplication runningApplicationsWithBundleIdentifier:@"com.alibaba.DingTalkMac"];
    if (apps.firstObject) [apps.firstObject activateWithOptions:0];
}

- (void)openDingTalk:(id)sender {
    if (self.sending || !self.cards.count) { [self activateDingTalk]; return; }
    NSDictionary *c = self.cards[self.idx];
    if ([c[@"is_confidential"] boolValue] || [c[@"filled_in_dingtalk"] boolValue]) {
        [self activateDingTalk];
        return;
    }
    NSString *body = [self.replyView.string stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
    if (!body.length) { [self activateDingTalk]; return; }
    self.sending = YES;
    self.openBtn.enabled = self.sendBtn.enabled = self.dismissBtn.enabled = NO;
    self.statusLbl.textColor = NSColor.secondaryLabelColor;
    self.statusLbl.stringValue = @"正在填入钉钉输入框（不发送）…";
    NSString *sel = [c[@"selection"] description] ?: @"";
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        NSDictionary *res = callDeskRules(@{@"action": @"fillReviewDraft", @"selection": sel, @"body": body});
        dispatch_async(dispatch_get_main_queue(), ^{
            self.sending = NO;
            self.openBtn.enabled = self.sendBtn.enabled = self.dismissBtn.enabled = YES;
            if ([res[@"filled"] boolValue]) {
                self.statusLbl.textColor = NSColor.systemGreenColor;
                self.statusLbl.stringValue = [NSString stringWithFormat:@"✓ %@", res[@"message"] ?: @"已填入钉钉输入框（未发送）"];
                [self activateDingTalk];
            } else {
                if ([res[@"need_switch_chat"] boolValue]) {
                    NSPasteboard *pb = [NSPasteboard generalPasteboard];
                    [pb clearContents];
                    [pb setString:body forType:NSPasteboardTypeString];
                }
                if ([res[@"need_switch_chat"] boolValue] || [res[@"occupied"] boolValue]) [self activateDingTalk];
                self.statusLbl.textColor = NSColor.systemOrangeColor;
                self.statusLbl.stringValue = res[@"message"] ?: @"已为您打开钉钉，请亲自核对。";
            }
        });
    });
}

- (void)dismissCurrent:(id)sender {
    if (self.sending || !self.cards.count) return;
    NSDictionary *c = self.cards[self.idx];
    callDeskRules(@{@"action": @"handled", @"tail": c[@"selection"] ?: @""});
    NSMutableArray *rem = [self.cards mutableCopy];
    [rem removeObjectAtIndex:self.idx];
    self.cards = rem;
    NSData *jd = [NSJSONSerialization dataWithJSONObject:@{@"ok": @YES, @"cards": rem} options:0 error:nil];
    if (jd) [jd writeToFile:@"/tmp/replypilot_review_cards.json" atomically:YES];
    [self renderCurrent];
}

- (void)closeOnly:(id)sender {
    [self.panel orderOut:nil];
    [NSApp terminate:nil];
}

- (void)confirmSend:(id)sender {
    if (self.sending || !self.cards.count) return;
    NSDictionary *c = self.cards[self.idx];
    if ([c[@"is_confidential"] boolValue]) {
        [self activateDingTalk];
        return;
    }
    NSString *body = [self.replyView.string stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
    if (!body.length) {
        self.statusLbl.stringValue = @"回复内容不能为空，请填写后再发送。";
        return;
    }
    self.sending = YES;
    self.sendBtn.enabled = NO;
    self.dismissBtn.enabled = NO;
    self.statusLbl.stringValue = @"正在核实钉钉聊天并发送…";
    NSString *sel = [c[@"selection"] description] ?: @"";
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        NSDictionary *res = callDeskRules(@{@"action": @"sendReviewReply", @"selection": sel, @"body": body});
        dispatch_async(dispatch_get_main_queue(), ^{
            self.sending = NO;
            self.sendBtn.enabled = YES;
            self.dismissBtn.enabled = YES;
            if ([res[@"sent"] boolValue]) {
                self.statusLbl.textColor = NSColor.systemGreenColor;
                self.statusLbl.stringValue = [NSString stringWithFormat:@"✓ %@", res[@"message"] ?: @"已发送"];
                dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(1.0 * NSEC_PER_SEC)), dispatch_get_main_queue(), ^{
                    self.statusLbl.textColor = NSColor.secondaryLabelColor;
                    [self reloadCards:nil];
                });
            } else {
                if ([res[@"need_switch_chat"] boolValue]) {
                    NSPasteboard *pb = [NSPasteboard generalPasteboard];
                    [pb clearContents];
                    [pb setString:body forType:NSPasteboardTypeString];
                    [self activateDingTalk];
                }
                self.statusLbl.textColor = NSColor.systemOrangeColor;
                self.statusLbl.stringValue = res[@"message"] ?: @"暂未发送，请检查钉钉窗口。";
            }
        });
    });
}

- (void)applicationDidFinishLaunching:(NSNotification *)note {
    NSPanel *p = [[NSPanel alloc] initWithContentRect:NSMakeRect(0, 0, 420, 316)
        styleMask:NSWindowStyleMaskNonactivatingPanel | NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskUtilityWindow
        backing:NSBackingStoreBuffered defer:NO];
    p.title = @"信笺助手 · 高风险待您确认";
    p.level = NSPopUpMenuWindowLevel;
    p.hidesOnDeactivate = NO;
    p.collectionBehavior = NSWindowCollectionBehaviorCanJoinAllSpaces | NSWindowCollectionBehaviorFullScreenAuxiliary | NSWindowCollectionBehaviorStationary | NSWindowCollectionBehaviorIgnoresCycle;
    p.becomesKeyOnlyIfNeeded = YES;
    p.floatingPanel = YES;
    p.delegate = self;
    self.panel = p;

    NSView *cv = p.contentView;
    self.titleLbl = [NSTextField labelWithString:@"联系人"];
    self.titleLbl.font = [NSFont boldSystemFontOfSize:15];
    self.titleLbl.frame = NSMakeRect(16, 280, 260, 22);
    [cv addSubview:self.titleLbl];

    self.prevBtn = [NSButton buttonWithTitle:@"◀" target:self action:@selector(prevCard:)];
    self.prevBtn.frame = NSMakeRect(284, 277, 32, 24);
    [cv addSubview:self.prevBtn];
    self.pagerLbl = [NSTextField labelWithString:@"1 / 1"];
    self.pagerLbl.font = [NSFont systemFontOfSize:11.5];
    self.pagerLbl.alignment = NSTextAlignmentCenter;
    self.pagerLbl.frame = NSMakeRect(318, 281, 44, 18);
    [cv addSubview:self.pagerLbl];
    self.nextBtn = [NSButton buttonWithTitle:@"▶" target:self action:@selector(nextCard:)];
    self.nextBtn.frame = NSMakeRect(366, 277, 32, 24);
    [cv addSubview:self.nextBtn];

    self.reasonLbl = [NSTextField labelWithString:@"需要您人工确认"];
    self.reasonLbl.font = [NSFont systemFontOfSize:12 weight:NSFontWeightMedium];
    self.reasonLbl.textColor = NSColor.systemOrangeColor;
    self.reasonLbl.frame = NSMakeRect(16, 258, 388, 18);
    [cv addSubview:self.reasonLbl];

    NSTextField *inLbl = [NSTextField labelWithString:@"对方来信"];
    inLbl.font = [NSFont systemFontOfSize:11.5 weight:NSFontWeightSemibold];
    inLbl.textColor = NSColor.secondaryLabelColor;
    inLbl.frame = NSMakeRect(16, 236, 100, 16);
    [cv addSubview:inLbl];

    NSScrollView *isv = [[NSScrollView alloc] initWithFrame:NSMakeRect(16, 174, 388, 58)];
    isv.hasVerticalScroller = YES; isv.borderType = NSBezelBorder;
    self.incomingView = [[NSTextView alloc] initWithFrame:isv.bounds];
    self.incomingView.editable = NO;
    self.incomingView.font = [NSFont systemFontOfSize:13];
    self.incomingView.textContainerInset = NSMakeSize(6, 5);
    isv.documentView = self.incomingView;
    [cv addSubview:isv];

    NSTextField *rpLbl = [NSTextField labelWithString:@"AI 建议回复（已为您准备好，未发送）"];
    rpLbl.font = [NSFont systemFontOfSize:11.5 weight:NSFontWeightSemibold];
    rpLbl.textColor = NSColor.secondaryLabelColor;
    rpLbl.frame = NSMakeRect(16, 152, 260, 16);
    [cv addSubview:rpLbl];

    NSScrollView *rsv = [[NSScrollView alloc] initWithFrame:NSMakeRect(16, 80, 388, 68)];
    rsv.hasVerticalScroller = YES; rsv.borderType = NSBezelBorder;
    self.replyView = [[NSTextView alloc] initWithFrame:rsv.bounds];
    self.replyView.editable = YES; self.replyView.richText = NO;
    self.replyView.font = [NSFont systemFontOfSize:13.5];
    self.replyView.textContainerInset = NSMakeSize(6, 5);
    rsv.documentView = self.replyView;
    [cv addSubview:rsv];

    self.statusLbl = [NSTextField labelWithString:@""];
    self.statusLbl.font = [NSFont systemFontOfSize:11.5];
    self.statusLbl.textColor = NSColor.secondaryLabelColor;
    self.statusLbl.lineBreakMode = NSLineBreakByTruncatingTail;
    self.statusLbl.frame = NSMakeRect(16, 52, 388, 20);
    [cv addSubview:self.statusLbl];

    self.dismissBtn = [NSButton buttonWithTitle:@"已处理" target:self action:@selector(dismissCurrent:)];
    self.dismissBtn.frame = NSMakeRect(16, 14, 86, 32);
    [cv addSubview:self.dismissBtn];

    self.openBtn = [NSButton buttonWithTitle:@"去钉钉确认发送" target:self action:@selector(openDingTalk:)];
    self.openBtn.bezelColor = NSColor.systemTealColor;
    self.openBtn.frame = NSMakeRect(244, 14, 160, 32);
    [cv addSubview:self.openBtn];

    // Keep sendBtn instantiated for code compatibility, hidden so popup stays clean & focused on DingTalk confirmation
    self.sendBtn = [NSButton buttonWithTitle:@"确认发送" target:self action:@selector(confirmSend:)];
    self.sendBtn.hidden = YES;

    [[NSDistributedNotificationCenter defaultCenter] addObserver:self selector:@selector(reloadCards:) name:kPopupRefreshNotif object:nil suspensionBehavior:NSNotificationSuspensionBehaviorDeliverImmediately];
    signal(SIGUSR1, SIG_IGN);
    static dispatch_source_t sigSrc = nil;
    sigSrc = dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, SIGUSR1, 0, dispatch_get_main_queue());
    if (sigSrc) {
        __weak typeof(self) weakSelf = self;
        dispatch_source_set_event_handler(sigSrc, ^{
            [weakSelf reloadCards:[NSNotification notificationWithName:kPopupRefreshNotif object:nil]];
        });
        dispatch_resume(sigSrc);
    }
    writePopupMeta();
    [NSTimer scheduledTimerWithTimeInterval:4.0 target:self selector:@selector(periodicCheck:) userInfo:nil repeats:YES];
    [self reloadCards:nil];
}

- (void)applicationWillTerminate:(NSNotification *)note {
    [NSFileManager.defaultManager removeItemAtPath:kMetaFile error:nil];
}
@end

int main(int argc, char **argv) {
    @autoreleasepool {
        int fd = open(kLockFile.fileSystemRepresentation, O_CREAT | O_RDWR | O_NOFOLLOW | O_CLOEXEC, 0600);
        if (fd >= 0 && flock(fd, LOCK_EX | LOCK_NB) != 0 && errno == EWOULDBLOCK) {
            [[NSDistributedNotificationCenter defaultCenter] postNotificationName:kPopupRefreshNotif object:nil userInfo:nil deliverImmediately:YES];
            NSData *md = [NSData dataWithContentsOfFile:kMetaFile];
            if (md.length) {
                NSDictionary *mj = [NSJSONSerialization JSONObjectWithData:md options:0 error:nil];
                int existingPid = [mj isKindOfClass:NSDictionary.class] ? [mj[@"pid"] intValue] : 0;
                if (existingPid > 0 && existingPid != getpid()) kill(existingPid, SIGUSR1);
            }
            close(fd);
            return 0;
        }
        [NSApplication sharedApplication];
        [NSApp setActivationPolicy:NSApplicationActivationPolicyAccessory];
        __attribute__((objc_precise_lifetime)) ReviewPopupApp *app = [ReviewPopupApp new];
        NSApp.delegate = app;
        [NSApp run];
        if (fd >= 0) close(fd);
    }
    return 0;
}
