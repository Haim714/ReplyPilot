// Some WebKit avatars are drawn as backgrounds, not AXImage elements.
static NSArray *edgeRows(NSArray *nodes, CGRect frame){
 NSMutableArray *items=[NSMutableArray array];
 for(NSDictionary *v in nodes){
  CGRect b=[v[@"box"] rectValue];
  CGFloat l=CGRectGetMinX(b)-CGRectGetMinX(frame),r=CGRectGetMaxX(frame)-CGRectGetMaxX(b);
  CGFloat gap=MIN(l,r);BOOL own=r<l, image=[v[@"image"] boolValue];
  // The image action can remain accessible when the preview is clipped.
  if(!image && [v[@"text"] containsString:@"快速阅读"] && [v[@"text"] containsString:@"智能识别图片"] && gap>=40 && gap<=110){
   NSDictionary *prev=items.lastObject;
   BOOL duplicate=[prev[@"text"] isEqual:@"[图片]"] && [prev[@"own"] boolValue]==own && b.origin.y-[prev[@"y"] doubleValue]<frame.size.height;
   if(!duplicate && b.origin.y-frame.origin.y<90 && !items.count){
    [items addObject:@{@"row":v[@"row"],@"own":@(own),@"sender":own?@"我":@"身份未确认",@"text":@"[图片]",@"simple":@NO,@"recovered":@YES,@"inferred":@YES,@"y":@(b.origin.y)}];
    fprintf(stderr,"顶部图片占位：由图片专属操作推断\n");
   }
   continue;
  }
  if(gap<40||gap>92||!CGRectIntersectsRect(frame,b))continue;
  if(!image&&!CGRectContainsPoint(frame,CGPointMake(CGRectGetMidX(b),CGRectGetMidY(b))))continue;
  NSString *s=v[@"text"];
  if(image){
   if(b.size.width<34||b.size.height<18||CGRectIntersection(frame,b).size.height<8)continue;
   s=(fabs(b.size.width-b.size.height)<5&&b.size.width<=64)?@"[表情]":@"[图片]";
  }else{
   if(gap<50||!s.length||[s containsString:@"快速阅读"]||[s containsString:@"智能识别图片"]||[@[@"已读",@"未读",@"看闲忙",@"请输入消息",@"发送",@"撤回",@"更多"] containsObject:s])continue;
   if(fabs(CGRectGetMidX(b)-CGRectGetMidX(frame))<30&&[s rangeOfString:@"[0-9]{1,2}:[0-9]{2}" options:NSRegularExpressionSearch].location!=NSNotFound)continue;
  }
  NSDictionary *last=items.lastObject;
  if(last&&fabs([last[@"y"] doubleValue]-b.origin.y)<5&&[last[@"text"] isEqual:s])continue;
  [items addObject:@{@"row":v[@"row"],@"own":@(own),@"sender":own?@"我":@"身份未确认",@"text":s,@"simple":@NO,@"recovered":@YES,@"y":@(b.origin.y)}];
 }
 return items;
}
