#define main unused_main
#import "relative_reader.inc"
#undef main
int main(){@autoreleasepool{
 [NSApplication sharedApplication];if(!AXIsProcessTrustedWithOptions((__bridge CFDictionaryRef)@{(__bridge id)kAXTrustedCheckOptionPrompt:@YES})){fprintf(stderr,"AX authorization required (prompted)\n");return 2;}
 NSDictionary *d=observeDD();if(!d){fprintf(stderr,"未读到聊天区域：%s\n",(ddReason?:@"请检查聊天窗口").UTF8String);return 3;}
 if(![d[@"room"] length]||[d[@"room"] containsString:@"未核实"]){fprintf(stderr,"已读到 %lu 条，但未确认会话名称，不写入\n",(unsigned long)[d[@"rows"] count]);return 4;}
 NSString *mode=@"unknown";
 do{
  id web=d[@"web"];if(!web)break;
  CGRect wb=boxOf((__bridge AXUIElementRef)web);if(wb.size.width<100)break;
  AXUIElementRef input=part(d,@"input");if(!input)break;
  CGRect ib=boxOf(input);if(ib.size.width<1)break;
  NSArray *rows=d[@"rows"];if(!rows.count)break;
  id last=rows.lastObject;id rv=last[@"y"]?:last[@"row"];
  CGFloat ly=[rv isKindOfClass:NSNumber.class]?[rv doubleValue]:[rv isKindOfClass:NSValue.class]?[rv rectValue].origin.y:NAN;
  if(isnan(ly)){CGRect lb=boxOf((__bridge AXUIElementRef)last[@"node"]);ly=CGRectGetMaxY(lb);}
  if(!isfinite(ly))break;
  CGFloat gap=CGRectGetMinY(ib)-ly;
  mode=(gap<=MAX(120,wb.size.height*0.35))?@"bottom":@"history";
  fprintf(stderr,"底部判定：聊天区 y=%.0f..%.0f 末行 y=%.0f 输入框 y=%.0f 间距=%.0f → %s\n",wb.origin.y,CGRectGetMaxY(wb),ly,ib.origin.y,gap,mode.UTF8String);
 }while(0);
 NSMutableArray *rows=[NSMutableArray array];for(NSDictionary *m in d[@"rows"]){BOOL own=[m[@"own"] boolValue];[rows addObject:@[NSNull.null,own?@"self":@"other",own?@"":m[@"sender"],m[@"text"],m[@"stamp"]?:NSNull.null]];}
 for(NSDictionary *row in d[@"rows"])if(row[@"stamp"]&&row[@"stamp"]!=NSNull.null)mode=@"history";
 NSData *out=[NSJSONSerialization dataWithJSONObject:@[d[@"room"],rows,mode] options:0 error:nil];fwrite(out.bytes,1,out.length,stdout);return 0;}}
