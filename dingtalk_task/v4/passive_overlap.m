// Read an already loaded suffix bounded by a known anchor and the visible keys. No scrolling.
#define main unusedDesk
#import "reader_trial.inc"
#undef main

static NSArray *loadedSuffix(id web, NSArray *expected, CGRect *first) {
    int budget=25000;
    NSMutableArray *nodes=[NSMutableArray array];
    collectWrappers(web,0,&budget,nodes);
    if (budget<=0 || nodes.count<expected.count) return nil;
    NSUInteger start=nodes.count-expected.count;
    NSMutableArray *keys=[NSMutableArray array];
    CGFloat last=-CGFLOAT_MAX;
    for (NSUInteger i=start; i<nodes.count; i++) {
        id node=nodes[i];
        NSString *key=domIdent(node);
        NSUInteger j=i-start;
        CGRect box=boxOf((__bridge AXUIElementRef)node);
        if (![key hasPrefix:@"message-"] || key.length<=8 || [keys containsObject:key] ||
            (expected[j]!=NSNull.null && ![expected[j] isEqual:key]) ||
            box.size.height<8 || box.origin.y<=last) return nil;
        [keys addObject:key];
        if (!j) *first=box;
        last=box.origin.y;
    }
    for (NSUInteger i=0;i<start;i++)
        if ([keys containsObject:domIdent(nodes[i])]) return nil;
    return keys;
}

int main(void) {@autoreleasepool {
    [NSApplication sharedApplication];
    [NSApp setActivationPolicy:NSApplicationActivationPolicyProhibited];
    if (!AXIsProcessTrusted()) return 2;
    NSData *input=[[NSFileHandle fileHandleWithStandardInput] readDataToEndOfFile];
    if (!input.length || input.length>16384) return 3;
    NSArray *expected=[NSJSONSerialization JSONObjectWithData:input options:0 error:nil];
    if (![expected isKindOfClass:NSArray.class] || expected.count<2 || expected.count>31) return 3;
    // Nulls denote a precise number of unread rows, only BETWEEN anchor and viewport.
    NSUInteger offset=1;
    while (offset<expected.count && expected[offset]==NSNull.null) offset++;
    if (offset==expected.count) return 3;
    for (NSUInteger i=0;i<expected.count;i++) {
        if (i && i<offset) continue;
        if (![expected[i] isKindOfClass:NSString.class] || ![expected[i] hasPrefix:@"message-"]) return 3;
    }
    NSDictionary *d=observeDD();
    id web=d[@"web"];
    if (!web || ![d[@"room"] length]) return 4;
    NSArray *visible=d[@"rows"];
    if (visible.count+offset!=expected.count) return 5;
    for (NSUInteger i=0;i<visible.count;i++)
        if (![expected[i+offset] isEqual:visible[i][@"key"]]) return 5;
    CGRect first=CGRectZero, frame=boxOf((__bridge AXUIElementRef)web);
    NSArray *keys=loadedSuffix(web,expected,&first);
    // Only already loaded, contiguous wrappers; bound work even for long groups.
    if (!keys || CGRectIsEmpty(frame) || first.origin.y>=frame.origin.y ||
        frame.origin.y-first.origin.y>8*frame.size.height) return 5;
    // Only the parser's geometry changes; never set any AX attribute.
    CGRect extended=CGRectMake(frame.origin.x,first.origin.y-1,frame.size.width,
                                CGRectGetMaxY(frame)-first.origin.y+1);
    NSArray *messages=structuredRows(web,extended);
    if (messages.count!=keys.count) return 5;
    NSMutableArray *rows=[NSMutableArray array], *evidence=[NSMutableArray array];
    for (NSUInteger i=0;i<messages.count;i++) {
        NSDictionary *m=messages[i], *ev=m[@"evidence"];
        if (![keys[i] isEqual:ev[@"key"]] || ![m[@"structured"] boolValue] ||
            [m[@"system"] boolValue] || [ev[@"clipped"] boolValue] ||
            [ev[@"body_incomplete"] boolValue] || ![m[@"text"] length]) return 6;
        if (i>=offset && ![m[@"text"] isEqual:visible[i-offset][@"text"]]) return 6;
        BOOL own=[m[@"own"] boolValue];
        if (i && own) return 6;
        [rows addObject:@[ev[@"key"],own?@"self":@"other",own?@"":ev[@"sender"],
                          m[@"text"],m[@"stamp"]?:NSNull.null]];
        [evidence addObject:ev];
    }
    CGRect check=CGRectZero;
    if (![loadedSuffix(web,keys,&check) isEqual:keys] || !CGRectEqualToRect(first,check) ||
        !CGRectEqualToRect(frame,boxOf((__bridge AXUIElementRef)web))) return 5;
    NSData *data=[NSJSONSerialization dataWithJSONObject:@[d[@"room"],rows,evidence] options:0 error:nil];
    return data.length && fwrite(data.bytes,1,data.length,stdout)==data.length ? 0 : 6;
}}
