// Phase 5 Round 2 Pre-Work (Build 4032 · P0-08):
// Independent macOS DingTalk Notification Banner Reader (AX-only, ZERO screen recording,
// ZERO focus steal, ZERO clicks, ZERO mouse/keyboard interference, strictly DingTalk-only!).
//
// Priority 1: com.apple.notificationcenterui AXWindows (filtered strictly to DingTalk/钉钉 banners).
// Priority 2: com.alibaba.DingTalkMac small floating notification/toast AXWindows.

#import <ApplicationServices/ApplicationServices.h>
#import <AppKit/AppKit.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <CommonCrypto/CommonDigest.h>

static id av(AXUIElementRef e, CFStringRef a) {
    CFTypeRef v = NULL;
    if (e && AXUIElementCopyAttributeValue(e, a, &v) == kAXErrorSuccess && v) {
        return CFBridgingRelease(v);
    }
    return nil;
}

static NSString *trimS(NSString *s) {
    if (![s isKindOfClass:NSString.class]) return @"";
    return [s stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
}

static CGRect boxOf(AXUIElementRef e) {
    CGPoint p = CGPointZero;
    CGSize s = CGSizeZero;
    CFTypeRef pv = NULL, sv = NULL;
    if (AXUIElementCopyAttributeValue(e, kAXPositionAttribute, &pv) == kAXErrorSuccess && pv) {
        AXValueGetValue((AXValueRef)pv, kAXValueCGPointType, &p);
        CFRelease(pv);
    }
    if (AXUIElementCopyAttributeValue(e, kAXSizeAttribute, &sv) == kAXErrorSuccess && sv) {
        AXValueGetValue((AXValueRef)sv, kAXValueCGSizeType, &s);
        CFRelease(sv);
    }
    return CGRectMake(p.x, p.y, s.width, s.height);
}

static NSString *sha16(NSString *s) {
    NSData *d = [s dataUsingEncoding:NSUTF8StringEncoding] ?: [NSData data];
    unsigned char dig[CC_SHA256_DIGEST_LENGTH];
    CC_SHA256(d.bytes, (CC_LONG)d.length, dig);
    NSMutableString *hex = [NSMutableString stringWithCapacity:16];
    for (int i = 0; i < 8; i++) [hex appendFormat:@"%02x", dig[i]];
    return hex;
}

static BOOL isIgnoredChromeText(NSString *t) {
    static NSSet *ign = nil;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        ign = [NSSet setWithArray:@[
            @"关闭", @"选项", @"回复", @"显示更多", @"通知中心", @"清除", @"全部清除",
            @"Close", @"Options", @"Reply", @"Show more", @"Notification Center", @"Clear"
        ]];
    });
    return !t.length || [ign containsObject:t];
}

static BOOL appLabel(NSString *s) {
    return [s isEqual:@"钉钉"] || [s isEqual:@"DingTalk"] || [s isEqual:@"钉钉通知"];
}

// Check attribution before reading static text. A sender or body mentioning
// DingTalk in another app is not an application label.
static BOOL sourceLabel(NSString *role, NSString *identifier, NSString *label) {
    BOOL container=[role isEqual:@"AXWindow"] || [role isEqual:@"AXGroup"];
    if (!container && ![role isEqual:@"AXImage"]) return NO;
    if ([identifier isEqual:@"com.alibaba.DingTalkMac"] || appLabel(label)) return YES;
    if (!container) return NO;
    NSRange sep=[label rangeOfCharacterFromSet:[NSCharacterSet characterSetWithCharactersInString:@"，,\r\n"]];
    return sep.location!=NSNotFound && appLabel(trimS([label substringToIndex:sep.location]));
}

static BOOL belongsToPopup(AXUIElementRef el,pid_t pid,CGRect window,BOOL child) {
    pid_t owner=0;
    if (!el || AXUIElementGetPid(el,&owner)!=kAXErrorSuccess || owner!=pid ||
        [av(el,CFSTR("AXHidden")) boolValue]) return NO;
    if (!child) return YES;
    CGRect r=boxOf(el);
    return CGRectIsEmpty(r) || CGRectIntersectsRect(window,r);
}

