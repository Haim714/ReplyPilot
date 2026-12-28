// 结构化消息行：以钉钉 AX 树暴露的 DOM 类名/标识、容器层级与几何位置为准，
// 提取每行消息的方向、发言人、头像证据、稳定消息 ID、分组继承与会话类型线索。
// 仅读取当前可见窗口，不点击、不发送。
static NSSet *domClasses(id node){
    id v=attr((__bridge AXUIElementRef)node,CFSTR("AXDOMClassList"));
    if(![v isKindOfClass:NSArray.class])return [NSSet set];
    return [NSSet setWithArray:(NSArray*)v];
}
static BOOL domClassHas(NSSet *cls,NSString *needle){
    if(!cls.count||!needle.length)return NO;
    if([cls containsObject:needle])return YES;
    for(NSString *c in cls)if([c rangeOfString:needle options:NSCaseInsensitiveSearch].location!=NSNotFound)return YES;
    return NO;
}
static NSString *domIdent(id node){
    id v=attr((__bridge AXUIElementRef)node,CFSTR("AXDOMIdentifier"));
    return [v isKindOfClass:NSString.class]?v:@"";
}
static NSString *domAttrStr(id node,CFStringRef key){
    id v=attr((__bridge AXUIElementRef)node,key);
    if([v isKindOfClass:NSString.class])return trim(v);
    if([v isKindOfClass:NSURL.class])return [((NSURL*)v) absoluteString]?:@"";
    return @"";
}
static NSString *parseAvatarNameStr(NSString *raw,NSString *body){
    NSString *v=trim(raw);
    if(!v.length)return @"";
    NSString *name=@"";
    if([v hasSuffix:@"的头像"]&&v.length>3)name=trim([v substringToIndex:v.length-3]);
    else if([v hasPrefix:@"头像："]&&v.length>3)name=trim([v substringFromIndex:3]);
    else if([v hasPrefix:@"头像:"]&&v.length>3)name=trim([v substringFromIndex:3]);
    if(!name.length||name.length>32)return @"";
    if(body.length&&[name isEqual:body])return @"";
    if(receipt(name)||timeLabel(name)||systemRow(name))return @"";
    if([@[@"我",@"对方",@"用户",@"好友",@"群成员",@"联系人",@"个人",@"默认",@"头像"] containsObject:name])return @"";
    return name;
}
static BOOL isSystemNoticeText(NSString *v){
    NSString *t=trim(v);
    if(!t.length)return NO;
    if(systemRow(t))return YES;
    NSArray *pats=@[
        @"撤回了一条消息",@"加入了群聊",@"邀请.*加入群聊",@"移出了群聊",@"退出了群聊",
        @"修改群名为",@"成为新群主",@"开启了群",@"关闭了群",@"拍了拍",@"以上是历史消息"
    ];
    for(NSString *p in pats){
        if([t rangeOfString:p options:NSRegularExpressionSearch].location!=NSNotFound)return YES;
    }
    return NO;
}
// 递归在单个消息容器内定位头像节点（支持嵌套容器及 CSS/文字头像类）。
static void findAvatarInNode(id node,int depth,int *budget,id *avatar,NSString **avatarURL,NSString **avatarDesc){
    if(depth>8||--*budget<0||!node||*avatar)return;
    NSString *role=roleOf(node);
    NSSet *cls=domClasses(node);
    CGRect b=boxOf((__bridge AXUIElementRef)node);
    BOOL squareIcon=(b.size.width>=18&&b.size.width<=64&&b.size.height>=18&&b.size.height<=64&&fabs(b.size.width-b.size.height)<=10);
    BOOL classAvatar=domClassHas(cls,@"avatar");
    if(([role isEqual:@"AXImage"]&&squareIcon)||(classAvatar&&squareIcon&&[@[@"AXImage",@"AXButton",@"AXGroup"] containsObject:role])){
        NSString *u=domAttrStr(node,CFSTR("AXURL"));
        if(!u.length)u=domAttrStr(node,kAXURLAttribute);
        NSString *d=domAttrStr(node,kAXDescriptionAttribute);
        if(!d.length)d=domAttrStr(node,kAXTitleAttribute);
        if(!d.length)d=domAttrStr(node,kAXHelpAttribute);
        // 若容器带 avatar 类但内部有 AXImage 子节点，优先取子 AXImage 的 AXURL/描述。
        if(![role isEqual:@"AXImage"]&&!u.length){
            for(id c in children(node)){
                if([roleOf(c) isEqual:@"AXImage"]){
                    NSString *cu=domAttrStr(c,CFSTR("AXURL"));
                    if(!cu.length)cu=domAttrStr(c,kAXURLAttribute);
                    if(cu.length){u=cu;node=c;break;}
                    NSString *cd=domAttrStr(c,kAXDescriptionAttribute);
                    if(!d.length&&cd.length)d=cd;
                }
            }
        }
        *avatar=node;
        *avatarURL=u?:@"";
        *avatarDesc=d?:@"";
        return;
    }
    for(id c in children(node)){if(*budget<=0||*avatar)break;findAvatarInNode(c,depth+1,budget,avatar,avatarURL,avatarDesc);}
}
// 查找同组父容器（例如 msg-bubble-list / message-group），使用 AXUIElementRef 真正的 CFEqual（isEqual:）匹配，绝不用 %p 指针地址。
static id findBubbleGroupContainer(id wrapper){
    id cur=attr((__bridge AXUIElementRef)wrapper,kAXParentAttribute);
    for(int hop=0;hop<3&&cur;hop++){
        NSSet *cls=domClasses(cur);
        if([cls containsObject:@"msg-bubble-list"]||domClassHas(cls,@"bubble-list")||domClassHas(cls,@"message-group")){
            return cur;
        }
        cur=attr((__bridge AXUIElementRef)cur,kAXParentAttribute);
    }
    return nil;
}
static NSString *groupIndexFor(id groupNode,NSMutableArray *seenGroups){
    if(!groupNode)return @"";
    for(NSUInteger i=0;i<seenGroups.count;i++){
        if([seenGroups[i] isEqual:groupNode])return [NSString stringWithFormat:@"g%lu",(unsigned long)i];
    }
    NSUInteger idx=seenGroups.count;
    [seenGroups addObject:groupNode];
    return [NSString stringWithFormat:@"g%lu",(unsigned long)idx];
}
static void collectWrappers(id node,int depth,int *budget,NSMutableArray *out){
    if(depth>34||--*budget<0||!node)return;
    NSSet *cls=domClasses(node);
    NSString *ident=domIdent(node);
    if(([cls containsObject:@"component-message-container-wrapper"]&&[ident hasPrefix:@"message-"])||
       ([cls containsObject:@"component-message-container-wrapper"]&&domClassHas(cls,@"message"))){
        [out addObject:node];return;
    }
    for(id c in children(node)){if(*budget<=0)break;collectWrappers(c,depth+1,budget,out);}
}
// 在一个消息容器内收集：姓名头文本（含嵌套子节点）、气泡文本(带坐标)、气泡容器框、气泡及无框媒体/附件、头像节点与头像 URL。
static NSString *mediaTagForNode(id node,NSString *role,NSSet *cls,CGRect b){
    if([role isEqual:@"AXImage"]){
        if(b.size.width>=16&&b.size.height>=16){
            if(domClassHas(cls,@"emotion")||domClassHas(cls,@"sticker")||domClassHas(cls,@"emoji"))return @"[表情]";
            if(fabs(b.size.width-b.size.height)<=14&&b.size.width<=168)return @"[表情]";
            return @"[图片]";
        }
        return nil;
    }
    if(domClassHas(cls,@"emotion")||domClassHas(cls,@"sticker")||domClassHas(cls,@"emoji-img"))return @"[表情]";
    if(domClassHas(cls,@"msg-img")||domClassHas(cls,@"image-content")||domClassHas(cls,@"pic-content"))return @"[图片]";
    if(domClassHas(cls,@"file-card")||domClassHas(cls,@"msg-file")||domClassHas(cls,@"attachment"))return @"[文件]";
    if(domClassHas(cls,@"msg-audio")||domClassHas(cls,@"voice-msg")||domClassHas(cls,@"audio-bubble"))return @"[语音]";
    if(domClassHas(cls,@"msg-video")||domClassHas(cls,@"video-content"))return @"[视频]";
    if(domClassHas(cls,@"interactive-card")||domClassHas(cls,@"msg-card"))return @"[卡片]";
    return nil;
}
static BOOL isControlOrChromeClass(NSSet *cls){
    if(!cls.count)return NO;
    for(NSString *kw in @[@"toolbar",@"action-bar",@"msg-operate",@"msg-status",@"read-status",@"receipt",
                          @"reply-count",@"thread-count",@"msg-footer",@"msg-action",@"hover-menu",
                          @"msg-time",@"time-divider",@"quote-content",@"reply-quote"]){
        if(domClassHas(cls,kw))return YES;
    }
    return NO;
}
// Only query the same static text node. A range from the entire web area could mix conversations.
static NSString *fullBubbleText(NSString *value, NSString *whole, NSInteger count, BOOL *partial) {
    if (count<=0 || count==(NSInteger)value.length) return value;
    NSString *prefix=value;
    if ([prefix hasSuffix:@"…"]) prefix=[prefix substringToIndex:prefix.length-1];
    else if ([prefix hasSuffix:@"..."]) prefix=[prefix substringToIndex:prefix.length-3];
    if (count>0 && count<=131072 && whole.length==(NSUInteger)count &&
        whole.length>value.length && (!value.length || (prefix.length && [whole hasPrefix:prefix]))) return whole;
    *partial=YES;
    return value;
}
static NSString *bubbleNodeText(id node, NSString *value, BOOL *partial, BOOL *ranged) {
    AXUIElementRef el=(__bridge AXUIElementRef)node;
    id total=attr(el,kAXNumberOfCharactersAttribute);
    if (![total isKindOfClass:NSNumber.class]) return value;
    NSInteger count=[total integerValue];
    if (count<=0 || count==(NSInteger)value.length) return value;
    NSString *whole=nil;
    if (count>0 && count<=131072 && count>(NSInteger)value.length) {
        CFRange range=CFRangeMake(0,count);
        AXValueRef arg=AXValueCreate(kAXValueCFRangeType,&range);
        if (arg) {
            for (NSString *key in @[@"AXStringForRange",@"AXAttributedStringForRange"]) {
                CFTypeRef raw=NULL;
                if (AXUIElementCopyParameterizedAttributeValue(el,(__bridge CFStringRef)key,arg,&raw)==kAXErrorSuccess && raw) {
                    id v=CFBridgingRelease(raw);
                    if ([v isKindOfClass:NSAttributedString.class]) v=[v string];
                    if ([v isKindOfClass:NSString.class] && [v length]==(NSUInteger)count) {whole=v;break;}
                }
            }
            CFRelease(arg);
        }
    }
    NSString *out=fullBubbleText(value,whole,count,partial);
    if (out.length>value.length) *ranged=YES;
    return out;
}
static void collectWrapperParts(id node,int depth,int *budget,BOOL inBubble,BOOL inName,BOOL inControl,
                                NSMutableArray *nameTexts,NSMutableArray *bubbleTokens,
                                NSMutableArray *bubbleBoxes,NSMutableArray *mediaHints,
                                id *avatar,NSString **avatarURL,NSString **avatarDesc,BOOL *partial,BOOL *ranged){
    if(depth>22||--*budget<0||!node){*partial=YES;return;}
    NSString *role=roleOf(node);
    NSSet *cls=domClasses(node);
    BOOL isAvatarNode=NO;
    BOOL bubbleHere=inBubble||[cls containsObject:@"msg-bubble-content"]||domClassHas(cls,@"bubble-content")||domClassHas(cls,@"msg-content");
    BOOL nameHere=inName||[cls containsObject:@"msg-user-name-wrapper"]||domClassHas(cls,@"user-name-wrapper")||domClassHas(cls,@"sender-name");
    BOOL controlHere=inControl||isControlOrChromeClass(cls)||([role isEqual:@"AXButton"]&&!nameHere);
    if(!nameHere && ([role isEqual:@"AXButton"] || [role isEqual:@"AXLink"] || domClassHas(cls,@"expand"))){
        NSString *action=trim(val(node));
        if(!action.length)action=domAttrStr(node,kAXTitleAttribute);
        if([@[@"展开全文",@"查看全文",@"展开全部",@"显示全文",@"展开更多",@"Read more",@"Show more"] containsObject:action]) *partial=YES;
    }
    if([cls containsObject:@"msg-bubble-content"]||domClassHas(cls,@"bubble-content")){
        CGRect bb=boxOf((__bridge AXUIElementRef)node);
        if(bb.size.width>1&&bb.size.height>1)[bubbleBoxes addObject:[NSValue valueWithRect:bb]];
    }
    if(!inBubble&&!*avatar){
        CGRect b=boxOf((__bridge AXUIElementRef)node);
        BOOL squareIcon=(b.size.width>=20&&b.size.width<=56&&b.size.height>=20&&b.size.height<=56&&fabs(b.size.width-b.size.height)<=10);
        if(([role isEqual:@"AXImage"]&&squareIcon&&!domClassHas(cls,@"emotion")&&!domClassHas(cls,@"sticker"))||(domClassHas(cls,@"avatar")&&squareIcon&&[@[@"AXImage",@"AXButton",@"AXGroup"] containsObject:role])){
            NSString *u=domAttrStr(node,CFSTR("AXURL"));
            if(!u.length)u=domAttrStr(node,kAXURLAttribute);
            NSString *d=domAttrStr(node,kAXDescriptionAttribute);
            if(!d.length)d=domAttrStr(node,kAXTitleAttribute);
            if(!d.length)d=domAttrStr(node,kAXHelpAttribute);
            if([role isEqual:@"AXImage"]||u.length||d.length){
                *avatar=node;*avatarURL=u?:@"";*avatarDesc=d?:@"";isAvatarNode=YES;
            }
        }
    }
    if(!isAvatarNode&&!nameHere&&!controlHere){
        CGRect b=boxOf((__bridge AXUIElementRef)node);
        BOOL notSelfAvatar=(!*avatar||![node isEqual:*avatar]);
        if(notSelfAvatar&&b.size.width>=16&&b.size.height>=16){
            NSString *tag=mediaTagForNode(node,role,cls,b);
            if(tag.length&&(bubbleHere||b.size.width>=32||![role isEqual:@"AXImage"])){
                [mediaHints addObject:@{@"tag":tag,@"y":@(b.origin.y),@"box":[NSValue valueWithRect:b]}];
                if(!bubbleBoxes.count&&b.size.width>=24&&b.size.height>=24)[bubbleBoxes addObject:[NSValue valueWithRect:b]];
            }
        }
    }
    if([role isEqual:@"AXStaticText"]){
        NSString *v=trim(val(node));
        if(bubbleHere&&!nameHere&&!controlHere){
            id raw=attr((__bridge AXUIElementRef)node,kAXValueAttribute);
            if([raw isKindOfClass:NSAttributedString.class])raw=[raw string];
            if([raw isKindOfClass:NSString.class] && (!v.length || v.length>=80 || [v hasSuffix:@"…"] || [v hasSuffix:@"..."] || [v containsString:@"\n"]))
                v=trim(bubbleNodeText(node,raw,partial,ranged));
        }
        if(v.length){
            if(nameHere&&!inBubble){
                if(![nameTexts containsObject:v])[nameTexts addObject:v];
            }else if(bubbleHere&&!nameHere&&!controlHere){
                CGRect b=boxOf((__bridge AXUIElementRef)node);
                if(b.size.width>0&&b.size.height>0){
                    BOOL inStrictBubble=[cls containsObject:@"msg-bubble-content"]||inBubble;
                    [bubbleTokens addObject:@{@"text":v,@"x":@(b.origin.x),@"y":@(b.origin.y),@"w":@(b.size.width),@"h":@(b.size.height),@"strict":@(inStrictBubble)}];
                }
            }
        }
    }
    for(id c in children(node)){if(*budget<=0)break;collectWrapperParts(c,depth+1,budget,bubbleHere,nameHere,controlHere,nameTexts,bubbleTokens,bubbleBoxes,mediaHints,avatar,avatarURL,avatarDesc,partial,ranged);}
}
static BOOL toolbarWord(NSString *v){
    return [@[@"创建任务",@"任务列表",@"我的任务",@"进入项目",@"AI听记",@"查看详情",@"点赞",@"点踩",@"复制",@"有帮助",@"没帮助",@"已读",@"未读",@"全部已读",@"已送达",@"回复"] containsObject:v];
}
static NSString *structuredBody(NSArray *tokens,NSArray *mediaHints){
    // 结构化气泡内正文不再仅凭 timeLabel/receipt/toolbarWord 误杀真实消息（如对方发送“20:48”“已读”“回复”“1条回复”）；
    // 控件、回执、工具栏已由 collectWrapperParts() 的容器类/角色(inControl)过滤；
    // 仅当同一气泡同时存在多条 token 且包含已知非正文回执/工具栏碎片时才过滤尾部/边缘非 strict 控件词。
    NSMutableArray *kept=[NSMutableArray array];
    BOOL multiToken=tokens.count>1;
    for(NSDictionary *t in tokens){
        NSString *v=trim(t[@"text"]);
        if(!v.length)continue;
        BOOL strict=[t[@"strict"] boolValue];
        if(multiToken&&!strict){
            if(toolbarWord(v)||receipt(v)||systemRow(v))continue;
            if([v rangeOfString:@"^[0-9]+(人未读|人已读|条回复)$" options:NSRegularExpressionSearch].location!=NSNotFound)continue;
        }
        [kept addObject:t];
    }
    if(!kept.count){
        if(mediaHints.count)return mediaHints.firstObject[@"tag"]?:@"";
        return @"";
    }
    // Wrapped inline spans have overlapping AX boxes. Their x is the left edge
    // of the whole block, not the start of the text. Preserve tree order there.
    BOOL wrapped=NO,ordered=YES;
    double previousTop=-1e9,previousBottom=-1e9;
    NSMutableString *flow=[NSMutableString string];
    for(NSDictionary *t in kept){
        double y=[t[@"y"] doubleValue],height=[t[@"h"] doubleValue];
        if(![t[@"strict"] boolValue]||height<=0||y<previousTop-3){ordered=NO;break;}
        if(flow.length){
            if(y>=previousBottom-3)[flow appendString:@"\n"];
            else if((y>previousTop+3 && previousBottom-y>3) ||
                    (fabs(y-previousTop)<=3 && height>2*(previousBottom-previousTop)))wrapped=YES;
        }
        [flow appendString:trim(t[@"text"])];
        previousTop=y;previousBottom=y+height;
    }
    if(ordered&&wrapped)return flow;
    CGFloat minX=1e9;for(NSDictionary *t in kept)minX=MIN(minX,[t[@"x"] doubleValue]);
    NSArray *sorted=[kept sortedArrayUsingComparator:^NSComparisonResult(NSDictionary *a,NSDictionary *b){
        double ay=[a[@"y"] doubleValue],by=[b[@"y"] doubleValue];
        if(fabs(ay-by)>3)return ay<by?NSOrderedAscending:NSOrderedDescending;
        double ax=[a[@"x"] doubleValue],bx=[b[@"x"] doubleValue];
        return ax<bx?NSOrderedAscending:(ax>bx?NSOrderedDescending:NSOrderedSame);
    }];
    NSUInteger start=0;
    while(start<sorted.count&&![sorted[start][@"strict"] boolValue]&&[sorted[start][@"x"] doubleValue]>=minX+6)start++;
    if(start>=sorted.count)start=0;
    NSMutableArray *lines=[NSMutableArray array];NSMutableString *cur=[NSMutableString string];CGFloat lineY=-1e9;
    for(NSUInteger i=start;i<sorted.count;i++){
        NSDictionary *t=sorted[i];CGFloat y=[t[@"y"] doubleValue];
        if(lineY<-1e8||fabs(y-lineY)>3){
            if(cur.length){[lines addObject:[cur copy]];[cur setString:@""];}
            lineY=y;
        }
        NSString *v=trim(t[@"text"]);
        if(!v.length)continue;
        [cur appendString:v];
    }
    if(cur.length)[lines addObject:[cur copy]];
    return [[lines componentsJoinedByString:@"\n"] stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
}
// 提取聊天窗口顶栏的会话标题与类型证据（支持群聊包装容器/人数徽标/多层级顶栏），绝不从左侧会话列表或正文中猜标题。
static void collectHeaderItems(id node,CGRect headerRect,int depth,int *budget,NSMutableArray *textItems,NSMutableArray *buttons){
    if(depth>22||--*budget<0||!node)return;
    NSString *role=roleOf(node);
    if([@[@"AXWebArea",@"AXTable",@"AXOutline",@"AXList",@"AXTextArea"] containsObject:role])return;
    CGRect b=boxOf((__bridge AXUIElementRef)node);
    BOOL inBand=(b.size.width>0&&b.size.height>0&&CGRectIntersectsRect(headerRect,b));
    if(inBand){
        if([role isEqual:@"AXStaticText"]||[role isEqual:@"AXHeading"]||[role isEqual:@"AXTextField"]){
            NSString *v=trim(val(node));
            if(!v.length)v=domAttrStr(node,kAXTitleAttribute);
            if(!v.length)v=domAttrStr(node,kAXDescriptionAttribute);
            if(v.length&&v.length<=120){
                [textItems addObject:@{@"text":v,@"x":@(b.origin.x),@"y":@(b.origin.y),@"w":@(b.size.width),@"h":@(b.size.height)}];
            }
        }else if([role isEqual:@"AXButton"]){
            NSString *d=domAttrStr(node,kAXTitleAttribute);
            if(!d.length)d=domAttrStr(node,kAXDescriptionAttribute);
            if(!d.length)d=domAttrStr(node,kAXHelpAttribute);
            if(d.length&&d.length<=80){
                if(![buttons containsObject:d])[buttons addObject:d];
                // 部分群聊标题本身是可点击的 AXButton（位于顶栏左侧）
                if(b.origin.x<headerRect.origin.x+headerRect.size.width*0.55&&b.size.width>=28&&b.size.height>=14&&b.size.height<=44){
                    [textItems addObject:@{@"text":d,@"x":@(b.origin.x),@"y":@(b.origin.y),@"w":@(b.size.width),@"h":@(b.size.height),@"btn":@YES}];
                }
            }
        }
    }
    for(id c in children(node)){if(*budget<=0)break;collectHeaderItems(c,headerRect,depth+1,budget,textItems,buttons);}
}
static BOOL isHeaderNoiseWord(NSString *t){
    if(!t.length||[t hasPrefix:@"归属于"])return YES;
    if([t rangeOfCharacterFromSet:NSCharacterSet.decimalDigitCharacterSet.invertedSet].location==NSNotFound)return YES;
    if([t rangeOfString:@"^[（(]\\s*[0-9]{1,5}\\s*[)）]$|^[0-9]{1,5}\\s*人$" options:NSRegularExpressionSearch].location!=NSNotFound)return YES;
    return [@[@"外部",@"内部",@"全员",@"部门",@"企业",@"群聊",@"单聊",@"密聊",@"置顶",@"免打扰",@"静音",
              @"群设置",@"群公告",@"群文件",@"群直播",@"群管理",@"群机器人",@"聊天设置",@"单聊设置",
              @"添加群成员",@"查看群成员",@"搜索",@"搜索聊天记录",@"更多",@"发送",@"语音通话",@"视频通话",
              @"发起语音通话",@"发起视频通话",@"看闲忙",@"钉一下",@"日程",@"待办",@"云盘",@"文档",@"公告",
              @"关闭",@"最小化",@"缩放",@"全屏",@"返回",@"刷新"] containsObject:t];
}
static NSString *lastHeaderDiag=@"";
static NSInteger lastDomSingleChatCount=0;
static NSInteger lastDomGroupChatCount=0;
static NSString *headerChatTitle(id win,id web){
    CGRect wf=boxOf((__bridge AXUIElementRef)win),bf=boxOf((__bridge AXUIElementRef)web);
    CGRect header=CGRectMake(bf.origin.x-8,wf.origin.y,bf.size.width+16,MAX(0,bf.origin.y-wf.origin.y+12));
    if(header.size.width<120||header.size.height<20){
        lastHeaderDiag=[NSString stringWithFormat:@"hdr_small_%.0fx%.0f_wf%.0f_bf%.0f",header.size.width,header.size.height,wf.origin.y,bf.origin.y];
        return nil;
    }
    NSMutableArray *items=[NSMutableArray array],*buttons=[NSMutableArray array];
    int budget=2200;
    collectHeaderItems(win,header,0,&budget,items,buttons);
    NSMutableArray *cands=[NSMutableArray array];
    for(NSDictionary *it in items){
        NSString *t=trim(it[@"text"]);
        double x=[it[@"x"] doubleValue],y=[it[@"y"] doubleValue];
        if(isHeaderNoiseWord(t)||x>bf.origin.x+bf.size.width*0.62||y>bf.origin.y+4)continue;
        if([t containsString:@"\n"])t=trim([[t componentsSeparatedByString:@"\n"] firstObject]);
        if(!t.length||isHeaderNoiseWord(t))continue;
        [cands addObject:@{@"text":t,@"x":@(x),@"y":@(y),@"btn":it[@"btn"]?:@NO}];
    }
    lastHeaderDiag=[NSString stringWithFormat:@"hdr_h%.0f_it%lu_bt%lu_ca%lu_rem%d",header.size.height,(unsigned long)items.count,(unsigned long)buttons.count,(unsigned long)cands.count,budget];
    if(!cands.count)return nil;
    // 顶栏左侧最靠上的非噪声文字（优先非按钮静态文本，其次按钮标题）即为当前会话标题。
    [cands sortUsingComparator:^NSComparisonResult(NSDictionary *a,NSDictionary *b){
        BOOL ab=[a[@"btn"] boolValue],bb=[b[@"btn"] boolValue];
        if(ab!=bb)return ab?NSOrderedDescending:NSOrderedAscending;
        double ay=[a[@"y"] doubleValue],by=[b[@"y"] doubleValue];
        if(fabs(ay-by)>10)return ay<by?NSOrderedAscending:NSOrderedDescending;
        double ax=[a[@"x"] doubleValue],bx=[b[@"x"] doubleValue];
        return ax<bx?NSOrderedAscending:(ax>bx?NSOrderedDescending:NSOrderedSame);
    }];
    return cands.firstObject[@"text"];
}
static NSDictionary *roomKindSignals(id win,id web,NSString *room,NSString *org){
    CGRect wf=boxOf((__bridge AXUIElementRef)win),bf=boxOf((__bridge AXUIElementRef)web);
    CGRect header=CGRectMake(bf.origin.x-8,wf.origin.y,bf.size.width+16,MAX(0,bf.origin.y-wf.origin.y+12));
    NSMutableArray *items=[NSMutableArray array],*buttons=[NSMutableArray array];
    if(header.size.width>100&&header.size.height>18){
        int budget=2200;
        collectHeaderItems(win,header,0,&budget,items,buttons);
    }
    NSMutableArray *texts=[NSMutableArray array];
    for(NSDictionary *it in items){NSString *t=it[@"text"];if(t.length&&![texts containsObject:t])[texts addObject:t];}
    NSMutableArray *groupSignals=[NSMutableArray array],*directSignals=[NSMutableArray array];
    NSInteger memberCount=0;
    NSRegularExpression *countRe=[NSRegularExpression regularExpressionWithPattern:@"[（(]\\s*([0-9]{1,5})\\s*[)）]$|^([0-9]{1,5})\\s*人$" options:0 error:nil];
    for(NSString *t in texts){
        NSTextCheckingResult *m=[countRe firstMatchInString:t options:0 range:NSMakeRange(0,t.length)];
        if(m){
            NSRange r1=[m rangeAtIndex:1],r2=[m rangeAtIndex:2];
            NSString *num=(r1.location!=NSNotFound)?[t substringWithRange:r1]:((r2.location!=NSNotFound)?[t substringWithRange:r2]:@"");
            NSInteger c=[num integerValue];
            if(c>=2){memberCount=c;[groupSignals addObject:[NSString stringWithFormat:@"header_member_count:%ld",(long)c]];}
        }
        for(NSString *kw in @[@"群公告",@"群设置",@"群文件",@"群直播",@"全员群",@"部门群",@"内部群",@"外部群"]){
            if([t containsString:kw])[groupSignals addObject:[@"header_text:" stringByAppendingString:kw]];
        }
    }
    for(NSString *b in buttons){
        for(NSString *kw in @[@"群设置",@"群公告",@"群文件",@"群聊设置",@"添加群成员",@"查看群成员",@"群管理",@"群机器人"]){
            if([b containsString:kw])[groupSignals addObject:[@"header_button:" stringByAppendingString:kw]];
        }
        for(NSString *kw in @[@"查看个人资料",@"单聊设置",@"发起语音通话"]){
            if([b containsString:kw])[directSignals addObject:[@"header_button:" stringByAppendingString:kw]];
        }
    }
    if(org.length&&!groupSignals.count){
        [directSignals addObject:@"header_organization"];
    }
    if(lastDomGroupChatCount>0){
        [groupSignals addObject:@"dom_class:group-chat"];
    }else if(lastDomSingleChatCount>0&&!groupSignals.count){
        [directSignals addObject:@"dom_class:single-chat"];
    }
    NSString *hint=@"unknown";
    if(groupSignals.count)hint=@"group";
    else if(directSignals.count)hint=@"direct";
    // 检查 AXWebArea URL 是否暴露真实平台会话 ID（cid / conversationId），未暴露时如实留空绝不拼接伪造。
    NSString *webURL=domAttrStr(web,kAXURLAttribute);
    NSString *platformCID=@"";
    if(webURL.length){
        NSRegularExpression *cidRe=[NSRegularExpression regularExpressionWithPattern:@"(?:[?&#](?:cid|conversationId|chatId)=)([^&#\\s]+)" options:NSRegularExpressionCaseInsensitive error:nil];
        NSTextCheckingResult *cm=[cidRe firstMatchInString:webURL options:0 range:NSMakeRange(0,webURL.length)];
        if(cm&&[cm rangeAtIndex:1].location!=NSNotFound){
            NSString *rawCid=[[webURL substringWithRange:[cm rangeAtIndex:1]] stringByRemovingPercentEncoding]?:@"";
            if(rawCid.length>=4&&rawCid.length<=128)platformCID=rawCid;
        }
    }
    return @{@"room_kind_hint":hint,@"member_count":@(memberCount),@"group_signals":[groupSignals copy],
             @"direct_signals":[directSignals copy],@"organization":org?:@"",
             @"dom_single_chat_count":@(lastDomSingleChatCount),@"dom_group_chat_count":@(lastDomGroupChatCount),
             @"platform_conversation_id":platformCID,@"web_url_cid_available":@(platformCID.length>0)};
}
static NSArray *structuredRows(id web,CGRect frame){
    lastDomSingleChatCount=0;
    lastDomGroupChatCount=0;
    NSMutableArray *wrappers=[NSMutableArray array];int budget=25000;
    collectWrappers(web,0,&budget,wrappers);
    if(!wrappers.count)return @[];
    NSArray *sorted=[wrappers sortedArrayUsingComparator:^NSComparisonResult(id a,id b){
        CGRect ra=boxOf((__bridge AXUIElementRef)a),rb=boxOf((__bridge AXUIElementRef)b);
        return ra.origin.y<rb.origin.y?NSOrderedAscending:(ra.origin.y>rb.origin.y?NSOrderedDescending:NSOrderedSame);
    }];
    NSMutableArray *out=[NSMutableArray array];
    NSMutableArray *seenGroups=[NSMutableArray array];
    NSMutableDictionary *groupSender=[NSMutableDictionary dictionary];   // gN -> 具名发言人
    NSMutableDictionary *groupAvatar=[NSMutableDictionary dictionary];   // gN -> 头像 URL
    NSMutableDictionary *groupType=[NSMutableDictionary dictionary];     // gN -> human/bot
    for(id wrapper in sorted){
        NSSet *cls=domClasses(wrapper);NSString *key=domIdent(wrapper);
        if([cls containsObject:@"single-chat"])lastDomSingleChatCount++;
        if([cls containsObject:@"group-chat"])lastDomGroupChatCount++;
        BOOL own=[cls containsObject:@"row-reverse"];
        NSMutableArray *nameTexts=[NSMutableArray array],*tokens=[NSMutableArray array],*boxes=[NSMutableArray array],*mediaHints=[NSMutableArray array];
        id avatar=nil;NSString *avatarURL=@"",*avatarDesc=@"";
        BOOL partial=NO,ranged=NO;
        int wb=1800;
        collectWrapperParts(wrapper,0,&wb,NO,NO,NO,nameTexts,tokens,boxes,mediaHints,&avatar,&avatarURL,&avatarDesc,&partial,&ranged);
        if(wb<=0)partial=YES;
        if(!avatar){int ab=120;findAvatarInNode(wrapper,0,&ab,&avatar,&avatarURL,&avatarDesc);}
        if(!tokens.count&&!mediaHints.count)continue;
        // 气泡容器可见性：优先气泡框，无气泡框时检查 wrapper 框（系统提示行）。
        CGFloat top=1e9,bottom=-1e9;BOOL haveBox=NO;CGRect mainBubble=CGRectZero;
        for(NSValue *v in boxes){
            CGRect r=[v rectValue];if(r.size.height<8)continue;
            top=MIN(top,r.origin.y);bottom=MAX(bottom,CGRectGetMaxY(r));
            if(!haveBox)mainBubble=r;else mainBubble=CGRectUnion(mainBubble,r);
            haveBox=YES;
        }
        if(!haveBox){
            CGRect wr=boxOf((__bridge AXUIElementRef)wrapper);
            if(wr.size.height<8)continue;
            top=wr.origin.y;bottom=CGRectGetMaxY(wr);mainBubble=wr;
        }
        // 允许长消息略微超出视口上下沿，只要气泡主体明显在视口内；完全在视口外的跳过。
        if(bottom<=CGRectGetMinY(frame)+6||top>=CGRectGetMaxY(frame)-6)continue;
        BOOL clipped=(top<CGRectGetMinY(frame)-2||bottom>CGRectGetMaxY(frame)+2);
        NSString *body=structuredBody(tokens,mediaHints);
        if(!body.length)continue;
        CGRect avatarBox=avatar?boxOf((__bridge AXUIElementRef)avatar):CGRectZero;
        BOOL hasAvatar=avatar!=nil;
        BOOL textInitialsAvatar=NO;
        // 钉钉无自定义图片头像的联系人会以左侧 1–3 字默认文字头像（AXStaticText）直接挂在 wrapper 下，位于气泡左侧槽位。
        if(!hasAvatar&&!own&&haveBox){
            for(id c in children(wrapper)){
                if([roleOf(c) isEqual:@"AXStaticText"]){
                    CGRect cb=boxOf((__bridge AXUIElementRef)c);
                    NSString *cv=trim(val(c));
                    if(cv.length>=1&&cv.length<=3&&cb.size.width>=12&&cb.size.width<=52&&cb.size.height>=12&&cb.size.height<=52&&
                       CGRectGetMaxX(cb)<=mainBubble.origin.x-4&&cb.origin.x>=frame.origin.x&&cb.origin.x<=frame.origin.x+90){
                        avatar=c;avatarBox=cb;hasAvatar=YES;textInitialsAvatar=YES;
                        if(!avatarDesc.length)avatarDesc=@"text_initials_default";
                        break;
                    }
                }
            }
        }
        BOOL avatarRight=hasAvatar&&(CGRectGetMidX(avatarBox)-frame.origin.x)>frame.size.width/2;
        BOOL bubbleRight=(!hasAvatar&&!own&&haveBox&&CGRectGetMidX(mainBubble)-frame.origin.x>frame.size.width*0.58&&CGRectGetMinX(mainBubble)-frame.origin.x>frame.size.width*0.25);
        // 居中无头像的系统提示行独立标为 system，绝不归入未知联系人。
        BOOL centered=!hasAvatar&&!own&&fabs(CGRectGetMidX(mainBubble)-CGRectGetMidX(frame))<36;
        if((!hasAvatar&&!haveBox)||isSystemNoticeText(body)||(centered&&!nameTexts.count)){
            NSDictionary *sev=@{@"key":key?:@"",@"direction":@"system",@"sender":@"",@"sender_type":@"system",
                                @"sender_source":@"system_notice",@"header_text":@"",@"header_texts":@[],
                                @"has_avatar":@NO,@"avatar_url":@"",@"avatar_desc":@"",@"avatar_side":@"none",
                                @"bubble_group":@"",@"inherited_group":@"",@"clipped":@(clipped),@"path":@"structured"};
            [out addObject:@{@"row":wrapper,@"sender":@"",@"own":@NO,@"system":@YES,@"text":body,@"simple":@NO,
                             @"recovered":@NO,@"structured":@YES,@"key":key?:@"",@"y":@(top),@"evidence":sev}];
            continue;
        }
        own=own||avatarRight||bubbleRight;
        id groupNode=findBubbleGroupContainer(wrapper);
        NSString *gid=groupIndexFor(groupNode,seenGroups);
        NSString *headerRaw=nameTexts.count?[nameTexts componentsJoinedByString:@"·"]:@"";
        NSString *sender=own?@"我":@"";
        NSString *senderType=own?@"self":@"unknown";
        NSString *source=own?@"self":@"no_header";
        NSString *inherited=@"";
        if(!own){
            if(nameTexts.count){
                NSString *first=trim(nameTexts.firstObject);
                BOOL bot=botName(first);
                for(NSString *t in nameTexts)if(botName(t)||[t containsString:@"智能群助手"]||[t containsString:@"机器人"])bot=YES;
                if(bot){sender=botName(first)?first:@"智能群助手";senderType=@"bot";source=@"header_bot";}
                else{sender=first;senderType=@"human";source=@"header_name";}
            }else{
                NSString *avName=parseAvatarNameStr(avatarDesc,body);
                if(avName.length){
                    BOOL bot=botName(avName);
                    sender=avName;senderType=bot?@"bot":@"human";source=@"avatar_desc";
                }else if(gid.length&&groupSender[gid]){
                    NSString *gAv=groupAvatar[gid]?:@"";
                    BOOL avConflict=(gAv.length&&avatarURL.length&&![gAv isEqual:avatarURL]);
                    if(!avConflict){
                        sender=groupSender[gid];
                        senderType=groupType[gid]?:@"human";
                        source=@"group_inherited";
                        inherited=gid;
                        if(!avatarURL.length&&gAv.length)avatarURL=gAv;
                    }else{
                        sender=@"身份未确认";senderType=@"unknown";source=@"no_header";
                    }
                }else{
                    sender=@"身份未确认";senderType=@"unknown";source=@"no_header";
                }
            }
        }
        if(!own&&gid.length&&sender.length&&![sender isEqual:@"身份未确认"]){
            groupSender[gid]=sender;
            groupType[gid]=senderType;
            if(avatarURL.length)groupAvatar[gid]=avatarURL;
        }
        NSString *avSide=hasAvatar?(avatarRight?@"right":@"left"):@"none";
        NSDictionary *ev=@{@"key":key?:@"",@"direction":own?@"self":@"other",@"sender":sender,@"sender_type":senderType,
                           @"sender_source":source,@"header_text":headerRaw,@"header_texts":[nameTexts copy],
                           @"has_avatar":@(hasAvatar),@"avatar_is_default":@(textInitialsAvatar),@"avatar_url":avatarURL?:@"",@"avatar_desc":avatarDesc?:@"",
                           @"avatar_side":avSide,@"bubble_group":gid,@"inherited_group":inherited,
                           @"clipped":@(clipped),@"body_incomplete":@(partial),@"range_recovered":@(ranged),@"path":@"structured"};
        [out addObject:@{@"row":wrapper,@"sender":sender,@"own":@(own),@"text":body,@"simple":@NO,@"recovered":@NO,
                         @"structured":@YES,@"key":key?:@"",@"y":@(top),@"box":[NSValue valueWithRect:mainBubble],@"evidence":ev}];
    }
    [out sortUsingComparator:^NSComparisonResult(NSDictionary *a,NSDictionary *b){
        double ay=[a[@"y"] doubleValue],by=[b[@"y"] doubleValue];
        return ay<by?NSOrderedAscending:(ay>by?NSOrderedDescending:NSOrderedSame);
    }];
    return out;
}
