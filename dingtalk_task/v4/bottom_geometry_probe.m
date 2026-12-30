// 只读独立底部证据探测：不切窗、不移鼠、不碰剪贴板、不滚动。
// 从聊天 AXWebArea 的内容容器底边与底部工具条/可视区底边关系、AXVerticalScrollBar、
// 以及“回到最新消息”负向提示中，给出与数据库无关的 at-bottom 证据。
#define main unusedDesk
#import "reader_trial.inc"
#undef main
#import "native_table_reader.inc"

static BOOL containsJumpHint(NSString *s){
 if(!s.length)return NO;
 return [s containsString:@"回到最新消息"]||[s containsString:@"回到底部"]||[s containsString:@"返回最新消息"];
}

static void scanHints(id node,int depth,int *budget,NSMutableArray *hints){
 if(depth>18||*budget<=0)return;
 (*budget)--;
 NSString *role=roleOf(node);
 if([role isEqual:@"AXStaticText"]||[role isEqual:@"AXButton"]){
  NSString *t=trim(attr((__bridge AXUIElementRef)node,kAXTitleAttribute));
  if(!t.length)t=trim(attr((__bridge AXUIElementRef)node,kAXDescriptionAttribute));
  if(containsJumpHint(t))[hints addObject:@"jump_to_bottom_hint"];
 }
 for(id c in children(node))scanHints(c,depth+1,budget,hints);
}