// Dedupe elements, not strings: two separate lines may legitimately be identical.
static NSArray *popupChildren(AXUIElementRef el,BOOL *fallback,BOOL *overflow) {
    NSMutableOrderedSet *out=[NSMutableOrderedSet orderedSet];
    for (NSString *key in @[@"AXChildren",@"AXVisibleChildren",@"AXChildrenInNavigationOrder"]) {
        id children=av(el,(__bridge CFStringRef)key);
        if (![children isKindOfClass:NSArray.class]) continue;
        if ([children count]>72) {*overflow=YES;return @[];}
        NSUInteger n=out.count;
        for (id child in children) {
            if (CFGetTypeID((__bridge CFTypeRef)child)==AXUIElementGetTypeID()) [out addObject:child];
        }
        if (out.count>72) {*overflow=YES;return @[];}
        if (out.count>n && ![key isEqual:@"AXChildren"]) *fallback=YES;
    }
    return out.array;
}

// Return the attributed subtree only. Do not read siblings of an attributed group.
static id dingTalkBanner(AXUIElementRef e,pid_t pid,CGRect window,id parent,int depth,
                         NSMutableSet *seen,BOOL *fallback) {
    if (depth>7 || seen.count>=32 || [seen containsObject:(__bridge id)e]) return nil;
    [seen addObject:(__bridge id)e];
    if (!belongsToPopup(e,pid,window,depth>0)) return nil;
    NSString *role=av(e,kAXRoleAttribute);
    if (!([role isEqual:@"AXWindow"] && !depth) && ![role isEqual:@"AXGroup"] && ![role isEqual:@"AXImage"]) return nil;
    NSString *ident=trimS(av(e,kAXIdentifierAttribute));
    if (sourceLabel(role,ident,trimS(av(e,kAXDescriptionAttribute))) ||
        sourceLabel(role,ident,trimS(av(e,kAXTitleAttribute))))
        return [role isEqual:@"AXImage"] ? parent : (__bridge id)e;
    if ([role isEqual:@"AXImage"]) return nil;
    BOOL overflow=NO;
    for (id child in popupChildren(e,fallback,&overflow)) {
        id banner=dingTalkBanner((__bridge AXUIElementRef)child,pid,window,(__bridge id)e,depth+1,seen,fallback);
        if (banner) return banner;
    }
    return nil;
}

static NSDictionary *buildNotificationRecord(NSArray<NSString *> *lines, NSString *sourceType, CGRect wb, NSString *instId) {
    NSString *title = lines.count >= 1 ? lines[0] : @"";
    NSString *body = @"";
    if (lines.count >= 2) {
        body = [[lines subarrayWithRange:NSMakeRange(1, lines.count - 1)] componentsJoinedByString:@"\n"];
    }
    NSString *sigSeed = [NSString stringWithFormat:@"%@|%.0f,%.0f|%@|%@", sourceType, wb.origin.x, wb.origin.y, title, body];
    return @{
        @"platform": @"dingtalk",
        @"source_type": sourceType,
        @"notification_title": title,
        @"preview_text": body,
        @"raw_lines_count": @(lines.count),
        @"instance_id": (instId ?: @""),
        @"instance_signature": sha16(sigSeed),
        @"bounds": @[@((int)wb.origin.x), @((int)wb.origin.y), @((int)wb.size.width), @((int)wb.size.height)],
        @"confidence": @([sourceType isEqualToString:@"macos_notification_center_ax"] ? 0.90 : 0.85),
    };
}

// Custom-drawn DingTalk popups can expose only a text range or visible children.
// Never follow parent/linked elements out of the popup, or read editable fields.
static NSString *popupText(id raw) {
    if ([raw isKindOfClass:NSAttributedString.class]) raw=[raw string];
    NSString *t=trimS(raw);
    return (t.length>2048 || isIgnoredChromeText(t)) ? @"" : t;
}

