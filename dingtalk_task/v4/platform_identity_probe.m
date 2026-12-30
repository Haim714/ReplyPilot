// Read-only AX probe for stable DingTalk platform identity references (4083).
// Strictly passive: NO focus stealing, NO mouse/keyboard events, NO clipboard access,
// NO window switching, NO credential reading. Prints desensitized JSON only.
#import <Cocoa/Cocoa.h>
#import <ApplicationServices/ApplicationServices.h>
#import <CommonCrypto/CommonDigest.h>

static NSString *xjSafeAttr(AXUIElementRef el, CFStringRef name){
    if(!el||!name)return @"";
    CFTypeRef v=NULL;
    if(AXUIElementCopyAttributeValue(el,name,&v)!=kAXErrorSuccess||!v)return @"";
    id obj=(__bridge_transfer id)v;
    NSString *s=[obj isKindOfClass:NSString.class]?obj:[obj description];
    if(![s isKindOfClass:NSString.class])return @"";
    return s.length>400?[s substringToIndex:400]:s;
}

static NSString *xjHexHash(NSString *s, NSUInteger len){
    NSData *d=[s dataUsingEncoding:NSUTF8StringEncoding];
    unsigned char buf[CC_SHA256_DIGEST_LENGTH];
    CC_SHA256(d.bytes,(CC_LONG)d.length,buf);
    NSMutableString *out=[NSMutableString stringWithCapacity:len];
    for(NSUInteger i=0;i<len&&i<CC_SHA256_DIGEST_LENGTH;i++)[out appendFormat:@"%02x",buf[i]];
    return out;
}

