// 诊断：打印当前聊天气泡头像及其祖先的属性名与值，判断可用于稳定关联的头像证据。
#define main unusedDesk
#import "reader_trial.inc"
#undef main
static void printAttrs(id node,const char *tag){
    if(!node)return;
    CFArrayRef names=NULL;AXUIElementCopyAttributeNames((__bridge AXUIElementRef)node,&names);
    fprintf(stderr,"[%s] role=%s\n",tag,roleOf(node).UTF8String);
    if(!names)return;
    for(NSString *n in (__bridge NSArray*)names){
        if([@[@"AXChildren",@"AXParent",@"AXWindow",@"AXTopLevelUIElement",@"AXRole",@"AXSubrole",@"AXRoleDescription"] containsObject:n])continue;
        id v=attr((__bridge AXUIElementRef)node,(__bridge CFStringRef)n);
        if(!v)continue;
        NSString *s=[v isKindOfClass:NSString.class]?v:[v description];
        if(s.length>90)s=[s substringToIndex:90];
        s=[s stringByReplacingOccurrencesOfString:@"\n" withString:@"\\n"];
        fprintf(stderr,"   %s = %s\n",n.UTF8String,s.UTF8String);
    }
    CFRelease(names);
}
static id findAvatar(id node,int depth){
    if(depth>14||!node)return nil;
    NSString *r=roleOf(node);
    if([r isEqual:@"AXImage"]){CGRect b=boxOf((__bridge AXUIElementRef)node);if(b.size.width>=28&&b.size.width<=44&&fabs(b.size.width-b.size.height)<6)return node;}
    for(id c in children(node)){id hit=findAvatar(c,depth+1);if(hit)return hit;}
    return nil;
}
int main(){@autoreleasepool{
    [NSApplication sharedApplication];[NSApp setActivationPolicy:NSApplicationActivationPolicyProhibited];
    if(!AXIsProcessTrusted())return 2;
    NSDictionary *d=observeDD();id web=d[@"web"];if(!web)return 4;
    id img=findAvatar(web,0);if(!img){fprintf(stderr,"no avatar\n");return 5;}
    printAttrs(img,"avatar AXImage");
    id parent=attr((__bridge AXUIElementRef)img,kAXParentAttribute);
    if(parent)printAttrs(parent,"avatar parent");
    id gp=parent?attr((__bridge AXUIElementRef)parent,kAXParentAttribute):nil;
    if(gp)printAttrs(gp,"avatar grandparent");
    // 同时打印一个姓名标签的属性
    CGRect webBox=boxOf((__bridge AXUIElementRef)web);
    NSMutableArray *vis=[NSMutableArray array];int budget=4000;positionedText(web,webBox,0,&budget,vis);
    for(NSDictionary *v in vis){NSString *s=v[@"text"];if(!s.length)continue;
        if([s rangeOfString:@"^[^（(]{1,12}([（(][^）)]{1,12}[）)])?$" options:NSRegularExpressionSearch].location!=NSNotFound&&![v[@"image"] boolValue]){
            printAttrs(v[@"row"],"name text node");break;}}
    return 0;}}
