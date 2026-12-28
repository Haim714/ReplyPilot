// Phase 3 Round 5 (P0-05): Read-Only Silent Multi-Window Chat Reader for DingTalk.
// Enumerates all non-minimized DingTalk chat windows OTHER than the primary window.
// Strictly read-only: NEVER activates DingTalk, NEVER raises windows, NEVER clicks, NEVER changes read state.
#define main unusedDesk
#import "reader_trial.inc"
#undef main

static NSDictionary *fallbackEvidenceFor(NSDictionary *m,NSString *body,CGRect frame){
 BOOL own=[m[@"own"] boolValue];
 NSString *existing=trim(m[@"sender"]?:@"");
 if(!existing.length)existing=own?@"我":@"身份未确认";
 id row=m[@"row"];
 id avatar=nil;NSString *avatarURL=@"",*avatarDesc=@"";
 if(row){
  int budget=80;
  findAvatarInNode(row,0,&budget,&avatar,&avatarURL,&avatarDesc);
  if(!avatar){
   id cur=attr((__bridge AXUIElementRef)row,kAXParentAttribute);
   for(int up=0;up<2&&cur&&!avatar;up++){
    CGRect cb=boxOf((__bridge AXUIElementRef)cur);
    if(cb.size.height>0&&cb.size.height<=260&&cb.size.width<=frame.size.width*0.98){
     int ub=60;findAvatarInNode(cur,0,&ub,&avatar,&avatarURL,&avatarDesc);
    }
    cur=attr((__bridge AXUIElementRef)cur,kAXParentAttribute);
   }
  }
 }
 BOOL hasAvatar=avatar!=nil;
 CGRect ab=hasAvatar?boxOf((__bridge AXUIElementRef)avatar):CGRectZero;
 BOOL avatarRight=hasAvatar&&(CGRectGetMidX(ab)-frame.origin.x)>frame.size.width/2;
 NSString *avSide=hasAvatar?(avatarRight?@"right":@"left"):@"none";
 NSString *sender=own?@"我":existing;
 NSString *senderType=own?@"self":@"unknown";
 NSString *source=own?@"self":@"no_header";
 if(!own){
  if([sender isEqual:@"身份未确认"]||!sender.length){
   NSString *avName=parseAvatarNameStr(avatarDesc,body);
   if(avName.length){
    sender=avName;senderType=botName(avName)?@"bot":@"human";source=@"avatar_desc";
   }else{
    sender=@"身份未确认";senderType=@"unknown";source=@"no_header";
   }
  }else if(botName(sender)||[sender containsString:@"智能群助手"]||[sender containsString:@"机器人"]){
   senderType=@"bot";source=@"fallback_bot";
  }else{
   senderType=@"human";source=@"fallback_label";
  }
 }
 NSString *key=row?domIdent(row):@"";
 if(![key hasPrefix:@"message-"])key=@"";
 return @{@"key":key,@"direction":own?@"self":@"other",@"sender":sender,@"sender_type":senderType,
          @"sender_source":source,@"header_text":(![sender isEqual:@"身份未确认"]&&!own)?sender:@"",
          @"header_texts":(![sender isEqual:@"身份未确认"]&&!own)?@[sender]:@[],
          @"has_avatar":@(hasAvatar),@"avatar_url":avatarURL?:@"",@"avatar_desc":avatarDesc?:@"",
          @"avatar_side":avSide,@"bubble_group":@"",@"inherited_group":@"",@"clipped":@NO,
          @"path":[m[@"recovered"] boolValue]?@"fallback_recovered":@"fallback_scan"};
}

