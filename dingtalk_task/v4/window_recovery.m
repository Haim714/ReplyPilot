// Phase 6 P0-01: Guarded DingTalk window restore from minimized state.
// Invoked ONLY when background_op_policies allows foreground_assisted activation
// and Python-side idle/draft/modal/screen-lock guards all pass.
// NEVER moves the mouse, NEVER touches the clipboard, NEVER sends a message.
#import <ApplicationServices/ApplicationServices.h>
#import <AppKit/AppKit.h>
#include <stdio.h>
#include <string.h>

static id av(AXUIElementRef e, CFStringRef a) {
    CFTypeRef v = NULL;
    if (e && AXUIElementCopyAttributeValue(e, a, &v) == kAXErrorSuccess && v)
        return CFBridgingRelease(v);
    return nil;
}
static void writeJSON(NSDictionary *d) {
    NSData *j = [NSJSONSerialization dataWithJSONObject:d options:0 error:nil];
    printf("%s\n", [[[NSString alloc] initWithData:j encoding:NSUTF8StringEncoding] UTF8String]);
    fflush(stdout);
}
static NSArray *actionsOf(AXUIElementRef e) {
    CFArrayRef a = NULL;
    NSMutableArray *out = [NSMutableArray array];
    if (e && AXUIElementCopyActionNames(e, &a) == kAXErrorSuccess && a) {
        for (id x in (__bridge NSArray *)a) [out addObject:(NSString *)x];
        CFRelease(a);
    }
    return out;
}
static AXUIElementRef findRestoreButton(AXUIElementRef node, int depth, int *budget) {
    if (!node || depth > 5 || --*budget < 0) return NULL;
    NSString *role = av(node, kAXRoleAttribute);
    if ([role isEqual:@"AXButton"]) {
        NSString *t = av(node, kAXTitleAttribute);
        NSString *desc = av(node, kAXDescriptionAttribute);
        NSString *s = [NSString stringWithFormat:@"%@ %@", t ?: @"", desc ?: @""];
        if ([s containsString:@"还原"] || [s containsString:@"恢复"] ||
            [s localizedCaseInsensitiveContainsString:@"restore"] ||
            [s localizedCaseInsensitiveContainsString:@"deminiaturize"]) {
            return node;
        }
    }
    id kids = av(node, kAXChildrenAttribute);
    if ([kids isKindOfClass:NSArray.class]) {
        for (id c in (NSArray *)kids) {
            AXUIElementRef hit = findRestoreButton((__bridge AXUIElementRef)c, depth + 1, budget);
            if (hit) return hit;
        }
    }
    return NULL;
}
static int minimizedCount(NSArray *wins, NSMutableArray *minWins) {
    int n = 0;
    for (id w in wins ?: @[]) {
        if ([av((__bridge AXUIElementRef)w, kAXMinimizedAttribute) boolValue]) {
            n++;
            if (minWins) [minWins addObject:w];
        }
    }
    return n;
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        [NSApplication sharedApplication];
        [NSApp setActivationPolicy:NSApplicationActivationPolicyProhibited];
        BOOL doRestore = (argc >= 2 && strcmp(argv[1], "--restore") == 0);
        if (!AXIsProcessTrusted()) {
            writeJSON(@{@"ok": @NO, @"restored": @NO, @"reason": @"accessibility_not_trusted",
                        @"window_count": @0, @"window_count_before": @0, @"window_count_after": @0,
                        @"visible_non_minimized_after": @0});
            return 2;
        }
        NSArray *apps = [NSRunningApplication runningApplicationsWithBundleIdentifier:@"com.alibaba.DingTalkMac"];
        if (apps.count != 1) {
            writeJSON(@{@"ok": @NO, @"restored": @NO, @"reason": @"dingtalk_not_unique",
                        @"app_count": @(apps.count), @"window_count": @0,
                        @"window_count_before": @0, @"window_count_after": @0,
                        @"visible_non_minimized_after": @0});
            return 0;
        }
        NSRunningApplication *app = apps.firstObject;
        NSString *frontBefore = [[NSWorkspace sharedWorkspace] frontmostApplication].bundleIdentifier ?: @"";
        AXUIElementRef root = AXUIElementCreateApplication(app.processIdentifier);
        AXUIElementSetMessagingTimeout(root, 1.5);
        id winsObj = av(root, kAXWindowsAttribute);
        NSArray *wins = [winsObj isKindOfClass:NSArray.class] ? (NSArray *)winsObj : @[];
        int winCountBefore = (int)wins.count;
        NSMutableArray *minWins = [NSMutableArray array];
        int before = minimizedCount(wins, minWins);
        int visibleBefore = winCountBefore - before;
        NSString *method = @"";
        if (!doRestore) {
            BOOL dryOk = (winCountBefore > 0);
            writeJSON(@{@"ok": @(dryOk), @"dry_run": @YES,
                        @"reason": dryOk ? @"ok" : @"window_not_found",
                        @"window_count": @(winCountBefore),
                        @"minimized_count": @(before),
                        @"visible_non_minimized_count": @(visibleBefore),
                        @"frontmost_bundle": frontBefore});
            CFRelease(root);
            return 0;
        }
        // Build 4059 P0-03: NEVER falsely report ok=true / restored=true when 0 DingTalk windows exist!
        if (winCountBefore == 0) {
            writeJSON(@{@"ok": @NO, @"restored": @NO, @"reason": @"window_not_found",
                        @"window_count": @0, @"window_count_before": @0, @"window_count_after": @0,
                        @"visible_non_minimized_after": @0,
                        @"minimized_before": @0, @"minimized_after": @0, @"method": @"none",
                        @"frontmost_bundle": frontBefore, @"mouse_moved": @NO, @"clipboard_touched": @NO});
            CFRelease(root);
            return 0;
        }
        if (before == 0 && visibleBefore > 0) {
            writeJSON(@{@"ok": @YES, @"restored": @YES, @"already_not_minimized": @YES,
                        @"window_count": @(winCountBefore), @"window_count_before": @(winCountBefore),
                        @"window_count_after": @(winCountBefore), @"visible_non_minimized_after": @(visibleBefore),
                        @"minimized_before": @0, @"minimized_after": @0, @"method": @"already_visible",
                        @"frontmost_bundle": frontBefore, @"mouse_moved": @NO, @"clipboard_touched": @NO});
            CFRelease(root);
            return 0;
        }
        BOOL acted = NO;
        for (id w in minWins) {
            AXUIElementRef win = (__bridge AXUIElementRef)w;
            if ([[actionsOf(win) componentsJoinedByString:@","] containsString:@"AXRaise"] &&
                AXUIElementPerformAction(win, kAXRaiseAction) == kAXErrorSuccess) {
                acted = YES;
                method = @"ax_raise";
                break;
            }
            int budget = 120;
            AXUIElementRef btn = findRestoreButton(win, 0, &budget);
            if (btn && [[actionsOf(btn) componentsJoinedByString:@","] containsString:@"AXPress"] &&
                AXUIElementPerformAction(btn, kAXPressAction) == kAXErrorSuccess) {
                acted = YES;
                method = @"ax_press_restore_button";
                break;
            }
        }
        int after = before;
        int winCountAfter = winCountBefore;
        int visibleAfter = 0;
        for (int i = 0; i < 8 && (after > 0 || visibleAfter <= 0); i++) {
            usleep(120000);
            id cur = av(root, kAXWindowsAttribute);
            NSArray *curWins = [cur isKindOfClass:NSArray.class] ? (NSArray *)cur : @[];
            winCountAfter = (int)curWins.count;
            after = minimizedCount(curWins, nil);
            visibleAfter = winCountAfter - after;
        }
        if (after > 0 || visibleAfter <= 0) {
            // User explicitly authorized allow_activate_dingtalk=1 for foreground_assisted mode.
            [app activateWithOptions:0];
            method = acted ? [method stringByAppendingString:@"+activate"] : @"activate_app";
            for (int i = 0; i < 10 && (after > 0 || visibleAfter <= 0); i++) {
                usleep(120000);
                id cur = av(root, kAXWindowsAttribute);
                NSArray *curWins = [cur isKindOfClass:NSArray.class] ? (NSArray *)cur : @[];
                winCountAfter = (int)curWins.count;
                after = minimizedCount(curWins, nil);
                visibleAfter = winCountAfter - after;
            }
        }
        NSString *frontAfter = [[NSWorkspace sharedWorkspace] frontmostApplication].bundleIdentifier ?: @"";
        // Build 4059 P0-03: Require at least one actual visible non-minimized window after restore!
        BOOL restored = (winCountAfter > 0 && visibleAfter > 0 && after == 0);
        NSString *reason = restored ? @"window_restored" : (winCountAfter == 0 ? @"window_not_found" : @"restore_unverified");
        CFRelease(root);
        writeJSON(@{@"ok": @(restored), @"restored": @(restored),
                    @"reason": reason,
                    @"window_count": @(winCountAfter),
                    @"window_count_before": @(winCountBefore),
                    @"window_count_after": @(winCountAfter),
                    @"visible_non_minimized_after": @(visibleAfter),
                    @"minimized_before": @(before), @"minimized_after": @(after),
                    @"method": method, @"frontmost_before": frontBefore,
                    @"frontmost_after": frontAfter,
                    @"mouse_moved": @NO, @"clipboard_touched": @NO});
        return 0;
    }
}
