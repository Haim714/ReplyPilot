// Cocoa DingTalk: only read the transcript under the conversation header, never AXList previews.
static CGRect ntBox(id e){return boxOf((__bridge AXUIElementRef)e);}
static id ntAttr(id e,CFStringRef key){return attr((__bridge AXUIElementRef)e,key);}
static NSString *ntText(id e,CFStringRef key){id v=ntAttr(e,key);return [v isKindOfClass:NSString.class]?trim(v):@"";}
static void ntCollect(id e,NSInteger depth,NSMutableArray *areas,NSMutableArray *lists,NSMutableArray *titles,int *budget){
 if(depth>18||--*budget<0)return;
 NSString *r=roleOf(e);
 if([r isEqual:@"AXList"]){if([ntAttr(e,kAXSelectedChildrenAttribute) count]==1)[lists addObject:e];return;}
 if([r isEqual:@"AXScrollArea"]){[areas addObject:e];return;}
 if([r isEqual:@"AXStaticText"]){[titles addObject:e];return;}
 if([@[@"AXTable",@"AXRow",@"AXOutline",@"AXWebArea",@"AXButton",@"AXTextArea",@"AXMenu"] containsObject:r])return;
 for(id child in children(e))ntCollect(child,depth+1,areas,lists,titles,budget);
}
static NSString *ntSelected(id list){
 NSArray *a=ntAttr(list,kAXSelectedChildrenAttribute);
 if(a.count!=1||![roleOf(a.firstObject) isEqual:@"AXRow"])return nil;
 return ntText(a.firstObject,kAXDescriptionAttribute);
}
static BOOL ntVisible(CGRect b,CGRect view){
 return b.size.width>0&&b.size.height>0&&CGRectContainsRect(CGRectInset(view,-2,-2),b);
}
// 4075 P1-2: A long multi-paragraph message bubble can be taller than the remaining viewport
// so its top edge scrolls above `view.origin.y` while its bottom sits cleanly inside `view`.
// Its Cocoa AXValue still holds the FULL message text; never admit bottom-clipped bubbles.
static BOOL ntTallBubbleVisible(CGRect b,CGRect view){
 if(b.size.width<=0||b.size.height<120)return NO;
 if(CGRectGetMinX(b)<CGRectGetMinX(view)-2||CGRectGetMaxX(b)>CGRectGetMaxX(view)+2)return NO;
 return CGRectGetMinY(b)<CGRectGetMinY(view)&&CGRectGetMaxY(b)>=CGRectGetMinY(view)+18&&CGRectGetMaxY(b)<=CGRectGetMaxY(view)+2;
}
// The first complete text can sit below an avatar clipped by the top edge.
// Only use that image as directional evidence; never relax text visibility.
static BOOL ntAvatarVisible(CGRect b,CGRect view){
 if(b.size.width<24||b.size.width>54||fabs(b.size.width-b.size.height)>=2)return NO;
 if(CGRectGetMinX(b)<CGRectGetMinX(view)||CGRectGetMaxX(b)>CGRectGetMaxX(view))return NO;
 CGFloat clipped=MAX(0,CGRectGetMinY(view)-CGRectGetMinY(b));
 return clipped<=MIN(24,b.size.height*.6)&&CGRectGetMaxY(b)<=CGRectGetMaxY(view)+2;
}
static BOOL ntAvatarForTallBubble(CGRect b,CGRect view){
 if(b.size.width<24||b.size.width>54||fabs(b.size.width-b.size.height)>=2)return NO;
 if(CGRectGetMinX(b)<CGRectGetMinX(view)||CGRectGetMaxX(b)>CGRectGetMaxX(view))return NO;
 return CGRectGetMaxY(b)<=CGRectGetMaxY(view)+2&&CGRectGetMinY(b)>=CGRectGetMinY(view)-2400;
}
static NSDictionary *ntPage(id win){
 NSMutableArray *areas=[NSMutableArray array],*lists=[NSMutableArray array],*titles=[NSMutableArray array];int budget=6000;
 ntCollect(win,0,areas,lists,titles,&budget);if(budget<=0)return nil;
 id table=nil,viewport=nil;
 for(id a in areas){CGRect b=ntBox(a);if(b.size.width<220||b.size.height<160)continue;
  for(id c in children(a))if([roleOf(c) isEqual:@"AXTable"]&&fabs(ntBox(c).origin.x-b.origin.x)<6&&fabs(ntBox(c).size.width-b.size.width)<24){if(table)return nil;table=c;viewport=a;}}
 if(!table)return nil;
 CGRect frame=ntBox(viewport);id matchedList=nil,header=nil,editor=nil;NSString *room=nil;
 for(id l in lists){CGRect b=ntBox(l);if(fabs(CGRectGetMaxX(b)-frame.origin.x)>24||b.size.height<150)continue;
  NSString *name=ntSelected(l);if(!name.length||name.length>128)continue;
  for(id t in titles){CGRect z=ntBox(t);CGFloat gap=frame.origin.y-CGRectGetMaxY(z);
   if(gap<0||gap>80||z.origin.x<frame.origin.x||CGRectGetMaxX(z)>CGRectGetMaxX(frame)||![ntText(t,kAXValueAttribute) isEqual:name])continue;
   if(header)return nil;header=t;room=name;matchedList=l;}}
 if(!room.length)return nil;
 for(id a in areas){CGRect b=ntBox(a);CGFloat gap=b.origin.y-CGRectGetMaxY(frame);
  if(gap < -3||gap>160||fabs(CGRectGetMidX(b)-CGRectGetMidX(frame))>50||b.size.width<frame.size.width*.55)continue;
  for(id c in children(a))if([roleOf(c) isEqual:@"AXTextArea"]){if(editor)return nil;editor=c;}}
 if(!editor)return nil;
 NSArray *items=children(table);if(!items.count||items.count>20000)return nil;
 NSMutableArray *avatars=[NSMutableArray array],*tallAvatars=[NSMutableArray array],*texts=[NSMutableArray array],*senderBtns=[NSMutableArray array],*rows=[NSMutableArray array];
 for(id c in items){NSString *role=roleOf(c);CGRect b=ntBox(c);
  if([role isEqual:@"AXImage"]&&ntAvatarForTallBubble(b,frame)){
   CGFloat left=b.origin.x-frame.origin.x,right=CGRectGetMaxX(frame)-CGRectGetMaxX(b);
   if(MIN(left,right)>=0&&MIN(left,right)<28){
    NSDictionary *avItem=@{ @"box":[NSValue valueWithRect:b],@"own":@(right<left)};
    [tallAvatars addObject:avItem];
    if(ntAvatarVisible(b,frame))[avatars addObject:avItem];
   }
  }else if([role isEqual:@"AXTextArea"]&&(ntVisible(b,frame)||ntTallBubbleVisible(b,frame))){[texts addObject:c];}
  else if(!ntVisible(b,frame))continue;
  else if([role isEqual:@"AXButton"]&&b.size.width>=12&&b.size.height>=12&&b.size.height<=28&&b.origin.x<frame.origin.x+frame.size.width*.55){
   NSString *sname=ntText(c,kAXTitleAttribute);
   if(sname.length>=1&&sname.length<=48)[senderBtns addObject:@{@"box":[NSValue valueWithRect:b],@"name":sname}];
  }
  else if([role isEqual:@"AXStaticText"]&&fabs(CGRectGetMidX(b)-CGRectGetMidX(frame))<10){NSString *s=ntText(c,kAXValueAttribute);if(timeLabel(s))[rows addObject:@{@"text":s,@"anchor":@YES,@"y":@(b.origin.y)}];}
 }
 NSMutableSet *used=[NSMutableSet set];
 for(id t in texts){CGRect b=ntBox(t);NSString *body=ntText(t,kAXValueAttribute);if(!body.length)continue;
  NSNumber *side=nil;
  CGRect matchedAv=CGRectZero;
  BOOL isTall=ntTallBubbleVisible(b,frame);
  NSArray *avPool=isTall?tallAvatars:avatars;
  for(NSDictionary *a in avPool){CGRect ab=[a[@"box"] rectValue];BOOL own=[a[@"own"] boolValue];
   CGFloat gap=own?ab.origin.x-CGRectGetMaxX(b):b.origin.x-CGRectGetMaxX(ab);
   CGFloat dy=b.origin.y-ab.origin.y;
   if(dy< -5||dy>62||gap<6||gap>54)continue;
   if(side&&side.boolValue!=own)return nil;side=a[@"own"];matchedAv=ab;
  }
  if(!side){
   // Quote-reply / multi-line header bubble: reply text can sit 63..260px below its own avatar.
   // Only bind when NO other message's avatar sits vertically between that avatar and this text!
   CGFloat bestDy=9999;
   for(NSDictionary *a in avPool){CGRect ab=[a[@"box"] rectValue];BOOL own=[a[@"own"] boolValue];
    CGFloat gap=own?ab.origin.x-CGRectGetMaxX(b):b.origin.x-CGRectGetMaxX(ab);
    CGFloat dy=b.origin.y-ab.origin.y;
    if(dy<=62||dy>260||gap<6||gap>54)continue;
    BOOL blocked=NO;
    for(NSDictionary *other in avPool){
     CGRect ob=[other[@"box"] rectValue];
     if(ob.origin.y>ab.origin.y+12&&ob.origin.y<=b.origin.y+5){blocked=YES;break;}
    }
    if(blocked)continue;
    if(dy<bestDy){bestDy=dy;side=a[@"own"];matchedAv=ab;}
   }
  }
  if(!side){
   // Skip top-edge clipped bubbles (<70px from top) AND centered non-bubble system/card widgets
   // (neither left-aligned nor right-aligned) so a single rich card never blinds the whole room.
   CGFloat leftM=b.origin.x-frame.origin.x, rightM=CGRectGetMaxX(frame)-CGRectGetMaxX(b);
   if(b.origin.y - frame.origin.y < 70 || (leftM > 90 && rightM > 90))continue;
   return nil;
  }
  if([used containsObject:@(b.origin.y)])continue;
  [used addObject:@(b.origin.y)];
  NSString *sender=side.boolValue?@"我":@"身份未确认";
  if(!side.boolValue&&senderBtns.count){
   NSString *hitName=nil;
   for(NSDictionary *sb in senderBtns){
    CGRect sbox=[sb[@"box"] rectValue];
    CGFloat sdx=sbox.origin.x-CGRectGetMaxX(matchedAv);
    CGFloat sdy=fabs(sbox.origin.y-matchedAv.origin.y);
    if(sdx>=-2&&sdx<=40&&sdy<=14&&CGRectGetMaxY(sbox)<=b.origin.y+6){
     if(hitName&&![hitName isEqual:sb[@"name"]]){hitName=nil;break;}
     hitName=sb[@"name"];
    }
   }
   if(hitName.length)sender=hitName;
  }
  [rows addObject:@{@"row":t,@"text":body,@"own":side,@"sender":sender,@"box":[NSValue valueWithRect:b],@"y":@(b.origin.y)}];
 }
 if(!used.count||![ntSelected(matchedList) isEqual:room]||![ntText(header,kAXValueAttribute) isEqual:room]||!CGRectEqualToRect(ntBox(viewport),frame)||![children(table) isEqual:items])return nil;
 for(NSDictionary *m in rows)if(m[@"row"]&&(![ntText(m[@"row"],kAXValueAttribute) isEqual:m[@"text"]]||!CGRectEqualToRect(ntBox(m[@"row"]),[m[@"box"] rectValue])))return nil;
 id scroll=nil;
 for(id v in children(viewport))if([roleOf(v) isEqual:@"AXScrollBar"]&&[ntText(v,kAXOrientationAttribute) isEqual:@"AXVerticalOrientation"]){if(scroll)return nil;scroll=v;}
 id fraction=scroll?ntAttr(scroll,kAXValueAttribute):nil;
 BOOL hasCursor=[fraction isKindOfClass:NSNumber.class]&&[fraction doubleValue]>=0&&[fraction doubleValue]<=1;
 CGRect doc=ntBox(table);
 BOOL geometry=CGRectGetMaxY(doc)<=CGRectGetMaxY(frame)+2&&CGRectGetMaxY(doc)>=CGRectGetMaxY(frame)-90;
 BOOL bottom=geometry&&hasCursor&&[fraction doubleValue]>=0.9999;
 return @{@"editor":editor,@"nativeBottom":@(bottom),@"nativeCursor":hasCursor?fraction:NSNull.null,@"web":viewport,@"room":room,@"rows":rows,@"nativeTable":@YES,@"readOnly":@YES};
}
/* 4074 P0-01: a non-minimized auxiliary window (file preview, settings, dock panel)
   must never disable chat reading. Iterate EVERY window and keep only windows that
   actually expose the full chat feature set (message table + session list + header +
   composer) via ntPage(). Auxiliary windows simply fail ntPage() and are ignored. */
