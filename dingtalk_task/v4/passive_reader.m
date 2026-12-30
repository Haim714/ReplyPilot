#define main unusedDesk
#import "reader_trial.inc"
#undef main
#import "native_table_reader.inc"
/* 仅在退出码 4 时输出脱敏状态类别，不含会话标题、正文或窗口坐标。 */
static NSString *diagnoseStage(id web,NSString *room){
 NSString *why=ddReason?:@"";
 NSArray *apps=[NSRunningApplication runningApplicationsWithBundleIdentifier:@"com.alibaba.DingTalkMac"];
 if(apps.count==0)return @"app_not_running";
 if(apps.count!=1)return @"session_ambiguous";
 AXUIElementRef root=AXUIElementCreateApplication([[apps firstObject] processIdentifier]);
 AXUIElementSetMessagingTimeout(root,.6);
 NSArray *wins=attr(root,kAXWindowsAttribute);
 NSInteger total=0,minimized=0;
 if([wins isKindOfClass:NSArray.class])for(id w in wins){total++;if([attr((__bridge AXUIElementRef)w,kAXMinimizedAttribute) boolValue])minimized++;}
 CFRelease(root);
 if(total>0&&minimized==total)return @"window_minimized";
 if([why containsString:@"多个候选"])return @"session_ambiguous";
 if([why containsString:@"聊天区域"]||[why containsString:@"尺寸"]||[why containsString:@"节点上限"])return @"chat_area_not_found";
 if([why containsString:@"没有提供聊天网页"]||[why containsString:@"文字气泡"]||[why containsString:@"可见文字"])return @"non_chat_page";
 if(total==0&&[why containsString:@"未找到唯一"])return @"window_not_found";
 if(!room.length||[room containsString:@"未核实"])return @"session_title_missing";
 if(!web)return @"chat_area_not_found";
 return @"window_or_session_unverified";
}
// 备用路径统一发言人证据：支持嵌套容器查找头像、AXURL 及 AXDescription/AXTitle/AXHelp 姓名，
// 输出与 structured.inc 同构的证据字典。
static NSDictionary *fallbackEvidenceFor(NSDictionary *m,NSString *body,CGRect frame){
 BOOL own=[m[@"own"] boolValue];
 NSString *existing=trim(m[@"sender"]?:@"");
 if(!existing.length)existing=own?@"我":@"身份未确认";
 id row=m[@"row"];
 id avatar=nil;NSString *avatarURL=@"",*avatarDesc=@"";
 if(row){
  int budget=80;
  findAvatarInNode(row,0,&budget,&avatar,&avatarURL,&avatarDesc);
  // 若 row 本身是气泡内文本节点（如 edgeRows/namedPage），向上最多 2 层同消息容器内找头像（不跨出消息容器）。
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
int main(int argc,char **argv){@autoreleasepool{
 [NSApplication sharedApplication];[NSApp setActivationPolicy:NSApplicationActivationPolicyProhibited]; if(!AXIsProcessTrusted())return 2;
 BOOL allowNative=argc==2&&!strcmp(argv[1],"--native-readonly");
 if(argc!=1&&!allowNative)return 3;
 NSDictionary *d=observeDD();
 // 4074 P0-01: try the feature-based native chat-window reader on ANY DD failure,
 // not just "没有提供聊天网页". Auxiliary windows are filtered by ntPage() itself.
 if(allowNative&&!d)d=ntObserve(nil);
 id web=d[@"web"];NSString *room=d[@"room"];
 if(!web||!room.length||[room containsString:@"未核实"]){
  NSString *stage=diagnoseStage(web,room);
  if(allowNative&&ntObserveReason.length){
   if([ntObserveReason isEqualToString:@"window_minimized"])stage=@"window_minimized";
   else if([ntObserveReason isEqualToString:@"non_chat_page"])stage=@"non_chat_page";
   else if([ntObserveReason isEqualToString:@"app_not_running"])stage=@"app_not_running";
   else stage=@"session_ambiguous"; // multiple real chat windows -> pause, never kill the listener
  }
  NSString *diag=[NSString stringWithFormat:@"web=%d|room=%lu|hdr=%@|why=%d|nt=%@",web!=nil,(unsigned long)room.length,lastHeaderDiag?:@"",(int)(ddReason.length),ntObserveReason?:@""];
  fprintf(stderr,"{\"stage\":\"%s\",\"diag\":\"%s\"}\n",stage.UTF8String,diag.UTF8String);
  return 4;
 }
 CGRect rect=boxOf((__bridge AXUIElementRef)web);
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
 NSMutableArray *rows=[NSMutableArray array],*ys=[NSMutableArray array],*evs=[NSMutableArray array];
 // The bubble fallback deliberately drops centered labels. Collect those independently.
 NSMutableArray *visible=[NSMutableArray array],*ordered=[d[@"rows"] mutableCopy];int budget=18000;
 if(![d[@"nativeTable"] boolValue])positionedText(web,rect,0,&budget,visible);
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
  // 仅对非结构化备用扫描按文案过滤回执/控件/系统行；已确认位于真实 DOM 气泡内的消息不按正文字符串误杀。
  if(!structured){
   if(receipt(text)||systemRow(text)||isSystemNoticeText(text)||[text rangeOfString:@"^[0-9]+条回复$" options:NSRegularExpressionSearch].location!=NSNotFound)continue;
  }
  NSDictionary *ev=structured&&[m[@"evidence"] isKindOfClass:NSDictionary.class]?m[@"evidence"]:fallbackEvidenceFor(m,text,rect);
  if([ev[@"body_incomplete"] boolValue]){
   fprintf(stderr,"incomplete_bubble\n");return 6;
  }
  NSString *who=own?@"":(ev[@"sender"]?:@"身份未确认");
  NSString *evKey=[ev[@"key"] isKindOfClass:NSString.class]?ev[@"key"]:@"";
  id key=evKey.length?evKey:(id)NSNull.null;
  [rows addObject:@[key,own?@"self":@"other",who,m[@"text"],m[@"stamp"]?:NSNull.null]];
  [ys addObject:@(round([m[@"y"] doubleValue]-rect.origin.y))];
  [evs addObject:ev];
 }
 if(!rows.count||[rows filteredArrayUsingPredicate:[NSPredicate predicateWithBlock:^BOOL(NSArray *a,NSDictionary *unused){return ![a[1] isEqual:@"time"];}]].count==0)return 5;
 NSDictionary *meta=@{@"organization":d[@"profile41"]?:@"",@"room_meta":d[@"room_meta"]?:@{},
                      @"sender_evidence":evs,@"reader_version":@3};
 if([d[@"nativeTable"] boolValue]){NSMutableDictionary *extra=[meta mutableCopy];extra[@"reader_path"]=@"native_table";cursor=d[@"nativeCursor"]?:NSNull.null;extra[@"native_bottom"]=d[@"nativeBottom"]?:@NO;extra[@"read_only"]=@YES;meta=extra;}
 NSData *data=[NSJSONSerialization dataWithJSONObject:@[room,rows,ys,cursor,meta] options:0 error:nil];
 fwrite(data.bytes,1,data.length,stdout);return 0;}}
