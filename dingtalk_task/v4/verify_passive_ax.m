// Offline fixtures: the readers see local dictionaries instead of application nodes.
#import <AppKit/AppKit.h>
#import <ApplicationServices/ApplicationServices.h>
#include <assert.h>

static AXError fixtureValue(AXUIElementRef node,CFStringRef key,CFTypeRef *out) {
    NSDictionary *item=(__bridge NSDictionary *)node;
    NSString *attr=(__bridge NSString *)key;
    if ([attr isEqual:@"AXPosition"] || [attr isEqual:@"AXSize"]) {
        CGRect f=[item[@"box"] rectValue];
        *out=[attr isEqual:@"AXPosition"] ? AXValueCreate(kAXValueCGPointType,&f.origin)
                                              : AXValueCreate(kAXValueCGSizeType,&f.size);
    } else {
        if ([item[@"unreadable"] boolValue]) assert(![attr isEqual:@"AXValue"]);
        *out=CFBridgingRetain(item[attr]);
    }
    return *out ? kAXErrorSuccess : kAXErrorNoValue;
}
static AXError fixtureOwner(AXUIElementRef node,pid_t *owner) {
    *owner=[((__bridge NSDictionary *)node)[@"other"] boolValue]?2:1;
    return kAXErrorSuccess;
}
static AXError fixtureRange(AXUIElementRef node,CFStringRef key,CFTypeRef arg,CFTypeRef *out) {
    return fixtureValue(node,CFSTR("range"),out);
}
#define AXUIElementCopyAttributeValue fixtureValue
#define AXUIElementGetPid fixtureOwner
#define AXUIElementGetTypeID CFDictionaryGetTypeID
#define AXUIElementCopyParameterizedAttributeValue fixtureRange
#define main unusedBridgeMain
#import "bg_ops_bridge.m"
#undef main
#define av notificationValue
#define main unusedNotificationMain
#import "notification_probe.m"
#undef main

static NSDictionary *element(NSString *role,CGRect box,NSString *value) {
    return @{@"AXRole":role,@"box":[NSValue valueWithRect:box],@"AXValue":value};
}

static void verifyTable(int width) {
    NSMutableArray *nodes=[NSMutableArray array];
    for (int i=0;i<14;i++) {
        int y=310+62*i;
        [nodes addObject:element(@"AXImage",CGRectMake(244,y,43,43),@"")];
        [nodes addObject:element(@"AXStaticText",CGRectMake(293,y,30+i*10,21),@(i).stringValue)];
        [nodes addObject:element(@"AXStaticText",CGRectMake(293,y+22,width-101,22),@"preview")];
        [nodes addObject:element(@"AXImage",CGRectMake(293,y+24,2,2),@"")];
        [nodes addObject:element(@"AXStaticText",CGRectMake(230+width-55,y+3,48,15),@"00:00")];
        [nodes addObject:element(@"AXImage",CGRectMake(230+width-15,y-6,11,11),@"")];
    }
    NSDictionary *table=@{@"box":[NSValue valueWithRect:CGRectMake(230,176,width,36954)],@"AXRows":nodes};
    AXUIElementRef t=(__bridge AXUIElementRef)table;
    id selected=element(@"AXRow",CGRectMake(231,611,width-2,62),@"");
    assert(nodes.count==84 && flatTitleCandidates(t).count==14);
    assert(flatSelectedTitleMatches(t,@[selected],@"5"));
    assert(!flatSelectedTitleMatches(t,@[selected],@"4"));
    assert(!flatSelectedTitleMatches(t,@[selected,selected],@"5"));
    assert(!flatTitleNode(t,@"preview"));
    nodes[1]=element(@"AXStaticText",CGRectMake(293,310,55,21),@"5");
    assert(!flatSelectedTitleMatches(t,@[selected],@"5"));
    [nodes removeObjectAtIndex:1];
    assert(flatTitleCandidates(t).count==13 && !flatTitleNode(t,@"preview"));
    [nodes addObject:nodes[1+6*5]]; // duplicate lower line on selected row
    assert(!flatTitleNode(t,@"5"));
    [nodes removeLastObject];
    for (id item in nodes.copy) if ([item[@"AXRole"] isEqual:@"AXImage"]) [nodes removeObject:item];
    assert(flatTitleCandidates(t).count==13 && flatSelectedTitleMatches(t,@[selected],@"5"));
}

