// Phase 3 Round 5 (P0-02 + P0-03): Safe DingTalk Window Inspector, Guarded Idle Session Switcher
// & Frontmost Application Restorer.
// Strict safety invariants:
// 1. NEVER sends keyboard events, NEVER presses Return/Enter, NEVER writes to or clears the input box,
//    NEVER touches the clipboard.
// 2. Distinguishes synthetic mouse clicks from genuine user activity via kCGEventKeyDown idle time,
//    mouse cursor displacement from saved warp position, and frontmost application identity.
//    NEVER allows a blind min_idle=0 bypass!
// 3. Before clicking, verifies DingTalk is frontmost, target sidebar node frame is stable, and the
//    click point is NOT occluded by any other window or dialog/popup above DingTalk.
// 4. Refuses to click when multiple sidebar rows match the same title (prevents cross-chat misclick).
// 5. --inspect is 100% read-only (zero clicks, zero focus changes, zero read-state changes).
#import <ApplicationServices/ApplicationServices.h>
#import <AppKit/AppKit.h>
#import <CommonCrypto/CommonDigest.h>
#include <math.h>
#include <stdio.h>
#include <string.h>

static NSString *sha256Hex(NSString *s){
 if(!s.length)return @"";
 NSData *d=[s dataUsingEncoding:NSUTF8StringEncoding];
 if(!d.length)return @"";
 unsigned char out[CC_SHA256_DIGEST_LENGTH];
 CC_SHA256(d.bytes,(CC_LONG)d.length,out);
 NSMutableString *hex=[NSMutableString stringWithCapacity:CC_SHA256_DIGEST_LENGTH*2];
 for(int i=0;i<CC_SHA256_DIGEST_LENGTH;i++)[hex appendFormat:@"%02x",out[i]];
 return hex;
}

