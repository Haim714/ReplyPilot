// A compact label immediately above an incoming bubble is a possible sender.
static NSArray *groupLabels(NSArray *visible, NSArray *rows,CGRect frame){
 NSMutableArray *out=[NSMutableArray array];
 NSMutableSet *used=[NSMutableSet set];
 for(NSDictionary *row in rows){
  if([row[@"own"] boolValue]||![row[@"sender"] isEqual:@"身份未确认"]){[out addObject:row];continue;}
  CGFloat y=[row[@"y"] doubleValue];
  NSMutableArray *labels=[NSMutableArray array];
  for(NSDictionary *v in visible){
   CGRect b=[v[@"box"] rectValue];CGFloat dx=b.origin.x-frame.origin.x,dy=y-b.origin.y;
   NSString *s=v[@"text"];
   if([v[@"image"] boolValue]||dx<45||dx>76||dy<18||dy>41||b.size.height>18||CGRectGetMaxY(b)>y+1||!s.length||s.length>32||[used containsObject:v[@"row"]])continue;
   if([s rangeOfString:@"已读|未读|快速阅读|智能识别|看闲忙|撤回|[0-9]:[0-9]|[\\n\\r]" options:NSRegularExpressionSearch].location!=NSNotFound)continue;
   [labels addObject:v];
  }
  if(labels.count==1){
   NSDictionary *label=labels.firstObject;
   [used addObject:label[@"row"]];
   NSMutableDictionary *m=[row mutableCopy];m[@"sender"]=label[@"text"];[out addObject:m];
  }else [out addObject:row];
 }
 NSPredicate *body=[NSPredicate predicateWithBlock:^BOOL(NSDictionary *r,NSDictionary *bindings){return ![used containsObject:r[@"row"]];}];
 return [out filteredArrayUsingPredicate:body];
}
