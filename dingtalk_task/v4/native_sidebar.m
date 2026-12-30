// Native Cocoa DingTalk Sidebar Scanner & Guarded Zero-Interference AX Switcher.
// Modes:
//   --scan
//       100% READ-ONLY scan of the native AXList conversation sidebar + header + composer hash.
//   --switch <title> [--expected-pid PID] [--expected-draft-sha256 SHA]
//       Guarded pure-AX switch (AXPress / AXPick) with zero mouse movement and zero focus steal.
//       Refuses on ambiguous title, unsent user draft, active typing, or modal dialogs.
#import <Cocoa/Cocoa.h>
#import <ApplicationServices/ApplicationServices.h>
#import <CommonCrypto/CommonDigest.h>
#include <math.h>
#include <stdio.h>
#include <string.h>

static id av(AXUIElementRef e, CFStringRef a) {
    CFTypeRef v = NULL;
    if (e && AXUIElementCopyAttributeValue(e, a, &v) == kAXErrorSuccess && v) {
        return CFBridgingRelease(v);
    }
    return nil;
}
static NSString *trim(id s) {
    if (![s isKindOfClass:NSString.class]) return @"";
    return [(NSString *)s stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
}
static CGRect boxOf(id el) {
    AXUIElementRef e = (__bridge AXUIElementRef)el;
    CGPoint p = CGPointZero; CGSize s = CGSizeZero;
    CFTypeRef pv = NULL, sv = NULL;
    if (AXUIElementCopyAttributeValue(e, kAXPositionAttribute, &pv) == kAXErrorSuccess && pv) {
        AXValueGetValue((AXValueRef)pv, kAXValueCGPointType, &p); CFRelease(pv);
    }
    if (AXUIElementCopyAttributeValue(e, kAXSizeAttribute, &sv) == kAXErrorSuccess && sv) {
        AXValueGetValue((AXValueRef)sv, kAXValueCGSizeType, &s); CFRelease(sv);
    }
    return CGRectMake(p.x, p.y, s.width, s.height);
}
static NSString *sha256Hex(NSString *s) {
    if (!s.length) return @"";
    NSData *d = [s dataUsingEncoding:NSUTF8StringEncoding];
    if (!d.length) return @"";
    unsigned char out[CC_SHA256_DIGEST_LENGTH];
    CC_SHA256(d.bytes, (CC_LONG)d.length, out);
    NSMutableString *hex = [NSMutableString stringWithCapacity:CC_SHA256_DIGEST_LENGTH * 2];
    for (int i = 0; i < CC_SHA256_DIGEST_LENGTH; i++) [hex appendFormat:@"%02x", out[i]];
    return hex;
}
static void writeJSON(NSDictionary *obj) {
    NSData *d = [NSJSONSerialization dataWithJSONObject:obj options:0 error:nil];
    if (d) {
        fwrite(d.bytes, 1, d.length, stdout);
        fputc('\n', stdout);
    } else {
        printf("{\"ok\":false,\"reason\":\"json_encode_error\"}\n");
    }
}
static NSInteger windowNumberForFrame(pid_t pid, CGRect wf) {
    CFArrayRef list = CGWindowListCopyWindowInfo(kCGWindowListOptionAll | kCGWindowListExcludeDesktopElements, kCGNullWindowID);
    if (!list) return 0;
    NSArray *wins = CFBridgingRelease(list);
    NSInteger bestNum = 0;
    double bestDist = 1e9;
    for (NSDictionary *info in wins) {
        if ([info[(id)kCGWindowOwnerPID] intValue] != pid) continue;
        if ([info[(id)kCGWindowLayer] intValue] != 0) continue;
        CGRect b = CGRectZero;
        if (!CGRectMakeWithDictionaryRepresentation((__bridge CFDictionaryRef)info[(id)kCGWindowBounds], &b)) continue;
        double dist = fabs(b.origin.x - wf.origin.x) + fabs(b.origin.y - wf.origin.y) + fabs(b.size.width - wf.size.width) + fabs(b.size.height - wf.size.height);
        if (dist < bestDist && dist < 30.0) {
            bestDist = dist;
            bestNum = [info[(id)kCGWindowNumber] integerValue];
        }
    }
    return bestNum;
}
static void collectNativeUI(id e, NSInteger depth, NSMutableArray *areas, NSMutableArray *lists, NSMutableArray *titles, BOOL *hasModal, int *budget) {
    if (depth > 18 || --*budget < 0) return;
    NSString *r = av((__bridge AXUIElementRef)e, kAXRoleAttribute) ?: @"";
    if ([r isEqual:@"AXSheet"] || [r isEqual:@"AXDialog"] || [r isEqual:@"AXPopover"]) {
        if (hasModal) *hasModal = YES;
        return;
    }
    if ([r isEqual:@"AXList"]) {
        if ([av((__bridge AXUIElementRef)e, kAXSelectedChildrenAttribute) count] == 1) [lists addObject:e];
        return;
    }
    if ([r isEqual:@"AXScrollArea"]) { [areas addObject:e]; return; }
    if ([r isEqual:@"AXStaticText"]) { [titles addObject:e]; return; }
    if ([@[@"AXTable", @"AXRow", @"AXOutline", @"AXWebArea", @"AXButton", @"AXTextArea", @"AXMenu"] containsObject:r]) return;
    NSArray *kids = av((__bridge AXUIElementRef)e, kAXChildrenAttribute);
    if ([kids isKindOfClass:NSArray.class]) {
        for (id c in kids) collectNativeUI(c, depth + 1, areas, lists, titles, hasModal, budget);
    }
}
static NSString *selectedTitleOfList(id list) {
    NSArray *sel = av((__bridge AXUIElementRef)list, kAXSelectedChildrenAttribute);
    if (![sel isKindOfClass:NSArray.class] || sel.count != 1) return @"";
    return trim(av((__bridge AXUIElementRef)sel.firstObject, kAXDescriptionAttribute));
}
static NSString *selectedIdentifierOfList(id list) {
    NSArray *sel = av((__bridge AXUIElementRef)list, kAXSelectedChildrenAttribute);
    if (![sel isKindOfClass:NSArray.class] || sel.count != 1) return @"";
    return trim(av((__bridge AXUIElementRef)sel.firstObject, kAXIdentifierAttribute));
}
static NSDictionary *findNativeStructure(id win) {
    NSMutableArray *areas = [NSMutableArray array], *lists = [NSMutableArray array], *titles = [NSMutableArray array];
    BOOL hasModal = NO;
    int budget = 2200;
    collectNativeUI(win, 0, areas, lists, titles, &hasModal, &budget);
    if (budget <= 0) return nil;
    id table = nil, viewport = nil;
    for (id a in areas) {
        CGRect b = boxOf(a);
        if (b.size.width < 220 || b.size.height < 160) continue;
        NSArray *ch = av((__bridge AXUIElementRef)a, kAXChildrenAttribute);
        if (![ch isKindOfClass:NSArray.class]) continue;
        for (id c in ch) {
            NSString *cr = av((__bridge AXUIElementRef)c, kAXRoleAttribute) ?: @"";
            if ([cr isEqual:@"AXTable"] && fabs(boxOf(c).origin.x - b.origin.x) < 6 && fabs(boxOf(c).size.width - b.size.width) < 24) {
                if (table) return nil;
                table = c; viewport = a;
            }
        }
    }
    if (!viewport) return nil;
    CGRect frame = boxOf(viewport);
    id sessionList = nil;
    for (id l in lists) {
        CGRect b = boxOf(l);
        if (fabs(CGRectGetMaxX(b) - frame.origin.x) <= 28 && b.size.height >= 150) {
            sessionList = l; break;
        }
    }
    if (!sessionList) return nil;
    NSString *selTitle = selectedTitleOfList(sessionList);
    NSString *headerTitle = @"";
    for (id t in titles) {
        CGRect z = boxOf(t);
        CGFloat gap = frame.origin.y - CGRectGetMaxY(z);
        if (gap < 0 || gap > 80 || z.origin.x < frame.origin.x || CGRectGetMaxX(z) > CGRectGetMaxX(frame)) continue;
        NSString *v = trim(av((__bridge AXUIElementRef)t, kAXValueAttribute));
        if (v.length && [v isEqual:selTitle]) { headerTitle = v; break; }
    }
    if (!headerTitle.length) {
        // Fallback: pick largest/leftmost header text inside the chat header strip
        double bestH = -1.0;
        for (id t in titles) {
            CGRect z = boxOf(t);
            CGFloat gap = frame.origin.y - CGRectGetMaxY(z);
            if (gap < 0 || gap > 80 || z.origin.x < frame.origin.x || CGRectGetMaxX(z) > CGRectGetMaxX(frame)) continue;
            NSString *v = trim(av((__bridge AXUIElementRef)t, kAXValueAttribute));
            if (v.length && v.length <= 128 && z.size.height > bestH) {
                bestH = z.size.height; headerTitle = v;
            }
        }
    }
    id editor = nil;
    for (id a in areas) {
        CGRect b = boxOf(a);
        CGFloat gap = b.origin.y - CGRectGetMaxY(frame);
        if (gap < -3 || gap > 160 || fabs(CGRectGetMidX(b) - CGRectGetMidX(frame)) > 50 || b.size.width < frame.size.width * 0.55) continue;
        NSArray *ch = av((__bridge AXUIElementRef)a, kAXChildrenAttribute);
        if (![ch isKindOfClass:NSArray.class]) continue;
        for (id c in ch) {
            if ([[av((__bridge AXUIElementRef)c, kAXRoleAttribute) ?: @"" description] isEqual:@"AXTextArea"]) {
                editor = c; break;
            }
        }
    }
    NSString *compText = editor ? trim(av((__bridge AXUIElementRef)editor, kAXValueAttribute)) : @"";
    BOOL compFocused = editor ? [av((__bridge AXUIElementRef)editor, kAXFocusedAttribute) boolValue] : NO;
    return @{
        @"viewport": viewport,
        @"list": sessionList,
        @"selected_title": selTitle ?: @"",
        @"selected_identifier": selectedIdentifierOfList(sessionList) ?: @"",
        @"header_title": headerTitle ?: @"",
        @"has_modal": @(hasModal),
        @"composer_text": compText ?: @"",
        @"composer_len": @(compText.length),
        @"composer_sha256": sha256Hex(compText),
        @"composer_focused": @(compFocused),
    };
}

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        if (!AXIsProcessTrusted()) {
            writeJSON(@{@"ok": @NO, @"reason": @"accessibility_not_trusted"});
            return 0;
        }
        BOOL doScan = NO, doSwitch = NO;
        NSString *wantTitle = @"";
        pid_t expectedPid = 0;
        NSString *expectedDraftSha = @"";
        NSString *expectedRoomTitle = @"";  // 4074: verify target when several real chat windows exist
        NSString *expectedIdent = @"";      // 4075 P0-4: verify exact AXRow identifier before & after switch
        int maxRows = 150;
        for (int i = 1; i < argc; i++) {
            if (!strcmp(argv[i], "--scan")) doScan = YES;
            else if (!strcmp(argv[i], "--switch") && i + 1 < argc) { doSwitch = YES; wantTitle = [NSString stringWithUTF8String:argv[++i]]; }
            else if (!strcmp(argv[i], "--expected-pid") && i + 1 < argc) expectedPid = (pid_t)atoi(argv[++i]);
            else if (!strcmp(argv[i], "--expected-draft-sha256") && i + 1 < argc) expectedDraftSha = [NSString stringWithUTF8String:argv[++i]];
            else if (!strcmp(argv[i], "--expected-identifier") && i + 1 < argc) expectedIdent = [NSString stringWithUTF8String:argv[++i]];
            else if (!strcmp(argv[i], "--max-rows") && i + 1 < argc) maxRows = atoi(argv[++i]);
            else if (!strcmp(argv[i], "--expected-room-title") && i + 1 < argc) expectedRoomTitle = [NSString stringWithUTF8String:argv[++i]];
        }
        if (!doScan && !doSwitch) {
            writeJSON(@{@"ok": @NO, @"reason": @"missing_mode"});
            return 1;
        }
        NSArray *apps = [NSRunningApplication runningApplicationsWithBundleIdentifier:@"com.alibaba.DingTalkMac"];
        if (apps.count != 1) {
            writeJSON(@{@"ok": @NO, @"reason": @"app_not_running"});
            return 0;
        }
        NSRunningApplication *app = apps.firstObject;
        pid_t pid = app.processIdentifier;
        if (expectedPid > 0 && pid != expectedPid) {
            writeJSON(@{@"ok": @NO, @"reason": @"dingtalk_pid_mismatch", @"dingtalk_pid": @(pid)});
            return 0;
        }
        AXUIElementRef root = AXUIElementCreateApplication(pid);
        AXUIElementSetMessagingTimeout(root, 1.0);
        NSArray *wins = av(root, kAXWindowsAttribute);
        id mainWin = nil;
        int visCount = 0, chatCount = 0;
        id axMain = av(root, kAXMainWindowAttribute), axFocused = av(root, kAXFocusedWindowAttribute);
        NSMutableArray *chatWins = [NSMutableArray array];
        /* 4074 P0-01: never require "exactly one visible window". Classify each window by
           chat structure (message table + session list + header + composer), so file-preview /
           settings / auxiliary windows cannot suppress listening. */
        if ([wins isKindOfClass:NSArray.class]) {
            for (id w in wins) {
                if ([av((__bridge AXUIElementRef)w, kAXMinimizedAttribute) boolValue]) continue;
                visCount++;
                NSDictionary *u = findNativeStructure(w);
                if (u && [u[@"selected_title"] length] && [u[@"header_title"] length]) {
                    chatCount++;
                    [chatWins addObject:w];
                }
            }
        }
        if (!visCount) {
            CFRelease(root);
            writeJSON(@{@"ok": @NO, @"reason": @"window_minimized_or_missing", @"visible_windows": @(visCount)});
            return 0;
        }
        if (chatCount == 1) {
            mainWin = chatWins.firstObject;
        } else if (chatCount > 1) {
            // Multiple REAL chat windows: only proceed when the target conversation is provable.
            id pick = nil;
            if (expectedRoomTitle.length) {
                for (id w in chatWins) {
                    NSDictionary *u = findNativeStructure(w);
                    if ([u[@"header_title"] isEqualToString:expectedRoomTitle]) {
                        if (pick) { pick = nil; break; }
                        pick = w;
                    }
                }
            } else {
                for (id pref in @[axFocused ?: NSNull.null, axMain ?: NSNull.null]) {
                    if ([pref isKindOfClass:NSNull.class]) continue;
                    for (id w in chatWins) if (CFEqual((__bridge CFTypeRef)w, (__bridge CFTypeRef)pref)) { pick = w; break; }
                    if (pick) break;
                }
            }
            // A switch with no verified target window could change what the user is reading.
            if (!pick || (doSwitch && !expectedRoomTitle.length)) {
                CFRelease(root);
                writeJSON(@{@"ok": @NO, @"reason": @"ambiguous_chat_windows",
                            @"visible_windows": @(visCount), @"chat_windows": @(chatCount)});
                return 0;
            }
            mainWin = pick;
        } else {
            CFRelease(root);
            writeJSON(@{@"ok": @NO, @"reason": @"native_sidebar_not_found",
                        @"visible_windows": @(visCount), @"chat_windows": @(0)});
            return 0;
        }
        CGRect wf = boxOf(mainWin);
        NSInteger winNum = windowNumberForFrame(pid, wf);
        NSDictionary *ui = findNativeStructure(mainWin);
        if (!ui) {
            CFRelease(root);
            writeJSON(@{@"ok": @NO, @"reason": @"native_sidebar_not_found"});
            return 0;
        }
        id sessionList = ui[@"list"];
        CGRect listBox = boxOf(sessionList);
        NSArray *ch = av((__bridge AXUIElementRef)sessionList, kAXChildrenAttribute);
        if (![ch isKindOfClass:NSArray.class]) ch = @[];

        if (doScan) {
            NSMutableArray *rows = [NSMutableArray array];
            NSUInteger limit = MIN(ch.count, (NSUInteger)MAX(10, MIN(maxRows, 300)));
            for (NSUInteger i = 0; i < limit; i++) {
                id r = ch[i];
                AXUIElementRef re = (__bridge AXUIElementRef)r;
                if (![[av(re, kAXRoleAttribute) ?: @"" description] isEqual:@"AXRow"]) continue;
                NSString *title = trim(av(re, kAXDescriptionAttribute));
                if (!title.length) continue;
                NSString *val = trim(av(re, kAXValueAttribute));
                NSString *ident = trim(av(re, kAXIdentifierAttribute));
                BOOL sel = [av(re, kAXSelectedAttribute) boolValue];
                CGRect rb = boxOf(r);
                BOOL vis = (rb.size.height > 0 && CGRectGetMaxY(rb) >= CGRectGetMinY(listBox) && CGRectGetMinY(rb) <= CGRectGetMaxY(listBox));
                [rows addObject:@{
                    @"index": @(i),
                    @"title": title,
                    @"preview": val ?: @"",
                    @"identifier": ident ?: @"",
                    @"selected": @(sel),
                    @"visible": @(vis),
                    @"y": @(round(rb.origin.y)),
                    @"h": @(round(rb.size.height)),
                }];
            }
            CFRelease(root);
            writeJSON(@{
                @"ok": @YES,
                @"dingtalk_pid": @(pid),
                @"window_number": @(winNum),
                @"active": @(app.active),
                @"hidden": @(app.hidden),
                @"has_modal": ui[@"has_modal"],
                @"selected_title": ui[@"selected_title"],
                @"header_title": ui[@"header_title"],
                @"composer_len": ui[@"composer_len"],
                @"composer_sha256": ui[@"composer_sha256"],
                @"total_list_rows": @(ch.count),
                @"window_count": @(visCount),
                @"chat_window_count": @(chatCount),
                @"rows": rows,
            });
            return 0;
        }

        // --switch mode: strict safety checks BEFORE any AX action!
        if ([ui[@"has_modal"] boolValue]) {
            CFRelease(root);
            writeJSON(@{@"ok": @NO, @"reason": @"modal_active"});
            return 0;
        }
        NSUInteger compLen = [ui[@"composer_len"] unsignedIntegerValue];
        NSString *compSha = ui[@"composer_sha256"] ?: @"";
        BOOL preservedReviewDraft = NO;
        if (compLen > 0) {
            if (expectedDraftSha.length == 64 && [compSha isEqualToString:expectedDraftSha]) {
                preservedReviewDraft = YES;
            } else {
                CFRelease(root);
                writeJSON(@{@"ok": @NO, @"reason": @"unsent_user_draft_present", @"composer_len": @(compLen)});
                return 0;
            }
        }
        BOOL screenLocked = NO;
        CFDictionaryRef sessDict = CGSessionCopyCurrentDictionary();
        if (sessDict) {
            id lv = (__bridge id)CFDictionaryGetValue(sessDict, CFSTR("CGSSessionScreenIsLocked"));
            if ([lv isKindOfClass:NSNumber.class] && [lv boolValue]) screenLocked = YES;
            CFRelease(sessDict);
        }
        if (app.active && !screenLocked) {
            // 4075 P1-1: Immediately yield when user is actively typing, clicking, dragging, scrolling,
            // or moving the pointer inside foreground DingTalk (never blocks background occluded mode!).
            double kbdIdle = CGEventSourceSecondsSinceLastEventType(kCGEventSourceStateCombinedSessionState, kCGEventKeyDown);
            double lmdIdle = CGEventSourceSecondsSinceLastEventType(kCGEventSourceStateCombinedSessionState, kCGEventLeftMouseDown);
            double rmdIdle = CGEventSourceSecondsSinceLastEventType(kCGEventSourceStateCombinedSessionState, kCGEventRightMouseDown);
            double dragIdle = CGEventSourceSecondsSinceLastEventType(kCGEventSourceStateCombinedSessionState, kCGEventLeftMouseDragged);
            double scrollIdle = CGEventSourceSecondsSinceLastEventType(kCGEventSourceStateCombinedSessionState, kCGEventScrollWheel);
            double moveIdle = CGEventSourceSecondsSinceLastEventType(kCGEventSourceStateCombinedSessionState, kCGEventMouseMoved);
            double minAct = fmin(kbdIdle, fmin(fmin(lmdIdle, rmdIdle), fmin(dragIdle, scrollIdle)));
            if (minAct < 2.5 || moveIdle < 0.8) {
                CFRelease(root);
                writeJSON(@{@"ok": @NO,
                            @"reason": (kbdIdle < 2.5 ? @"user_typing_in_dingtalk" : @"user_active_in_dingtalk"),
                            @"idle_seconds": @(round(fmin(minAct, moveIdle) * 100) / 100.0)});
                return 0;
            }
        }
        if ([ui[@"selected_title"] isEqualToString:wantTitle] && [ui[@"header_title"] isEqualToString:wantTitle]
            && (!expectedIdent.length || [ui[@"selected_identifier"] isEqualToString:expectedIdent])) {
            CFRelease(root);
            writeJSON(@{@"ok": @YES, @"method": @"already_selected", @"switched_to": wantTitle, @"active_after": @(app.active), @"preserved_review_draft": @(preservedReviewDraft)});
            return 0;
        }

        // Locate EXACT UNIQUE row matching `wantTitle` (and verify `expectedIdent` if supplied)
        NSMutableArray *hits = [NSMutableArray array];
        for (id r in ch) {
            AXUIElementRef re = (__bridge AXUIElementRef)r;
            if (![[av(re, kAXRoleAttribute) ?: @"" description] isEqual:@"AXRow"]) continue;
            NSString *title = trim(av(re, kAXDescriptionAttribute));
            if ([title isEqualToString:wantTitle]) [hits addObject:r];
        }
        if (hits.count == 0) {
            CFRelease(root);
            writeJSON(@{@"ok": @NO, @"reason": @"target_not_found_in_axlist"});
            return 0;
        }
        if (hits.count > 1) {
            CFRelease(root);
            writeJSON(@{@"ok": @NO, @"reason": @"ambiguous_duplicate_title", @"matches": @(hits.count)});
            return 0;
        }
        AXUIElementRef targetRow = (__bridge AXUIElementRef)hits.firstObject;
        NSString *targetIdent = trim(av(targetRow, kAXIdentifierAttribute));
        if (expectedIdent.length && ![targetIdent isEqualToString:expectedIdent]) {
            CFRelease(root);
            writeJSON(@{@"ok": @NO, @"reason": @"identifier_mismatch"});
            return 0;
        }
        AXError err = AXUIElementPerformAction(targetRow, kAXPressAction);
        NSString *method = @"ax_press_background";
        if (err != kAXErrorSuccess) {
            err = AXUIElementPerformAction(targetRow, kAXPickAction);
            method = @"ax_pick_background";
        }
        if (err != kAXErrorSuccess) {
            CFRelease(root);
            writeJSON(@{@"ok": @NO, @"reason": @"ax_action_failed", @"ax_error": @(err)});
            return 0;
        }
        // Poll up to 900ms to confirm header + selected title + selected identifier actually loaded `wantTitle`!
        BOOL loaded = NO;
        NSString *afterHeader = @"", *afterSel = @"", *afterIdent = @"";
        for (int attempt = 0; attempt < 15; attempt++) {
            usleep(60000);
            NSDictionary *ui2 = findNativeStructure(mainWin);
            afterHeader = ui2[@"header_title"] ?: @"";
            afterSel = ui2[@"selected_title"] ?: @"";
            afterIdent = ui2[@"selected_identifier"] ?: @"";
            BOOL identOk = (!expectedIdent.length || [afterIdent isEqualToString:expectedIdent]);
            if ([afterHeader isEqualToString:wantTitle] && [afterSel isEqualToString:wantTitle] && identOk) {
                loaded = YES;
                break;
            }
        }
        CFRelease(root);
        if (!loaded) {
            writeJSON(@{@"ok": @NO, @"reason": @"ax_press_did_not_load_transcript", @"method": method,
                        @"selected_after": afterSel, @"header_after": afterHeader, @"active_after": @(app.active)});
            return 0;
        }
        writeJSON(@{@"ok": @YES, @"method": method, @"switched_to": wantTitle,
                    @"active_after": @(app.active), @"preserved_review_draft": @(preservedReviewDraft)});
        return 0;
    }
}