// P0-02 (4062): target a specific chat window by its AX room title so cross-session /
// background-read / popout-window verification measures THAT window's own geometry.
static NSDictionary *observeExactRoom(NSString *want){
 NSArray *apps=[NSRunningApplication runningApplicationsWithBundleIdentifier:@"com.alibaba.DingTalkMac"];
 if(apps.count!=1)return nil;
 AXUIElementRef root=AXUIElementCreateApplication([[apps firstObject] processIdentifier]);
 AXUIElementSetMessagingTimeout(root,.6);
 NSArray *windows=attr(root,kAXWindowsAttribute);
 CFRelease(root);
 NSDictionary *hit=nil;
 if(![windows isKindOfClass:NSArray.class])return nil;
 for(id w in windows){
  if([attr((__bridge AXUIElementRef)w,kAXMinimizedAttribute) boolValue])continue;
  NSDictionary *page=readDD(w);
  NSString *title=page[@"room"];
  if(!title.length||[title containsString:@"未核实"])continue;
  if(![title isEqualToString:want])continue;
  if(hit)return nil;
  hit=page;
 }
 return hit;
}
int main(int argc,char **argv){@autoreleasepool{
 [NSApplication sharedApplication];[NSApp setActivationPolicy:NSApplicationActivationPolicyProhibited];
 if(!AXIsProcessTrusted()){fprintf(stdout,"{\"ok\":false,\"reason\":\"accessibility_not_trusted\",\"independent_bottom_evidence\":false}\n");return 2;}
 NSString *wantRoom=nil;if(argc>=3&&strcmp(argv[1],"--room-title")==0)wantRoom=[NSString stringWithUTF8String:argv[2]];NSDictionary *d=wantRoom?observeExactRoom(wantRoom):observeDD();
 if(!d){NSDictionary *nt=ntObserve(wantRoom);if(nt&&(!wantRoom||[nt[@"room"] isEqual:wantRoom])){
   int budget=2500;NSMutableArray *hints=[NSMutableArray array];scanHints(nt[@"web"],0,&budget,hints);
   BOOL valid=budget>0&&!hints.count&&[nt[@"nativeBottom"] boolValue];
   NSDictionary *report=@{@"ok":@YES,@"room":nt[@"room"],@"reason":@"native_scrollbar_geometry",@"jump_hint":@(hints.count>0),@"has_content_geometry":@YES,@"at_bottom_geometry":@(valid),@"independent_bottom_evidence":@(valid)};
   NSData *buf=[NSJSONSerialization dataWithJSONObject:report options:0 error:nil];fwrite(buf.bytes,1,buf.length,stdout);return 0;
 }}
 id web=d[@"web"];NSString *webURL=([web isKindOfClass:NSObject.class]?[NSString stringWithFormat:@"%@",attr((__bridge AXUIElementRef)web,kAXURLAttribute)]:@"");
 if(!web||![d[@"room"] length]||[d[@"room"] containsString:@"未核实"]){
  fprintf(stdout,"{\"ok\":false,\"reason\":\"session_unverified\",\"independent_bottom_evidence\":false}\n");return 0;
 }
 CGRect rect=boxOf((__bridge AXUIElementRef)web);
 if(rect.size.width<220||rect.size.height<160){
  fprintf(stdout,"{\"ok\":false,\"reason\":\"chat_area_too_small\",\"independent_bottom_evidence\":false}\n");return 0;
 }
 // 1) AXVerticalScrollBar 归一化位置（存在时优先）
 id cursor=NSNull.null;
 id ancestor=web;
 for(int k=0;k<6&&ancestor;k++){
  AXUIElementRef element=(__bridge AXUIElementRef)ancestor;
  id scrollbar=attr(element,kAXVerticalScrollBarAttribute);
  if(scrollbar){
   AXUIElementRef axis=(__bridge AXUIElementRef)scrollbar;CGRect b=boxOf(axis);
   NSNumber *v=attr(axis,kAXValueAttribute),*lo=attr(axis,kAXMinValueAttribute),*hi=attr(axis,kAXMaxValueAttribute);
   if(fabs(CGRectGetMaxX(b)-CGRectGetMaxX(rect))<24&&b.size.height>rect.size.height*.55&&[v isKindOfClass:NSNumber.class]&&[lo isKindOfClass:NSNumber.class]&&[hi isKindOfClass:NSNumber.class]&&hi.doubleValue>lo.doubleValue){
    cursor=@((v.doubleValue-lo.doubleValue)/(hi.doubleValue-lo.doubleValue));break;
   }
  }
  ancestor=attr(element,kAXParentAttribute);
 }
 // 2) 内容容器底边 vs 底部工具条/可视区底边（独立几何证据）
 NSArray *direct=children(web);
 id content=nil;CGFloat contentH=0;
 for(id node in direct){
  if(![roleOf(node) isEqual:@"AXGroup"])continue;
  CGRect b=boxOf((__bridge AXUIElementRef)node);
  if(b.size.width>rect.size.width*.6&&b.size.height>rect.size.height*.8&&b.size.height>contentH){
   content=node;contentH=b.size.height;
  }
 }
 CGFloat toolbarY=rect.size.height;
 BOOL toolbarsFound=NO;
 for(id node in direct){
  CGRect b=boxOf((__bridge AXUIElementRef)node);
  if(b.size.width>rect.size.width*.5&&b.size.height>=12&&b.size.height<70){
   CGFloat y=b.origin.y-rect.origin.y;
   if(y>rect.size.height*.75&&y<toolbarY){toolbarY=y;toolbarsFound=YES;}
  }
 }
 BOOL hasGeometry=NO,atBottomGeometry=NO;
 CGFloat contentBottom=0,gap=0;
 if(content){
  CGRect cb=boxOf((__bridge AXUIElementRef)content);
  contentBottom=(cb.origin.y+cb.size.height)-rect.origin.y;
  gap=toolbarY-contentBottom;
  hasGeometry=YES;
  // 内容底边落在底部工具条/可视区底边附近（允许 40px 内边距），说明下方没有未显示的新内容。
  atBottomGeometry=(gap>=-40&&gap<=72);
 }
 // 3) 负向证据：回到最新消息/回到底部提示
 NSMutableArray *hints=[NSMutableArray array];int budget=4000;
 scanHints(web,0,&budget,hints);
 BOOL jumpHint=hints.count>0;
 BOOL cursorOk=[cursor isKindOfClass:NSNumber.class]&&[cursor doubleValue]>=0.92;
 BOOL independent=jumpHint?NO:(cursorOk||atBottomGeometry);
 NSString *reason=jumpHint?@"jump_to_bottom_hint_visible":(cursorOk?@"ax_scrollbar_at_bottom":(atBottomGeometry?@"ax_content_bottom_geometry":@"no_independent_bottom_evidence"));
 NSDictionary *out=@{@"ok":@YES,@"reason":reason,@"independent_bottom_evidence":@(independent),
  @"jump_hint":@(jumpHint),@"scroll_cursor":cursor?:NSNull.null,
  @"has_content_geometry":@(hasGeometry),@"content_bottom":@(round(contentBottom)),
  @"toolbar_y":@(round(toolbarY)),@"bottom_gap":@(round(gap)),
  @"at_bottom_geometry":@(atBottomGeometry),@"toolbar_detected":@(toolbarsFound),
  @"web_height":@(round(rect.size.height)),@"room":(d[@"room"]?:@""),@"web_url":(webURL?:@"")};
 NSData *data=[NSJSONSerialization dataWithJSONObject:out options:0 error:nil];
 fwrite(data.bytes,1,data.length,stdout);return 0;}}