static NSString *rangeText(AXUIElementRef el) {
    id count=av(el,kAXNumberOfCharactersAttribute);
    if (![count isKindOfClass:NSNumber.class] || [count integerValue]<1 || [count integerValue]>2048) return @"";
    CFRange range=CFRangeMake(0,[count integerValue]);
    AXValueRef arg=AXValueCreate(kAXValueCFRangeType,&range);
    if (!arg) return @"";
    NSString *text=@"";
    for(NSString *attr in @[@"AXStringForRange",@"AXAttributedStringForRange"]) {
        CFTypeRef raw=NULL;
        if (AXUIElementCopyParameterizedAttributeValue(el,(__bridge CFStringRef)attr,arg,&raw)==kAXErrorSuccess && raw) {
            text=popupText(CFBridgingRelease(raw));
            if (text.length) break;
        }
    }
    CFRelease(arg);
    return text;
}

static BOOL popupEditable(NSString *role) {
    return [@[@"AXTextField",@"AXTextArea",@"AXComboBox",@"AXSecureTextField",@"AXSearchField"] containsObject:role];
}

static NSArray *normalPopupLines(NSArray *parts);

static void popupParts(AXUIElementRef el, pid_t pid, CGRect window, NSMutableArray *lines,
                       NSMutableSet *visited, int depth, BOOL *editable, BOOL *fallback) {
    if (!el || *editable || [visited containsObject:(__bridge id)el]) return;
    if (depth>12 || visited.count>=72 || lines.count>16) {*editable=YES;return;}
    [visited addObject:(__bridge id)el];
    if (!belongsToPopup(el,pid,window,depth>0)) return;
    NSString *role=av(el,kAXRoleAttribute)?:@"";
    if (popupEditable(role)) {*editable=YES;return;}
    if (depth && [role isEqual:@"AXWindow"]) return;
    if ([@[@"AXMenu",@"AXMenuItem",@"AXButton",@"AXImage",@"AXToolbar",@"AXPopUpButton"] containsObject:role]) return;
    NSUInteger start=lines.count;
    NSArray *children=popupChildren(el,fallback,editable);
    for (id child in children) {
        popupParts((__bridge AXUIElementRef)child,pid,window,lines,visited,depth+1,editable,fallback);
        if (*editable) return;
    }
    if (*editable || lines.count>start+1) return;
    BOOL container=[role isEqual:@"AXWindow"] || [role isEqual:@"AXGroup"];
    if (container) {
        for (NSString *attr in @[@"AXDescription",@"AXTitle"]) {
            NSString *label=popupText(av(el,(__bridge CFStringRef)attr));
            if (!sourceLabel(role,@"",label) || appLabel(label)) continue;
            NSArray *combined=normalPopupLines(@[label]);
            if (combined.count<2 || (lines.count>start && ![lines.lastObject isEqual:combined.firstObject])) continue;
            if (lines.count>start) [lines removeLastObject];
            [lines addObject:label];
            *fallback=YES;
            return;
        }
    }
    if (lines.count>start) return;
    BOOL textRole=[role isEqual:@"AXStaticText"] || [role isEqual:@"AXHeading"] || [role isEqual:@"AXLink"];
    if (!textRole && !container && ![role isEqual:@"AXUnknown"]) return;
    NSString *text=popupText(av(el,kAXValueAttribute));
    if (!text.length && textRole) text=popupText(av(el,kAXTitleAttribute));
    if ((!text.length || appLabel(text)) && (textRole || (container && !children.count))) {
        NSString *r=rangeText(el);
        if (r.length) {text=r;*fallback=YES;}
    }
    if (!text.length) text=popupText(av(el,kAXDescriptionAttribute));
    if (!text.length) text=popupText(av(el,kAXTitleAttribute));
    if (text.length) [lines addObject:text];
}

