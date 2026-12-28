// Named group bubbles: headers delimit messages, including nested image quotes.
static NSArray *namedPage(NSArray *nodes, CGRect frame){
 NSMutableArray *heads=[NSMutableArray array];
 NSRegularExpression *stamp=[NSRegularExpression regularExpressionWithPattern:@"([0-9]{1,2}月[0-9]{1,2}日\\s*[0-9]{1,2}:[0-9]{2})" options:0 error:nil];
 for(NSDictionary *n in nodes){
  NSString *s=n[@"text"]; CGRect b=[n[@"box"] rectValue];
  if(!s.length||b.size.height>20)continue;
  CGFloat l=b.origin.x-frame.origin.x,r=CGRectGetMaxX(frame)-CGRectGetMaxX(b);
  BOOL own=r>=46&&r<=78;
  if(!own&&(l<46||l>76))continue;
  NSString *label=[[stamp stringByReplacingMatchesInString:s options:0 range:NSMakeRange(0,s.length) withTemplate:@""] stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
  if([label rangeOfString:@"^[^（(]{1,40}[（(][^）)]{1,40}[）)]$" options:NSRegularExpressionSearch].location==NSNotFound)continue;
  [heads addObject:@{@"name":label,@"own":@(own),@"y":n[@"y"]}];
 }
 if(heads.count<2)return nil;
 NSMutableArray *out=[NSMutableArray array];
 for(NSUInteger i=0;i<heads.count;i++){
  NSDictionary *h=heads[i];BOOL own=[h[@"own"] boolValue];CGFloat y=[h[@"y"] doubleValue];
  CGFloat stop=i+1<heads.count?[heads[i+1][@"y"] doubleValue]-4:CGRectGetMaxY(frame);
  NSString *time=nil; BOOL quoted=NO,picture=NO;NSMutableArray *parts=[NSMutableArray array];id first=nil;
  for(NSDictionary *n in nodes){
   CGRect b=[n[@"box"] rectValue];CGFloat dy=b.origin.y-y;
   NSString *s=n[@"text"];
   if(fabs(dy)<9&&s.length){NSRange m=[stamp rangeOfFirstMatchInString:s options:0 range:NSMakeRange(0,s.length)];if(m.location!=NSNotFound)time=[s substringWithRange:m];}
   if(dy<16||b.origin.y>=stop)continue;
   CGFloat gap=own?CGRectGetMaxX(frame)-CGRectGetMaxX(b):b.origin.x-frame.origin.x;
   if(gap<48||gap>110)continue;
   if([n[@"image"] boolValue]){if(quoted&&b.size.height>30&&b.size.width>24)picture=YES;continue;}
   if(!s.length||[s rangeOfString:@"^(全部已读|已读|未读|[0-9]+人未读|[0-9]+条回复|看闲忙|创建任务|任务列表|我的任务|进入项目|AI听记)$" options:NSRegularExpressionSearch].location!=NSNotFound)continue;
   if(gap>78&&b.size.height<=18&&([s hasSuffix:@":"]||[s hasSuffix:@"："])){quoted=YES;continue;}
   if(quoted&&gap>78){if([s containsString:@"图片"])picture=YES;continue;}
   if(gap>86||b.size.height<14)continue;
   if(!first)first=n[@"row"];
   [parts addObject:s];
  }
  if(!parts.count)continue;
  NSString *body=[parts componentsJoinedByString:@"\n"];
  if(picture)body=[@"[引用图片]\n" stringByAppendingString:body];
  [out addObject:@{@"row":first,@"y":h[@"y"],@"own":@(own),@"sender":own?@"我":h[@"name"],@"text":body,@"simple":@NO,@"recovered":@YES,@"stamp":time?:NSNull.null}];
 }
 return out.count?out:nil;
}
