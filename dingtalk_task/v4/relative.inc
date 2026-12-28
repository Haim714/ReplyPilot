static NSArray *relativeRows(NSArray *visible,CGRect frame){
 NSMutableArray *anchors=[NSMutableArray array],*result=[NSMutableArray array];
 for(NSDictionary *v in visible){if(![v[@"image"] boolValue])continue;
 CGRect b=[v[@"box"] rectValue];CGFloat x=(CGRectGetMidX(b)-frame.origin.x)/MAX(1,frame.size.width);
 if((x<.28||x>.72)&&b.size.height>=18&&fabs(b.size.width-b.size.height)<10)[anchors addObject:v];}
 for(NSUInteger i=0;i<anchors.count;i++){
 CGRect a=[anchors[i][@"box"] rectValue];BOOL own=CGRectGetMidX(a)>CGRectGetMidX(frame);
 CGFloat stop=i+1<anchors.count?[anchors[i+1][@"box"] rectValue].origin.y-4:CGRectGetMaxY(frame);
 NSMutableArray *words=[NSMutableArray array];NSString *name=nil;
 for(NSDictionary *v in visible){if([v[@"image"] boolValue])continue;CGRect b=[v[@"box"] rectValue];CGFloat dy=b.origin.y-a.origin.y;
 if(dy< -4||b.origin.y>=stop||CGRectGetMaxY(b)>stop+4)continue;
 CGFloat gap=own?a.origin.x-CGRectGetMaxX(b):b.origin.x-CGRectGetMaxX(a);
 if(gap< -3||gap>MAX(64,a.size.width*2))continue;
 NSString *s=v[@"text"];
 if(fabs(CGRectGetMidX(b)-CGRectGetMidX(frame))<32 && [s rangeOfString:@"^((今天|昨天|前天|星期[一二三四五六日]|[0-9]+月[0-9]+日) *)?([上下]午 *)?[0-9]{1,2}:[0-9]{2}$" options:NSRegularExpressionSearch].location!=NSNotFound)continue;
 if(![s isEqual:@"回复"]&&!chatText(s)&&![s isEqual:@"AI小钉"])continue;
 if(!own&&!words.count&&dy<10&&gap<16&&b.size.height<=20&&s.length<=60&&!name){name=s;continue;}
 [words addObject:s];}
 if(!words.count&&name.length&&!botName(name)){[words addObject:name];name=nil;}
 NSString *body=botName(name)?botBody(words):cleanBody(words);if(!body.length)continue;
 [result addObject:@{@"row":anchors[i][@"row"],@"own":@(own),@"sender":own?@"我":(name?:@"身份未确认"),@"text":body,@"simple":@NO,@"recovered":@YES,@"y":@(a.origin.y)}];}
 fprintf(stderr,"相对位置：边缘头像=%lu 配对=%lu\n",(unsigned long)anchors.count,(unsigned long)result.count);return result;
}
