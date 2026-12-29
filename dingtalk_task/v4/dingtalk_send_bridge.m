// Phase 5 Round 1 (Build 4031 · P0-05, P0-08, P0-09, P1-03):
// Controlled DingTalk Accessibility Send Bridge (macOS Apple Silicon).
//
// Supported modes:
//   --inspect
//       100% READ-ONLY inspection of DingTalk window, chat area, lower-pane composer AXTextArea,
//       send AXButton presence, IME composition state, and search-box separation. ZERO writes/clicks!
//   --prepare-write --window-number <N> --expected-text-b64 <b64>
//       Verifies target window + empty lower-pane composer + no IME composition, writes exact text
//       to that AXTextArea ONLY, reads back & verifies exact normalized text match. NEVER submits!
//   --submit-prepared --window-number <N> --expected-text-b64 <b64> [--allow-enter-fallback]
//       Re-verifies target window + exact composer text match + no IME composition, then executes
//       STRICTLY ONE submission (AX send button preferred; optional foreground focused Return fallback).
//
// Privacy (P1-03): NEVER outputs raw message text, room titles, contact names, or AX tree dumps.

#import <ApplicationServices/ApplicationServices.h>
#import <AppKit/AppKit.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <CommonCrypto/CommonDigest.h>

static id av(AXUIElementRef e, CFStringRef a) {
    CFTypeRef v = NULL;
    if (e && AXUIElementCopyAttributeValue(e, a, &v) == kAXErrorSuccess && v) {
        return CFBridgingRelease(v);
    }
    return nil;
}

#define WINDOW_NUMBER_ATTR CFSTR("AXWindowNumber")
#define MARKED_TEXT_RANGE_ATTR CFSTR("AXMarkedTextRange")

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

static int resolveCGWindowNumber(pid_t pid, CGRect axBox, int *outOnscreen) {
    if (outOnscreen) *outOnscreen = 0;
    CFArrayRef list = CGWindowListCopyWindowInfo(kCGWindowListOptionAll, kCGNullWindowID);
    if (!list) return 0;
    int bestNum = 0, bestOn = 0;
    double bestDist = 1e18;
    for (NSDictionary *d in (__bridge NSArray *)list) {
        if ([d[(id)kCGWindowOwnerPID] intValue] != (int)pid) continue;
        if ([d[(id)kCGWindowLayer] intValue] != 0) continue;
        CGRect r = CGRectZero;
        if (!CGRectMakeWithDictionaryRepresentation((__bridge CFDictionaryRef)d[(id)kCGWindowBounds], &r)) continue;
        if (r.size.width < 100 || r.size.height < 100) continue;
        double dist = fabs(r.origin.x - axBox.origin.x) + fabs(r.origin.y - axBox.origin.y)
                    + fabs(r.size.width - axBox.size.width) + fabs(r.size.height - axBox.size.height);
        if (dist < bestDist) {
            bestDist = dist;
            bestNum = [d[(id)kCGWindowNumber] intValue];
            bestOn = [d[(id)kCGWindowIsOnscreen] boolValue] ? 1 : 0;
        }
    }
    CFRelease(list);
    if (outOnscreen) *outOnscreen = bestOn;
    return bestNum;
}

