// Narrow fallback for the group assistant card layout. Match labels, not message prose.
static NSArray *cardPage(NSArray *nodes,CGRect frame){
 NSMutableArray *headers=[NSMutableArray array];BOOL assistant=NO;
 for(NSDictionary *n in nodes){
  NSString *s=n[@"text"];CGRect b=[n[@"box"] rectValue];
  CGFloat left=CGRectGetMinX(b)-CGRectGetMinX(frame),right=CGRectGetMaxX(frame)-CGRectGetMaxX(b);
  if(!s.length||b.size.height>19)continue;
  BOOL bot=left>=50&&left<76&&[s hasPrefix:@"AI小钉"];
  BOOL me=right>=50&&right<76&&[s rangeOfString:@"^.{1,32}[(（].{1,32}[)）]$" options:NSRegularExpressionSearch].location!=NSNotFound;
  if(bot||me){[headers addObject:@{@"y":n[@"y"],@"own":@(me)}];assistant|=bot;}
 }
 if(!assistant||headers.count<2)return nil;
 NSMutableArray *result=[NSMutableArray array];
 for(NSInteger i=-1;i<(NSInteger)headers.count;i++){
  CGFloat start=i<0?CGRectGetMinY(frame):[headers[i][@"y"] doubleValue]+18;
  CGFloat end=i+1<(NSInteger)headers.count?[headers[i+1][@"y"] doubleValue]:CGRectGetMaxY(frame);
  BOOL own=i>=0&&[headers[i][@"own"] boolValue];
  NSMutableArray *parts=[NSMutableArray array];NSDictionary *first=nil;CGFloat last=-100;
  for(NSDictionary *n in nodes){
   CGRect b=[n[@"box"] rectValue];NSString *s=n[@"text"];CGFloat y=b.origin.y;
   if(!s.length||y<start||y>=end||b.size.height<14||CGRectGetMinX(b)-CGRectGetMinX(frame)<62)continue;
   if([s rangeOfString:@"^([0-9]+(人未读|条回复)|已读|未读|智能群助手|\\\\[交互卡片消息\\\\])$" options:NSRegularExpressionSearch].location!=NSNotFound)continue;
   if(!first&&b.size.height<=16&&b.origin.x-frame.origin.x>80)continue;
   if(!first)first=n;
   if(parts.count&&fabs(y-last)<5)parts[parts.count-1]=[parts.lastObject stringByAppendingString:s];else [parts addObject:s];
   last=y;
  }
  if(!first){if(i<0)continue;return nil;}
  [result addObject:@{@"row":first[@"row"],@"y":first[@"y"],@"own":@(own),@"sender":own?@"我":(i<0?@"身份未确认":@"AI小钉"),@"text":[parts componentsJoinedByString:@"\n"],@"simple":@NO,@"recovered":@YES}];
 }
 return result;
}