static NSString *xjCanonical(NSString *raw){
    NSString *v=[raw stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
    if(v.length<6||v.length>64)return nil;
    NSRegularExpression *ok=[NSRegularExpression regularExpressionWithPattern:@"^[A-Za-z0-9][A-Za-z0-9_.-]*$" options:0 error:nil];
    if([ok numberOfMatchesInString:v options:0 range:NSMakeRange(0,v.length)]!=1)return nil;
    NSString *low=v.lowercaseString;
    NSArray *weak=@[@"default",@"unknown",@"none",@"null",@"self",@"true",@"false",@"test",@"demo",@"dingtalk",@"unconfirmed",@"pending",@"verified"];
    if([weak containsObject:low])return nil;
    NSRegularExpression *digits=[NSRegularExpression regularExpressionWithPattern:@"^[0-9]+$" options:0 error:nil];
    if([digits numberOfMatchesInString:v options:0 range:NSMakeRange(0,v.length)]==1){
        if(v.length<16)return nil; // PID / phone / short employee number = weak evidence
    }else{
        NSRegularExpression *letter=[NSRegularExpression regularExpressionWithPattern:@"[A-Za-z]" options:0 error:nil];
        if([letter numberOfMatchesInString:v options:0 range:NSMakeRange(0,v.length)]!=1)return nil;
    }
    return v.lowercaseString;
}

static NSString *xjMask(NSString *v){
    if(v.length<=4)return [@"" stringByPaddingToLength:v.length withString:@"*" startingAtIndex:0];
    return [NSString stringWithFormat:@"%@***%@",[v substringToIndex:2],[v substringFromIndex:v.length-2]];
}

static NSRegularExpression *xjPairRegex(void){
    static NSRegularExpression *re=nil;
    if(!re){
        re=[NSRegularExpression regularExpressionWithPattern:@"(?<![A-Za-z0-9_])(钉钉号|钉钉ID|DingTalk[ \\t]*ID|用户ID|User[ \\t]*ID|UID|员工ID|Staff[ \\t]*ID|openDingTalkId|open_dingtalk_id)\\s*[:：=]?\\s*([\\r\\n]+)?\\s*([A-Za-z0-9][A-Za-z0-9_.-]{5,63})" options:NSRegularExpressionCaseInsensitive error:nil];
    }
    return re;
}

static NSRegularExpression *xjLabelOnlyRegex(void){
    static NSRegularExpression *re=nil;
    if(!re){
        re=[NSRegularExpression regularExpressionWithPattern:@"(?<![A-Za-z0-9_])(钉钉号|钉钉ID|DingTalk[ \\t]*ID|用户ID|User[ \\t]*ID|UID|员工ID|Staff[ \\t]*ID|openDingTalkId|open_dingtalk_id)\\s*[:：=]?\\s*$" options:NSRegularExpressionCaseInsensitive error:nil];
    }
    return re;
}

static void xjPrintJSON(NSDictionary *obj){
    NSData *d=[NSJSONSerialization dataWithJSONObject:obj options:0 error:nil];
    if(d)fwrite(d.bytes,1,d.length,stdout);
    fputc('\n',stdout);
}

static void xjAddCandidate(NSMutableArray *cands, NSMutableSet *seen, NSString *label, NSString *raw){
    NSString *v=xjCanonical(raw);
    if(!v)return;
    NSString *ref=[NSString stringWithFormat:@"dt:%@",xjHexHash([@"dingtalk|" stringByAppendingString:v],24)];
    if([seen containsObject:ref])return;
    [seen addObject:ref];
    [cands addObject:@{
        @"evidence_kind":@"platform_stable_id",
        @"label":label,
        @"label_hash":xjHexHash(label,12),
        @"platform_identity_ref":ref,
        @"raw_masked":xjMask(v),
        @"platform_authorized":@YES,
    }];
}

static CFAbsoluteTime xjDeadline=0;

static void xjWalk(id node, int depth, NSUInteger *count, NSUInteger cap,
                   NSMutableArray *cands, NSMutableSet *seen, NSString **pendingLabel){
    if(!node||depth>20||*count>=cap||CFAbsoluteTimeGetCurrent()>xjDeadline)return;
    (*count)++;
    // Work directly on AXUIElementRef attributes (no role assumptions needed).
    AXUIElementRef el=(__bridge AXUIElementRef)node;
    NSString *val=xjSafeAttr(el,kAXValueAttribute);
    NSString *tit=xjSafeAttr(el,kAXTitleAttribute);
    NSString *texts[2]={val,tit};
    for(int i=0;i<2;i++){
        NSString *t=texts[i];
        if(!t.length)continue;
        NSTextCheckingResult *m=[xjPairRegex() firstMatchInString:t options:0 range:NSMakeRange(0,t.length)];
        if(m&&m.numberOfRanges>=4){
            NSString *label=[t substringWithRange:[m rangeAtIndex:1]];
            NSString *raw=[t substringWithRange:[m rangeAtIndex:3]];
            xjAddCandidate(cands,seen,label,raw);
        }else if([xjLabelOnlyRegex() firstMatchInString:t options:0 range:NSMakeRange(0,t.length)]){
            *pendingLabel=[t stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
        }else if(*pendingLabel){
            NSString *c=xjCanonical(t);
            if(c){
                xjAddCandidate(cands,seen,*pendingLabel,c);
                *pendingLabel=nil;
            }
        }
    }
    CFTypeRef childrenRef=NULL;
    if(AXUIElementCopyAttributeValue(el,kAXChildrenAttribute,&childrenRef)==kAXErrorSuccess&&childrenRef){
        NSArray *cs=(__bridge NSArray*)childrenRef;
        for(id c in cs){if(*count>=cap)break;xjWalk(c,depth+1,count,cap,cands,seen,pendingLabel);}
        CFRelease(childrenRef);
    }
}

int main(void){@autoreleasepool{
    [NSApplication sharedApplication];
    [NSApp setActivationPolicy:NSApplicationActivationPolicyProhibited];
    if(!AXIsProcessTrusted()){
        xjPrintJSON(@{@"ok":@NO,@"code":@"ax_not_trusted",@"source":@"ax_readonly",
                      @"error":@"辅助功能只读权限不可用，未采集任何平台身份信息"});
        return 0;
    }
    xjDeadline=CFAbsoluteTimeGetCurrent()+2.5;
    NSArray *apps=[NSRunningApplication runningApplicationsWithBundleIdentifier:@"com.alibaba.DingTalkMac"];
    if(apps.count!=1){
        xjPrintJSON(@{@"ok":@NO,@"code":@"dingtalk_not_running",@"source":@"ax_readonly",
                      @"error":@"未检测到唯一钉钉进程"});
        return 0;
    }
    pid_t pid=[[apps firstObject] processIdentifier];
    AXUIElementRef root=AXUIElementCreateApplication(pid);
    CFTypeRef winsRef=NULL;
    NSMutableArray *cands=[NSMutableArray array];
    NSMutableSet *seen=[NSMutableSet set];
    NSString *titleHash=@"";
    if(AXUIElementCopyAttributeValue(root,kAXWindowsAttribute,&winsRef)==kAXErrorSuccess&&winsRef){
        for(id w in (__bridge NSArray*)winsRef){
            AXUIElementRef win=(__bridge AXUIElementRef)w;
            CFTypeRef mini=NULL;
            if(AXUIElementCopyAttributeValue(win,kAXMinimizedAttribute,&mini)==kAXErrorSuccess&&mini){
                BOOL isMini=(mini==kCFBooleanTrue);
                CFRelease(mini);
                if(isMini)continue;
            }
            NSString *title=xjSafeAttr(win,kAXTitleAttribute);
            if(title.length&&!titleHash.length)titleHash=xjHexHash(title,16);
            NSUInteger count=0;
            NSString *pending=nil;
            xjWalk(w,0,&count,1500,cands,seen,&pending);
        }
        CFRelease(winsRef);
    }
    CFRelease(root);
    BOOL truncated=(CFAbsoluteTimeGetCurrent()>xjDeadline);
    xjPrintJSON(@{
        @"ok":@YES,
        @"truncated":@(truncated),
        @"code":cands.count?@"ok":@"platform_identity_unavailable",
        @"source":@"ax_readonly",
        @"evidence_kind":@"platform_stable_id",
        @"platform_authorized":@YES,
        @"dingtalk_pid":@(pid),
        @"captured_at_ts":@([[NSDate date] timeIntervalSince1970]),
        @"window_title_hash":titleHash,
        @"candidates":cands,
    });
    return 0;
}}
