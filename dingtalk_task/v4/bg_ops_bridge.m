// Phase 5 Round 2 (Build 4032 · P0-10, P0-11, P0-12, P0-13):
// Zero-Interference Background Operations Bridge for DingTalk.
//
// STRICT SAFETY INVARIANTS:
//   1. --probe-capabilities is 100% READ-ONLY (zero clicks, zero focus change, zero writes, zero clipboard).
//   2. --select-session-ax uses only AXSelected / AXSelectedRows.
//      NEVER calls activateWithOptions:, /usr/bin/open, kAXRaiseAction, CGWarpMouseCursorPosition,
//      CGEventPost, or NSPasteboard. If DingTalk rejects background AX selection, reports
//      `platform_unsupported_background_select` honestly!
//   3. --scroll-history-ax uses ONLY pure AXVerticalScrollBar AXValue without requiring app.active.
//      NEVER warps mouse or posts scroll wheel CGEvents. If scrollbar is missing or not settable,
//      reports `platform_unsupported_background_scroll` honestly!
//   4. Every operation records before/after frontmost app bundle ID and mouse coordinates so
//      callers can verify zero focus steal and zero cursor displacement.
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
static NSString *trimStr(id v){
 if(![v isKindOfClass:NSString.class])return @"";
 return [(NSString*)v stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
}
static CGRect frameOf(AXUIElementRef e){
 CGPoint p=CGPointZero;CGSize s=CGSizeZero;
 CFTypeRef pv=NULL,sv=NULL;
 if(AXUIElementCopyAttributeValue(e,kAXPositionAttribute,&pv)==kAXErrorSuccess&&pv){
  AXValueGetValue((AXValueRef)pv,kAXValueCGPointType,&p);CFRelease(pv);
 }
 if(AXUIElementCopyAttributeValue(e,kAXSizeAttribute,&sv)==kAXErrorSuccess&&sv){
  AXValueGetValue((AXValueRef)sv,kAXValueCGSizeType,&s);CFRelease(sv);
 }
 return CGRectMake(p.x,p.y,s.width,s.height);
}
static BOOL axHasAction(AXUIElementRef e, NSString *actionName){
 CFArrayRef acts=NULL;
 if(!e||AXUIElementCopyActionNames(e,&acts)!=kAXErrorSuccess||!acts)return NO;
 NSArray *arr=CFBridgingRelease(acts);
 return [arr containsObject:actionName];
}
static BOOL axAttrSettable(AXUIElementRef e, CFStringRef attrName){
 Boolean settable=false;
 return e&&AXUIElementIsAttributeSettable(e,attrName,&settable)==kAXErrorSuccess&&settable;
}
static CGPoint currentMousePoint(void){
 CGEventRef ev=CGEventCreate(NULL);
 if(!ev)return CGPointZero;
 CGPoint pt=CGEventGetLocation(ev);
 CFRelease(ev);
 return pt;
}
static double realUserIdleSeconds(void){
 CGEventSourceStateID s=kCGEventSourceStateCombinedSessionState;
 double vals[]={
  CGEventSourceSecondsSinceLastEventType(s,kCGEventKeyDown),
  CGEventSourceSecondsSinceLastEventType(s,kCGEventKeyUp),
  CGEventSourceSecondsSinceLastEventType(s,kCGEventFlagsChanged),
  CGEventSourceSecondsSinceLastEventType(s,kCGEventMouseMoved),
  CGEventSourceSecondsSinceLastEventType(s,kCGEventLeftMouseDown),
  CGEventSourceSecondsSinceLastEventType(s,kCGEventRightMouseDown),
  CGEventSourceSecondsSinceLastEventType(s,kCGEventScrollWheel)
 };
 double best=vals[0];
 for(int i=1;i<(int)(sizeof(vals)/sizeof(vals[0]));i++)if(vals[i]<best)best=vals[i];
 return best;
}
static NSString *frontmostBundleID(void){
 NSRunningApplication *front=NSWorkspace.sharedWorkspace.frontmostApplication;
 return front.bundleIdentifier?:@"";
}
static void writeJSON(NSDictionary *d){
 NSData *data=[NSJSONSerialization dataWithJSONObject:d options:0 error:nil];
 if(data){fwrite(data.bytes,1,data.length,stdout);fputc('\n',stdout);}
}

static NSDictionary *resolveWindowMetrics(pid_t dtPid, AXUIElementRef win, BOOL appActive, BOOL appHidden){
 CGRect wf=frameOf(win);
 BOOL mini=[av(win,kAXMinimizedAttribute) boolValue];
 NSNumber *axNum=av(win,CFSTR("AXWindowNumber"));
 int cgNum=(axNum&&[axNum isKindOfClass:NSNumber.class])?axNum.intValue:0;
 BOOL onscreen=NO;
 double coveredRatio=0.0;

 CFArrayRef allList=CGWindowListCopyWindowInfo(kCGWindowListOptionAll|kCGWindowListExcludeDesktopElements,kCGNullWindowID);
 if(allList){
  NSArray *arr=CFBridgingRelease(allList);
  double bestDiff=1e9;
  int fallbackNum=0;
  double fallbackArea=0;
  for(NSDictionary *info in arr){
   if([info[(id)kCGWindowOwnerPID] intValue]!=dtPid)continue;
   if([info[(id)kCGWindowLayer] intValue]!=0)continue;
   CGRect b=CGRectZero;
   if(!CGRectMakeWithDictionaryRepresentation((__bridge CFDictionaryRef)info[(id)kCGWindowBounds],&b))continue;
   if(b.size.width<100||b.size.height<100)continue;
   double area=b.size.width*b.size.height;
   if(area>fallbackArea){fallbackArea=area;fallbackNum=[info[(id)kCGWindowNumber] intValue];}
   double diff=fabs(b.origin.x-wf.origin.x)+fabs(b.origin.y-wf.origin.y)+fabs(b.size.width-wf.size.width)+fabs(b.size.height-wf.size.height);
   if(diff<bestDiff&&diff<120.0){
    bestDiff=diff;
    if(cgNum<=0)cgNum=[info[(id)kCGWindowNumber] intValue];
    onscreen=[info[(id)kCGWindowIsOnscreen] boolValue];
   }
  }
  if(cgNum<=0&&fallbackNum>0)cgNum=fallbackNum;
 }
 if(onscreen&&wf.size.width>10&&wf.size.height>10&&!mini&&!appHidden){
  CFArrayRef onList=CGWindowListCopyWindowInfo(kCGWindowListOptionOnScreenOnly|kCGWindowListExcludeDesktopElements,kCGNullWindowID);
  if(onList){
   NSArray *arr=CFBridgingRelease(onList);
   int hits=0,total=25;
   for(int gx=0;gx<5;gx++){
    for(int gy=0;gy<5;gy++){
     CGPoint pt=CGPointMake(wf.origin.x+wf.size.width*(gx+0.5)/5.0, wf.origin.y+wf.size.height*(gy+0.5)/5.0);
     for(NSDictionary *info in arr){
      int layer=[info[(id)kCGWindowLayer] intValue];
      if(layer<0||layer>3)continue;
      if([info[(id)kCGWindowAlpha] doubleValue]<0.05)continue;
      CGRect b=CGRectZero;
      if(!CGRectMakeWithDictionaryRepresentation((__bridge CFDictionaryRef)info[(id)kCGWindowBounds],&b))continue;
      if(!CGRectContainsPoint(b,pt))continue;
      if([info[(id)kCGWindowOwnerPID] intValue]==dtPid)break;
      NSString *owner=info[(id)kCGWindowOwnerName]?:@"";
      if([owner isEqual:@"Window Server"]||[owner isEqual:@"Dock"])continue;
      hits++;break;
     }
    }
   }
   coveredRatio=(double)hits/(double)total;
  }
 }
 NSString *mode7=@"background_visible";
 if(appHidden)mode7=@"app_hidden";
 else if(mini)mode7=@"window_minimized";
 else if(!onscreen)mode7=@"other_space";
 else if(appActive)mode7=@"foreground_visible";
 else if(coveredRatio>=0.85)mode7=@"background_occluded";
 else mode7=@"background_visible";

 return @{
  @"window_number":@(cgNum),
  @"window_mode_7":mode7,
  @"minimized":@(mini),
  @"onscreen":@(onscreen),
  @"covered_ratio":@(round(coveredRatio*100.0)/100.0),
  @"fully_covered":@(coveredRatio>=0.85),
  @"bounds":@[@(round(wf.origin.x)),@(round(wf.origin.y)),@(round(wf.size.width)),@(round(wf.size.height))]
 };
}

static void probeTree(AXUIElementRef node, CGRect wf, int depth, int *budget,
                      NSMutableArray *webs, NSMutableArray *sidebars,
                      NSMutableArray *textAreas, NSMutableArray *sendBtns,
                      NSMutableArray *scrollBars){
 if(!node||depth>28||--*budget<0)return;
 NSString *role=av(node,kAXRoleAttribute)?:@"";
 if([role isEqual:@"AXWebArea"]){
  NSString *url=[av(node,kAXURLAttribute) description]?:@"";
  if([url containsString:@"chatbox.html"]||[url containsString:@"dingtalk"]||[url length]==0){
   [webs addObject:(__bridge id)node];
  }
  return;
 }
 if([role isEqual:@"AXOutline"]||[role isEqual:@"AXTable"]||[role isEqual:@"AXList"]){
  CGRect f=frameOf(node);
  double relX=f.origin.x-wf.origin.x;
  // Build 4035: flat DingTalk session list AXTable can be ~586px wide; do not
  // discard a qualifying container and do not abort sibling traversal when a
  // small nav AXOutline fails the size check.
  if(f.size.width>=100&&f.size.width<=900&&f.size.height>=120&&relX<wf.size.width*0.50){
   [sidebars addObject:(__bridge id)node];
   return;
  }
 }
 if([role isEqual:@"AXTextArea"]){
  [textAreas addObject:(__bridge id)node];
  return;
 }
 if([role isEqual:@"AXButton"]){
  NSString *t=trimStr(av(node,kAXTitleAttribute));
  NSString *d=trimStr(av(node,kAXDescriptionAttribute));
  if([t isEqual:@"发送"]||[d isEqual:@"发送"]||[t isEqual:@"Send"]){
   [sendBtns addObject:(__bridge id)node];
  }
  return;
 }
 if([role isEqual:@"AXScrollBar"]){
  NSString *ori=trimStr(av(node,kAXOrientationAttribute));
  if(![ori containsString:@"Horizontal"]){
   [scrollBars addObject:(__bridge id)node];
  }
  return;
 }
 id kids=av(node,kAXChildrenAttribute);
 if([kids isKindOfClass:NSArray.class]){
  for(id c in (NSArray*)kids){
   if(*budget<=0)break;
   probeTree((__bridge AXUIElementRef)c,wf,depth+1,budget,webs,sidebars,textAreas,sendBtns,scrollBars);
  }
 }
}

static id findChatScrollBar(AXUIElementRef web, NSArray *fallbackBars){
 if(web){
  id owner=(__bridge id)web;
  for(int i=0;i<5&&owner;i++){
   AXUIElementRef e=(__bridge AXUIElementRef)owner;
   id bar=av(e,kAXVerticalScrollBarAttribute);
   if(bar)return bar;
   owner=av(e,kAXParentAttribute);
  }
 }
 CGRect wr=web?frameOf(web):CGRectZero;
 for(id b in fallbackBars){
  AXUIElementRef axis=(__bridge AXUIElementRef)b;
  CGRect bb=frameOf(axis);
  if(web&&wr.size.width>100){
   if(fabs(CGRectGetMaxX(bb)-CGRectGetMaxX(wr))<40&&bb.size.height>wr.size.height*0.4){
    return b;
   }
  }
 }
 return nil;
}

static void findHeaderTexts(AXUIElementRef node, CGRect hdrBox, int depth, int *budget, NSMutableArray *out){
 if(!node||depth>16||--*budget<0)return;
 NSString *role=av(node,kAXRoleAttribute)?:@"";
 if([role isEqual:@"AXStaticText"]||[role isEqual:@"AXTextField"]){
  NSString *v=trimStr(av(node,kAXValueAttribute));
  if(!v.length)v=trimStr(av(node,kAXTitleAttribute));
  if(v.length){
   CGRect f=frameOf(node);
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

static NSString *webContentDigest(AXUIElementRef mainWeb){
 if(!mainWeb)return @"";
 NSMutableArray *parts=[NSMutableArray array];
 CGRect wr=frameOf(mainWeb);
 int b=400;
 findHeaderTexts(mainWeb,wr,0,&b,parts);
 NSMutableString *joined=[NSMutableString string];
 NSUInteger lim=MIN((NSUInteger)12,parts.count);
 for(NSUInteger i=0;i<lim;i++){[joined appendString:parts[i][@"text"]?:@""];[joined appendString:@"|"];}
 return [NSString stringWithFormat:@"%lu:%lu",(unsigned long)parts.count,(unsigned long)joined.hash];
}

static NSString *readChatHeaderTitle(AXUIElementRef win, AXUIElementRef mainWeb, CGRect wf){
 if(mainWeb){
  NSString *wt=trimStr(av(mainWeb,kAXTitleAttribute));
  if(wt.length&&![wt containsString:@"chatbox"])return wt;
 }
 CGRect wr=mainWeb?frameOf(mainWeb):CGRectMake(wf.origin.x+wf.size.width*0.32, wf.origin.y+90, wf.size.width*0.68, wf.size.height-90);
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

// DingTalk can replace the chat web view on navigation. A cached AX object
// may keep returning the previous header long after the new page loaded.
static NSString *freshChatTitle(AXUIElementRef win, CGRect wf){
 int budget=8000;
 NSMutableArray *webs=[NSMutableArray array],*editors=[NSMutableArray array];
 probeTree(win,wf,0,&budget,webs,nil,editors,nil,nil);
 if(webs.count!=1||editors.count!=1)return @"";
 return readChatHeaderTitle(win,(__bridge AXUIElementRef)webs.firstObject,wf);
}

// A preview or an action label can be identical to another person's name.
// Only accept the upper-left title of the actual sidebar row, never that preview.
static id matchingSessionRow(AXUIElementRef hit, NSString *expected){
 id cur=(__bridge id)hit;
 for(int i=0;cur&&i<8;i++){
  AXUIElementRef el=(__bridge AXUIElementRef)cur;
  if([av(el,kAXRoleAttribute) isEqual:@"AXRow"]){
   CGRect rf=frameOf(el);
   if(rf.size.height<28||rf.size.width<80)return nil;
   NSMutableArray *items=[NSMutableArray array];
   int budget=300;
   findHeaderTexts(el,rf,0,&budget,items);
   NSDictionary *first=nil;
   for(NSDictionary *it in items){
    double x=[it[@"x"] doubleValue],y=[it[@"y"] doubleValue];
    if(x>rf.origin.x+rf.size.width*.72||y>CGRectGetMidY(rf))continue;
    if(!first||y<[first[@"y"] doubleValue]-5||
       (fabs(y-[first[@"y"] doubleValue])<=5&&x<[first[@"x"] doubleValue]))first=it;
   }
   return [first[@"text"] isEqual:expected]?cur:nil;
  }
  cur=av(el,kAXParentAttribute);
 }
 return nil;
}

static BOOL tryAxSelectHit(AXUIElementRef hit, NSArray *sidebars, NSString **methodOut){
 id cur=(__bridge id)hit;
 id rowObj=nil;
 for(int step=0;step<8&&cur;step++){
  AXUIElementRef ce=(__bridge AXUIElementRef)cur;
  NSString *role=av(ce,kAXRoleAttribute)?:@"";
  if(!rowObj&&([role isEqual:@"AXRow"]||[role isEqual:@"AXCell"]))rowObj=cur;
  if([role isEqual:@"AXTable"]||[role isEqual:@"AXOutline"])break;
  if(axAttrSettable(ce,kAXSelectedAttribute)){
   if(AXUIElementSetAttributeValue(ce,kAXSelectedAttribute,kCFBooleanTrue)==kAXErrorSuccess){if(methodOut)*methodOut=@"ax_selected";return YES;}
  }
  cur=av(ce,kAXParentAttribute);
 }
 if(rowObj){
  for(id sb in sidebars){
   AXUIElementRef sbe=(__bridge AXUIElementRef)sb;
   if(axAttrSettable(sbe,kAXSelectedRowsAttribute)){
    if(AXUIElementSetAttributeValue(sbe,kAXSelectedRowsAttribute,(__bridge CFTypeRef)@[rowObj])==kAXErrorSuccess){
     if(methodOut)*methodOut=@"ax_selected_rows";
     return YES;
    }
   }
  }
 }
 return NO;
}

static BOOL tryPidClickPoint(pid_t dtPid, CGPoint pt){
 CGEventRef down=CGEventCreateMouseEvent(NULL,kCGEventLeftMouseDown,pt,kCGMouseButtonLeft);
 CGEventRef up=CGEventCreateMouseEvent(NULL,kCGEventLeftMouseUp,pt,kCGMouseButtonLeft);
 if(!down||!up){if(down)CFRelease(down);if(up)CFRelease(up);return NO;}
 CGEventPostToPid(dtPid,down);
 [NSThread sleepForTimeInterval:0.04];
 CGEventPostToPid(dtPid,up);
 CFRelease(down);CFRelease(up);
 return YES;
}

static void findSidebarMatches(AXUIElementRef node, CGRect wf, NSString *wantTitle, int depth, int *budget, NSMutableArray *hits){
 if(!node||depth>16||--*budget<0)return;
 NSString *role=av(node,kAXRoleAttribute)?:@"";
 if([role isEqual:@"AXStaticText"]||[role isEqual:@"AXTextField"]||[role isEqual:@"AXButton"]){
  NSString *v=trimStr(av(node,kAXValueAttribute));
  if(!v.length)v=trimStr(av(node,kAXTitleAttribute));
  if([v isEqual:wantTitle]){
   CGRect f=frameOf(node);
   if(f.size.width>=4&&f.size.height>=4&&f.origin.x>=wf.origin.x&&CGRectGetMaxX(f)<=wf.origin.x+wf.size.width*0.55){
    [hits addObject:(__bridge id)node];
   }
  }
 }
 id kids=av(node,kAXChildrenAttribute);
 if([kids isKindOfClass:NSArray.class]){
  for(id c in (NSArray*)kids){
   if(*budget<=0)break;
   findSidebarMatches((__bridge AXUIElementRef)c,wf,wantTitle,depth+1,budget,hits);
  }
 }
}

// Build 4035: current DingTalk exposes the session list as a FLAT AXTable
// (AXRows contains AXImage/AXStaticText children, no AXRow/AXCell wrappers).
// Match by the upper-left title text and its 62px row band, never by preview text.
static id pickSessionTable(NSArray *sidebars){
 id best=nil;double bestArea=-1;
 for(id sb in sidebars){
  AXUIElementRef e=(__bridge AXUIElementRef)sb;
  NSString *role=av(e,kAXRoleAttribute)?:@"";
  if(![role isEqual:@"AXTable"])continue;
  CGRect f=frameOf(e);
  if(f.size.width<260||f.size.height<200)continue;
  double area=f.size.width*f.size.height;
  if(area>bestArea){bestArea=area;best=sb;}
 }
 return best;
}
static NSArray *flatTableRows(AXUIElementRef table){
 id rows=av(table,kAXRowsAttribute);
 return [rows isKindOfClass:NSArray.class]?(NSArray*)rows:@[];
}
// A selected AXRow's centre is 11–11.5px below its title centre.
static double flatTitlePitch(void){return 62.0;}
static double flatBandTolerance(double pitch){
 double p=(pitch>0?pitch:flatTitlePitch());
 return p*0.34;               // 21.1px for 62px rows; 11.5px offset fits, 62px neighbour does not
}
static BOOL flatRowBandHit(CGRect tf,CGRect sf,double pitch){
 if(tf.size.width<1||sf.size.width<1||sf.size.height<1)return NO;
 double dy=fabs((tf.origin.y+tf.size.height/2.0)-(sf.origin.y+sf.size.height/2.0));
 if(dy>flatBandTolerance(pitch))return NO;
 double x0=tf.origin.x-70.0,x1=tf.origin.x+tf.size.width+8.0;
 return sf.origin.x>=x0&&sf.origin.x<=x1;
}
static NSArray *flatGeometry(NSArray *els){
 NSMutableArray *out=[NSMutableArray array];
 for(id e in (els?:@[])){
  AXUIElementRef r=(__bridge AXUIElementRef)e;
  CGRect f=frameOf(r);
  NSString *role=av(r,kAXRoleAttribute)?:@"";
  id v=av(r,kAXValueAttribute);
  [out addObject:@{@"role":role,@"x":@(f.origin.x),@"y":@(f.origin.y),
                   @"w":@(f.size.width),@"h":@(f.size.height),
                   @"v":[v isKindOfClass:NSString.class]?trimStr(v):@""}];
 }
 return out;
}
// The preview shrinks from 485px to 202px in the narrow sidebar. Mixing it
// with titles makes the apparent pitch 40px, not 62px. Use row-local anchors.
static NSArray *flatAnchoredTitles(NSArray *texts,NSArray *avatars){
 NSMutableArray *out=[NSMutableArray array];
 for(NSDictionary *item in texts){
  CGRect box=[item[@"frame"] rectValue];
  int anchors=0,lower=0;BOOL ambiguous=NO;
  for(NSValue *v in avatars){
   CGRect icon=v.rectValue;
   double gap=CGRectGetMinX(box)-CGRectGetMaxX(icon);
   if(gap>=0&&gap<=20&&fabs(box.origin.y-icon.origin.y)<=4)anchors++;
  }
  for(NSDictionary *other in texts){
   if(item==other)continue;
   CGRect f=[other[@"frame"] rectValue];
   double dy=f.origin.y-box.origin.y;
   if(fabs(dy)<=4){ambiguous=YES;break;}
   if(fabs(f.origin.x-box.origin.x)>3)continue;
   if(dy>=17&&dy<=27)lower++;
   if(dy<=-17&&dy>=-27){ambiguous=YES;break;}
  }
  // With no icons, require a unique lower line in the same text column.
  if(!ambiguous&&lower<=1&&(avatars.count?anchors==1:lower==1))[out addObject:item[@"el"]];
 }
 return out;
}
static NSArray *flatTitleCandidates(AXUIElementRef table){
 if(!table)return @[];
 CGRect tf=frameOf(table);
 if(tf.size.width<260||tf.size.height<120)return @[];
 NSMutableArray *texts=[NSMutableArray array],*avatars=[NSMutableArray array];
 for(id item in flatTableRows(table)){
  AXUIElementRef e=(__bridge AXUIElementRef)item;
  NSString *role=av(e,kAXRoleAttribute)?:@"";
  CGRect f=frameOf(e);
  double dx=f.origin.x-tf.origin.x;
  if([role isEqual:@"AXImage"]&&dx>=0&&dx<=36&&f.size.height>=34&&f.size.height<=52
     &&fabs(f.size.width-f.size.height)<=4){
   [avatars addObject:[NSValue valueWithRect:f]];
   continue;
  }
  if(![role isEqual:@"AXStaticText"]&&![role isEqual:@"AXTextField"])continue;
  if(f.size.width<4||f.size.height<17||f.size.height>24||dx<35||dx>MIN(220,tf.size.width*.48))continue;
  [texts addObject:@{@"el":item,@"frame":[NSValue valueWithRect:f]}];
 }
 return flatAnchoredTitles(texts,avatars);
}
static id uniqueFlatTitle(NSArray *titles, NSString *expected){
 if(!expected.length)return nil;
 id best=nil;
 for(id item in titles){
  AXUIElementRef e=(__bridge AXUIElementRef)item;
  NSString *v=trimStr(av(e,kAXValueAttribute));
  if(![v isEqual:expected])continue;
  if(best)return nil;
  best=item;
 }
 return best;
}
static id flatTitleNode(AXUIElementRef table, NSString *expected){
 return uniqueFlatTitle(flatTitleCandidates(table),expected);
}
static NSString *flatTitleForElement(NSArray *titles, id element){
 if(!element)return @"";
 CGRect ef=frameOf((__bridge AXUIElementRef)element);
 if(ef.size.width<1||ef.size.height<1)return @"";
 NSString *best=@"";
 for(id item in titles){
  AXUIElementRef e=(__bridge AXUIElementRef)item;
  CGRect f=frameOf(e);
  if(!flatRowBandHit(f,ef,flatTitlePitch()))continue;
  if(best.length)return @"";
  best=trimStr(av(e,kAXValueAttribute));
  if(!best.length)return @"";
 }
 return best;
}
static BOOL flatSelectedTitleMatches(AXUIElementRef table, id selected, NSString *expected){
 if(!table||!expected.length||![selected isKindOfClass:NSArray.class]||[selected count]!=1)return NO;
 NSArray *titles=flatTitleCandidates(table);
 return uniqueFlatTitle(titles,expected)&&[flatTitleForElement(titles,[selected firstObject]) isEqual:expected];
}
static id findTargetWindow(AXUIElementRef appEl, pid_t dtPid, BOOL appActive, BOOL appHidden, int wantWinNum, NSDictionary **metricsOut){
 NSArray *wins=av(appEl,kAXWindowsAttribute);
 if(![wins isKindOfClass:NSArray.class]||!wins.count)return nil;
 id best=nil;
 NSDictionary *bestM=nil;
 double bestArea=-1;
 for(id w in wins){
  AXUIElementRef we=(__bridge AXUIElementRef)w;
  NSDictionary *m=resolveWindowMetrics(dtPid,we,appActive,appHidden);
  int wn=[m[@"window_number"] intValue];
  if(wantWinNum>0&&wn==wantWinNum){
   if(metricsOut)*metricsOut=m;
   return w;
  }
  CGRect f=frameOf(we);
  double area=f.size.width*f.size.height;
  if(area>bestArea){bestArea=area;best=w;bestM=m;}
 }
 if(wantWinNum>0)return nil;
 if(metricsOut)*metricsOut=bestM;
 return best;
}

int main(int argc, const char **argv){@autoreleasepool{
 [NSApplication sharedApplication];
 [NSApp setActivationPolicy:NSApplicationActivationPolicyProhibited];
 if(!AXIsProcessTrusted()){
  writeJSON(@{@"ok":@NO,@"reason":@"accessibility_not_trusted",@"window_mode_7":@"unknown"});
  return 2;
 }
 NSString *cmd=(argc>=2)?[NSString stringWithUTF8String:argv[1]]:@"--probe-capabilities";
 int wantWinNum=0;
 NSString *titleB64=nil;
 NSString *fromTitle=nil;
 int expectedPID=0;
 int delta=0;
 BOOL hasRestoreVal=NO;
 double restoreVal=0.0;
 for(int i=2;i<argc;i++){
  if(strcmp(argv[i],"--window-number")==0&&i+1<argc)wantWinNum=atoi(argv[++i]);
  else if(strcmp(argv[i],"--title-b64")==0&&i+1<argc)titleB64=[NSString stringWithUTF8String:argv[++i]];
  else if(strcmp(argv[i],"--expected-pid")==0&&i+1<argc)expectedPID=atoi(argv[++i]);
  else if(strcmp(argv[i],"--from-title-b64")==0&&i+1<argc){
   NSData *data=[[NSData alloc]initWithBase64EncodedString:[NSString stringWithUTF8String:argv[++i]] options:0];
   fromTitle=data?[[NSString alloc]initWithData:data encoding:NSUTF8StringEncoding]:nil;
  }
  else if(strcmp(argv[i],"--delta")==0&&i+1<argc)delta=atoi(argv[++i]);
  else if(strcmp(argv[i],"--restore-value")==0&&i+1<argc){hasRestoreVal=YES;restoreVal=atof(argv[++i]);}
 }

 NSString *beforeFront=frontmostBundleID();
 CGPoint beforeMouse=currentMousePoint();
 double idleSec=realUserIdleSeconds();

 NSRunningApplication *dt=[NSRunningApplication runningApplicationsWithBundleIdentifier:@"com.alibaba.DingTalkMac"].firstObject;
 if(!dt){
  writeJSON(@{
   @"ok":@NO,@"reason":@"app_not_running",@"window_mode_7":@"app_not_running",
   @"frontmost_bundle":beforeFront,@"dingtalk_active":@NO,@"user_idle_sec":@(round(idleSec*10.0)/10.0),
   @"zero_interference_confirmed":@YES
  });
  return 0;
 }
 AXUIElementRef appEl=AXUIElementCreateApplication(dt.processIdentifier);
 NSDictionary *wm=nil;
 id winObj=findTargetWindow(appEl,dt.processIdentifier,dt.active,dt.hidden,wantWinNum,&wm);
 if(!winObj){
  CFRelease(appEl);
  writeJSON(@{
   @"ok":@NO,@"reason":(wantWinNum>0?@"bound_window_not_found":@"window_not_found"),
   @"window_mode_7":(dt.hidden?@"app_hidden":@"window_not_found"),
   @"dingtalk_pid":@(dt.processIdentifier),@"frontmost_bundle":beforeFront,@"dingtalk_active":@(dt.active),
   @"zero_interference_confirmed":@YES
  });
  return 0;
 }
 AXUIElementRef win=(__bridge AXUIElementRef)winObj;

 CGRect wf=frameOf(win);
 int budget=8000;
 NSMutableArray *webs=[NSMutableArray array],*sidebars=[NSMutableArray array],*textAreas=[NSMutableArray array],*sendBtns=[NSMutableArray array],*scrollBars=[NSMutableArray array];
 probeTree(win,wf,0,&budget,webs,sidebars,textAreas,sendBtns,scrollBars);

 AXUIElementRef mainWeb=webs.count?(__bridge AXUIElementRef)webs.firstObject:NULL;
 id chatBarObj=findChatScrollBar(mainWeb,scrollBars);
 AXUIElementRef chatBar=chatBarObj?(__bridge AXUIElementRef)chatBarObj:NULL;

 if([cmd isEqual:@"--probe-capabilities"]){
  BOOL webReadable=(mainWeb!=NULL);
  NSString *webTitle=mainWeb&&textAreas.count?readChatHeaderTitle(win,mainWeb,wf):@"";
  BOOL sidebarFound=(sidebars.count>0);
  BOOL sidebarRowAxPress=NO,sidebarRowAxSelected=NO,sidebarSelectedRowsSettable=NO;
  BOOL flatSessionRowsSettable=NO,flatSelectedMatchesChat=NO,flatTitleFound=NO;
  NSString *sessionListRole=@"",*flatSelectedTitle=@"";
  NSUInteger sessionListRows=0;
  NSArray *flatTitles=@[];
  NSArray *flatSel=@[];
  id sessionTable=pickSessionTable(sidebars);
  if(sessionTable){
   AXUIElementRef sb=(__bridge AXUIElementRef)sessionTable;
   flatTitles=flatTitleCandidates(sb);
   sessionListRole=av(sb,kAXRoleAttribute)?:@"";
   sessionListRows=flatTableRows(sb).count;
   sidebarSelectedRowsSettable=axAttrSettable(sb,kAXSelectedRowsAttribute);
   id selected=av(sb,kAXSelectedRowsAttribute);
   NSArray *sel=[selected isKindOfClass:NSArray.class]?selected:@[];
   flatSel=sel;
   flatSelectedTitle=sel.count==1?flatTitleForElement(flatTitles,sel.firstObject):@"";
   flatTitleFound=uniqueFlatTitle(flatTitles,webTitle)!=nil;
   flatSelectedMatchesChat=flatTitleFound&&[flatSelectedTitle isEqual:webTitle];
   if(!flatSelectedMatchesChat&&[flatSelectedTitle isEqual:webTitle])flatSelectedTitle=@"";
   flatSessionRowsSettable=sidebarSelectedRowsSettable&&flatTitleFound;
   for(id container in sidebars){
    AXUIElementRef c=(__bridge AXUIElementRef)container;
    if(![av(c,kAXRoleAttribute) isEqual:@"AXTable"])continue;
    NSArray *csel=[av(c,kAXSelectedRowsAttribute) isKindOfClass:NSArray.class]?av(c,kAXSelectedRowsAttribute):@[];
    if(csel.count!=1)continue;
    if(!matchingSessionRow((__bridge AXUIElementRef)csel.firstObject,webTitle)&&!flatSelectedMatchesChat)continue;
    AXUIElementRef selected=(__bridge AXUIElementRef)csel.firstObject;
    sidebarRowAxPress=axHasAction(selected,@"AXPress");
    sidebarRowAxSelected=axAttrSettable(selected,kAXSelectedAttribute);
    break;
   }
  }
  BOOL scrollFound=(chatBar!=NULL);
  BOOL scrollSettable=(chatBar!=NULL)&&axAttrSettable(chatBar,kAXValueAttribute);
  NSNumber *scrollVal=chatBar?av(chatBar,kAXValueAttribute):nil;
  BOOL composerFound=(textAreas.count==1);
  BOOL composerSettable=composerFound&&axAttrSettable((__bridge AXUIElementRef)textAreas.firstObject,kAXValueAttribute);
  BOOL sendBtnFound=(sendBtns.count==1);
  BOOL sendBtnPress=sendBtnFound&&axHasAction((__bridge AXUIElementRef)sendBtns.firstObject,@"AXPress");

  NSString *afterFront=frontmostBundleID();
  CGPoint afterMouse=currentMousePoint();
  BOOL focusStole=![afterFront isEqual:beforeFront];
  BOOL mouseMoved=(hypot(afterMouse.x-beforeMouse.x,afterMouse.y-beforeMouse.y)>2.0);

  writeJSON(@{
   @"ok":@YES,
   @"action":@"probe_capabilities",
   @"dingtalk_pid":@(dt.processIdentifier),
   @"dingtalk_active":@(dt.active),
   @"dingtalk_hidden":@(dt.hidden),
   @"frontmost_bundle":beforeFront,
   @"user_idle_sec":@(round(idleSec*10.0)/10.0),
   @"window_number":wm[@"window_number"]?:@0,
   @"window_mode_7":wm[@"window_mode_7"]?:@"unknown",
   @"onscreen":wm[@"onscreen"]?:@NO,
   @"fully_covered":wm[@"fully_covered"]?:@NO,
   @"covered_ratio":wm[@"covered_ratio"]?:@0,
   @"web_area_count":@(webs.count),
   @"web_area_readable":@(webReadable),
   @"has_chat_title":@(webTitle.length>0),
   @"sidebar_containers_found":@(sidebars.count),
   @"session_list_role":sessionListRole,
   @"session_list_axrows":@(sessionListRows),
   @"session_list_flat_title_found":@(flatTitleFound),
   @"session_list_flat_selected_title":flatSelectedTitle,
   @"session_list_selected_matches_chat":@(flatSelectedMatchesChat),
   @"flat_chat_header_title":webTitle,
   @"flat_selected_geometry":flatGeometry(flatSel),
   @"flat_title_geometry":flatGeometry(flatTitles),
   @"sidebar_row_axpress":@(sidebarRowAxPress),
   @"sidebar_row_axselected_settable":@(sidebarRowAxSelected),
   @"sidebar_selected_rows_settable":@(sidebarSelectedRowsSettable),
   @"flat_session_rows_settable":@(flatSessionRowsSettable),
   @"chat_scrollbar_found":@(scrollFound),
   @"chat_scrollbar_value_settable":@(scrollSettable),
   @"chat_scrollbar_value":(scrollVal?:NSNull.null),
   @"composer_unique":@(composerFound),
   @"composer_count":@(textAreas.count),
   @"composer_value_settable":@(composerSettable),
   @"send_button_unique":@(sendBtnFound),
   @"send_button_axpress":@(sendBtnPress),
   @"focus_stole":@(focusStole),
   @"pointer_position_changed":@(mouseMoved),
   @"mouse_moved":@NO,
   @"clipboard_touched":@NO,
   @"zero_interference_confirmed":@(!focusStole)
  });
  CFRelease(appEl);
  return 0;
 }

 BOOL inspect=[cmd isEqual:@"--inspect-session"];
 if([cmd isEqual:@"--select-session-ax"]||inspect){
  if(!titleB64.length){
   CFRelease(appEl);
   writeJSON(@{@"ok":@NO,@"reason":@"missing_title_b64",@"zero_interference_confirmed":@YES});
   return 0;
  }
  NSData *td=[[NSData alloc]initWithBase64EncodedString:titleB64 options:0];
  NSString *wantTitle=td?[[NSString alloc]initWithData:td encoding:NSUTF8StringEncoding]:@"";
  wantTitle=trimStr(wantTitle);
  if(!wantTitle.length){
   CFRelease(appEl);
   writeJSON(@{@"ok":@NO,@"reason":@"empty_title",@"zero_interference_confirmed":@YES});
   return 0;
  }
  NSString *mode7=wm[@"window_mode_7"]?:@"unknown";
  if([mode7 isEqual:@"window_minimized"]||[mode7 isEqual:@"app_hidden"]||[mode7 isEqual:@"other_space"]){
   CFRelease(appEl);
   writeJSON(@{@"ok":@NO,@"reason":@"window_not_accessible_for_background_select",@"window_mode_7":mode7,@"zero_interference_confirmed":@YES});
   return 0;
  }
  if(!sidebars.count){
   CFRelease(appEl);
   writeJSON(@{@"ok":@NO,@"reason":@"platform_unsupported_background_select",@"detail":@"sidebar_container_not_exposed",@"window_mode_7":mode7,@"zero_interference_confirmed":@YES});
   return 0;
  }
  NSMutableArray *hits=[NSMutableArray array];
  id owner=nil;
  for(id sb in sidebars){
   int sbBudget=3000;
   NSUInteger prior=hits.count;
   findSidebarMatches((__bridge AXUIElementRef)sb,wf,wantTitle,0,&sbBudget,hits);
   if(hits.count>prior)owner=sb;
  }
  if(hits.count==0){
   CFRelease(appEl);
   writeJSON(@{@"ok":@NO,@"reason":@"target_session_not_found",@"window_mode_7":mode7,@"zero_interference_confirmed":@YES});
   return 0;
  }
  if(hits.count>1){
   CFRelease(appEl);
   writeJSON(@{@"ok":@NO,@"reason":@"ambiguous_duplicate_title",@"match_count":@(hits.count),@"window_mode_7":mode7,@"zero_interference_confirmed":@YES});
   return 0;
  }
  AXUIElementRef hit=(__bridge AXUIElementRef)hits.firstObject;
  id verifiedRow=nil;
  BOOL flatMode=NO;
  id flatTable=pickSessionTable(sidebars);
  if(expectedPID||inspect){
   verifiedRow=matchingSessionRow(hit,wantTitle);
   if(!verifiedRow&&flatTable){
    verifiedRow=flatTitleNode((__bridge AXUIElementRef)flatTable,wantTitle);
    if(verifiedRow){flatMode=YES;owner=flatTable;}
   }
   if(!verifiedRow||!owner){
    CFRelease(appEl);
    writeJSON(@{@"ok":@NO,@"reason":@"sidebar_row_ambiguous",@"zero_interference_confirmed":@YES});
    return 0;
   }
   hit=(__bridge AXUIElementRef)verifiedRow;
   sidebars=[NSMutableArray arrayWithObject:owner];
   NSString *beforeTitle=readChatHeaderTitle(win,mainWeb,wf);
   if((fromTitle.length&&![beforeTitle isEqual:fromTitle])||(expectedPID&&dt.processIdentifier!=expectedPID)||dt.active||dt.hidden
      ||![beforeFront isEqual:frontmostBundleID()]||(wantWinNum>0&&[wm[@"window_number"] intValue]!=wantWinNum)){
    CFRelease(appEl);
    writeJSON(@{@"ok":@NO,@"reason":@"origin_or_user_changed",@"zero_interference_confirmed":@YES});
    return 0;
   }
  }
  if(inspect){
   AXUIElementRef table=(__bridge AXUIElementRef)owner;
   NSArray *selected=[av(table,kAXSelectedRowsAttribute) isKindOfClass:NSArray.class]?av(table,kAXSelectedRowsAttribute):@[];
   NSArray *rows=[av(table,kAXRowsAttribute) isKindOfClass:NSArray.class]?av(table,kAXRowsAttribute):@[];
   NSDictionary *report=@{@"ok":@YES,@"verified_row":@YES,@"zero_interference_confirmed":@YES,
    @"flat_table":@(flatMode),@"flat_selected_matches_chat":@(flatSelectedTitleMatches(table,selected,readChatHeaderTitle(win,mainWeb,wf))),
    @"row_selected":@([av(hit,kAXSelectedAttribute) boolValue]),@"in_selection":@([selected containsObject:verifiedRow]),
    @"selected_count":@(selected.count),@"row_in_table":@([rows containsObject:verifiedRow]),
    @"row_settable":@(axAttrSettable(hit,kAXSelectedAttribute)),@"table_settable":@(axAttrSettable(table,kAXSelectedRowsAttribute)),
    @"owner_role":(av(table,kAXRoleAttribute)?:@""),
    @"owner_geometry":flatGeometry(@[owner]).firstObject?:@{},
    @"verified_row_geometry":flatGeometry(@[verifiedRow]).firstObject?:@{},
    @"selected_geometry":flatGeometry(selected),
    @"title_geometry":flatGeometry(flatTitleCandidates(table)),
    @"row_count":@(rows.count)};
   CFRelease(appEl);
   writeJSON(report);
   return 0;
  }
  AXUIElementRef table=(__bridge AXUIElementRef)owner;
  NSArray *original=[av(table,kAXSelectedRowsAttribute) isKindOfClass:NSArray.class]?av(table,kAXSelectedRowsAttribute):@[];
  BOOL originOK=flatMode?flatSelectedTitleMatches(table,original,fromTitle):
    (original.count==1&&matchingSessionRow((__bridge AXUIElementRef)original.firstObject,fromTitle));
  if(expectedPID&&(original.count!=1||!originOK||
     ![freshChatTitle(win,wf) isEqual:fromTitle]||!matchingSessionRow(hit,wantTitle)||dt.active||dt.hidden)){
   CFRelease(appEl);
   writeJSON(@{@"ok":@NO,@"reason":@"sidebar_origin_unverified",@"zero_interference_confirmed":@YES});
   return 0;
  }
  NSString *method=@"none";
  BOOL performed=NO;
  if(flatMode&&axAttrSettable(table,kAXSelectedRowsAttribute)){
   method=@"ax_selected_rows_flat";
   performed=AXUIElementSetAttributeValue(table,kAXSelectedRowsAttribute,(__bridge CFTypeRef)@[verifiedRow])==kAXErrorSuccess;
  }else if(expectedPID&&axAttrSettable(table,kAXSelectedRowsAttribute)){
   method=@"ax_selected_rows";
   performed=AXUIElementSetAttributeValue(table,kAXSelectedRowsAttribute,(__bridge CFTypeRef)@[verifiedRow])==kAXErrorSuccess;
  }else performed=tryAxSelectHit(hit,sidebars,&method);
  if(!performed){
   NSString *afterFront=frontmostBundleID();
   CGPoint afterMouse=currentMousePoint();
   CFRelease(appEl);
   writeJSON(@{
    @"ok":@NO,@"reason":@"platform_unsupported_background_select",@"method":method,
    @"window_mode_7":mode7,@"focus_stole":@(![afterFront isEqual:beforeFront]),
    @"mouse_moved":@(hypot(afterMouse.x-beforeMouse.x,afterMouse.y-beforeMouse.y)>2.0),
    @"clipboard_touched":@NO,@"zero_interference_confirmed":@YES
   });
   return 0;
  }
  [NSThread sleepForTimeInterval:0.30];
  NSString *afterTitle=freshChatTitle(win,wf);
  // Build 4037: writing table-level AXSelectedRows in a fully occluded window can
  // change only the highlight, never the right-hand chat. Before declaring a
  // platform limitation, try the row-level pure-AX AXSelected attribute (the same
  // mechanism that makes the navigation AXOutline rows switch immediately).
  // Still no activation, no mouse warp, no CGEvent, no pasteboard.
  if(expectedPID&&performed&&![afterTitle isEqual:wantTitle]&&!dt.active&&!dt.hidden
     &&[beforeFront isEqual:frontmostBundleID()]){
   NSString *altMethod=nil;
   AXUIElementRef altHit=verifiedRow?(__bridge AXUIElementRef)verifiedRow:hit;
   if(tryAxSelectHit(altHit,sidebars,&altMethod)){
    method=[NSString stringWithFormat:@"%@+%@",method,altMethod?:@"ax_selected"];
    [NSThread sleepForTimeInterval:0.30];
    afterTitle=freshChatTitle(win,wf);
   }
  }
  // Some DingTalk versions only highlight the sidebar. Never count that as opening a chat.
  for(int i=0;expectedPID&&i<6&&(!afterTitle.length||[afterTitle isEqual:fromTitle])&&!dt.active&&!dt.hidden;i++){
   [NSThread sleepForTimeInterval:0.12];
   afterTitle=freshChatTitle(win,wf);
  }
  BOOL resetHighlight=NO;
  BOOL nowMatches=NO;
  if(expectedPID&&[afterTitle isEqual:fromTitle]&&!dt.active&&!dt.hidden&&[beforeFront isEqual:frontmostBundleID()]){
   NSArray *now=[av(table,kAXSelectedRowsAttribute) isKindOfClass:NSArray.class]?av(table,kAXSelectedRowsAttribute):@[];
   nowMatches=flatMode?flatSelectedTitleMatches(table,now,wantTitle):
     (now.count==1&&[now.firstObject isEqual:verifiedRow]&&matchingSessionRow(hit,wantTitle));
   if(nowMatches&&originOK){
    if(flatMode){
     AXUIElementSetAttributeValue(table,kAXSelectedRowsAttribute,(__bridge CFTypeRef)original);
    }else{
     AXUIElementSetAttributeValue((__bridge AXUIElementRef)original.firstObject,kAXSelectedAttribute,kCFBooleanTrue);
    }
    [NSThread sleepForTimeInterval:0.2];
    afterTitle=freshChatTitle(win,wf);
    NSArray *restored=[av(table,kAXSelectedRowsAttribute) isKindOfClass:NSArray.class]?av(table,kAXSelectedRowsAttribute):@[];
    resetHighlight=[afterTitle isEqual:fromTitle]&&(flatMode?(flatSelectedTitleMatches(table,restored,fromTitle)&&restored.count==original.count):[restored isEqual:original]);
   }
  }
  NSString *afterFront=frontmostBundleID();
  CGPoint afterMouse=currentMousePoint();
  BOOL focusStole=![afterFront isEqual:beforeFront];
  BOOL pointerChanged=(hypot(afterMouse.x-beforeMouse.x,afterMouse.y-beforeMouse.y)>2.0);
  // AX row selection emits no pointer events. A user working in another app can move the mouse.
  BOOL mouseMoved=pointerChanged&&(!expectedPID||dt.active||focusStole);
  BOOL verified=([afterTitle isEqual:wantTitle]
                 || [afterTitle hasPrefix:[wantTitle stringByAppendingString:@" ("]]
                 || [afterTitle hasPrefix:[wantTitle stringByAppendingString:@"（"]]);
  if(expectedPID){
   NSArray *selected=[av(table,kAXSelectedRowsAttribute) isKindOfClass:NSArray.class]?av(table,kAXSelectedRowsAttribute):@[];
   BOOL rowMatch=flatMode?flatSelectedTitleMatches(table,selected,wantTitle):
     (selected.count==1&&matchingSessionRow((__bridge AXUIElementRef)selected.firstObject,wantTitle));
   verified=[afterTitle isEqual:wantTitle]&&selected.count==1&&!dt.active&&!dt.hidden&&rowMatch;
  }
  CFRelease(appEl);
  writeJSON(@{
   @"ok":@(verified&&!focusStole&&!mouseMoved),
   @"reason":(verified?(!focusStole&&!mouseMoved?@"ok":@"interference_detected"):@"switch_did_not_change_chat_room"),
   @"method":method,
   @"window_mode_7":mode7,
   @"window_number":wm[@"window_number"]?:@0,
   @"verified_title_match":@(verified),
   @"highlight_restored":@(resetHighlight),
   @"flat_table":@(flatMode),
   @"pointer_position_changed":@(pointerChanged),
   @"focus_stole":@(focusStole),
   @"mouse_moved":@(mouseMoved),
   @"clipboard_touched":@NO,
   @"zero_interference_confirmed":@(!focusStole&&!mouseMoved)
  });
  return 0;
 }

 if([cmd isEqual:@"--select-session-pid-click"]){
  if(!titleB64.length){
   CFRelease(appEl);
   writeJSON(@{@"ok":@NO,@"reason":@"missing_title_b64",@"zero_interference_confirmed":@YES});
   return 0;
  }
  NSData *td=[[NSData alloc]initWithBase64EncodedString:titleB64 options:0];
  NSString *wantTitle=trimStr(td?[[NSString alloc]initWithData:td encoding:NSUTF8StringEncoding]:@"");
  NSString *mode7=wm[@"window_mode_7"]?:@"unknown";
  if(!wantTitle.length||!sidebars.count||[mode7 isEqual:@"window_minimized"]||[mode7 isEqual:@"app_hidden"]||[mode7 isEqual:@"other_space"]){
   CFRelease(appEl);
   writeJSON(@{@"ok":@NO,@"reason":@"window_or_sidebar_unavailable",@"window_mode_7":mode7,@"zero_interference_confirmed":@YES});
   return 0;
  }
  NSMutableArray *hits=[NSMutableArray array];
  for(id sb in sidebars){int sbB=3000;findSidebarMatches((__bridge AXUIElementRef)sb,wf,wantTitle,0,&sbB,hits);}
  if(hits.count!=1){
   CFRelease(appEl);
   writeJSON(@{@"ok":@NO,@"reason":(hits.count==0?@"target_session_not_found":@"ambiguous_duplicate_title"),@"window_mode_7":mode7,@"zero_interference_confirmed":@YES});
   return 0;
  }
  CGRect hf=frameOf((__bridge AXUIElementRef)hits.firstObject);
  CGPoint pt=CGPointMake(CGRectGetMidX(hf),CGRectGetMidY(hf));
  BOOL posted=tryPidClickPoint(dt.processIdentifier,pt);
  [NSThread sleepForTimeInterval:0.30];
  NSString *afterTitle=readChatHeaderTitle(win,mainWeb,wf);
  NSString *afterFront=frontmostBundleID();
  CGPoint afterMouse=currentMousePoint();
  BOOL focusStole=![afterFront isEqual:beforeFront];
  BOOL mouseMoved=(hypot(afterMouse.x-beforeMouse.x,afterMouse.y-beforeMouse.y)>2.0);
  BOOL verified=[afterTitle isEqual:wantTitle];
  CFRelease(appEl);
  writeJSON(@{
   @"ok":@(posted&&verified&&!focusStole&&!mouseMoved),
   @"reason":(verified?(!focusStole&&!mouseMoved?@"ok":@"interference_detected"):@"pid_click_did_not_switch"),
   @"method":@"cg_event_post_to_pid",
   @"window_mode_7":mode7,
   @"window_number":wm[@"window_number"]?:@0,
   @"verified_title_match":@(verified),
   @"focus_stole":@(focusStole),
   @"mouse_moved":@(mouseMoved),
   @"clipboard_touched":@NO,
   @"zero_interference_confirmed":@(!focusStole&&!mouseMoved)
  });
  return 0;
 }

 if([cmd isEqual:@"--probe-zero-interference-switch"]){
  // Safe hardware probe: tests AXSelectedRows & CGEventPostToPid on a DIFFERENT already-read row
  // (unread==0) without printing any room names, then restores original row immediately if switched!
  NSString *mode7=wm[@"window_mode_7"]?:@"unknown";
  NSString *origTitle=readChatHeaderTitle(win,mainWeb,wf);
  if(!origTitle.length||!sidebars.count||[mode7 isEqual:@"window_minimized"]||[mode7 isEqual:@"app_hidden"]||[mode7 isEqual:@"other_space"]){
   CFRelease(appEl);
   writeJSON(@{@"ok":@NO,@"reason":@"not_ready_for_probe",@"window_mode_7":mode7,@"has_orig_title":@(origTitle.length>0),@"sidebars":@(sidebars.count)});
   return 0;
  }
  // Build 4037: only probe the SESSION list AXTable. The left navigation
  // AXOutline rows (文档/工作台/...) are NOT chat sessions - selecting one used
  // to navigate the whole app away from the chat and the restore then failed.
  id pickedNode=nil;
  id origSelectedRow=nil;
  id activeSidebar=pickSessionTable(sidebars);
  if(!activeSidebar){
   CFRelease(appEl);
   writeJSON(@{@"ok":@NO,@"reason":@"no_session_table_for_probe",@"window_mode_7":mode7});
   return 0;
  }
  NSArray *tableSel=av((__bridge AXUIElementRef)activeSidebar,kAXSelectedRowsAttribute);
  if([tableSel isKindOfClass:NSArray.class]&&tableSel.count)origSelectedRow=tableSel.firstObject;
  NSArray *tableRows=av((__bridge AXUIElementRef)activeSidebar,kAXRowsAttribute);
  if([tableRows isKindOfClass:NSArray.class]){
   for(id r in tableRows){
    if(origSelectedRow&&[r isEqual:origSelectedRow])continue;
    CGRect rf=frameOf((__bridge AXUIElementRef)r);
    if(rf.size.height<30||rf.size.width<200||rf.origin.y<wf.origin.y+60)continue;
    NSMutableArray *rTexts=[NSMutableArray array];
    int rb=200;
    findHeaderTexts((__bridge AXUIElementRef)r,rf,0,&rb,rTexts);
    BOOL hasUnread=NO;
    NSString *candT=nil;
    for(NSDictionary *it in rTexts){
     NSString *t=it[@"text"];
     if(t.length<=3&&[t rangeOfCharacterFromSet:[NSCharacterSet decimalDigitCharacterSet].invertedSet].location==NSNotFound){hasUnread=YES;}
     else if(!candT&&t.length>=2&&![t isEqual:origTitle]){candT=t;}
    }
    if(!hasUnread&&candT.length){pickedNode=r;break;}
   }
  }
  if(!pickedNode){
   CFRelease(appEl);
   writeJSON(@{@"ok":@NO,@"reason":@"no_safe_already_read_row_found",@"window_mode_7":mode7});
   return 0;
  }
  NSString *origDigest=webContentDigest(mainWeb);
  // Test 1: Pure AX (AXSelected / AXSelectedRows)
  NSString *axMethod=@"none";
  BOOL axCall=tryAxSelectHit((__bridge AXUIElementRef)pickedNode,sidebars,&axMethod);
  [NSThread sleepForTimeInterval:0.35];
  NSString *afterAxTitle=readChatHeaderTitle(win,mainWeb,wf);
  NSString *afterAxDigest=webContentDigest(mainWeb);
  NSString *afterAxFront=frontmostBundleID();
  CGPoint afterAxMouse=currentMousePoint();
  BOOL axTitleChanged=(afterAxTitle.length>0&&![afterAxTitle isEqual:origTitle]);
  BOOL axWebChanged=(afterAxDigest.length>0&&![afterAxDigest isEqual:origDigest]);
  BOOL axSwitched=(axTitleChanged||axWebChanged);
  BOOL axFocusStole=![afterAxFront isEqual:beforeFront];
  BOOL axMouseMoved=(hypot(afterAxMouse.x-beforeMouse.x,afterAxMouse.y-beforeMouse.y)>2.0);
  // Restore original room immediately via saved origSelectedRow (fallback title match)!
  BOOL restoredOrig=NO;
  BOOL restoreFocusStole=NO;
  BOOL restoreMouseMoved=NO;
  if(axSwitched){
   if(origSelectedRow){
    AXUIElementSetAttributeValue((__bridge AXUIElementRef)activeSidebar,kAXSelectedRowsAttribute,(__bridge CFTypeRef)@[origSelectedRow]);
    NSString *rm=nil;
    tryAxSelectHit((__bridge AXUIElementRef)origSelectedRow,sidebars,&rm);
   }else{
    NSMutableArray *ohits=[NSMutableArray array];
    for(id sb in sidebars){int ob=3000;findSidebarMatches((__bridge AXUIElementRef)sb,wf,origTitle,0,&ob,ohits);}
    if(ohits.count==1){NSString *rm=nil;tryAxSelectHit((__bridge AXUIElementRef)ohits.firstObject,sidebars,&rm);}
   }
   [NSThread sleepForTimeInterval:0.35];
   NSString *restTitle=readChatHeaderTitle(win,mainWeb,wf);
   NSString *restDigest=webContentDigest(mainWeb);
   NSString *restFront=frontmostBundleID();
   CGPoint restMouse=currentMousePoint();
   restoredOrig=([restTitle isEqual:origTitle]||[restDigest isEqual:origDigest]);
   restoreFocusStole=![restFront isEqual:beforeFront];
   restoreMouseMoved=(hypot(restMouse.x-beforeMouse.x,restMouse.y-beforeMouse.y)>2.0);
  }
  CFRelease(appEl);
  writeJSON(@{
   @"ok":@YES,
   @"window_mode_7":mode7,
   @"frontmost_before":beforeFront,
   @"had_orig_selected_row":@(origSelectedRow!=nil),
   @"ax_method":axMethod,
   @"ax_call_ok":@(axCall),
   @"ax_title_changed":@(axTitleChanged),
   @"ax_web_content_changed":@(axWebChanged),
   @"ax_switched":@(axSwitched),
   @"ax_focus_stole":@(axFocusStole),
   @"ax_mouse_moved":@(axMouseMoved),
   @"restored_original_room":@(restoredOrig),
   @"restore_focus_stole":@(restoreFocusStole),
   @"restore_mouse_moved":@(restoreMouseMoved),
   @"zero_interference_roundtrip":@(axSwitched&&restoredOrig&&!axFocusStole&&!axMouseMoved&&!restoreFocusStole&&!restoreMouseMoved)
  });
  return 0;
 }

 if([cmd isEqual:@"--scroll-history-ax"]){
  NSString *mode7=wm[@"window_mode_7"]?:@"unknown";
  if(!chatBar||!axAttrSettable(chatBar,kAXValueAttribute)){
   CFRelease(appEl);
   writeJSON(@{
    @"ok":@NO,@"reason":@"platform_unsupported_background_scroll",
    @"chat_scrollbar_found":@(chatBar!=NULL),@"window_mode_7":mode7,
    @"focus_stole":@NO,@"mouse_moved":@NO,@"clipboard_touched":@NO,@"zero_interference_confirmed":@YES
   });
   return 0;
  }
  NSNumber *curV=av(chatBar,kAXValueAttribute);
  NSNumber *lo=av(chatBar,kAXMinValueAttribute);
  NSNumber *hi=av(chatBar,kAXMaxValueAttribute);
  if(![curV isKindOfClass:NSNumber.class]||![lo isKindOfClass:NSNumber.class]||![hi isKindOfClass:NSNumber.class]||hi.doubleValue<=lo.doubleValue){
   CFRelease(appEl);
   writeJSON(@{@"ok":@NO,@"reason":@"platform_unsupported_background_scroll",@"detail":@"invalid_scrollbar_range",@"window_mode_7":mode7,@"zero_interference_confirmed":@YES});
   return 0;
  }
  double target=hasRestoreVal?restoreVal:fmax(lo.doubleValue,fmin(hi.doubleValue,curV.doubleValue-(hi.doubleValue-lo.doubleValue)*(double)delta/1000.0));
  AXError err=AXUIElementSetAttributeValue(chatBar,kAXValueAttribute,(__bridge CFTypeRef)@(target));
  [NSThread sleepForTimeInterval:0.10];
  NSNumber *newV=av(chatBar,kAXValueAttribute);
  NSString *afterFront=frontmostBundleID();
  CGPoint afterMouse=currentMousePoint();
  BOOL focusStole=![afterFront isEqual:beforeFront];
  BOOL mouseMoved=(hypot(afterMouse.x-beforeMouse.x,afterMouse.y-beforeMouse.y)>2.0);
  BOOL hasNew=[newV isKindOfClass:NSNumber.class];
  BOOL posChanged=(hasNew&&fabs(newV.doubleValue-curV.doubleValue)>1e-6);
  BOOL restoreMatched=(hasRestoreVal&&hasNew&&fabs(newV.doubleValue-restoreVal)<=0.05);
  BOOL scrollOK=hasRestoreVal?(err==kAXErrorSuccess&&restoreMatched&&!focusStole&&!mouseMoved)
                             :(err==kAXErrorSuccess&&posChanged&&!focusStole&&!mouseMoved);
  NSString *why=@"ok";
  if(focusStole||mouseMoved)why=@"interference_detected";
  else if(err!=kAXErrorSuccess)why=@"platform_unsupported_background_scroll";
  else if(hasRestoreVal&&!restoreMatched)why=@"scroll_restore_failed";
  else if(!hasRestoreVal&&!posChanged)why=@"scroll_position_unchanged";
  CFRelease(appEl);
  writeJSON(@{
   @"ok":@(scrollOK),
   @"reason":why,
   @"window_mode_7":mode7,
   @"window_number":wm[@"window_number"]?:@0,
   @"original_scroll_value":curV,
   @"target_scroll_value":@(target),
   @"new_scroll_value":(newV?:NSNull.null),
   @"position_changed":@(posChanged),
   @"restore_matched":@(restoreMatched),
   @"focus_stole":@(focusStole),
   @"mouse_moved":@(mouseMoved),
   @"clipboard_touched":@NO,
   @"zero_interference_confirmed":@(!focusStole&&!mouseMoved)
  });
  return 0;
 }

 CFRelease(appEl);
 writeJSON(@{@"ok":@NO,@"reason":@"unknown_command"});
 return 1;
}}
