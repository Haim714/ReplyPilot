#define main unusedDesk
#import "reader_trial.inc"
#undef main
int main(){@autoreleasepool{
 [NSApplication sharedApplication];[NSApp setActivationPolicy:NSApplicationActivationPolicyProhibited];
 if(!AXIsProcessTrusted())return 2;
 NSDictionary *d=observeDD();id web=d[@"web"];if(!web)return 4;
 CGRect rect=boxOf((__bridge AXUIElementRef)web);NSMutableArray *v=[NSMutableArray array];int budget=9000;
 positionedText(web,rect,0,&budget,v);int images=0,times=0,names=0;
 for(NSDictionary *r in v){NSString *s=r[@"text"];images+=[r[@"image"] boolValue];times+=timeLabel(s);
 if(timeLabel(s)){CGRect b=[r[@"box"] rectValue];printf("time mid=%.0f y=%.0f width=%.0f\n",CGRectGetMidX(b)-CGRectGetMidX(rect),b.origin.y-rect.origin.y,b.size.width);} if([s rangeOfString:@"^[0-9]+条回复$" options:NSRegularExpressionSearch].location==NSNotFound)continue;
 id node=r[@"row"];for(int j=0;j<5&&node;j++){
 CFArrayRef acts=NULL;AXUIElementRef n=(__bridge AXUIElementRef)node;AXUIElementCopyActionNames(n,&acts);
 printf("role=%s press=%d ",roleOf(node).UTF8String,acts&&[(__bridge NSArray*)acts containsObject:@"AXPress"]);if(acts)CFRelease(acts);node=attr(n,kAXParentAttribute);
 }puts("");}
 for(NSDictionary *r in d[@"rows"])names+=![r[@"own"] boolValue]&&[r[@"sender"] length]&&![r[@"sender"] isEqual:@"身份未确认"];
 printf("images=%d time=%d named=%d org=%d\n",images,times,names,[d[@"profile41"] length]>0);return 0;}}
