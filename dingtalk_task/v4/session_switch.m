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
#include <math.h>
#include <stdio.h>
#include <string.h>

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

static void inspectWindowSafety(AXUIElementRef node, int depth, int *budget, BOOL *inputFocused, BOOL *hasDraft, BOOL *hasModal, NSMutableArray *webTitles){
 if(depth>24||--*budget<0||!node)return;
 NSString *role=av(node,kAXRoleAttribute)?:@"";
 if([role isEqual:@"AXSheet"]||[role isEqual:@"AXDialog"]||[role isEqual:@"AXPopover"]){
  *hasModal=YES;
 }
 if([role isEqual:@"AXTextArea"]){
  id foc=av(node,kAXFocusedAttribute);
  if([foc respondsToSelector:@selector(boolValue)]&&[foc boolValue])*inputFocused=YES;
  NSString *v=trim(av(node,kAXValueAttribute));
  if(v.length>0)*hasDraft=YES;
  return;
 }
 if([role isEqual:@"AXWebArea"]){
  NSString *url=[av(node,kAXURLAttribute) description]?:@"";
  if([url containsString:@"chatbox.html"]){
   NSString *t=trim(av(node,kAXTitleAttribute));
   [webTitles addObject:t?:@""];
  }
  return;
 }
 if([role isEqual:@"AXTable"]||[role isEqual:@"AXOutline"]||[role isEqual:@"AXRow"])return;
 id kids=av(node,kAXChildrenAttribute);
 if([kids isKindOfClass:NSArray.class]){
  for(id c in (NSArray*)kids){
   if(*budget<=0)break;
   inspectWindowSafety((__bridge AXUIElementRef)c,depth+1,budget,inputFocused,hasDraft,hasModal,webTitles);
  }
 }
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
 int visibleChatWindows=0;
 id mainWin=av(root,kAXMainWindowAttribute)?:av(root,kAXFocusedWindowAttribute);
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
   inspectWindowSafety(we,0,&b,&inputFocused,&hasDraft,&hasModal,wtitles);
   if(wtitles.count){visibleChatWindows++;[allWebs addObjectsFromArray:wtitles];}
  }
 }
 CGRect mainWf=mainWin?frameOf(mainWin):CGRectZero;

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
   @"input_focused":@(inputFocused),
   @"input_has_draft":@(hasDraft),
   @"modal_active":@(hasModal),
   @"call_or_file_dialog_active":@(hasCall),
   @"visible_chat_windows":@(visibleChatWindows),
   @"extra_chat_windows":@(MAX(0,visibleChatWindows-1)),
   @"window_frame":@[@(round(mainWf.origin.x)),@(round(mainWf.origin.y)),@(round(mainWf.size.width)),@(round(mainWf.size.height))],
   @"safe_for_idle_switch":@(!hasDraft&&!hasModal&&!hasCall&&!app.hidden&&mainWin!=nil)
  });
  return 0;
 }

 if([cmd isEqual:@"--select-title"]){
  if(argc<3){CFRelease(root);writeJSON(@{@"ok":@NO,@"reason":@"missing_target_title"});return 1;}
  NSString *wantTitle=trim([NSString stringWithUTF8String:argv[2]]);
  double minIdle=(argc>=4)?atof(argv[3]):25.0;
  // Optional synthetic continuation guard: --after-synthetic <expected_x> <expected_y> <min_kbd_idle>
  BOOL afterSynthetic=NO;
  double expectedX=0, expectedY=0, minKbdIdle=25.0;
  for(int ai=4;ai+3<argc;ai++){
   if(strcmp(argv[ai],"--after-synthetic")==0){
    afterSynthetic=YES;
    expectedX=atof(argv[ai+1]);
    expectedY=atof(argv[ai+2]);
    minKbdIdle=fmax(1.0,atof(argv[ai+3]));
    break;
   }
  }
  if(hasDraft){CFRelease(root);writeJSON(@{@"ok":@NO,@"reason":@"unsent_draft_present"});return 0;}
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
  NSMutableArray *matches=[NSMutableArray array];
  for(id c in containers){
   int cb=1800;
   findMatchingTitleNodesInContainer((__bridge AXUIElementRef)c,wf,wantTitle,0,&cb,matches);
  }
  if(matches.count==0){
   CFRelease(root);
   writeJSON(@{@"ok":@NO,@"reason":@"target_row_not_visible_in_sidebar",@"sidebar_containers":@(containers.count)});
   return 0;
  }
  if(matches.count>1){
   CFRelease(root);
   writeJSON(@{@"ok":@NO,@"reason":@"ambiguous_duplicate_sidebar_title",@"matches":@(matches.count)});
   return 0;
  }
  id hitNode=matches.firstObject;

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