static id av(AXUIElementRef e, CFStringRef a){
 CFTypeRef v=NULL;
 if(e&&AXUIElementCopyAttributeValue(e,a,&v)==kAXErrorSuccess&&v)return CFBridgingRelease(v);
 return nil;
}
static NSString *trim(NSString *s){
 if(![s isKindOfClass:NSString.class])return @"";
 return [s stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
}
static CGRect frameOf(id w){
 AXUIElementRef e=(__bridge AXUIElementRef)w;
 CGPoint p=CGPointZero;CGSize s=CGSizeZero;
 CFTypeRef pv=NULL,sv=NULL;
 if(AXUIElementCopyAttributeValue(e,kAXPositionAttribute,&pv)==kAXErrorSuccess&&pv){
  AXValueGetValue((AXValueRef)pv,kAXValueCGPointType,&p);
  CFRelease(pv);
 }
 if(AXUIElementCopyAttributeValue(e,kAXSizeAttribute,&sv)==kAXErrorSuccess&&sv){
  AXValueGetValue((AXValueRef)sv,kAXValueCGSizeType,&s);
  CFRelease(sv);
 }
 return CGRectMake(p.x,p.y,s.width,s.height);
}
static CGPoint currentMousePoint(BOOL *okOut){
 CGEventRef ev=CGEventCreate(NULL);
 if(!ev){if(okOut)*okOut=NO;return CGPointZero;}
 CGPoint pt=CGEventGetLocation(ev);
 CFRelease(ev);
 if(okOut)*okOut=YES;
 return pt;
}
// Compute true user input idle time across ALL real keyboard/mouse/scroll events,
// excluding kCGEventNull keepalives (e.g. ToDesk/remote desktop anti-sleep heartbeats).
static double realUserIdleSeconds(void){
 CGEventSourceStateID s=kCGEventSourceStateCombinedSessionState;
 double vals[]={
  CGEventSourceSecondsSinceLastEventType(s,kCGEventKeyDown),
  CGEventSourceSecondsSinceLastEventType(s,kCGEventKeyUp),
  CGEventSourceSecondsSinceLastEventType(s,kCGEventFlagsChanged),
  CGEventSourceSecondsSinceLastEventType(s,kCGEventMouseMoved),
  CGEventSourceSecondsSinceLastEventType(s,kCGEventLeftMouseDown),
  CGEventSourceSecondsSinceLastEventType(s,kCGEventRightMouseDown),
  CGEventSourceSecondsSinceLastEventType(s,kCGEventOtherMouseDown),
  CGEventSourceSecondsSinceLastEventType(s,kCGEventLeftMouseDragged),
  CGEventSourceSecondsSinceLastEventType(s,kCGEventRightMouseDragged),
  CGEventSourceSecondsSinceLastEventType(s,kCGEventScrollWheel)
 };
 double best=vals[0];
 for(int i=1;i<(int)(sizeof(vals)/sizeof(vals[0]));i++){
  if(vals[i]<best)best=vals[i];
 }
 return best;
}

// Check if any real clickable window owned by another PID covers `pt` above DingTalk.
// Uses macOS Window Server hit-testing (AXUIElementCopyElementAtPosition) to distinguish
// click-through floating overlays (layer 1..3, e.g. ChatGPT Companion HUD) from real modals/windows.
static BOOL isPointOccludedAbovePID(CGPoint pt, pid_t dtPid, NSString **occluderOut){
 CFArrayRef list=CGWindowListCopyWindowInfo(kCGWindowListOptionOnScreenOnly|kCGWindowListExcludeDesktopElements,kCGNullWindowID);
 if(!list)return NO;
 NSArray *wins=CFBridgingRelease(list);
 AXUIElementRef sysWide=NULL;
 BOOL hitTested=NO;
 pid_t hitPid=0;
 for(NSDictionary *info in wins){
  NSNumber *pidNum=info[(id)kCGWindowOwnerPID];
  NSNumber *layerNum=info[(id)kCGWindowLayer];
  NSNumber *alphaNum=info[(id)kCGWindowAlpha];
  if(!pidNum)continue;
  int layer=layerNum?layerNum.intValue:0;
  double alpha=alphaNum?alphaNum.doubleValue:1.0;
  if(alpha<0.05)continue;
  // Ignore menu bar / status items / overlays above normal floating dialogs unless they cover pt at layer 0..3
  if(layer<0||layer>3)continue;
  NSDictionary *bdict=info[(id)kCGWindowBounds];
  CGRect b=CGRectZero;
  if(!bdict||!CGRectMakeWithDictionaryRepresentation((__bridge CFDictionaryRef)bdict,&b))continue;
  if(b.size.width<10||b.size.height<10)continue;
  if(!CGRectContainsPoint(b,pt))continue;
  if(pidNum.intValue==dtPid){
   // First hit at `pt` in front-to-back order is DingTalk itself -> unoccluded!
   if(sysWide)CFRelease(sysWide);
   return NO;
  }
  NSString *owner=info[(id)kCGWindowOwnerName]?:@"other_window";
  if([owner isEqual:@"Window Server"]||[owner isEqual:@"Dock"])continue;
  // For floating/overlay layers (1..3), verify with macOS AX hit-testing whether the window
  // actually intercepts mouse clicks or is a click-through transparent companion overlay!
  if(layer>0){
   if(!hitTested){
    hitTested=YES;
    sysWide=AXUIElementCreateSystemWide();
    AXUIElementRef hitEl=NULL;
    if(sysWide&&AXUIElementCopyElementAtPosition(sysWide,(float)pt.x,(float)pt.y,&hitEl)==kAXErrorSuccess&&hitEl){
     AXUIElementGetPid(hitEl,&hitPid);
     CFRelease(hitEl);
    }
   }
   if(hitPid==dtPid){
    // Click-through overlay: Window Server delivers clicks at `pt` straight to DingTalk!
    continue;
   }
  }
  if(sysWide)CFRelease(sysWide);
  if(occluderOut)*occluderOut=owner;
  return YES;
 }
 if(sysWide)CFRelease(sysWide);
 return NO;
}

static void findHeaderTexts(AXUIElementRef node, CGRect hdrBox, int depth, int *budget, NSMutableArray *out){
 if(!node||depth>16||--*budget<0)return;
 NSString *role=av(node,kAXRoleAttribute)?:@"";
 if([role isEqual:@"AXStaticText"]||[role isEqual:@"AXTextField"]){
  NSString *v=trim(av(node,kAXValueAttribute));
  if(!v.length)v=trim(av(node,kAXTitleAttribute));
  if(v.length){
   CGRect f=frameOf((__bridge id)node);
   if(f.origin.x>=hdrBox.origin.x&&f.origin.y>=hdrBox.origin.y&&CGRectGetMaxY(f)<=CGRectGetMaxY(hdrBox)&&f.size.height>=10){
    [out addObject:@{@"text":v,@"x":@(f.origin.x),@"y":@(f.origin.y),@"h":@(f.size.height)}];
   }
  }
 }
 id kids=av(node,kAXChildrenAttribute);
 if([kids isKindOfClass:NSArray.class]){
  for(id c in (NSArray*)kids){if(*budget<=0)break;findHeaderTexts((__bridge AXUIElementRef)c,hdrBox,depth+1,budget,out);}
 }
}

static NSString *readChatHeaderTitle(AXUIElementRef win, AXUIElementRef mainWeb, CGRect wf){
 if(mainWeb){
  NSString *wt=trim(av(mainWeb,kAXTitleAttribute));
  if(wt.length&&![wt containsString:@"chatbox"])return wt;
 }
 CGRect wr=mainWeb?frameOf((__bridge id)mainWeb):CGRectMake(wf.origin.x+wf.size.width*0.32, wf.origin.y+90, wf.size.width*0.68, wf.size.height-90);
 CGRect hdrBox=CGRectMake(wr.origin.x-20, wf.origin.y+20, wr.size.width+20, fmax(90.0, wr.origin.y-wf.origin.y));
 NSMutableArray *texts=[NSMutableArray array];
 int b=1500;
 findHeaderTexts(win,hdrBox,0,&b,texts);
 NSString *best=@"";
 double bestScore=-1e9;
 for(NSDictionary *it in texts){
  NSString *t=it[@"text"];
  if(t.length<1||t.length>80)continue;
  if([t isEqual:@"钉钉"]||[t isEqual:@"搜索"]||[t hasPrefix:@"("])continue;
  double score=[it[@"h"] doubleValue]*3.0 - ([it[@"x"] doubleValue]-hdrBox.origin.x)*0.02 - ([it[@"y"] doubleValue]-hdrBox.origin.y)*0.05;
  if(score>bestScore){bestScore=score;best=t;}
 }
 return best;
}

static void inspectWindowSafety(AXUIElementRef node, int depth, int *budget, BOOL *inputFocused, BOOL *hasDraft, NSString **draftShaOut, NSUInteger *draftLenOut, BOOL *hasModal, NSMutableArray *webTitles, id *mainWebOut){
 if(depth>24||--*budget<0||!node)return;
 NSString *role=av(node,kAXRoleAttribute)?:@"";
 if([role isEqual:@"AXSheet"]||[role isEqual:@"AXDialog"]||[role isEqual:@"AXPopover"]){
  *hasModal=YES;
 }
 if([role isEqual:@"AXTextArea"]){
  id foc=av(node,kAXFocusedAttribute);
  if([foc respondsToSelector:@selector(boolValue)]&&[foc boolValue])*inputFocused=YES;
  NSString *v=trim(av(node,kAXValueAttribute));
  if(v.length>0){
   *hasDraft=YES;
   if(draftShaOut&&![*draftShaOut length])*draftShaOut=sha256Hex(v);
   if(draftLenOut&&*draftLenOut==0)*draftLenOut=v.length;
  }
  return;
 }
 if([role isEqual:@"AXWebArea"]){
  NSString *url=[av(node,kAXURLAttribute) description]?:@"";
  if([url containsString:@"chatbox.html"]||[url containsString:@"dingtalk"]||[url length]==0){
   NSString *t=trim(av(node,kAXTitleAttribute));
   [webTitles addObject:t?:@""];
   if(mainWebOut&&!*mainWebOut)*mainWebOut=(__bridge id)node;
  }
  return;
 }
 if([role isEqual:@"AXTable"]||[role isEqual:@"AXOutline"]||[role isEqual:@"AXRow"])return;
 id kids=av(node,kAXChildrenAttribute);
 if([kids isKindOfClass:NSArray.class]){
  for(id c in (NSArray*)kids){
   if(*budget<=0)break;
   inspectWindowSafety((__bridge AXUIElementRef)c,depth+1,budget,inputFocused,hasDraft,draftShaOut,draftLenOut,hasModal,webTitles,mainWebOut);
  }
 }
}

static id findSidebarScrollBar(id container){
 if(!container)return nil;
 id cur=container;
 for(int i=0;i<4&&cur;i++){
  AXUIElementRef e=(__bridge AXUIElementRef)cur;
  id vbar=av(e,kAXVerticalScrollBarAttribute);
  if(vbar)return vbar;
  cur=av(e,kAXParentAttribute);
 }
 return nil;
}

static void collectVisibleSidebarTitles(AXUIElementRef node, CGRect visibleWin, int depth, int *budget, NSMutableArray *titlesOut){
 if(depth>16||--*budget<0||!node)return;
 NSString *role=av(node,kAXRoleAttribute)?:@"";
 if([role isEqual:@"AXStaticText"]||[role isEqual:@"AXTextField"]){
  NSString *v=trim(av(node,kAXValueAttribute));
  if(!v.length)v=trim(av(node,kAXTitleAttribute));
  if(v.length){
   CGRect f=frameOf((__bridge id)node);
   if(f.size.width>=8&&f.size.height>=8&&
      f.origin.y>=visibleWin.origin.y+40&&
      CGRectGetMaxY(f)<=CGRectGetMaxY(visibleWin)-6&&
      f.origin.x>=visibleWin.origin.x&&
      CGRectGetMaxX(f)<=visibleWin.origin.x+visibleWin.size.width*0.55){
    if(![titlesOut containsObject:v])[titlesOut addObject:v];
   }
  }
 }
 id kids=av(node,kAXChildrenAttribute);
 if([kids isKindOfClass:NSArray.class]){
  for(id c in (NSArray*)kids){if(*budget<=0)break;collectVisibleSidebarTitles((__bridge AXUIElementRef)c,visibleWin,depth+1,budget,titlesOut);}
 }
}

static BOOL rowContainsExactTitle(AXUIElementRef node, NSString *wantTitle, int depth, int *budget){
 if(depth>8||--*budget<0||!node)return NO;
 NSString *role=av(node,kAXRoleAttribute)?:@"";
 if([role isEqual:@"AXStaticText"]||[role isEqual:@"AXTextField"]||[role isEqual:@"AXButton"]){
  NSString *v=trim(av(node,kAXValueAttribute));
  if(!v.length)v=trim(av(node,kAXTitleAttribute));
  if([v isEqual:wantTitle])return YES;
 }
 id kids=av(node,kAXChildrenAttribute);
 if([kids isKindOfClass:NSArray.class]){
  for(id c in (NSArray*)kids){
   if(*budget<=0)break;
   if(rowContainsExactTitle((__bridge AXUIElementRef)c,wantTitle,depth+1,budget))return YES;
  }
 }
 return NO;
}

static void findMatchingTitleNodesInContainer(AXUIElementRef node, CGRect visibleWin, NSString *wantTitle, int depth, int *budget, NSMutableArray *hitsOut){
 if(depth>16||--*budget<0||!node)return;
 NSString *role=av(node,kAXRoleAttribute)?:@"";
 if([role isEqual:@"AXStaticText"]||[role isEqual:@"AXTextField"]||[role isEqual:@"AXButton"]){
  NSString *v=trim(av(node,kAXValueAttribute));
  if(!v.length)v=trim(av(node,kAXTitleAttribute));
  if([v isEqual:wantTitle]){
   CGRect f=frameOf((__bridge id)node);
   if(f.size.width>=8&&f.size.height>=8&&
      f.origin.y>=visibleWin.origin.y+40&&
      CGRectGetMaxY(f)<=CGRectGetMaxY(visibleWin)-6&&
      f.origin.x>=visibleWin.origin.x&&
      CGRectGetMaxX(f)<=visibleWin.origin.x+visibleWin.size.width*0.55){
    BOOL dup=NO;
    for(id prev in hitsOut){
     CGRect pf=frameOf(prev);
     if(fabs(pf.origin.y-f.origin.y)<12&&fabs(pf.origin.x-f.origin.x)<12){dup=YES;break;}
    }
    if(!dup)[hitsOut addObject:(__bridge id)node];
   }
  }
 }
 // Build 4059 P0-01: On virtualized AXTable/AXOutline containers, inspect ONLY kAXVisibleRowsAttribute
 // (~14 rows instead of 80+ offscreen rows) so multi-stop sidebar scans run 5x faster and never time out!
 if(depth==0&&([role isEqual:@"AXTable"]||[role isEqual:@"AXOutline"]||[role isEqual:@"AXList"])){
  id vrows=av(node,kAXVisibleRowsAttribute);
  if([vrows isKindOfClass:NSArray.class]&&[(NSArray*)vrows count]>0){
   for(id vr in (NSArray*)vrows){
    if(*budget<=0)break;
    findMatchingTitleNodesInContainer((__bridge AXUIElementRef)vr,visibleWin,wantTitle,depth+1,budget,hitsOut);
   }
   return;
  }
 }
 id kids=av(node,kAXChildrenAttribute);
 if([kids isKindOfClass:NSArray.class]){
  for(id c in (NSArray*)kids){if(*budget<=0)break;findMatchingTitleNodesInContainer((__bridge AXUIElementRef)c,visibleWin,wantTitle,depth+1,budget,hitsOut);}
 }
}

static void findSidebarContainers(AXUIElementRef node, CGRect winFrame, int depth, int *budget, NSMutableArray *containersOut){
 if(depth>20||--*budget<0||!node)return;
 NSString *role=av(node,kAXRoleAttribute)?:@"";
 if([role isEqual:@"AXOutline"]||[role isEqual:@"AXTable"]||[role isEqual:@"AXList"]){
  CGRect f=frameOf((__bridge id)node);
  if(f.size.width>=120&&f.size.width<=520&&f.size.height>=120&&(f.origin.x-winFrame.origin.x)<winFrame.size.width*0.50){
   [containersOut addObject:(__bridge id)node];
  }
  return;
 }
 id kids=av(node,kAXChildrenAttribute);
 if([kids isKindOfClass:NSArray.class]){
  for(id c in (NSArray*)kids){if(*budget<=0)break;findSidebarContainers((__bridge AXUIElementRef)c,winFrame,depth+1,budget,containersOut);}
 }
}

static void writeJSON(NSDictionary *d){
 NSData *data=[NSJSONSerialization dataWithJSONObject:d options:0 error:nil];
 if(data){fwrite(data.bytes,1,data.length,stdout);fputc('\n',stdout);}
}

int main(int argc, const char **argv){@autoreleasepool{
 [NSApplication sharedApplication];
 [NSApp setActivationPolicy:NSApplicationActivationPolicyProhibited];
 if(!AXIsProcessTrusted()){
  writeJSON(@{@"ok":@NO,@"reason":@"accessibility_not_trusted"});
  return 2;
 }
 NSString *cmd=(argc>=2)?[NSString stringWithUTF8String:argv[1]]:@"--inspect";
 double idleSec=realUserIdleSeconds();
 double kbdIdleSec=CGEventSourceSecondsSinceLastEventType(kCGEventSourceStateCombinedSessionState,kCGEventKeyDown);
 double scrollIdleSec=CGEventSourceSecondsSinceLastEventType(kCGEventSourceStateCombinedSessionState,kCGEventScrollWheel);
 double leftClickIdle=CGEventSourceSecondsSinceLastEventType(kCGEventSourceStateCombinedSessionState,kCGEventLeftMouseDown);
 double rightClickIdle=CGEventSourceSecondsSinceLastEventType(kCGEventSourceStateCombinedSessionState,kCGEventRightMouseDown);
 double otherClickIdle=CGEventSourceSecondsSinceLastEventType(kCGEventSourceStateCombinedSessionState,kCGEventOtherMouseDown);
 double dragIdle=fmin(
  CGEventSourceSecondsSinceLastEventType(kCGEventSourceStateCombinedSessionState,kCGEventLeftMouseDragged),
  CGEventSourceSecondsSinceLastEventType(kCGEventSourceStateCombinedSessionState,kCGEventRightMouseDragged));
 double mouseClickIdle=fmin(leftClickIdle,fmin(rightClickIdle,fmin(otherClickIdle,dragIdle)));
 double mouseMoveIdle=CGEventSourceSecondsSinceLastEventType(kCGEventSourceStateCombinedSessionState,kCGEventMouseMoved);
 BOOL hasMouse=NO;
 CGPoint curMouse=currentMousePoint(&hasMouse);
 NSRunningApplication *frontApp=[[NSWorkspace sharedWorkspace] frontmostApplication];
 NSString *frontBundle=frontApp.bundleIdentifier?:@"";

 // Subcommand: --restore-app <bundle_id> <expected_x> <expected_y> <min_kbd_idle>
 if([cmd isEqual:@"--restore-app"]){
  if(argc<3){writeJSON(@{@"ok":@NO,@"reason":@"missing_bundle_id"});return 1;}
  NSString *targetBundle=trim([NSString stringWithUTF8String:argv[2]]);
  if(!targetBundle.length){writeJSON(@{@"ok":@NO,@"reason":@"empty_bundle_id"});return 0;}
  if(argc>=6){
   double ex=atof(argv[3]), ey=atof(argv[4]), minKbd=atof(argv[5]);
   if(kbdIdleSec<minKbd){
    writeJSON(@{@"ok":@NO,@"reason":@"user_keyboard_activity_detected",@"keyboard_idle_seconds":@(round(kbdIdleSec*100)/100.0)});
    return 0;
   }
   if(hasMouse&&hypot(curMouse.x-ex,curMouse.y-ey)>10.0){
    writeJSON(@{@"ok":@NO,@"reason":@"user_mouse_activity_detected",@"mouse_delta":@(round(hypot(curMouse.x-ex,curMouse.y-ey)*10)/10.0)});
    return 0;
   }
  }
  NSArray *targets=[NSRunningApplication runningApplicationsWithBundleIdentifier:targetBundle];
  if(targets.count==0){
   writeJSON(@{@"ok":@NO,@"reason":@"origin_app_no_longer_running",@"bundle_id":targetBundle});
   return 0;
  }
  NSTask *ot=[NSTask new];
  ot.executableURL=[NSURL fileURLWithPath:@"/usr/bin/open"];
  ot.arguments=@[@"-b",targetBundle];
  [ot launchAndReturnError:nil];
  [ot waitUntilExit];
  BOOL restored=NO;
  for(int w=0;w<15;w++){
   NSRunningApplication *fa=[[NSWorkspace sharedWorkspace] frontmostApplication];
   if([fa.bundleIdentifier isEqual:targetBundle]){restored=YES;break;}
   usleep(40000);
  }
  NSString *nowFront=[[NSWorkspace sharedWorkspace] frontmostApplication].bundleIdentifier?:@"";
  writeJSON(@{@"ok":@(restored),@"reason":restored?@"restored_frontmost_app":@"restore_frontmost_app_unverified",
              @"target_bundle_id":targetBundle,@"frontmost_bundle_id":nowFront});
  return 0;
 }

 NSArray *apps=[NSRunningApplication runningApplicationsWithBundleIdentifier:@"com.alibaba.DingTalkMac"];
 if(apps.count!=1){
  writeJSON(@{@"ok":@NO,@"reason":@"app_not_running",
              @"idle_seconds":@(round(idleSec*100)/100.0),
              @"keyboard_idle_seconds":@(round(kbdIdleSec*100)/100.0),
              @"frontmost_bundle_id":frontBundle});
  return 0;
 }
 NSRunningApplication *app=apps.firstObject;
 AXUIElementRef root=AXUIElementCreateApplication(app.processIdentifier);
 AXUIElementSetMessagingTimeout(root,1.2);
 id windows=av(root,kAXWindowsAttribute);
 BOOL inputFocused=NO,hasDraft=NO,hasModal=NO,hasCall=NO;
 NSString *draftSha=@"";
 NSUInteger draftLen=0;
 int visibleChatWindows=0;
 id mainWin=av(root,kAXMainWindowAttribute)?:av(root,kAXFocusedWindowAttribute);
 id mainWeb=nil;
 NSMutableArray *allWebs=[NSMutableArray array];

 if([windows isKindOfClass:NSArray.class]){
  for(id w in (NSArray*)windows){
   AXUIElementRef we=(__bridge AXUIElementRef)w;
   NSString *wt=trim(av(we,kAXTitleAttribute));
   if([wt containsString:@"语音通话"]||[wt containsString:@"视频通话"]||[wt containsString:@"通话中"]||[wt containsString:@"视频会议"]||[wt containsString:@"打开"]||[wt containsString:@"选择文件"]||[wt containsString:@"上传"]){
    hasCall=YES;
   }
   id mini=av(we,kAXMinimizedAttribute);
   if([mini respondsToSelector:@selector(boolValue)]&&[mini boolValue])continue;
   if(!mainWin)mainWin=w;
   int b=1600;
   NSMutableArray *wtitles=[NSMutableArray array];
   id wWeb=nil;
   inspectWindowSafety(we,0,&b,&inputFocused,&hasDraft,&draftSha,&draftLen,&hasModal,wtitles,&wWeb);
   if(wtitles.count){
    visibleChatWindows++;
    [allWebs addObjectsFromArray:wtitles];
    if(!mainWeb&&wWeb)mainWeb=wWeb;
   }
  }
 }
 CGRect mainWf=mainWin?frameOf(mainWin):CGRectZero;
 NSString *currentChatTitle=(mainWin?readChatHeaderTitle((__bridge AXUIElementRef)mainWin,(__bridge AXUIElementRef)mainWeb,mainWf):@"")?:@"";
 NSString *currentChatTitleSha=currentChatTitle.length?sha256Hex(currentChatTitle):@"";

 if([cmd isEqual:@"--probe-sidebar"]){
  NSString *wantTitle=(argc>=3)?trim([NSString stringWithUTF8String:argv[2]]):@"";
  NSMutableArray *containers=[NSMutableArray array];
  if(mainWin){
   int sb=2400;
   findSidebarContainers((__bridge AXUIElementRef)mainWin,mainWf,0,&sb,containers);
  }
  NSInteger bestRows=0, bestVisRows=0, offscreenHits=0, visibleHits=0;
  BOOL sbFound=NO, sbSettable=NO;
  id sbVal=nil;
  NSMutableArray *visTitles=[NSMutableArray array];
  for(id c in containers){
   AXUIElementRef ce=(__bridge AXUIElementRef)c;
   NSArray *rows=av(ce,kAXRowsAttribute);
   NSArray *vrows=av(ce,kAXVisibleRowsAttribute);
   if((NSInteger)rows.count>=bestRows){
    bestRows=(NSInteger)rows.count;
    bestVisRows=(NSInteger)vrows.count;
    id vb=findSidebarScrollBar(c);
    if(vb){
     sbFound=YES;
     Boolean isSet=false;
     AXUIElementIsAttributeSettable((__bridge AXUIElementRef)vb,kAXValueAttribute,&isSet);
     sbSettable=(BOOL)isSet;
     sbVal=av((__bridge AXUIElementRef)vb,kAXValueAttribute);
    }
   }
   int tb=1800;
   collectVisibleSidebarTitles(ce,mainWf,0,&tb,visTitles);
   if(wantTitle.length){
    NSMutableArray *m=[NSMutableArray array];
    int mb=1800;
    findMatchingTitleNodesInContainer(ce,mainWf,wantTitle,0,&mb,m);
    visibleHits+=(NSInteger)m.count;
    if([rows isKindOfClass:NSArray.class]){
     for(id r in rows){
      int rb=60;
      if(rowContainsExactTitle((__bridge AXUIElementRef)r,wantTitle,0,&rb))offscreenHits++;
     }
    }
   }
  }
  CFRelease(root);
  writeJSON(@{
   @"ok":@(mainWin!=nil),
   @"sidebar_containers":@(containers.count),
   @"total_rows":@(bestRows),
   @"visible_rows":@(bestVisRows),
   @"scrollbar_found":@(sbFound),
   @"scrollbar_settable":@(sbSettable),
   @"scrollbar_value":sbVal?:[NSNull null],
   @"visible_titles_count":@(visTitles.count),
   @"visible_matches":@(visibleHits),
   @"all_row_matches":@(offscreenHits),
   @"current_chat_title":currentChatTitle?:@"",
   @"current_chat_title_sha256":currentChatTitleSha?:@"",
   @"input_has_draft":@(hasDraft),
   @"draft_sha256":draftSha?:@"",
   @"draft_len":@(draftLen)
  });
  return 0;
 }

 if([cmd isEqual:@"--inspect"]){
  CFRelease(root);
  writeJSON(@{
   @"ok":@YES,
   @"idle_seconds":@(round(idleSec*100)/100.0),
   @"keyboard_idle_seconds":@(round(kbdIdleSec*100)/100.0),
   @"scroll_idle_seconds":@(round(scrollIdleSec*100)/100.0),
   @"mouse_click_idle_seconds":@(round(mouseClickIdle*100)/100.0),
   @"right_click_idle_seconds":@(round(rightClickIdle*100)/100.0),
   @"mouse_move_idle_seconds":@(round(mouseMoveIdle*100)/100.0),
   @"mouse_x":@(round(curMouse.x*10)/10.0),
   @"mouse_y":@(round(curMouse.y*10)/10.0),
   @"frontmost_bundle_id":frontBundle,
   @"app_active":@(app.active),
   @"app_hidden":@(app.hidden),
   @"current_chat_title":currentChatTitle?:@"",
   @"current_chat_title_sha256":currentChatTitleSha?:@"",
   @"input_focused":@(inputFocused),
   @"input_has_draft":@(hasDraft),
   @"draft_sha256":draftSha?:@"",
   @"draft_len":@(draftLen),
   @"modal_active":@(hasModal),
   @"call_or_file_dialog_active":@(hasCall),
   @"visible_chat_windows":@(visibleChatWindows),
   @"extra_chat_windows":@(MAX(0,visibleChatWindows-1)),
   @"window_frame":@[@(round(mainWf.origin.x)),@(round(mainWf.origin.y)),@(round(mainWf.size.width)),@(round(mainWf.size.height))],
   @"safe_for_idle_switch":@(!hasDraft&&!hasModal&&!hasCall&&!app.hidden&&mainWin!=nil&&mainWf.size.width>=200&&mainWf.size.height>=160&&![frontBundle isEqual:@"com.apple.loginwindow"]&&![frontBundle isEqual:@"com.apple.ScreenSaver.Engine"])
  });
  return 0;
 }

 if([cmd isEqual:@"--select-title"]){
  if(argc<3){CFRelease(root);writeJSON(@{@"ok":@NO,@"reason":@"missing_target_title"});return 1;}
  NSString *wantTitle=trim([NSString stringWithUTF8String:argv[2]]);
  double minIdle=(argc>=4)?atof(argv[3]):25.0;
  // Optional synthetic continuation guard: --after-synthetic <expected_x> <expected_y> <min_kbd_idle>
  // Build 4059 P0-02 STRICT room-bound cryptographic assistant review draft allowlist:
  // --allow-assistant-draft-binding <room_title_sha256:draft_sha256,...>
  // (Same draft text in a DIFFERENT chat, OR even a 1-character edit in the SAME chat,
  //  OR an unverified current chat title MUST strictly fail with `unsent_draft_present`!)
  BOOL afterSynthetic=NO, dryRunLocate=NO;
  double expectedX=0, expectedY=0, minKbdIdle=25.0;
  NSMutableSet *allowedDraftBindings=[NSMutableSet set];
  for(int ai=4;ai<argc;ai++){
   if(strcmp(argv[ai],"--after-synthetic")==0&&ai+3<argc){
    afterSynthetic=YES;
    expectedX=atof(argv[ai+1]);
    expectedY=atof(argv[ai+2]);
    minKbdIdle=fmax(1.0,atof(argv[ai+3]));
    ai+=3;
   }else if(strcmp(argv[ai],"--allow-assistant-draft-binding")==0&&ai+1<argc){
    NSString *csv=[NSString stringWithUTF8String:argv[ai+1]];
    for(NSString *part in [csv componentsSeparatedByString:@","]){
     NSString *p=[trim(part) lowercaseString];
     NSArray *kv=[p componentsSeparatedByString:@":"];
     if(kv.count==2&&[kv[0] length]==64&&[kv[1] length]==64){
      [allowedDraftBindings addObject:p];
     }
    }
    ai+=1;
   }else if(strcmp(argv[ai],"--allow-assistant-draft-sha256")==0&&ai+1<argc){
    // Deprecated unbound flag intentionally ignored for strict room-bound safety (Build 4059 P0-02).
    ai+=1;
   }else if(strcmp(argv[ai],"--dry-run-locate")==0){
    dryRunLocate=YES;
   }
  }
  BOOL preservedAssistantDraft=NO;
  if(hasDraft){
   NSString *curBinding=(currentChatTitleSha.length==64&&draftSha.length==64)
    ? [NSString stringWithFormat:@"%@:%@",[currentChatTitleSha lowercaseString],[draftSha lowercaseString]]
    : @"";
   if(curBinding.length==129&&[allowedDraftBindings containsObject:curBinding]){
    // Verified unmodified assistant-filled review draft strictly bound to THIS open chat room:
    // preserve it untouched in DingTalk while safely switching to Contact B!
    preservedAssistantDraft=YES;
   }else{
    CFRelease(root);
    writeJSON(@{@"ok":@NO,@"reason":@"unsent_draft_present",@"draft_len":@(draftLen),
                @"draft_room_verified":@(currentChatTitleSha.length==64)});
    return 0;
   }
  }
  if(hasModal||hasCall){CFRelease(root);writeJSON(@{@"ok":@NO,@"reason":@"modal_or_call_active"});return 0;}

  if(afterSynthetic){
   // P0-05: Distinguish our own prior click from real user keyboard / mouse / right-click / scroll / app-switch activity!
   if(kbdIdleSec<minKbdIdle){
    CFRelease(root);
    writeJSON(@{@"ok":@NO,@"reason":@"user_keyboard_activity_detected",@"keyboard_idle_seconds":@(round(kbdIdleSec*100)/100.0)});
    return 0;
   }
   if(rightClickIdle<minKbdIdle||otherClickIdle<minKbdIdle||dragIdle<minKbdIdle){
    CFRelease(root);
    writeJSON(@{@"ok":@NO,@"reason":@"user_mouse_click_detected",@"mouse_click_idle_seconds":@(round(mouseClickIdle*100)/100.0)});
    return 0;
   }
   if(hasMouse&&hypot(curMouse.x-expectedX,curMouse.y-expectedY)>10.0){
    CFRelease(root);
    writeJSON(@{@"ok":@NO,@"reason":@"user_mouse_activity_detected",@"mouse_delta":@(round(hypot(curMouse.x-expectedX,curMouse.y-expectedY)*10)/10.0)});
    return 0;
   }
   if(!app.active){
    CFRelease(root);
    writeJSON(@{@"ok":@NO,@"reason":@"user_switched_frontmost_app",@"frontmost_bundle_id":frontBundle});
    return 0;
   }
  }else{
   double reqIdle=fmax(minIdle,1.0);
   if(idleSec<reqIdle||kbdIdleSec<reqIdle){
    CFRelease(root);
    writeJSON(@{@"ok":@NO,@"reason":(app.active&&inputFocused)?@"user_typing_input_focused":@"user_not_idle",
                @"idle_seconds":@(round(idleSec*100)/100.0),@"keyboard_idle_seconds":@(round(kbdIdleSec*100)/100.0)});
    return 0;
   }
  }
  if(!mainWin){CFRelease(root);writeJSON(@{@"ok":@NO,@"reason":@"window_not_found"});return 0;}

  CGRect wf=frameOf(mainWin);
  NSMutableArray *containers=[NSMutableArray array];
  int sb=2400;
  findSidebarContainers((__bridge AXUIElementRef)mainWin,wf,0,&sb,containers);
  NSMutableArray *locatePathsTried=[NSMutableArray arrayWithObject:@"visible_sidebar"];
  NSString *locatePath=@"visible_sidebar";
  int scrollStepsUsed=0;
  NSMutableArray *matches=[NSMutableArray array];
  for(id c in containers){
   int cb=1800;
   findMatchingTitleNodesInContainer((__bridge AXUIElementRef)c,wf,wantTitle,0,&cb,matches);
  }

  // Build 4058 P0-03: Multi-path localization when target is scrolled offscreen in sidebar!
  // Path 2a: Pure AXVerticalScrollBar bounded sweep (NO keyboard, NO clipboard, zero focus steal!
  // Re-queries sidebar containers & AXVerticalScrollBar fresh on each step because DingTalk recycles virtualized AX nodes!)
  id origSbVal=nil;
  BOOL scrolledSidebar=NO;
  id (^findFreshSidebarVBar)(NSArray **) = ^id(NSArray **containersOut){
   NSMutableArray *cs=[NSMutableArray array];
   int b2=2400;
   findSidebarContainers((__bridge AXUIElementRef)mainWin,wf,0,&b2,cs);
   if(containersOut)*containersOut=cs;
   id bestC=nil; NSInteger maxR=-1;
   for(id c in cs){
    NSArray *rows=av((__bridge AXUIElementRef)c,kAXRowsAttribute);
    NSInteger rc=[rows isKindOfClass:NSArray.class]?(NSInteger)rows.count:0;
    if(rc>maxR){maxR=rc;bestC=c;}
   }
   return bestC?findSidebarScrollBar(bestC):nil;
  };
  if(matches.count==0){
   NSArray *freshCs=nil;
   id vbar0=findFreshSidebarVBar(&freshCs);
   Boolean sbSettable=false;
   if(vbar0)AXUIElementIsAttributeSettable((__bridge AXUIElementRef)vbar0,kAXValueAttribute,&sbSettable);
   if(vbar0&&sbSettable){
    [locatePathsTried addObject:@"sidebar_ax_scroll"];
    origSbVal=av((__bridge AXUIElementRef)vbar0,kAXValueAttribute);
    // Build 4059 P0-01: Dense 11-stop coverage (0.10 step -> 2x overlap on 14/70 viewport)
    // with 8.5s internal wall-clock budget so scan ALWAYS restores scrollbar & never times out!
    double stops[]={0.0, 0.10, 0.20, 0.30, 0.40, 0.50, 0.60, 0.70, 0.80, 0.90, 1.0};
    CFAbsoluteTime scanDeadline=CFAbsoluteTimeGetCurrent()+8.5;
    BOOL abortedByUser=NO;
    for(int si=0;si<(int)(sizeof(stops)/sizeof(stops[0]));si++){
     if(CFAbsoluteTimeGetCurrent()>scanDeadline)break;
     double kbdNowStep=CGEventSourceSecondsSinceLastEventType(kCGEventSourceStateCombinedSessionState,kCGEventKeyDown);
     double mMoveStep=CGEventSourceSecondsSinceLastEventType(kCGEventSourceStateCombinedSessionState,kCGEventMouseMoved);
     double mClickStep=fmin(
      CGEventSourceSecondsSinceLastEventType(kCGEventSourceStateCombinedSessionState,kCGEventLeftMouseDown),
      CGEventSourceSecondsSinceLastEventType(kCGEventSourceStateCombinedSessionState,kCGEventRightMouseDown));
     BOOL hmStep=NO; CGPoint mpStep=currentMousePoint(&hmStep);
     if(afterSynthetic){
      if(kbdNowStep<minKbdIdle||(hmStep&&hypot(mpStep.x-expectedX,mpStep.y-expectedY)>10.0)){abortedByUser=YES;break;}
     }else{
      double reqIdle=fmax(minIdle,1.0);
      // Exclude kCGEventScrollWheel during our own AXVerticalScrollBar sweep, while still strictly
      // aborting on ANY user keyboard, mouse movement, or mouse click activity!
      if(kbdNowStep<reqIdle||mMoveStep<reqIdle||mClickStep<reqIdle){abortedByUser=YES;break;}
     }
     NSArray *stepCs=nil;
     id vbar=findFreshSidebarVBar(&stepCs);
     if(!vbar){usleep(100000);vbar=findFreshSidebarVBar(&stepCs);}
     if(!vbar)break;
     NSNumber *nv=@(stops[si]);
     AXError se=AXUIElementSetAttributeValue((__bridge AXUIElementRef)vbar,kAXValueAttribute,(__bridge CFTypeRef)nv);
     if(se!=kAXErrorSuccess){
      usleep(100000);
      vbar=findFreshSidebarVBar(&stepCs);
      if(!vbar||AXUIElementSetAttributeValue((__bridge AXUIElementRef)vbar,kAXValueAttribute,(__bridge CFTypeRef)nv)!=kAXErrorSuccess)break;
     }
     scrolledSidebar=YES;
     scrollStepsUsed++;
     usleep(140000);
     // Re-query fresh containers after virtualized table re-renders
     NSArray *scanCs=nil;
     findFreshSidebarVBar(&scanCs);
     [matches removeAllObjects];
     for(id c in (scanCs?:containers)){
      int cb=1400;
      findMatchingTitleNodesInContainer((__bridge AXUIElementRef)c,wf,wantTitle,0,&cb,matches);
     }
     if(matches.count>0){
      locatePath=@"sidebar_ax_scroll";
      break;
     }
    }
    if(abortedByUser){
     if(scrolledSidebar&&origSbVal){id vr=findFreshSidebarVBar(NULL);if(vr)AXUIElementSetAttributeValue((__bridge AXUIElementRef)vr,kAXValueAttribute,(__bridge CFTypeRef)origSbVal);}
     CFRelease(root);
     writeJSON(@{@"ok":@NO,@"reason":@"user_became_active_during_sidebar_scan",@"locate_paths_tried":locatePathsTried,@"scroll_steps":@(scrollStepsUsed)});
     return 0;
    }
    if(matches.count==0&&scrolledSidebar&&origSbVal){
     id vr=findFreshSidebarVBar(NULL);
     if(vr)AXUIElementSetAttributeValue((__bridge AXUIElementRef)vr,kAXValueAttribute,(__bridge CFTypeRef)origSbVal);
    }
   }
  }

  if(matches.count==0){
   CFRelease(root);
   writeJSON(@{
    @"ok":@NO,
    @"reason":(scrollStepsUsed>0?@"target_not_found_after_sidebar_scan":@"target_row_not_visible_in_sidebar"),
    @"sidebar_containers":@(containers.count),
    @"locate_paths_tried":locatePathsTried,
    @"scroll_steps":@(scrollStepsUsed),
    @"safe_wait_reason":@"target_not_visible_waiting_natural_open"
   });
   return 0;
  }
  if(matches.count>1){
   if(scrolledSidebar&&origSbVal){id vr=findFreshSidebarVBar(NULL);if(vr)AXUIElementSetAttributeValue((__bridge AXUIElementRef)vr,kAXValueAttribute,(__bridge CFTypeRef)origSbVal);}
   CFRelease(root);
   writeJSON(@{@"ok":@NO,@"reason":@"ambiguous_duplicate_sidebar_title",@"matches":@(matches.count),@"locate_path":locatePath});
   return 0;
  }
  id hitNode=matches.firstObject;
  if(dryRunLocate){
   CGRect df=frameOf(hitNode);
   if(scrolledSidebar&&origSbVal){id vr=findFreshSidebarVBar(NULL);if(vr)AXUIElementSetAttributeValue((__bridge AXUIElementRef)vr,kAXValueAttribute,(__bridge CFTypeRef)origSbVal);}
   CFRelease(root);
   writeJSON(@{@"ok":@YES,@"dry_run":@YES,@"reason":@"located",@"locate_path":locatePath,@"locate_paths_tried":locatePathsTried,
               @"scroll_steps":@(scrollStepsUsed),@"preserved_assistant_review_draft":@(preservedAssistantDraft),
               @"frame":@[@(round(df.origin.x)),@(round(df.origin.y)),@(round(df.size.width)),@(round(df.size.height))]});
   return 0;
  }

  // Raise DingTalk via /usr/bin/open -b if needed (only for initial non-synthetic switch; afterSynthetic requires DingTalk still frontmost)
  AXError axErr=kAXErrorFailure;
  NSString *method=@"none";
  if(!app.active){
   NSTask *ot=[NSTask new];
   ot.executableURL=[NSURL fileURLWithPath:@"/usr/bin/open"];
   ot.arguments=@[@"-b",@"com.alibaba.DingTalkMac"];
   [ot launchAndReturnError:nil];
   [ot waitUntilExit];
   for(int w=0;w<15;w++){
    if(app.active)break;
    usleep(50000);
   }
   AXUIElementPerformAction((__bridge AXUIElementRef)mainWin,kAXRaiseAction);
   usleep(180000);
  }
  if(!app.active){
   CFRelease(root);
   writeJSON(@{@"ok":@NO,@"reason":@"dingtalk_not_frontmost_cannot_click_safely"});
   return 0;
  }

  // Re-verify user activity right before clicking!
  double idleNow=realUserIdleSeconds();
  double kbdNow=CGEventSourceSecondsSinceLastEventType(kCGEventSourceStateCombinedSessionState,kCGEventKeyDown);
  BOOL hasMouseNow=NO;
  CGPoint mouseNow=currentMousePoint(&hasMouseNow);
  if(afterSynthetic){
   if(kbdNow<minKbdIdle){CFRelease(root);writeJSON(@{@"ok":@NO,@"reason":@"user_keyboard_activity_before_click"});return 0;}
   if(hasMouseNow&&hypot(mouseNow.x-expectedX,mouseNow.y-expectedY)>10.0){CFRelease(root);writeJSON(@{@"ok":@NO,@"reason":@"user_mouse_activity_before_click"});return 0;}
  }else{
   double reqIdle=fmax(minIdle,1.0);
   if(idleNow<reqIdle||kbdNow<reqIdle){CFRelease(root);writeJSON(@{@"ok":@NO,@"reason":@"user_became_active_before_click"});return 0;}
  }

  // Re-read node frame twice to verify stability & check occlusion at target click point!
  CGRect rf1=frameOf(hitNode);
  usleep(35000);
  CGRect rf2=frameOf(hitNode);
  if(rf2.size.width<8||rf2.size.height<8||fabs(rf2.origin.x-rf1.origin.x)>2.5||fabs(rf2.origin.y-rf1.origin.y)>2.5){
   CFRelease(root);
   writeJSON(@{@"ok":@NO,@"reason":@"target_node_moved_before_click"});
   return 0;
  }
  // Try midpoint of title box first; if clipped on the right by a floating panel, try left-inside point of the exact title box.
  CGPoint candPts[2]={
   CGPointMake(CGRectGetMidX(rf2),CGRectGetMidY(rf2)),
   CGPointMake(rf2.origin.x+fmin(12.0,rf2.size.width*0.25),CGRectGetMidY(rf2))
  };
  CGPoint pt=candPts[0];
  NSString *occluder=nil;
  BOOL clearPointFound=NO;
  for(int ci=0;ci<2;ci++){
   NSString *occ=nil;
   if(!isPointOccludedAbovePID(candPts[ci],app.processIdentifier,&occ)){
    pt=candPts[ci];clearPointFound=YES;break;
   }
   if(!occluder&&occ)occluder=occ;
  }
  if(!clearPointFound){
   CFRelease(root);
   writeJSON(@{@"ok":@NO,@"reason":@"click_target_occluded_by_other_window",@"occluder":occluder?:@""});
   return 0;
  }

  CGPoint savedPt=mouseNow;
  BOOL hadCur=hasMouseNow;
  CGEventRef move=CGEventCreateMouseEvent(NULL,kCGEventMouseMoved,pt,kCGMouseButtonLeft);
  CGEventRef down=CGEventCreateMouseEvent(NULL,kCGEventLeftMouseDown,pt,kCGMouseButtonLeft);
  CGEventRef up=CGEventCreateMouseEvent(NULL,kCGEventLeftMouseUp,pt,kCGMouseButtonLeft);
  if(down&&up){
   if(move){CGEventPost(kCGHIDEventTap,move);usleep(25000);}
   CGEventPost(kCGHIDEventTap,down);
   usleep(55000);
   CGEventPost(kCGHIDEventTap,up);
   axErr=kAXErrorSuccess;
   method=@"mouse_click";
   if(hadCur){usleep(40000);CGWarpMouseCursorPosition(savedPt);}
  }
  if(move)CFRelease(move);
  if(down)CFRelease(down);
  if(up)CFRelease(up);

  CFRelease(root);
  if(axErr!=kAXErrorSuccess){
   writeJSON(@{@"ok":@NO,@"reason":@"ax_select_failed",@"ax_error":@(axErr)});
   return 0;
  }
  writeJSON(@{@"ok":@YES,@"reason":@"selected",@"method":method,
              @"locate_path":locatePath,
              @"locate_paths_tried":locatePathsTried,
              @"scroll_steps":@(scrollStepsUsed),
              @"preserved_assistant_review_draft":@(preservedAssistantDraft),
              @"idle_seconds":@(round(idleNow*100)/100.0),
              @"keyboard_idle_seconds":@(round(kbdNow*100)/100.0),
              @"saved_mouse_x":@(round(savedPt.x*10)/10.0),
              @"saved_mouse_y":@(round(savedPt.y*10)/10.0)});
  return 0;
 }

 CFRelease(root);
 writeJSON(@{@"ok":@NO,@"reason":@"unknown_command"});
 return 1;
}}