static NSArray *normalPopupLines(NSArray *parts) {
    NSMutableArray *out=[NSMutableArray array];
    for (NSString *part in parts) {
        for (NSString *line in [part componentsSeparatedByCharactersInSet:NSCharacterSet.newlineCharacterSet]) {
            NSString *t=popupText(line);
            if (!t.length || (!out.count && appLabel(t))) continue;
            // Only an explicit app prefix licenses the two separators. A bare
            // title containing a comma is never evidence of a body.
            if (!out.count && sourceLabel(@"AXGroup",@"",t)) {
                NSCharacterSet *seps=[NSCharacterSet characterSetWithCharactersInString:@"，,"];
                NSRange prefix=[t rangeOfCharacterFromSet:seps];
                t=popupText([t substringFromIndex:NSMaxRange(prefix)]);
                NSRange split=[t rangeOfCharacterFromSet:seps];
                if (split.location!=NSNotFound && parts.count==1) {
                    NSString *title=popupText([t substringToIndex:split.location]);
                    if (!title.length) return @[];
                    [out addObject:title];
                    t=popupText([t substringFromIndex:NSMaxRange(split)]);
                }
                if (!t.length) continue;
            }
            [out addObject:t];
            if (out.count>16) return @[];
        }
    }
    return out;
}

