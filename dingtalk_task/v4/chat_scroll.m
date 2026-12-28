#define main unusedDesk
#import "reader_trial.inc"
#undef main
static NSDictionary *scrollFallbackEvidence(NSDictionary *m,NSString *body,CGRect frame){
 BOOL own=[m[@"own"] boolValue];
 NSString *existing=trim(m[@"sender"]?:@"");
 if(!existing.length)existing=own?@"我":@"身份未确认";
 id row=m[@"row"];
 id avatar=nil;NSString *avatarURL=@"",*avatarDesc=@"";
 if(row){int budget=60;findAvatarInNode(row,0,&budget,&avatar,&avatarURL,&avatarDesc);}
 BOOL hasAvatar=avatar!=nil;
 CGRect ab=hasAvatar?boxOf((__bridge AXUIElementRef)avatar):CGRectZero;
 BOOL avatarRight=hasAvatar&&(CGRectGetMidX(ab)-frame.origin.x)>frame.size.width/2;
 NSString *sender=own?@"我":existing;
 NSString *senderType=own?@"self":@"unknown";
 NSString *source=own?@"self":@"no_header";
 if(!own){
  if([sender isEqual:@"身份未确认"]||!sender.length){
   NSString *avName=parseAvatarNameStr(avatarDesc,body);
   if(avName.length){sender=avName;senderType=botName(avName)?@"bot":@"human";source=@"avatar_desc";}
   else{sender=@"身份未确认";senderType=@"unknown";source=@"no_header";}
  }else if(botName(sender)||[sender containsString:@"智能群助手"]||[sender containsString:@"机器人"]){
   senderType=@"bot";source=@"fallback_bot";
  }else{senderType=@"human";source=@"fallback_label";}
 }
 NSString *key=row?domIdent(row):@"";
 if(![key hasPrefix:@"message-"])key=@"";
 return @{@"key":key,@"direction":own?@"self":@"other",@"sender":sender,@"sender_type":senderType,
          @"sender_source":source,@"header_text":(![sender isEqual:@"身份未确认"]&&!own)?sender:@"",
          @"header_texts":(![sender isEqual:@"身份未确认"]&&!own)?@[sender]:@[],
          @"has_avatar":@(hasAvatar),@"avatar_url":avatarURL?:@"",@"avatar_desc":avatarDesc?:@"",
          @"avatar_side":hasAvatar?(avatarRight?@"right":@"left"):@"none",
          @"bubble_group":@"",@"inherited_group":@"",@"clipped":@NO,@"path":@"scroll_fallback"};
}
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
 NSMutableArray *rows=[NSMutableArray array],*ys=[NSMutableArray array],*evs=[NSMutableArray array];
 for(NSDictionary *m in d[@"rows"]){
  NSString *text=[m[@"text"] stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
  if(!text.length||[m[@"system"] boolValue])continue;
  BOOL own=[m[@"own"] boolValue];BOOL structured=[m[@"structured"] boolValue];
  if(!structured){
   if(timeLabel(text)||systemRow(text)||receipt(text)||isSystemNoticeText(text)||[text rangeOfString:@"^[0-9]+条回复$" options:NSRegularExpressionSearch].location!=NSNotFound)continue;
  }
  NSDictionary *ev=structured&&[m[@"evidence"] isKindOfClass:NSDictionary.class]?m[@"evidence"]:scrollFallbackEvidence(m,text,rect);
  NSString *who=own?@"":(ev[@"sender"]?:@"身份未确认");
  NSString *evKey=[ev[@"key"] isKindOfClass:NSString.class]?ev[@"key"]:@"";
  id key=evKey.length?evKey:(id)NSNull.null;
  [rows addObject:@[key,own?@"self":@"other",who,m[@"text"],m[@"stamp"]?:NSNull.null]];
  [ys addObject:@(round([m[@"y"] doubleValue]-rect.origin.y))];
  [evs addObject:ev];
 }
 NSDictionary *meta=@{@"organization":d[@"profile41"]?:@"",@"room_meta":d[@"room_meta"]?:@{},
                      @"sender_evidence":evs,@"reader_version":@3};
 NSData *data=[NSJSONSerialization dataWithJSONObject:@[room,rows,ys,cursor,meta] options:0 error:nil];
 fwrite(data.bytes,1,data.length,stdout);return 0;}}
