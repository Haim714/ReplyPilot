#define main unusedDesk
#import "reader_trial.inc"
#undef main
int main(int argc,char **argv){@autoreleasepool{
 [NSApplication sharedApplication];[NSApp setActivationPolicy:NSApplicationActivationPolicyProhibited]; if(!AXIsProcessTrusted())return 2;
 NSRunningApplication *app=NSWorkspace.sharedWorkspace.frontmostApplication;
 if(![app.bundleIdentifier isEqual:@"com.alibaba.DingTalkMac"])return 3;
 NSDictionary *d=observeDD();id web=d[@"web"];NSString *room=d[@"room"];
 if(!web||!room.length||[room containsString:@"未核实"])return 4;
 CGRect rect=boxOf((__bridge AXUIElementRef)web);CGPoint pt=CGPointMake(CGRectGetMidX(rect),CGRectGetMidY(rect));
 if(rect.size.width<220||rect.size.height<160)return 5;
 id cursor=NSNull.null;
 id ancestor=web;
 for(int k=0;k<4&&ancestor;k++){
  AXUIElementRef element=(__bridge AXUIElementRef)ancestor;
  id scrollbar=attr(element,kAXVerticalScrollBarAttribute);
  if(scrollbar){
   AXUIElementRef axis=(__bridge AXUIElementRef)scrollbar;CGRect b=boxOf(axis);
   NSNumber *v=attr(axis,kAXValueAttribute),*lo=attr(axis,kAXMinValueAttribute),*hi=attr(axis,kAXMaxValueAttribute);
   if(fabs(CGRectGetMaxX(b)-CGRectGetMaxX(rect))<24&&b.size.height>rect.size.height*.55&&[v isKindOfClass:NSNumber.class]&&[lo isKindOfClass:NSNumber.class]&&[hi isKindOfClass:NSNumber.class]&&hi.doubleValue>lo.doubleValue){cursor=@((v.doubleValue-lo.doubleValue)/(hi.doubleValue-lo.doubleValue));break;}
  }
  ancestor=attr(element,kAXParentAttribute);
 }
 if(argc>1){
 NSData *input=[[NSFileHandle fileHandleWithStandardInput] readDataToEndOfFile];
 if(![room isEqual:[[NSString alloc]initWithData:input encoding:NSUTF8StringEncoding]])return 6;
 CGRect area=CGRectIntersection(rect,boxOf((__bridge AXUIElementRef)d[@"win"]));
 if(CGRectIsEmpty(area)||area.size.height<150||area.size.width<200)return 7;
 AXUIElementRef system=AXUIElementCreateSystemWide();BOOL valid=NO;
 CGPoint points[]={{.62,.43},{.36,.56},{.72,.62},{.47,.35}};
 for(int i=0;i<4&&!valid;i++){
  CGPoint f=points[(i+(argc>2))%4];pt=CGPointMake(area.origin.x+area.size.width*f.x,area.origin.y+area.size.height*f.y);
  AXUIElementRef hit=NULL;AXUIElementCopyElementAtPosition(system,pt.x,pt.y,&hit);id node=CFBridgingRelease(hit);
  for(int j=0;j<32&&node;j++){
   if([node isEqual:web]){valid=YES;break;}
   if([@[@"AXButton",@"AXTextArea",@"AXTextField",@"AXToolbar",@"AXLink",@"AXMenu"] containsObject:roleOf(node)])break;
   node=attr((__bridge AXUIElementRef)node,kAXParentAttribute);
  }
 }
 CFRelease(system);if(!valid)return 7;
 int delta=atoi(argv[1]);if(abs(delta)!=12||!app.active)return 9;
 CGEventRef probe=CGEventCreate(NULL);CGPoint original=CGEventGetLocation(probe);CFRelease(probe);
 CGWarpMouseCursorPosition(pt);[NSThread sleepForTimeInterval:.12];
 CGEventRef check=CGEventCreate(NULL);CGPoint here=CGEventGetLocation(check);CFRelease(check);
 if(!app.active||hypot(here.x-pt.x,here.y-pt.y)>3)return 8;
 CGEventRef ev=CGEventCreateScrollWheelEvent(NULL,kCGScrollEventUnitPixel,1,delta);
 CGEventSetLocation(ev,pt);CGEventSetIntegerValueField(ev,kCGScrollWheelEventIsContinuous,1);
 CGEventPost(kCGHIDEventTap,ev);CFRelease(ev);[NSThread sleepForTimeInterval:.08];
 check=CGEventCreate(NULL);here=CGEventGetLocation(check);CFRelease(check);
 if(app.active&&hypot(here.x-pt.x,here.y-pt.y)<=3)CGWarpMouseCursorPosition(original);
 return 0;}
 NSMutableArray *rows=[NSMutableArray array],*ys=[NSMutableArray array];
 for(NSDictionary *m in d[@"rows"]){NSString *text=[m[@"text"] stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
 if(!text.length||timeLabel(text)||systemRow(text))continue;
 BOOL own=[m[@"own"] boolValue];[rows addObject:@[NSNull.null,own?@"self":@"other",own?@"":m[@"sender"],m[@"text"],m[@"stamp"]?:NSNull.null]];[ys addObject:@(round([m[@"y"] doubleValue]-rect.origin.y))];}
 NSData *data=[NSJSONSerialization dataWithJSONObject:@[room,rows,ys,cursor] options:0 error:nil];fwrite(data.bytes,1,data.length,stdout);return 0;}}
