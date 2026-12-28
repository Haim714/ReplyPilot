#define main unused_main
#import "diag_reader.inc"
#undef main
int main(){@autoreleasepool{
 [NSApplication sharedApplication];if(!AXIsProcessTrusted()){fprintf(stderr,"AX authorization required\n");return 2;}
 NSDictionary *d=observeDD();if(!d){fprintf(stderr,"未读到聊天区域：%s\n",(ddReason?:@"请检查聊天窗口").UTF8String);return 3;}
 if(![d[@"room"] length]||[d[@"room"] containsString:@"未核实"]){fprintf(stderr,"已读到 %lu 条，但未确认会话名称，不写入\n",(unsigned long)[d[@"rows"] count]);return 4;}
 id w=d[@"web"];NSString *mode=@"unknown";
 for(int i=0;i<4&&w;i++){
 id bar=attr((__bridge AXUIElementRef)w,kAXVerticalScrollBarAttribute);
 if(bar){AXUIElementRef e=(__bridge AXUIElementRef)bar;id v=attr(e,kAXValueAttribute),max=attr(e,kAXMaxValueAttribute),min=attr(e,kAXMinValueAttribute);
 if([v isKindOfClass:NSNumber.class]&&[max isKindOfClass:NSNumber.class]&&[min isKindOfClass:NSNumber.class]&&[max doubleValue]>[min doubleValue])mode=[v doubleValue]==[max doubleValue]?@"bottom":@"history";break;}
 w=attr((__bridge AXUIElementRef)w,kAXParentAttribute);}
 NSMutableArray *rows=[NSMutableArray array];for(NSDictionary *m in d[@"rows"]){BOOL own=[m[@"own"] boolValue];[rows addObject:@[NSNull.null,own?@"self":@"other",own?@"":m[@"sender"],m[@"text"],NSNull.null]];}
 NSData *out=[NSJSONSerialization dataWithJSONObject:@[d[@"room"],rows,mode] options:0 error:nil];fwrite(out.bytes,1,out.length,stdout);return 0;}}