static NSDictionary *scan(BOOL summaryOnly) {
        if (!AXIsProcessTrusted()) {
            return @{@"ok":@NO, @"reason":@"accessibility_not_trusted", @"notifications":@[]};
        }

        NSMutableArray *found = [NSMutableArray array];
        int ncWindowsScanned = 0;
        int ncNonDingTalkSkipped = 0;
        int ncOversize=0, ncSmall=0, ncEmpty=0, ncRecovered=0, ncSingle=0, ncUnsafe=0;
        BOOL ncAvailable = NO;

        // Priority 1: macOS Notification Center AX windows (filtered STRICTLY to DingTalk!)
        NSRunningApplication *ncApp = [NSRunningApplication runningApplicationsWithBundleIdentifier:@"com.apple.notificationcenterui"].firstObject;
        if (ncApp) {
            ncAvailable = YES;
            AXUIElementRef root = AXUIElementCreateApplication(ncApp.processIdentifier);
            AXUIElementSetMessagingTimeout(root, 0.35);
            id wins = av(root, kAXWindowsAttribute);
            CFRelease(root);
            if ([wins isKindOfClass:NSArray.class]) {
                for (id w in (NSArray *)wins) {
                    AXUIElementRef win = (__bridge AXUIElementRef)w;
                    CGRect wb = boxOf(win);
                    // Never traverse an expanded notification centre containing unrelated apps.
                    if (wb.size.width < 200 || wb.size.height < 32) {ncSmall++;continue;}
                    if (wb.size.height > 420 || wb.size.width > 680) {ncOversize++;continue;}
                    ncWindowsScanned++;
                    BOOL unsafe=NO,fallback=NO;
                    id banner=dingTalkBanner(win,ncApp.processIdentifier,wb,nil,0,[NSMutableSet set],&fallback);
                    if (!banner) {
                        ncNonDingTalkSkipped++;
                        continue;
                    }
                    NSMutableArray *parts=[NSMutableArray array];
                    popupParts((__bridge AXUIElementRef)banner,ncApp.processIdentifier,wb,parts,[NSMutableSet set],0,&unsafe,&fallback);
                    if (unsafe) {ncUnsafe++;continue;}
                    NSArray *lines=normalPopupLines(parts);
                    if (!lines.count) {ncEmpty++;continue;}
                    if (lines.count==1) ncSingle++;
                    else if (fallback || lines.count>parts.count) ncRecovered++;
                    id axId = av(win, CFSTR("AXIdentifier"));
                    id axWn = av(win, CFSTR("AXWindowNumber"));
                    NSString *instId = @"";
                    if ([axId isKindOfClass:NSString.class] && trimS((NSString *)axId).length > 0) {
                        instId = [NSString stringWithFormat:@"nc:%@", trimS((NSString *)axId)];
                    } else if ([axWn isKindOfClass:NSNumber.class] && [(NSNumber *)axWn intValue] > 0) {
                        instId = [NSString stringWithFormat:@"ncwin:%d", [(NSNumber *)axWn intValue]];
                    }
                    NSDictionary *rec = buildNotificationRecord(lines, @"macos_notification_center_ax", wb, instId);
                    [found addObject:rec];
                }
            }
        }

        // Priority 2: DingTalk app's own small floating notification/toast windows (if any)
        int dtToastsScanned = 0, empty=0, leafless=0, unsafe=0, recovered=0, oneLine=0;
        NSArray *dtApps = [NSRunningApplication runningApplicationsWithBundleIdentifier:@"com.alibaba.DingTalkMac"];
        if (dtApps.count == 1) {
            NSRunningApplication *dtApp = dtApps.firstObject;
            AXUIElementRef droot = AXUIElementCreateApplication(dtApp.processIdentifier);
            AXUIElementSetMessagingTimeout(droot, 0.35);
            id dwins = av(droot, kAXWindowsAttribute);
            CFRelease(droot);
            if ([dwins isKindOfClass:NSArray.class]) {
                for (id w in (NSArray *)dwins) {
                    AXUIElementRef win = (__bridge AXUIElementRef)w;
                    if ([av(win, kAXMinimizedAttribute) boolValue]) continue;
                    CGRect wb = boxOf(win);
                    // Only small floating toast windows (NOT main chat window or full popup!)
                    if (wb.size.width >= 140 && wb.size.width <= 460 && wb.size.height >= 40 && wb.size.height <= 220) {
                        dtToastsScanned++;
                        if ([av(win,kAXMainAttribute) boolValue] || [av(win,kAXModalAttribute) boolValue]) {unsafe++;continue;}
                        BOOL editable=NO, fallback=NO;
                        NSMutableArray *parts=[NSMutableArray array];
                        NSMutableSet *visited=[NSMutableSet set];
                        popupParts(win,dtApp.processIdentifier,wb,parts,visited,0,&editable,&fallback);
                        if (editable || visited.count>=72) {unsafe++;continue;}
                        NSArray *lines=normalPopupLines(parts);
                        if (!lines.count) {empty++;if(visited.count<=1)leafless++;continue;}
                        if (lines.count==1) oneLine++;
                        else if (fallback || lines.count>parts.count) recovered++;
                        id axWn=av(win,CFSTR("AXWindowNumber"));
                        NSString *instId=([axWn isKindOfClass:NSNumber.class] && [axWn intValue]>0)
                            ? [NSString stringWithFormat:@"dtwin:%d",[axWn intValue]] : @"";
                        [found addObject:buildNotificationRecord(lines,@"dingtalk_toast_ax",wb,instId)];
                    }
                }
            }
        }

        NSMutableDictionary *out = [NSMutableDictionary dictionaryWithDictionary:@{
            @"ok": @YES,
            @"source": @"notification_ax",
            @"nc_process_running": @(ncAvailable),
            @"nc_windows_scanned": @(ncWindowsScanned),
            @"nc_small_skipped": @(ncSmall),
            @"nc_oversize_skipped": @(ncOversize),
            @"nc_non_dingtalk_filtered": @(ncNonDingTalkSkipped),
            @"nc_empty": @(ncEmpty), @"nc_unsafe": @(ncUnsafe),
            @"nc_recovered": @(ncRecovered), @"nc_single_line": @(ncSingle),
            @"dt_toasts_scanned": @(dtToastsScanned),
            @"dt_empty": @(empty), @"dt_no_children": @(leafless), @"dt_unsafe": @(unsafe),
            @"dt_recovered": @(recovered), @"dt_single_line": @(oneLine),
            @"count": @(found.count),
        }];
        if (!summaryOnly) {
            out[@"notifications"] = found;
        }
        return out;
}