static NSString *stripInvisible(NSString *raw) {
    if (![raw isKindOfClass:NSString.class] || !raw.length) return @"";
    NSString *t = [raw stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
    NSMutableString *clean = [NSMutableString stringWithCapacity:t.length];
    for (NSUInteger i = 0; i < t.length; i++) {
        unichar ch = [t characterAtIndex:i];
        if (ch == 0x200B || ch == 0x200C || ch == 0x200D || ch == 0xFEFF || ch == 0xFFFC || ch == 0x00A0) continue;
        [clean appendFormat:@"%C", ch];
    }
    return clean;
}

static NSString *normalizeLineBreaks(NSString *raw) {
    if (![raw isKindOfClass:NSString.class] || !raw.length) return @"";
    NSString *s = [raw stringByReplacingOccurrencesOfString:@"\r\n" withString:@"\n"];
    s = [s stringByReplacingOccurrencesOfString:@"\r" withString:@"\n"];
    NSMutableString *clean = [NSMutableString stringWithCapacity:s.length];
    for (NSUInteger i = 0; i < s.length; i++) {
        unichar ch = [s characterAtIndex:i];
        if (ch == 0x200B || ch == 0x200C || ch == 0x200D || ch == 0xFEFF || ch == 0xFFFC) continue;
        [clean appendFormat:@"%C", ch];
    }
    return [clean stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
}

static NSString *sha256Prefix16(NSString *s) {
    NSData *d = [s dataUsingEncoding:NSUTF8StringEncoding] ?: [NSData data];
    unsigned char digest[CC_SHA256_DIGEST_LENGTH];
    CC_SHA256(d.bytes, (CC_LONG)d.length, digest);
    NSMutableString *hex = [NSMutableString stringWithCapacity:16];
    for (int i = 0; i < 8; i++) [hex appendFormat:@"%02x", digest[i]];
    return hex;
}

static void collectDescendantText(id node, int depth, int *budget, NSString *placeholder, NSMutableString *buf) {
    if (depth > 8 || !node || --*budget < 0) return;
    AXUIElementRef e = (__bridge AXUIElementRef)node;
    NSString *role = av(e, kAXRoleAttribute) ?: @"";
    if ([role isEqual:@"AXStaticText"]) {
        NSString *v = av(e, kAXValueAttribute);
        if ([v isKindOfClass:NSString.class]) {
            NSString *clean = stripInvisible(v);
            if (clean.length && (!placeholder.length || ![clean isEqualToString:placeholder])) {
                if (buf.length) [buf appendString:@"\n"];
                [buf appendString:v];
            }
        }
        return;
    }
    id kids = av(e, kAXChildrenAttribute);
    if ([kids isKindOfClass:NSArray.class]) {
        for (id k in (NSArray *)kids) {
            if (*budget <= 0) break;
            collectDescendantText(k, depth + 1, budget, placeholder, buf);
        }
    }
}

static int checkImeComposing(AXUIElementRef e) {
    CFTypeRef mv = NULL;
    if (AXUIElementCopyAttributeValue(e, MARKED_TEXT_RANGE_ATTR, &mv) == kAXErrorSuccess && mv) {
        CFRange mr = CFRangeMake(0, 0);
        BOOL ok = (CFGetTypeID(mv) == AXValueGetTypeID() && AXValueGetValue((AXValueRef)mv, kAXValueCFRangeType, &mr));
        CFRelease(mv);
        if (ok && mr.length > 0) return 1;
    }
    return 0;
}

typedef struct {
    int hasChatArea;
    int composerCount;
    int foundComposer;
    int verified;
    int isEmpty;
    int textLen;
    int editable;
    int enabled;
    int focused;
    int imeComposing;
    int sendButtonCount;
    int foundSendButton;
    int sendButtonEnabled;
    double bestComposerY;
    CGRect composerBox;
    CGRect sendBtnBox;
} BridgeInspect;

// Adjacent macOS windows can overlap at the outer border. Never ignore
// another DingTalk panel, obscured controls, or an unlocated input area.
static BOOL blocksSend(CGRect win, CGRect above, BOOL sameApp, const BridgeInspect *s) {
    CGRect part = CGRectIntersection(win, above);
    if (CGRectIsEmpty(part)) return NO;
    if (sameApp || !s->foundComposer || !s->foundSendButton ||
        CGRectIsEmpty(s->composerBox) || CGRectIsEmpty(s->sendBtnBox) ||
        !CGRectContainsRect(win,s->composerBox) || !CGRectContainsRect(win,s->sendBtnBox)) return YES;
    if (CGRectIntersectsRect(part,CGRectInset(s->composerBox,-4,-4)) ||
        CGRectIntersectsRect(part,CGRectInset(s->sendBtnBox,-4,-4))) return YES;
    return CGRectIntersectsRect(part,CGRectInset(win,MIN(12,win.size.width*0.01),MIN(12,win.size.height*0.01)));
}

// Only consider overlays entering from the left edge of a verified background
// window. Keep the conversation centre, composer and send button protected.
static BOOL leftOverlapSafe(CGRect win, CGRect above, const BridgeInspect *s) {
    CGRect part = CGRectIntersection(win,above);
    if (CGRectIsEmpty(part) || CGRectGetMinX(part) != CGRectGetMinX(win) ||
        part.size.width > win.size.width * 0.45 || !s->hasChatArea ||
        !s->foundComposer || !s->verified || !s->enabled || !s->editable || s->imeComposing ||
        !s->foundSendButton || s->sendButtonCount != 1 ||
        CGRectIsEmpty(s->composerBox) || CGRectIsEmpty(s->sendBtnBox) ||
        !CGRectContainsRect(win,s->composerBox) || !CGRectContainsRect(win,s->sendBtnBox)) return NO;
    return !CGRectIntersectsRect(part,CGRectInset(s->composerBox,-8,-8)) &&
           !CGRectIntersectsRect(part,CGRectInset(s->sendBtnBox,-8,-8));
}

// For scoped direct replies only: AX addresses the controls, not screen pixels.
static BOOL backgroundAXReady(CGRect win, const BridgeInspect *s, BOOL verifiedBG,
                              int pid, int boundPID, BOOL matched, BOOL submitting) {
    return verifiedBG && matched && boundPID>0 && pid==boundPID && s->hasChatArea &&
        s->composerCount==1 && s->foundComposer && s->verified && s->editable && s->enabled &&
        !s->imeComposing && s->sendButtonCount==1 && s->foundSendButton &&
        (!submitting || s->sendButtonEnabled) && !CGRectIsEmpty(s->composerBox) &&
        !CGRectIsEmpty(s->sendBtnBox) && CGRectContainsRect(win,s->composerBox) &&
        CGRectContainsRect(win,s->sendBtnBox);
}

#import "native_controls.inc"
static void inspectForComposer(id node, CGRect wbox, int depth, int *budget, BridgeInspect *out,
                               AXUIElementRef *outComposer, AXUIElementRef *outSendBtn,
                               NSString **outComposerText) {
    if (depth > 30 || !node || --*budget < 0) return;
    AXUIElementRef e = (__bridge AXUIElementRef)node;
    NSString *role = av(e, kAXRoleAttribute) ?: @"";
    if ([role isEqual:@"AXWebArea"]) {
        CGRect rb = boxOf(e);
        if (rb.size.width >= 220 && rb.size.height >= 160) out->hasChatArea = 1;
    }
    if ([role isEqual:@"AXTextArea"]) {
        CGRect tb = boxOf(e);
        // Composer MUST be in lower portion of the SAME window (never top search bar!)
        BOOL inLowerPane = (wbox.size.height <= 10) || (tb.size.height <= 0) || ((tb.origin.y - wbox.origin.y) >= wbox.size.height * 0.42);
        BOOL notSearchDesc = YES;
        NSString *desc = av(e, kAXDescriptionAttribute) ?: @"";
        NSString *phRaw = av(e, kAXPlaceholderValueAttribute) ?: @"";
        if ([desc containsString:@"搜索"] || [phRaw containsString:@"搜索"]) notSearchDesc = NO;
        if (inLowerPane && notSearchDesc && !CGRectIsEmpty(tb)) out->composerCount++;
        if (inLowerPane && notSearchDesc && (!out->foundComposer || tb.origin.y >= out->bestComposerY)) {
            out->foundComposer = 1;
            out->bestComposerY = tb.origin.y;
            out->composerBox = tb;
            out->focused = [av(e, kAXFocusedAttribute) boolValue] ? 1 : 0;
            out->imeComposing = checkImeComposing(e);
            id enV = av(e, kAXEnabledAttribute);
            out->enabled = (enV == nil || [enV boolValue]) ? 1 : 0;
            Boolean settable = false;
            out->editable = (AXUIElementIsAttributeSettable(e, kAXValueAttribute, &settable) == kAXErrorSuccess && settable) ? 1 : 0;
            NSString *ph = stripInvisible(phRaw);
            id val = av(e, kAXValueAttribute);
            id nc = av(e, kAXNumberOfCharactersAttribute);
            NSMutableString *descBuf = [NSMutableString string];
            int cb = 140;
            collectDescendantText(node, 0, &cb, ph, descBuf);
            NSString *descClean = stripInvisible(descBuf);
            int childLen = (int)descClean.length;
            NSString *resolvedText = @"";
            if ([val isKindOfClass:NSString.class]) {
                NSString *clean = stripInvisible((NSString *)val);
                int vlen = (int)clean.length;
                if (ph.length && [clean isEqualToString:ph]) {
                    vlen = 0;
                    resolvedText = @"";
                } else {
                    resolvedText = (NSString *)val;
                }
                if (childLen > vlen) resolvedText = descBuf;
                int effLen = vlen > childLen ? vlen : childLen;
                out->verified = 1;
                out->textLen = effLen;
                out->isEmpty = (effLen == 0 && !out->imeComposing) ? 1 : 0;
            } else if ([nc isKindOfClass:NSNumber.class]) {
                int n = [nc intValue];
                int effLen = n > childLen ? n : childLen;
                resolvedText = descBuf;
                out->verified = 1;
                out->textLen = effLen;
                out->isEmpty = (effLen == 0 && !out->imeComposing) ? 1 : 0;
            } else if (childLen > 0 || out->imeComposing) {
                resolvedText = descBuf;
                out->verified = 1;
                out->textLen = childLen;
                out->isEmpty = 0;
            } else {
                out->verified = 0;
                out->textLen = -1;
                out->isEmpty = 0;
            }
            if (outComposer) {
                if (*outComposer) CFRelease(*outComposer);
                CFRetain(e);
                *outComposer = e;
            }
            if (outComposerText) *outComposerText = resolvedText ?: @"";
        }
        return;
    }
    if ([role isEqual:@"AXButton"]) {
        NSString *t = stripInvisible(av(e, kAXTitleAttribute));
        NSString *d = stripInvisible(av(e, kAXDescriptionAttribute));
        if ([t isEqualToString:@"发送"] || [d isEqualToString:@"发送"] || [t isEqualToString:@"Send"] || [d isEqualToString:@"Send"]) {
            CGRect bb = boxOf(e);
            BOOL inLower = (wbox.size.height <= 10) || ((bb.origin.y - wbox.origin.y) >= wbox.size.height * 0.50);
            if (inLower) {
                out->sendButtonCount++;
                out->foundSendButton = 1;
                out->sendBtnBox = bb;
                id enV = av(e, kAXEnabledAttribute);
                out->sendButtonEnabled = (enV == nil || [enV boolValue]) ? 1 : 0;
                if (outSendBtn) {
                    if (*outSendBtn) CFRelease(*outSendBtn);
                    CFRetain(e);
                    *outSendBtn = e;
                }
            }
        }
    }
    id kids = av(e, kAXChildrenAttribute);
    if ([kids isKindOfClass:NSArray.class]) {
        for (id k in (NSArray *)kids) {
            if (*budget <= 0) break;
            inspectForComposer(k, wbox, depth + 1, budget, out, outComposer, outSendBtn, outComposerText);
        }
    }
}

static NSString *readComposerCurrentText(AXUIElementRef composer) {
    if (!composer) return nil;
    NSString *ph = stripInvisible(av(composer, kAXPlaceholderValueAttribute));
    id val = av(composer, kAXValueAttribute);
    NSMutableString *descBuf = [NSMutableString string];
    int cb = 140;
    collectDescendantText((__bridge id)composer, 0, &cb, ph, descBuf);
    NSString *descClean = stripInvisible(descBuf);
    if ([val isKindOfClass:NSString.class]) {
        NSString *v = (NSString *)val;
        NSString *vc = stripInvisible(v);
        if (ph.length && [vc isEqualToString:ph]) v = @"";
        if (descClean.length > stripInvisible(v).length) return descBuf;
        return v;
    }
    if (descClean.length) return descBuf;
    return nil;
}

static void printJsonError(const char *code, const char *msg) {
    printf("{\"ok\":false,\"code\":\"%s\",\"reason\":\"%s\"}\n", code, msg);
}

#ifndef XJ_REVIEW_ONLY
int main(int argc, char **argv) {
    @autoreleasepool {
        NSString *mode = @"inspect";
        int targetWinNum = 0;
        NSString *expectedB64 = nil;
        BOOL allowEnterFallback = NO, scopedAX = NO, allowForeground = NO;
        int boundPID = 0;

        for (int i = 1; i < argc; i++) {
            if (strcmp(argv[i], "--inspect") == 0) mode = @"inspect";
            else if (strcmp(argv[i], "--prepare-write") == 0) mode = @"prepare_write";
            else if (strcmp(argv[i], "--submit-prepared") == 0) mode = @"submit_prepared";
            else if (strcmp(argv[i], "--safe-clear-prepared") == 0) mode = @"safe_clear_prepared";
            else if (strcmp(argv[i], "--scoped-ax-pid")==0) {
                scopedAX=YES;
                if (i+1<argc) boundPID=atoi(argv[++i]);
            }
            else if (strcmp(argv[i], "--allow-foreground") == 0) allowForeground = YES;
            else if (strcmp(argv[i], "--allow-enter-fallback") == 0) allowEnterFallback = YES;
            else if (strcmp(argv[i], "--window-number") == 0 && i + 1 < argc) targetWinNum = atoi(argv[++i]);
            else if (strcmp(argv[i], "--expected-text-b64") == 0 && i + 1 < argc) expectedB64 = [NSString stringWithUTF8String:argv[++i]];
        }

        if (!AXIsProcessTrusted()) {
            printJsonError("accessibility_not_trusted", "accessibility_permission_missing");
            return 0;
        }
        NSArray *apps = [NSRunningApplication runningApplicationsWithBundleIdentifier:@"com.alibaba.DingTalkMac"];
        if (apps.count != 1) {
            printJsonError("app_not_running", "dingtalk_not_running");
            return 0;
        }
        NSRunningApplication *app = apps.firstObject;
        int dtPid = (int)app.processIdentifier;
        AXUIElementRef root = AXUIElementCreateApplication(app.processIdentifier);
        AXUIElementSetMessagingTimeout(root, 1.2);

        NSMutableArray *allWins = [NSMutableArray array];
        id wins = av(root, kAXWindowsAttribute);
        if ([wins isKindOfClass:NSArray.class]) [allWins addObjectsFromArray:(NSArray *)wins];
        for (id extraW in @[av(root, kAXMainWindowAttribute) ?: NSNull.null, av(root, kAXFocusedWindowAttribute) ?: NSNull.null]) {
            if (extraW == NSNull.null) continue;
            BOOL dup = NO;
            for (id existing in allWins) {
                if (CFEqual((__bridge CFTypeRef)existing, (__bridge CFTypeRef)extraW)) { dup = YES; break; }
            }
            if (!dup) [allWins addObject:extraW];
        }
        int minimized = 0, visibleCount = 0, chatWinCount = 0, selectedNum = 0, matchedTarget = 0;
        CGRect selBox = CGRectZero;
        BridgeInspect sel = {0};
        AXUIElementRef selComposer = NULL;
        AXUIElementRef selSendBtn = NULL;
        NSString *selText = @"";

        if (allWins.count) {
            for (id w in allWins) {
                AXUIElementRef we = (__bridge AXUIElementRef)w;
                if ([av(we, kAXMinimizedAttribute) boolValue]) {
                    minimized++;
                    continue;
                }
                CGRect wb = boxOf(we);
                int wnum = 0;
                id n = av(we, WINDOW_NUMBER_ATTR);
                if ([n isKindOfClass:NSNumber.class]) wnum = [n intValue];
                int cgOn = 0;
                int cgNum = resolveCGWindowNumber(app.processIdentifier, wb, &cgOn);
                if (wnum <= 0 && cgNum > 0) wnum = cgNum;
                BridgeInspect bi = {0};
                AXUIElementRef wComp = NULL;
                AXUIElementRef wBtn = NULL;
                NSString *wTxt = @"";
                int budget = 7000;
                NSDictionary *nt=ntPage(w);
                if(nt){
                    bi.hasChatArea=1;
                    inspectForComposer(nt[@"editor"],wb,0,&budget,&bi,&wComp,&wBtn,&wTxt);
                    id parent=ntAttr(nt[@"editor"],kAXParentAttribute);
                    id pane=parent?ntAttr(parent,kAXParentAttribute):nil;
                    if(pane)for(id c in children(pane))if([roleOf(c) isEqual:@"AXButton"]&&ntBox(c).origin.y>=ntBox(nt[@"editor"]).origin.y)
                        inspectForComposer(c,wb,0,&budget,&bi,&wComp,&wBtn,&wTxt);
                }else inspectForComposer(w, wb, 0, &budget, &bi, &wComp, &wBtn, &wTxt);
                // Ignore tiny offscreen DingTalk helper windows (e.g. 141x153 onscreen=0) so they never break single-window verification.
                if (cgOn || bi.hasChatArea || bi.foundComposer) {
                    visibleCount++;
                }
                if (bi.hasChatArea && bi.foundComposer) chatWinCount++;
                BOOL pick = NO;
                if (targetWinNum > 0) {
                    if (wnum == targetWinNum) {
                        pick = YES;
                        matchedTarget = 1;
                    }
                } else if (!selectedNum) {
                    pick = YES;
                } else if ((!sel.hasChatArea || !sel.foundComposer) && (bi.hasChatArea && bi.foundComposer)) {
                    pick = YES;
                }
                if (pick) {
                    if (selComposer) CFRelease(selComposer);
                    if (selSendBtn) CFRelease(selSendBtn);
                    selComposer = wComp;
                    selSendBtn = wBtn;
                    selText = wTxt;
                    selectedNum = wnum;
                    selBox = wb;
                    sel = bi;
                } else {
                    if (wComp) CFRelease(wComp);
                    if (wBtn) CFRelease(wBtn);
                }
            }
        }
        CFRelease(root);

        int occluded = 0, edgeOnly = 0, leftOnly = 0;
        int onScreen = 0;
        BOOL verifiedBG = selectedNum > 0 && (!app.active || allowForeground) && !app.hidden && !allowEnterFallback &&
            visibleCount == 1 && chatWinCount == 1 &&
            resolveCGWindowNumber(dtPid,selBox,&onScreen) == selectedNum && onScreen &&
            ([mode isEqualToString:@"inspect"] || (matchedTarget && targetWinNum == selectedNum));
        BOOL directAX = scopedAX && backgroundAXReady(selBox,&sel,verifiedBG,dtPid,boundPID,
            targetWinNum>0 && matchedTarget,[mode isEqualToString:@"submit_prepared"]);
        int externalCover = 0;
        int occOwner = 0, occLayer = 0, occW = 0, occH = 0;
        if (selectedNum) {
            CFArrayRef above = CGWindowListCopyWindowInfo(kCGWindowListOptionOnScreenAboveWindow, (CGWindowID)selectedNum);
            if (!above) occluded++;
            if (above) {
                for (NSDictionary *d in (__bridge NSArray *)above) {
                    NSNumber *layer = d[(id)kCGWindowLayer];
                    int lval = layer.intValue;
                    if (lval >= 25) continue; // Ignore macOS menu bar / status bar icons
                    NSNumber *alphaN = d[(id)kCGWindowAlpha];
                    if (alphaN && alphaN.doubleValue <= 0.01) continue; // Ignore invisible overlays
                    int owner = [d[(id)kCGWindowOwnerPID] intValue];
                    if (lval != 0 && !(scopedAX && owner == dtPid && lval > 0)) continue;
                    CGRect r = CGRectZero;
                    if (!CGRectMakeWithDictionaryRepresentation((__bridge CFDictionaryRef)d[(id)kCGWindowBounds], &r)) { occluded++; continue; }
                    // Ignore DingTalk's own tiny hover tooltips/badges (e.g. sidebar hover) that do not cover composer/send button
                    if (scopedAX && owner == dtPid && lval > 0 && (r.size.width < 220 || r.size.height < 100)
                        && !CGRectIntersectsRect(r, CGRectInset(sel.composerBox, -4, -4))
                        && !CGRectIntersectsRect(r, CGRectInset(sel.sendBtnBox, -4, -4))) {
                        continue;
                    }
                    if (directAX && owner > 0 && owner != dtPid && CGRectIntersectsRect(selBox,r)) externalCover++;
                    else if (verifiedBG && owner > 0 && owner != dtPid && leftOverlapSafe(selBox,r,&sel)) leftOnly++;
                    else if (blocksSend(selBox, r, owner<=0 || owner==dtPid, &sel)) {
                        occluded++;
                        occOwner = owner; occLayer = lval; occW = (int)r.size.width; occH = (int)r.size.height;
                    }
                    else if (!CGRectIsEmpty(CGRectIntersection(selBox,r))) edgeOnly++;
                }
                CFRelease(above);
            }
        }

        int windowBound = (sel.hasChatArea && sel.foundComposer && ((targetWinNum > 0 && matchedTarget) || (targetWinNum == 0 && chatWinCount == 1))) ? 1 : 0;
        const char *inputState = "not_found";
        if (!sel.foundComposer) inputState = "not_found";
        else if (sel.imeComposing) inputState = "ime_composing";
        else if (!sel.verified) inputState = "unreadable_unknown";
        else if (sel.focused && sel.textLen > 0) inputState = "user_typing";
        else if (!sel.isEmpty) inputState = "has_unsent_text";
        else inputState = "empty_verified";

        if (scopedAX && (!directAX || occluded || (!allowForeground && app.active) || app.hidden)) {
            if (selComposer) CFRelease(selComposer);
            if (selSendBtn) CFRelease(selSendBtn);
            char dbg[320];
            snprintf(dbg, sizeof(dbg), "dax=%d,vbg=%d,occ=%d,act=%d,afg=%d,vis=%d,chat=%d,mt=%d,on=%d,cc=%d,sc=%d,ver=%d,ed=%d,en=%d,oown=%d,olyr=%d,ow=%d,oh=%d",
                     (int)directAX,(int)verifiedBG,occluded,(int)app.active,(int)allowForeground,visibleCount,chatWinCount,
                     matchedTarget,onScreen,sel.composerCount,sel.sendButtonCount,sel.verified,sel.editable,sel.enabled,
                     occOwner,occLayer,occW,occH);
            printJsonError(occluded ? "window_occluded" : "background_ax_unverified", dbg);
            return 0;
        }
        if ([mode isEqualToString:@"inspect"]) {
            NSString *normTxt = normalizeLineBreaks(selText);
            NSString *txtHash = normTxt.length ? sha256Prefix16(normTxt) : @"";
            printf("{\"ok\":true,\"mode\":\"inspect\",\"direct_ax\":%d,\"external_cover\":%d,\"left_only\":%d,\"edge_only\":%d,\"dingtalk_pid\":%d,\"active\":%d,\"minimized\":%d,\"visible_windows\":%d,\"chat_window_count\":%d,\"window_number\":%d,\"window_bound\":%d,\"occluded\":%d,\"has_chat_area\":%d,\"composer_found\":%d,\"composer_not_search_box\":%d,\"composer_editable\":%d,\"composer_enabled\":%d,\"composer_focused\":%d,\"input_box_verified\":%d,\"input_box_empty\":%d,\"input_box_len\":%d,\"input_text_hash\":\"%s\",\"ime_composing\":%d,\"input_state\":\"%s\",\"send_button_found\":%d,\"send_button_enabled\":%d}\n",(int)directAX,externalCover,leftOnly,edgeOnly,
                   dtPid, app.active ? 1 : 0, minimized, visibleCount, chatWinCount, selectedNum, windowBound, occluded,
                   sel.hasChatArea, sel.foundComposer, sel.foundComposer ? 1 : 0, sel.editable, sel.enabled, sel.focused,
                   sel.verified, sel.isEmpty, sel.textLen, txtHash.UTF8String, sel.imeComposing, inputState,
                   sel.foundSendButton, sel.sendButtonEnabled);
            if (selComposer) CFRelease(selComposer);
            if (selSendBtn) CFRelease(selSendBtn);
            return 0;
        }

        // Decode expected UTF-8 text from base64 (never logged!)
        if (!expectedB64.length) {
            if (selComposer) CFRelease(selComposer);
            if (selSendBtn) CFRelease(selSendBtn);
            printJsonError("missing_expected_text", "expected_text_b64_required");
            return 0;
        }
        NSData *decData = [[NSData alloc] initWithBase64EncodedString:expectedB64 options:0];
        NSString *expectedText = decData ? [[NSString alloc] initWithData:decData encoding:NSUTF8StringEncoding] : nil;
        if (!expectedText.length) {
            if (selComposer) CFRelease(selComposer);
            if (selSendBtn) CFRelease(selSendBtn);
            printJsonError("invalid_expected_text", "empty_or_invalid_utf8_text");
            return 0;
        }
        NSString *expectedNorm = normalizeLineBreaks(expectedText);
        NSString *expectedHash = sha256Prefix16(expectedNorm);

        // Common strict target checks before write or submit
        if (visibleCount == 0) {
            if (selComposer) CFRelease(selComposer);
            if (selSendBtn) CFRelease(selSendBtn);
            printJsonError("window_minimized", "dingtalk_window_minimized");
            return 0;
        }
        if (targetWinNum > 0 && !matchedTarget) {
            if (selComposer) CFRelease(selComposer);
            if (selSendBtn) CFRelease(selSendBtn);
            printJsonError("window_switched_or_missing", "target_window_number_not_found");
            return 0;
        }
        if (!windowBound || !selComposer) {
            if (selComposer) CFRelease(selComposer);
            if (selSendBtn) CFRelease(selSendBtn);
            printJsonError("composer_not_bound", "target_window_composer_not_uniquely_bound");
            return 0;
        }
        if (!sel.enabled) {
            CFRelease(selComposer);
            if (selSendBtn) CFRelease(selSendBtn);
            printJsonError("composer_disabled", "composer_not_enabled");
            return 0;
        }
        if (sel.imeComposing) {
            CFRelease(selComposer);
            if (selSendBtn) CFRelease(selSendBtn);
            printJsonError("ime_composing", "ime_composition_active");
            return 0;
        }

        if (occluded && ![mode isEqualToString:@"safe_clear_prepared"]) {
            CFRelease(selComposer);
            if (selSendBtn) CFRelease(selSendBtn);
            printJsonError("window_occluded", "target_obscured");
            return 0;
        }
        if ([mode isEqualToString:@"prepare_write"]) {
            if (!sel.verified) {
                CFRelease(selComposer);
                if (selSendBtn) CFRelease(selSendBtn);
                printJsonError("input_box_unverifiable", "cannot_verify_composer_empty");
                return 0;
            }
            if (!sel.isEmpty) {
                CFRelease(selComposer);
                if (selSendBtn) CFRelease(selSendBtn);
                printJsonError("input_box_not_empty", "unsent_user_draft_present");
                return 0;
            }
            // Write strictly to targeted AXTextArea attribute (no global keystrokes!)
            AXError werr = AXUIElementSetAttributeValue(selComposer, kAXValueAttribute, (__bridge CFTypeRef)expectedText);
            usleep(120000);
            NSString *rb = readComposerCurrentText(selComposer);
            NSString *rbNorm = normalizeLineBreaks(rb ?: @"");
            NSString *rbHash = rbNorm.length ? sha256Prefix16(rbNorm) : @"";
            BOOL match = (rb != nil && [rbNorm isEqualToString:expectedNorm]);
            printf("{\"ok\":%s,\"mode\":\"prepare_write\",\"code\":\"%s\",\"dingtalk_pid\":%d,\"window_number\":%d,\"ax_write_err\":%d,\"readback_match\":%d,\"expected_hash\":\"%s\",\"readback_hash\":\"%s\",\"written_len\":%lu,\"send_button_found\":%d,\"send_button_enabled\":%d}\n",
                   (werr == kAXErrorSuccess && match) ? "true" : "false",
                   (werr != kAXErrorSuccess) ? "ax_set_value_failed" : (match ? "prepared_ok" : "readback_mismatch"),
                   dtPid, selectedNum, (int)werr, match ? 1 : 0, expectedHash.UTF8String, rbHash.UTF8String,
                   (unsigned long)rbNorm.length, sel.foundSendButton, sel.sendButtonEnabled);
            CFRelease(selComposer);
            if (selSendBtn) CFRelease(selSendBtn);
            return 0;
        }

        if ([mode isEqualToString:@"safe_clear_prepared"]) {
            // P0-01 (Build 4032): ONLY restore empty composer if readback STILL matches our exact prepared text!
            // If user modified the composer, NEVER overwrite or clear!
            NSString *curTxt = readComposerCurrentText(selComposer);
            NSString *curNorm = normalizeLineBreaks(curTxt ?: @"");
            if (curTxt && [curNorm isEqualToString:expectedNorm]) {
                AXError cerr = AXUIElementSetAttributeValue(selComposer, kAXValueAttribute, (__bridge CFTypeRef)@"");
                printf("{\"ok\":%s,\"mode\":\"safe_clear_prepared\",\"code\":\"%s\",\"cleared\":%d,\"window_number\":%d}\n",
                       (cerr == kAXErrorSuccess) ? "true" : "false",
                       (cerr == kAXErrorSuccess) ? "safely_restored_empty" : "clear_ax_failed",
                       (cerr == kAXErrorSuccess) ? 1 : 0, selectedNum);
            } else {
                printf("{\"ok\":false,\"mode\":\"safe_clear_prepared\",\"code\":\"user_modified_preserved\",\"cleared\":0,\"window_number\":%d}\n", selectedNum);
            }
            CFRelease(selComposer);
            if (selSendBtn) CFRelease(selSendBtn);
            return 0;
        }

        if ([mode isEqualToString:@"submit_prepared"]) {
            NSString *curTxt = readComposerCurrentText(selComposer);
            NSString *curNorm = normalizeLineBreaks(curTxt ?: @"");
            NSString *curHash = curNorm.length ? sha256Prefix16(curNorm) : @"";
            if (!curTxt || ![curNorm isEqualToString:expectedNorm]) {
                printf("{\"ok\":false,\"mode\":\"submit_prepared\",\"code\":\"input_modified_after_write\",\"dingtalk_pid\":%d,\"window_number\":%d,\"expected_hash\":\"%s\",\"current_hash\":\"%s\"}\n",
                       dtPid, selectedNum, expectedHash.UTF8String, curHash.UTF8String);
                CFRelease(selComposer);
                if (selSendBtn) CFRelease(selSendBtn);
                return 0;
            }
            // Priority 1: Targeted AX Send Button press (works even without stealing focus if AXPress succeeds!)
            if (selSendBtn && sel.sendButtonEnabled) {
                // Hint AX focus on composer right before pressing send so DingTalk can mark the chat read when supported
                AXUIElementSetAttributeValue(selComposer, kAXFocusedAttribute, kCFBooleanTrue);
                AXError perr = AXUIElementPerformAction(selSendBtn, kAXPressAction);
                printf("{\"ok\":%s,\"mode\":\"submit_prepared\",\"code\":\"%s\",\"submit_method\":\"ax_send_button\",\"ax_err\":%d,\"dingtalk_pid\":%d,\"window_number\":%d}\n",
                       (perr == kAXErrorSuccess) ? "true" : "false",
                       (perr == kAXErrorSuccess) ? "submitted_once" : "ax_send_press_failed",
                       (int)perr, dtPid, selectedNum);
                CFRelease(selComposer);
                CFRelease(selSendBtn);
                return 0;
            }
            // Priority 2: Explicit foreground focused Return key fallback (strictly requires foreground app + focused composer!)
            if (allowEnterFallback) {
                if (!app.active) {
                    printJsonError("foreground_focus_required", "dingtalk_must_be_foreground_for_enter_fallback");
                    CFRelease(selComposer);
                    if (selSendBtn) CFRelease(selSendBtn);
                    return 0;
                }
                BOOL isFoc = [av(selComposer, kAXFocusedAttribute) boolValue];
                if (!isFoc) {
                    AXUIElementSetAttributeValue(selComposer, kAXFocusedAttribute, kCFBooleanTrue);
                    usleep(80000);
                    isFoc = [av(selComposer, kAXFocusedAttribute) boolValue];
                }
                if (!isFoc) {
                    printJsonError("composer_focus_failed", "cannot_confirm_composer_focus");
                    CFRelease(selComposer);
                    if (selSendBtn) CFRelease(selSendBtn);
                    return 0;
                }
                CGEventSourceRef src = CGEventSourceCreate(kCGEventSourceStateHIDSystemState);
                CGEventRef down = CGEventCreateKeyboardEvent(src, (CGKeyCode)36, true);
                CGEventRef up = CGEventCreateKeyboardEvent(src, (CGKeyCode)36, false);
                CGEventPostToPid(app.processIdentifier, down);
                usleep(40000);
                CGEventPostToPid(app.processIdentifier, up);
                if (down) CFRelease(down);
                if (up) CFRelease(up);
                if (src) CFRelease(src);
                printf("{\"ok\":true,\"mode\":\"submit_prepared\",\"code\":\"submitted_once\",\"submit_method\":\"focused_composer_enter\",\"dingtalk_pid\":%d,\"window_number\":%d}\n",
                       dtPid, selectedNum);
                CFRelease(selComposer);
                if (selSendBtn) CFRelease(selSendBtn);
                return 0;
            }
            printJsonError("send_button_unavailable", "no_enabled_ax_send_button_and_enter_fallback_disabled");
            CFRelease(selComposer);
            if (selSendBtn) CFRelease(selSendBtn);
            return 0;
        }

        if (selComposer) CFRelease(selComposer);
        if (selSendBtn) CFRelease(selSendBtn);
        printJsonError("unknown_mode", "unsupported_bridge_mode");
        return 0;
    }
}
#endif
