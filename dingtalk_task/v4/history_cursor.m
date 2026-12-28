#define main unusedDesk
#import "relative_reader.inc"
#undef main
int main(int argc,char **argv){@autoreleasepool{
 [NSApplication sharedApplication]; if(!AXIsProcessTrusted())return 2;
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
 AXUIElementRef system=AXUIElementCreateSystemWide(),hit=NULL;
 AXUIElementCopyElementAtPosition(system,pt.x,pt.y,&hit);CFRelease(system);
 id node=CFBridgingRelease(hit);BOOL valid=NO;
 for(int j=0;j<32&&node;j++){if([node isEqual:web]){valid=YES;break;}node=attr((__bridge AXUIElementRef)node,kAXParentAttribute);}
 if(!valid)return 7;
 int delta=MAX(-240,MIN(240,atoi(argv[1])));
 // Prefer the scrollbar tied to the chat viewport. Do not target the room list.
 id owner=web;
 for(int i=0;i<4&&owner;i++){
   AXUIElementRef e=(__bridge AXUIElementRef)owner;
   id bar=attr(e,kAXVerticalScrollBarAttribute);
   if(bar){
    AXUIElementRef axis=(__bridge AXUIElementRef)bar;
    CGRect bb=boxOf(axis);Boolean writable=false;
    NSNumber *v=attr(axis,kAXValueAttribute), *lo=attr(axis,kAXMinValueAttribute), *hi=attr(axis,kAXMaxValueAttribute);
    if(fabs(CGRectGetMaxX(bb)-CGRectGetMaxX(rect))<24&&CGRectGetHeight(bb)>rect.size.height*.55&&
       [v isKindOfClass:NSNumber.class]&&[lo isKindOfClass:NSNumber.class]&&[hi isKindOfClass:NSNumber.class]&&hi.doubleValue>lo.doubleValue&&
       AXUIElementIsAttributeSettable(axis,kAXValueAttribute,&writable)==kAXErrorSuccess&&writable&&app.active){
      double range=hi.doubleValue-lo.doubleValue;
      double target=MAX(lo.doubleValue,MIN(hi.doubleValue,v.doubleValue-range*delta/24000.0));
      if(target==v.doubleValue)break;
      if(AXUIElementSetAttributeValue(axis,kAXValueAttribute,(__bridge CFTypeRef)@(target))==kAXErrorSuccess){
       [NSThread sleepForTimeInterval:.35];NSNumber *after=attr(axis,kAXValueAttribute);
       if([after isKindOfClass:NSNumber.class]&&fabs(after.doubleValue-v.doubleValue)>1e-7)return 0;
      }
    }
   }
   owner=attr(e,kAXParentAttribute);
 }
 // Some clients route scroll events to the actual pointer, not the event location.
 CGEventRef probe=CGEventCreate(NULL);CGPoint original=CGEventGetLocation(probe);CFRelease(probe);
 CGWarpMouseCursorPosition(pt);[NSThread sleepForTimeInterval:.12];
 CGEventRef ev=CGEventCreateScrollWheelEvent(NULL,kCGScrollEventUnitPixel,1,delta);
 CGEventSetLocation(ev,pt);CGEventSetIntegerValueField(ev,kCGScrollWheelEventIsContinuous,1);CGEventPost(kCGHIDEventTap,ev);CFRelease(ev);[NSThread sleepForTimeInterval:.045];
 CGEventRef ck=CGEventCreate(NULL);CGPoint hre=CGEventGetLocation(ck);CFRelease(ck);
 if(!app.active||hypot(hre.x-pt.x,hre.y-pt.y)>3)return 8;
 CGWarpMouseCursorPosition(original);
 return 0;}
 NSMutableArray *rows=[NSMutableArray array],*ys=[NSMutableArray array];
 for(NSDictionary *m in d[@"rows"]){BOOL own=[m[@"own"] boolValue];[rows addObject:@[NSNull.null,own?@"self":@"other",own?@"":m[@"sender"],m[@"text"],m[@"stamp"]?:NSNull.null]];[ys addObject:@(round([m[@"y"] doubleValue]-rect.origin.y))];}
 NSData *data=[NSJSONSerialization dataWithJSONObject:@[room,rows,ys,cursor] options:0 error:nil];fwrite(data.bytes,1,data.length,stdout);return 0;}}
