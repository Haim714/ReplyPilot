// 诊断工具：导出当前聊天区 AX 树（角色、相对聊天区坐标、描述/标题/帮助/文本、可执行动作），只读不写。
#define main unusedDesk
#import "reader_trial.inc"
#undef main
static NSString *safeStr(id v){
    if(![v isKindOfClass:NSString.class])return @"";
    NSString *s=[v stringByReplacingOccurrencesOfString:@"\n" withString:@"\\n"];
    return s.length>120?[s substringToIndex:120]:s;
}
static void dumpNode(id node,CGRect web,int depth,NSMutableArray *out,NSUInteger *count,NSUInteger cap){
    if(depth>42||*count>=cap)return;
    NSString *role=roleOf(node);if(!role.length)return;
    CGRect b=boxOf((__bridge AXUIElementRef)node);
    NSNumber *press=@(NO);
    if([@[@"AXImage",@"AXButton",@"AXGroup",@"AXStaticText",@"AXLink"] containsObject:role]){
        CFArrayRef acts=NULL;AXUIElementCopyActionNames((__bridge AXUIElementRef)node,&acts);
        if(acts){press=@([(__bridge NSArray*)acts containsObject:@"AXPress"]);CFRelease(acts);}
    }
    NSString *desc=safeStr(attr((__bridge AXUIElementRef)node,kAXDescriptionAttribute));
    NSString *title=safeStr(attr((__bridge AXUIElementRef)node,kAXTitleAttribute));
    NSString *help=safeStr(attr((__bridge AXUIElementRef)node,kAXHelpAttribute));
    NSString *value=safeStr(attr((__bridge AXUIElementRef)node,kAXValueAttribute));
    NSString *subrole=safeStr(attr((__bridge AXUIElementRef)node,kAXSubroleAttribute));
    NSArray *cs=children(node);
    NSNumber *py=@(round(b.origin.y-web.origin.y));
    NSNumber *px=@(round(b.origin.x-web.origin.x));
    // 只输出聊天区范围内或容器节点，减少侧栏噪声
    BOOL inWeb=b.size.width>0&&b.size.height>0&&CGRectIntersectsRect(web,b);
    if(inWeb||[@[@"AXWebArea",@"AXGroup",@"AXScrollArea"] containsObject:role]){
        [out addObject:@[role,subrole,@(depth),px,py,@(round(b.size.width)),@(round(b.size.height)),@(cs.count),desc,title,help,value,press]];
    }
    (*count)++;
    for(id c in cs){if(*count>=cap)break;dumpNode(c,web,depth+1,out,count,cap);}
}
int main(int argc,char **argv){@autoreleasepool{
    [NSApplication sharedApplication];[NSApp setActivationPolicy:NSApplicationActivationPolicyProhibited];
    if(!AXIsProcessTrusted())return 2;
    NSDictionary *d=observeDD();id web=d[@"web"];
    if(!web){
        fprintf(stderr,"no_web reason=%s\n",(ddReason?:@"?").UTF8String);
        NSArray *apps=[NSRunningApplication runningApplicationsWithBundleIdentifier:@"com.alibaba.DingTalkMac"];
        if(apps.count==1){
            AXUIElementRef root=AXUIElementCreateApplication([[apps firstObject] processIdentifier]);
            id win=attr(root,kAXFocusedWindowAttribute);CFRelease(root);
            if(!win)win=attr(root,kAXMainWindowAttribute);
            if(win)web=win;
        }
        if(!web)return 4;
    }
    CGRect rect=boxOf((__bridge AXUIElementRef)web);
    NSMutableArray *out=[NSMutableArray array];NSUInteger count=0;
    dumpNode(web,rect,0,out,&count,6000);
    NSDictionary *meta=@{@"room":d[@"room"]?:@"",@"web":[NSValue valueWithRect:rect],@"count":@(count),@"nodes":out};
    NSData *data=[NSJSONSerialization dataWithJSONObject:@[d[@"room"]?:@"",out] options:0 error:nil];
    fwrite(data.bytes,1,data.length,stdout);
    NSString *roomName=[d[@"room"] isKindOfClass:NSString.class]?d[@"room"]:@"?";
    fprintf(stderr,"room=%s web=%.0fx%.0f nodes=%lu dumped=%lu\n",roomName.UTF8String,rect.size.width,rect.size.height,(unsigned long)count,(unsigned long)out.count);
    return 0;}}
