// 诊断：列出可见文本节点的坐标与其父/祖父的 DOM 标识与类名，确认姓名标签与消息容器的对应关系。
#define main unusedDesk
#import "reader_trial.inc"
#undef main
static NSString *cleanClass(id node){
    id v=attr((__bridge AXUIElementRef)node,CFSTR("AXDOMClassList"));
    if(![v isKindOfClass:NSArray.class])return @"";
    NSMutableArray *a=[NSMutableArray array];
    for(NSString *s in (NSArray*)v)if(s.length)[a addObject:s];
    return [a componentsJoinedByString:@" "];
}
static NSString *domId(id node){id v=attr((__bridge AXUIElementRef)node,CFSTR("AXDOMIdentifier"));return [v isKindOfClass:NSString.class]?v:@"";}
static void walk(id node,CGRect web,int depth,NSMutableArray *lines,NSUInteger *cap){
    if(depth>40||*cap==0||!node)return;
    NSString *role=roleOf(node);
    if([role isEqual:@"AXStaticText"]){
        CGRect b=boxOf((__bridge AXUIElementRef)node);
        if(CGRectIntersectsRect(web,b)){
            NSString *v=val(node);
            id parent=attr((__bridge AXUIElementRef)node,kAXParentAttribute);
            id gp=parent?attr((__bridge AXUIElementRef)parent,kAXParentAttribute):nil;
            id ggp=gp?attr((__bridge AXUIElementRef)gp,kAXParentAttribute):nil;
            [lines addObject:[NSString stringWithFormat:@"txt xy=(%.0f,%.0f) %.0fx%.0f val=%@ | p:%@[%@] gp:%@[%@] ggp:%@[%@]",
                b.origin.x-web.origin.x,b.origin.y-web.origin.y,b.size.width,b.size.height,v,
                domId(parent),cleanClass(parent),domId(gp),cleanClass(gp),domId(ggp),cleanClass(ggp)]];
            (*cap)--;
        }
    }
    for(id c in children(node))walk(c,web,depth+1,lines,cap);
}
int main(){@autoreleasepool{
    [NSApplication sharedApplication];[NSApp setActivationPolicy:NSApplicationActivationPolicyProhibited];
    if(!AXIsProcessTrusted())return 2;
    NSDictionary *d=observeDD();id web=d[@"web"];if(!web)return 4;
    CGRect wb=boxOf((__bridge AXUIElementRef)web);
    NSMutableArray *lines=[NSMutableArray array];NSUInteger cap=400;
    walk(web,wb,0,lines,&cap);
    for(NSString *l in lines)printf("%s\n",l.UTF8String);
    return 0;}}
