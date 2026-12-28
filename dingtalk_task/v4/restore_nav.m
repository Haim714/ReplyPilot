// Read-only probe (default) / minimal AXPress recovery for the left nav "消息" entry.
// Never activates DingTalk, never moves the mouse, never touches the clipboard.
#import <ApplicationServices/ApplicationServices.h>
#import <AppKit/AppKit.h>
#include <stdio.h>

static id av(AXUIElementRef e, CFStringRef a){
 CFTypeRef v=NULL;
 if(e&&AXUIElementCopyAttributeValue(e,a,&v)==kAXErrorSuccess&&v)return CFBridgingRelease(v);
 return nil;
}
static NSString *sval(id v){return [v isKindOfClass:NSString.class]?(NSString*)v:@"";}
static CGRect frameOf(AXUIElementRef e){
 CGPoint p=CGPointZero;CGSize s=CGSizeZero;CFTypeRef pv=NULL,sv=NULL;
 if(AXUIElementCopyAttributeValue(e,kAXPositionAttribute,&pv)==kAXErrorSuccess&&pv){AXValueGetValue((AXValueRef)pv,kAXValueCGPointType,&p);CFRelease(pv);}
 if(AXUIElementCopyAttributeValue(e,kAXSizeAttribute,&sv)==kAXErrorSuccess&&sv){AXValueGetValue((AXValueRef)sv,kAXValueCGSizeType,&s);CFRelease(sv);}
 return CGRectMake(p.x,p.y,s.width,s.height);
}
static void findAll(AXUIElementRef e,int depth,int *budget,NSMutableArray *out,NSString *want){
 if(!e||depth>24||--*budget<0)return;
 NSString *role=sval(av(e,kAXRoleAttribute));
 NSString *v=sval(av(e,kAXValueAttribute));
 if(!v.length)v=sval(av(e,kAXTitleAttribute));
 if([v isEqual:want]&&([role isEqual:@"AXStaticText"]||[role isEqual:@"AXButton"]||[role isEqual:@"AXRow"]||[role isEqual:@"AXCell"])){
  CGRect f=frameOf(e);
  CFArrayRef acts=NULL;NSMutableArray *names=[NSMutableArray array];
  if(AXUIElementCopyActionNames(e,&acts)==kAXErrorSuccess&&acts){for(id a in (__bridge NSArray*)acts)[names addObject:(NSString*)a];CFRelease(acts);}
  [out addObject:@{@"el":(__bridge id)e,@"role":role,@"x":@(f.origin.x),@"y":@(f.origin.y),@"w":@(f.size.width),@"h":@(f.size.height),@"actions":names}];
 }
 id kids=av(e,kAXChildrenAttribute);
 if([kids isKindOfClass:NSArray.class])for(id c in (NSArray*)kids)findAll((__bridge AXUIElementRef)c,depth+1,budget,out,want);
}
static BOOL subtreeHasText(AXUIElementRef e,NSString *want,int depth){
 if(!e||depth>5)return NO;
 NSString *v=sval(av(e,kAXValueAttribute));if(!v.length)v=sval(av(e,kAXTitleAttribute));
 if([v isEqual:want])return YES;
 id kids=av(e,kAXChildrenAttribute);
 if([kids isKindOfClass:NSArray.class])for(id c in (NSArray*)kids)if(subtreeHasText((__bridge AXUIElementRef)c,want,depth+1))return YES;
 return NO;
}
static void findRows(AXUIElementRef e,int depth,int *budget,NSMutableArray *out,NSString *want){
 if(!e||depth>24||--*budget<0)return;
 NSString *role=sval(av(e,kAXRoleAttribute));
 if(([role isEqual:@"AXRow"]||[role isEqual:@"AXCell"])&&subtreeHasText(e,want,0))[out addObject:(__bridge id)e];
 id kids=av(e,kAXChildrenAttribute);
 if([kids isKindOfClass:NSArray.class])for(id c in (NSArray*)kids)findRows((__bridge AXUIElementRef)c,depth+1,budget,out,want);
}
int main(int argc,const char **argv){@autoreleasepool{
 [NSApplication sharedApplication];[NSApp setActivationPolicy:NSApplicationActivationPolicyProhibited];
 if(!AXIsProcessTrusted()){printf("{\"ok\":false,\"reason\":\"accessibility_not_trusted\"}\n");return 2;}
 NSString *want=@"消息";
 BOOL press=(argc>=2&&(strcmp(argv[1],"--press")==0||strcmp(argv[1],"--click")==0||strcmp(argv[1],"--chain")==0));
 NSRunningApplication *dt=[NSRunningApplication runningApplicationsWithBundleIdentifier:@"com.alibaba.DingTalkMac"].firstObject;
 if(!dt){printf("{\"ok\":false,\"reason\":\"app_not_running\"}\n");return 0;}
 AXUIElementRef app=AXUIElementCreateApplication(dt.processIdentifier);
 id wins=av(app,kAXWindowsAttribute);
 AXUIElementRef win=NULL;
 if([wins isKindOfClass:NSArray.class]&&[(NSArray*)wins count])win=(__bridge AXUIElementRef)[(NSArray*)wins firstObject];
 if(!win){printf("{\"ok\":false,\"reason\":\"window_not_found\"}\n");return 0;}
 int budget=12000;NSMutableArray *hits=[NSMutableArray array];
 findAll(win,0,&budget,hits,want);
 if(argc>=2&&strcmp(argv[1],"--row")==0){
  int rb=12000;NSMutableArray *rows=[NSMutableArray array];findRows(win,0,&rb,rows,want);
  NSMutableArray *desc2=[NSMutableArray array];BOOL done=NO;NSString *method=@"";
  for(id r in rows){
   AXUIElementRef e=(__bridge AXUIElementRef)r;CGRect f=frameOf(e);
   CFArrayRef acts=NULL;NSMutableArray *names=[NSMutableArray array];
   if(AXUIElementCopyActionNames(e,&acts)==kAXErrorSuccess&&acts){for(id a in (__bridge NSArray*)acts)[names addObject:(NSString*)a];CFRelease(acts);}
   [desc2 addObject:@{@"x":@(f.origin.x),@"y":@(f.origin.y),@"w":@(f.size.width),@"h":@(f.size.height),@"actions":names}];
   if(!done&&[names containsObject:@"AXPress"]&&AXUIElementPerformAction(e,kAXPressAction)==kAXErrorSuccess){done=YES;method=@"ax_press_row";}
   if(!done&&AXUIElementSetAttributeValue(e,kAXSelectedAttribute,kCFBooleanTrue)==kAXErrorSuccess){done=YES;method=@"ax_selected_row";}
  }
  NSData *cd=[NSJSONSerialization dataWithJSONObject:desc2 options:0 error:nil];
  printf("{\"ok\":%s,\"method\":\"%s\",\"rows\":%s}\n",done?"true":"false",method.UTF8String,[[[NSString alloc]initWithData:cd encoding:NSUTF8StringEncoding] UTF8String]);
  return 0;
 }
 NSMutableArray *desc=[NSMutableArray array];
 for(NSDictionary *h in hits)[desc addObject:@{@"role":h[@"role"],@"x":h[@"x"],@"y":h[@"y"],@"w":h[@"w"],@"h":h[@"h"],@"actions":h[@"actions"]}];
 if(!press){printf("{\"ok\":true,\"hits\":%lu,\"nodes\":%s}\n",(unsigned long)hits.count,[[[NSString alloc]initWithData:[NSJSONSerialization dataWithJSONObject:desc options:0 error:nil] encoding:NSUTF8StringEncoding] UTF8String]);return 0;}
 if(hits.count!=1){printf("{\"ok\":false,\"reason\":\"ambiguous_nav_entry\",\"hits\":%lu}\n",(unsigned long)hits.count);return 0;}
 NSDictionary *h=hits.firstObject;
 if(argc>=2&&strcmp(argv[1],"--chain")==0){
  AXUIElementRef ce=(__bridge AXUIElementRef)h[@"el"];NSMutableArray *ch=[NSMutableArray array];
  for(int i=0;ce&&i<8;i++){
   CGRect f=frameOf(ce);CFArrayRef acts=NULL;NSMutableArray *names=[NSMutableArray array];
   if(AXUIElementCopyActionNames(ce,&acts)==kAXErrorSuccess&&acts){for(id a in (__bridge NSArray*)acts)[names addObject:(NSString*)a];CFRelease(acts);}
   [ch addObject:@{@"role":sval(av(ce,kAXRoleAttribute)),@"subrole":sval(av(ce,kAXSubroleAttribute)),
                   @"x":@(f.origin.x),@"y":@(f.origin.y),@"w":@(f.size.width),@"h":@(f.size.height),
                   @"actions":names,@"selected":(av(ce,kAXSelectedAttribute)?:@"null"),
                   @"parent_settable":@(AXUIElementIsAttributeSettable(ce,kAXSelectedAttribute,NULL)==kAXErrorSuccess)}];
   id p=av(ce,kAXParentAttribute);ce=p?(__bridge AXUIElementRef)p:NULL;
  }
  NSData *cd=[NSJSONSerialization dataWithJSONObject:ch options:0 error:nil];
  printf("{\"ok\":true,\"chain\":%s}\n",[[[NSString alloc]initWithData:cd encoding:NSUTF8StringEncoding] UTF8String]);return 0;
 }
 if(argc>=2&&strcmp(argv[1],"--click")==0){
  double cx=[h[@"x"] doubleValue]+[h[@"w"] doubleValue]/2.0;
  double cy=[h[@"y"] doubleValue]+[h[@"h"] doubleValue]/2.0;
  CGPoint pt=CGPointMake(cx,cy);
  CGEventRef down=CGEventCreateMouseEvent(NULL,kCGEventLeftMouseDown,pt,kCGMouseButtonLeft);
  CGEventRef up=CGEventCreateMouseEvent(NULL,kCGEventLeftMouseUp,pt,kCGMouseButtonLeft);
  BOOL posted=NO;
  if(down&&up){CGEventPostToPid(dt.processIdentifier,down);[NSThread sleepForTimeInterval:0.04];CGEventPostToPid(dt.processIdentifier,up);posted=YES;}
  if(down)CFRelease(down);if(up)CFRelease(up);
  printf("{\"ok\":%s,\"method\":\"cg_event_post_to_pid\",\"x\":%.1f,\"y\":%.1f}\n",posted?"true":"false",cx,cy);
  return 0;
 }
 AXUIElementRef el=(__bridge AXUIElementRef)h[@"el"];
 BOOL done=NO;NSString *method=@"";NSMutableArray *chain=[NSMutableArray array];
 id axSelectedFallback=nil;int fallbackAt=-1;NSString *fallbackRole=@"";
 for(int step=0;el&&step<7;step++){
  NSString *role=sval(av(el,kAXRoleAttribute));
  CFArrayRef acts=NULL;NSArray *names=@[];
  if(AXUIElementCopyActionNames(el,&acts)==kAXErrorSuccess&&acts){names=(__bridge NSArray*)acts;}
  [chain addObject:@{@"role":role,@"actions":names}];
  if(!done&&[names containsObject:@"AXPress"]&&AXUIElementPerformAction(el,kAXPressAction)==kAXErrorSuccess){done=YES;method=[NSString stringWithFormat:@"ax_press@%d_%@",step,role];}
  if(!axSelectedFallback&&AXUIElementSetAttributeValue(el,kAXSelectedAttribute,kCFBooleanTrue)==kAXErrorSuccess){axSelectedFallback=(__bridge id)el;fallbackAt=step;fallbackRole=role;}
  if(acts)CFRelease(acts);
  id parent=av(el,kAXParentAttribute);el=parent?(__bridge AXUIElementRef)parent:NULL;
 }
 if(!done&&axSelectedFallback){done=YES;method=[NSString stringWithFormat:@"ax_selected@%d_%@",fallbackAt,fallbackRole];}
 NSData *cd=[NSJSONSerialization dataWithJSONObject:chain options:0 error:nil];
 printf("{\"ok\":%s,\"method\":\"%s\",\"chain\":%s}\n",done?"true":"false",method.UTF8String,[[[NSString alloc]initWithData:cd encoding:NSUTF8StringEncoding] UTF8String]);
 return 0;}}