typedef struct {
    AXObserverRef observer;
    pid_t pid;
    unsigned int created;
    CFAbsoluteTime retryAt;
} WindowWatch;

static void windowCreated(AXObserverRef obs, AXUIElementRef element, CFStringRef name, void *ctx) {
    ((WindowWatch *)ctx)->created++;
}

static void bindWindowWatch(WindowWatch *watch, NSString *bundle) {
    pid_t pid=[NSRunningApplication runningApplicationsWithBundleIdentifier:bundle].firstObject.processIdentifier;
    if (pid==watch->pid && (watch->observer || CFAbsoluteTimeGetCurrent()<watch->retryAt)) return;
    if (watch->observer) {
        CFRunLoopRemoveSource(CFRunLoopGetCurrent(),AXObserverGetRunLoopSource(watch->observer),kCFRunLoopDefaultMode);
        CFRelease(watch->observer);
        watch->observer=NULL;
    }
    watch->pid=pid;
    watch->retryAt=CFAbsoluteTimeGetCurrent()+30;
    if (!pid) return;
    AXObserverRef observer=NULL;
    if (AXObserverCreate(pid,windowCreated,&observer)!=kAXErrorSuccess) return;
    AXUIElementRef root=AXUIElementCreateApplication(pid);
    AXUIElementSetMessagingTimeout(root,0.35);
    AXError status=AXObserverAddNotification(observer,root,kAXWindowCreatedNotification,watch);
    CFRelease(root);
    if (status!=kAXErrorSuccess) {CFRelease(observer);return;}
    watch->observer=observer;
    CFRunLoopAddSource(CFRunLoopGetCurrent(),AXObserverGetRunLoopSource(observer),kCFRunLoopDefaultMode);
}

int main(int argc, char **argv) {
    BOOL summaryOnly = NO, watch = NO;
    for (int i=1;i<argc;i++) {
        if (!strcmp(argv[i],"--summary-only")) summaryOnly=YES;
        if (!strcmp(argv[i],"--watch")) watch=YES;
    }
    pid_t parent=getppid();
    WindowWatch nc={0},dt={0};
    int burst=0;
    do {
        @autoreleasepool {
            if (watch && AXIsProcessTrusted()) {
                bindWindowWatch(&nc,@"com.apple.notificationcenterui");
                bindWindowWatch(&dt,@"com.alibaba.DingTalkMac");
            }
            NSMutableDictionary *frame=[scan(summaryOnly) mutableCopy];
            if (watch) {
                frame[@"nc_observing"]=@(nc.observer!=NULL);
                frame[@"dt_observing"]=@(dt.observer!=NULL);
                frame[@"nc_created"]=@(nc.created);
                frame[@"dt_created"]=@(dt.created);
            }
            NSData *jd=[NSJSONSerialization dataWithJSONObject:frame options:0 error:nil];
            if (!jd || fwrite(jd.bytes,1,jd.length,stdout)!=jd.length || fputc('\n',stdout)==EOF || fflush(stdout)) return 1;
            if (!watch || ![frame[@"ok"] boolValue]) return 0;
        }
        // Wake on creation, then resample as the banner's text becomes accessible.
        // Retain polling when either app lacks AX notification support.
        @autoreleasepool {
            unsigned int before=nc.created+dt.created;
            double wait=burst ? 0.09 : 0.4;
            if (burst) burst--;
            if (!nc.observer && !dt.observer) usleep(400000);
            else {
                CFAbsoluteTime end=CFAbsoluteTimeGetCurrent()+wait;
                while (nc.created+dt.created==before && CFAbsoluteTimeGetCurrent()<end) {
                    SInt32 result=CFRunLoopRunInMode(kCFRunLoopDefaultMode,MAX(0,end-CFAbsoluteTimeGetCurrent()),true);
                    if (result!=kCFRunLoopRunHandledSource) break;
                }
                if (nc.created+dt.created!=before) burst=3;
            }
        }
    } while (getppid()==parent && parent>1);
    return 0;
}