static NSString *ntObserveReason=nil;
static NSDictionary *ntObserve(NSString *wantRoom){
 ntObserveReason=nil;
 NSArray *apps=[NSRunningApplication runningApplicationsWithBundleIdentifier:@"com.alibaba.DingTalkMac"];
 if(apps.count!=1){ntObserveReason=@"app_not_running";return nil;}
 AXUIElementRef app=AXUIElementCreateApplication([apps.firstObject processIdentifier]);AXUIElementSetMessagingTimeout(app,.6);
 NSArray *wins=attr(app,kAXWindowsAttribute);
 id axMain=attr(app,kAXMainWindowAttribute),axFocused=attr(app,kAXFocusedWindowAttribute);
 NSInteger vis=0,minimized=0;
 NSMutableArray *chats=[NSMutableArray array];
 if([wins isKindOfClass:NSArray.class])for(id w in wins){
  if([ntAttr(w,kAXMinimizedAttribute) boolValue]){minimized++;continue;}
  vis++;
  NSDictionary *res=ntPage(w);
  if(!res){[NSThread sleepForTimeInterval:0.04];res=ntPage(w);} // brief redraw retry
  if(!res)continue; // auxiliary/non-chat window: does NOT compete
  NSMutableDictionary *m=[res mutableCopy];
  m[@"windowCount"]=@(vis+minimized);
  m[@"chatWindowCount"]=@((NSInteger)chats.count+1);
  m[@"auxiliaryWindowCount"]=@(vis-(NSInteger)chats.count-1);
  [chats addObject:@{@"win":w,@"res":m,@"room":res[@"room"]?:@""}];
 }
 CFRelease(app);
 if(!vis){ntObserveReason=@"window_minimized";return nil;}
 if(!chats.count){ntObserveReason=@"non_chat_page";return nil;}
 if(chats.count==1)return chats.firstObject[@"res"];
 // More than one REAL chat window: verify the target conversation before trusting any read.
 NSMutableArray *hits=[NSMutableArray array];
 if(wantRoom.length)for(NSDictionary *c in chats)if([c[@"room"] isEqual:wantRoom])[hits addObject:c];
 if(hits.count==1)return hits.firstObject[@"res"];
 if(!wantRoom.length){
  for(id pref in @[axFocused?:NSNull.null,axMain?:NSNull.null]){
   if([pref isKindOfClass:NSNull.class])continue;
   for(NSDictionary *c in chats)if(CFEqual((__bridge CFTypeRef)c[@"win"],(__bridge CFTypeRef)pref)){hits=[@[c] mutableCopy];break;}
   if(hits.count==1)break;
  }
  if(hits.count==1)return hits.firstObject[@"res"];
 }
 // Ambiguous target: pause sending/reading, but the listening service stays alive (4073 ReaderError guard).
 ntObserveReason=(wantRoom.length&&!hits.count)?@"target_room_ambiguous":@"multiple_chat_windows";
 return nil;
}