static NSArray *packWindowPage(NSDictionary *d){
 id web=d[@"web"];NSString *room=d[@"room"];
 if(!web||!room.length||[room containsString:@"未核实"])return nil;
 CGRect rect=boxOf((__bridge AXUIElementRef)web);
 if(rect.size.width<220||rect.size.height<160)return nil;
 NSMutableArray *rows=[NSMutableArray array],*ys=[NSMutableArray array],*evs=[NSMutableArray array];
 NSMutableArray *visible=[NSMutableArray array],*ordered=[d[@"rows"] mutableCopy];int budget=14000;
 positionedText(web,rect,0,&budget,visible);
 for(NSDictionary *v in visible){
  CGRect b=[v[@"box"] rectValue];NSString *t=trim(v[@"text"]);
  if(!(timeLabel(t)||[t rangeOfString:@"^(今天|昨天|前天|刚刚|[0-9]+分钟前)$" options:NSRegularExpressionSearch].location!=NSNotFound)||fabs(CGRectGetMidX(b)-CGRectGetMidX(rect))>16||b.size.width>rect.size.width*.55)continue;
  BOOL insideBubble=NO;
  for(NSDictionary *m in ordered){
   if(m[@"box"]&&CGRectIntersectsRect([m[@"box"] rectValue],b)){insideBubble=YES;break;}
   if([m[@"anchor"] boolValue]&&[m[@"text"] isEqual:t]&&fabs([m[@"y"] doubleValue]-b.origin.y)<6){insideBubble=YES;break;}
  }
  if(!insideBubble)[ordered addObject:@{@"text":t,@"y":@(b.origin.y),@"anchor":@YES}];
 }
 [ordered sortUsingDescriptors:@[[NSSortDescriptor sortDescriptorWithKey:@"y" ascending:YES]]];
 for(NSDictionary *m in ordered){
  NSString *text=[m[@"text"] stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
  if(!text.length)continue;
  if([m[@"anchor"] boolValue]){
   [rows addObject:@[NSNull.null,@"time",@"",m[@"text"],NSNull.null]];
   [ys addObject:@(round([m[@"y"] doubleValue]-rect.origin.y))];
   [evs addObject:@{@"key":@"",@"direction":@"time",@"sender":@"",@"sender_type":@"time",@"sender_source":@"time_divider",@"has_avatar":@NO}];
   continue;
  }
  if([m[@"system"] boolValue])continue;
  BOOL own=[m[@"own"] boolValue];BOOL structured=[m[@"structured"] boolValue];
  if(!structured){
   if(receipt(text)||systemRow(text)||isSystemNoticeText(text)||[text rangeOfString:@"^[0-9]+条回复$" options:NSRegularExpressionSearch].location!=NSNotFound)continue;
  }
  NSDictionary *ev=structured&&[m[@"evidence"] isKindOfClass:NSDictionary.class]?m[@"evidence"]:fallbackEvidenceFor(m,text,rect);
  if([ev[@"body_incomplete"] boolValue])return nil;
  NSString *who=own?@"":(ev[@"sender"]?:@"身份未确认");
  NSString *evKey=[ev[@"key"] isKindOfClass:NSString.class]?ev[@"key"]:@"";
  id key=evKey.length?evKey:(id)NSNull.null;
  [rows addObject:@[key,own?@"self":@"other",who,m[@"text"],m[@"stamp"]?:NSNull.null]];
  [ys addObject:@(round([m[@"y"] doubleValue]-rect.origin.y))];
  [evs addObject:ev];
 }
 NSUInteger msgCount=0;
 for(NSArray *a in rows)if(![a[1] isEqual:@"time"])msgCount++;
 if(msgCount==0)return nil;
 NSMutableDictionary *rm=[NSMutableDictionary dictionaryWithDictionary:d[@"room_meta"]?:@{}];
 rm[@"source_window"]=@"extra_window_silent";
 NSDictionary *meta=@{@"organization":d[@"profile41"]?:@"",@"room_meta":rm,
                      @"sender_evidence":evs,@"reader_version":@3,@"silent_extra_window":@YES};
 return @[room,rows,ys,NSNull.null,meta];
}

int main(int argc,char **argv){@autoreleasepool{
 [NSApplication sharedApplication];
 [NSApp setActivationPolicy:NSApplicationActivationPolicyProhibited];
 if(!AXIsProcessTrusted()){
  printf("{\"ok\":false,\"reason\":\"accessibility_not_trusted\",\"pages\":[]}\n");
  return 2;
 }
 NSArray *apps=[NSRunningApplication runningApplicationsWithBundleIdentifier:@"com.alibaba.DingTalkMac"];
 if(apps.count!=1){
  printf("{\"ok\":false,\"reason\":\"app_not_running\",\"pages\":[]}\n");
  return 0;
 }
 AXUIElementRef root=AXUIElementCreateApplication([[apps firstObject] processIdentifier]);
 AXUIElementSetMessagingTimeout(root,.8);
 id focus=attr(root,kAXFocusedWindowAttribute);
 id mainWindow=attr(root,kAXMainWindowAttribute);
 NSArray *windows=attr(root,kAXWindowsAttribute);
 CFRelease(root);

 // Match observeDD(): a focused independent chat takes priority over AXMainWindow.
 id primaryWin=focus?:mainWindow;
 NSMutableArray *pages=[NSMutableArray array];
 NSInteger totalWindows=0, extraScanned=0;
 if([windows isKindOfClass:NSArray.class]){
  totalWindows=(NSInteger)windows.count;
  if(!primaryWin&&windows.count)primaryWin=windows.firstObject;
  for(id w in windows){
   if([w isEqual:primaryWin])continue;
   if([attr((__bridge AXUIElementRef)w,kAXMinimizedAttribute) boolValue])continue;
   extraScanned++;
   NSDictionary *d=readDD(w);
   if(!d)continue;
   NSArray *packed=packWindowPage(d);
   if(packed)[pages addObject:packed];
  }
 }
 NSDictionary *out=@{@"ok":@YES,
                     @"total_windows":@(totalWindows),
                     @"extra_windows_scanned":@(extraScanned),
                     @"pages":pages};
 NSData *data=[NSJSONSerialization dataWithJSONObject:out options:0 error:nil];
 if(data){fwrite(data.bytes,1,data.length,stdout);fputc('\n',stdout);}
 return 0;
}}