static NSDictionary *fixtureBanner(NSDictionary *node,BOOL *fallback) {
    CGRect r=CGRectMake(0,0,320,90);
    id banner=dingTalkBanner((__bridge AXUIElementRef)node,1,r,nil,0,[NSMutableSet set],fallback);
    if (!banner) return nil;
    NSMutableArray *parts=[NSMutableArray array];
    BOOL unsafe=NO;
    popupParts((__bridge AXUIElementRef)banner,1,r,parts,[NSMutableSet set],0,&unsafe,fallback);
    NSArray *lines=normalPopupLines(parts);
    return unsafe || !lines.count ? nil : buildNotificationRecord(lines,@"macos_notification_center_ax",r,@"fixture");
}

static void verifyPopup(void) {
    BOOL fallback=NO;
    NSDictionary *title=element(@"AXStaticText",CGRectMake(8,9,100,20),@"room");
    NSDictionary *body=element(@"AXStaticText",CGRectMake(8,34,100,20),@"room");
    NSMutableDictionary *window=[@{@"AXRole":@"AXWindow",@"AXDescription":@"DingTalk, room, one, two"} mutableCopy];
    NSDictionary *rec=fixtureBanner(window,&fallback);
    assert([rec[@"notification_title"] isEqual:@"room"] && [rec[@"preview_text"] isEqual:@"one, two"]);
    window[@"AXDescription"]=@"钉钉，room，one，two";
    window[@"AXChildren"]=@[title];
    assert([fixtureBanner(window,&fallback)[@"preview_text"] isEqual:@"one，two"]);
    window[@"AXDescription"]=@"DingTalk";
    window[@"AXChildrenInNavigationOrder"]=@[title,body];
    fallback=NO;
    rec=fixtureBanner(window,&fallback);
    assert(fallback && [rec[@"raw_lines_count"] intValue]==2 && [rec[@"preview_text"] isEqual:@"room"]);
    [window removeObjectForKey:@"AXChildrenInNavigationOrder"];
    window[@"AXVisibleChildren"]=@[title,@{@"AXRole":@"AXStaticText",@"AXNumberOfCharacters":@3,@"range":@"abc"}];
    assert([fixtureBanner(window,&fallback)[@"preview_text"] isEqual:@"abc"]);
    window[@"AXVisibleChildren"]=@[@{@"AXRole":@"AXTextField",@"unreadable":@YES}];
    assert(!fixtureBanner(window,&fallback));
    window[@"AXVisibleChildren"]=@[@{@"AXRole":@"AXStaticText",@"other":@YES,@"unreadable":@YES},
        @{@"AXRole":@"AXStaticText",@"AXHidden":@YES,@"unreadable":@YES},
        element(@"AXStaticText",CGRectMake(340,230,100,20),@"outside")];
    assert([fixtureBanner(window,&fallback)[@"preview_text"] isEqual:@""]);
    window[@"AXDescription"]=@"other";
    window[@"AXChildren"]=@[@{@"AXRole":@"AXStaticText",@"AXTitle":@"DingTalk",@"unreadable":@YES}];
    assert(!fixtureBanner(window,&fallback));
    window[@"AXChildren"]=@[@{@"AXRole":@"AXGroup",@"AXTitle":@"DingTalk",@"AXChildren":@[title,body]},
                             @{@"AXRole":@"AXStaticText",@"unreadable":@YES}];
    assert([fixtureBanner(window,&fallback)[@"preview_text"] isEqual:@"room"]);
    assert(normalPopupLines(@[@"DingTalk"]).count==0);
    assert(normalPopupLines(@[@"room, title only"]).count==1);
    assert(normalPopupLines(@[@"DingTalk\nroom\nmessage"]).count==2);
}

int main(void) { @autoreleasepool {
    verifyTable(303);
    verifyTable(586);
    verifyPopup();
    puts("PASS: narrow/wide AX tables, bounded popup extraction, attribution and exclusions");
    return 0;
} }
