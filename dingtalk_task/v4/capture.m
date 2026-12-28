#define main unused_main
#import "../contacts.m"
#undef main
int main(){@autoreleasepool{
 [NSApplication sharedApplication];if(!AXIsProcessTrusted()){fprintf(stderr,"AX authorization required\n");return 2;}
 NSDictionary *d=observeDD();if(!d||![d[@"room"] length]||[d[@"room"] containsString:@"未核实"])return 3;
 id w=d[@"web"];NSString *mode=@"unknown";
 for(int i=0;i<4&&w;i++){
 id bar=attr((__bridge AXUIElementRef)w,kAXVerticalScrollBarAttribute);
 if(bar){AXUIElementRef e=(__bridge AXUIElementRef)bar;id v=attr(e,kAXValueAttribute),max=attr(e,kAXMaxValueAttribute),min=attr(e,kAXMinValueAttribute);
 if([v isKindOfClass:NSNumber.class]&&[max isKindOfClass:NSNumber.class]&&[min isKindOfClass:NSNumber.class]&&[max doubleValue]>[min doubleValue])mode=[v doubleValue]==[max doubleValue]?@"bottom":@"history";break;}
 w=attr((__bridge AXUIElementRef)w,kAXParentAttribute);}
 NSMutableArray *rows=[NSMutableArray array];for(NSDictionary *m in d[@"rows"]){BOOL own=[m[@"own"] boolValue];[rows addObject:@[NSNull.null,own?@"self":@"other",own?@"":m[@"sender"],m[@"text"],NSNull.null]];}
 NSData *out=[NSJSONSerialization dataWithJSONObject:@[d[@"room"],rows,mode] options:0 error:nil];fwrite(out.bytes,1,out.length,stdout);return 0;}}
