// Phase 3 Round 2 (P0-02, P1-01, P1-04):
// Dual-View 4-Pane Workbench helpers:
// - Semantic macOS Light/Dark Mode dynamic colors & live-repainting ThemedView
// - Real avatar image loader (with clean initials fallback)
// - Interactive BubbleView with right-click context menu (copy / inspect speaker / open room / flag review)
// - JumpButton for cross-view navigation to exact event_id (even >300 older history)
// - Strict isolated temp DB guard for all write-capable UI tests (P1-04)

static NSColor *xjDynColor(unsigned lightHex, unsigned darkHex){
 NSColor *lc=[NSColor colorWithRed:(lightHex>>16)/255. green:((lightHex>>8)&255)/255. blue:(lightHex&255)/255. alpha:1.0];
 NSColor *dc=[NSColor colorWithRed:(darkHex>>16)/255. green:((darkHex>>8)&255)/255. blue:(darkHex&255)/255. alpha:1.0];
 return [NSColor colorWithName:nil dynamicProvider:^NSColor *(NSAppearance *ap){
  NSAppearanceName m=[ap bestMatchFromAppearancesWithNames:@[NSAppearanceNameAqua,NSAppearanceNameDarkAqua]];
  return [m isEqualToString:NSAppearanceNameDarkAqua]?dc:lc;
 }];
}

static NSColor *xjBgWindow(void){return NSColor.windowBackgroundColor;}
static NSColor *xjBgRail(void){return xjDynColor(0xf4f7fb,0x181c23);}
static NSColor *xjBgCanvas(void){return xjDynColor(0xf1f5fa,0x1b2028);}
static NSColor *xjBgCard(void){return xjDynColor(0xffffff,0x252b35);}
static NSColor *xjBgSelfBubble(void){return xjDynColor(0xd6e8ff,0x1f4370);}
static NSColor *xjBgOtherBubble(void){return xjDynColor(0xffffff,0x272d38);}
static NSColor *xjBgHighlight(void){return xjDynColor(0xfff4cc,0x4a3d16);}
static NSColor *xjBgPill(void){return xjDynColor(0xedf3fb,0x2a3342);}
static NSColor *xjTextPrimary(void){return NSColor.labelColor;}
static NSColor *xjTextSecondary(void){return NSColor.secondaryLabelColor;}
static NSColor *xjBorderColor(void){return NSColor.separatorColor;}

@interface ThemedView:NSView
@property (nonatomic,strong) NSColor *bgColor;
@property (nonatomic,strong) NSColor *borderColor;
@property (nonatomic,assign) CGFloat cornerRadius;
@property (nonatomic,assign) CGFloat borderWidth;
@end
@implementation ThemedView
-(BOOL)wantsUpdateLayer{return YES;}
-(void)updateLayer{
 if(self.bgColor)self.layer.backgroundColor=self.bgColor.CGColor;
 if(self.borderColor)self.layer.borderColor=self.borderColor.CGColor;
 self.layer.cornerRadius=self.cornerRadius;
 self.layer.borderWidth=self.borderWidth;
}
@end

@interface JumpButton:NSButton
@property (nonatomic,strong) NSNumber *roomID;
@property (nonatomic,copy) NSString *roomTitle;
@property (nonatomic,strong) NSNumber *eventID;
@end
@implementation JumpButton
@end

@interface PersonChipButton:NSButton
@property (nonatomic,strong) NSNumber *personID;
@end
@implementation PersonChipButton
@end

@protocol BubbleMenuDelegate <NSObject>
-(void)bubbleCopyBody:(NSString*)body;
-(void)bubbleInspectPerson:(NSNumber*)personID;
-(void)bubbleOpenOriginalRoom:(NSNumber*)roomID roomTitle:(NSString*)roomTitle eventID:(NSNumber*)eventID;
-(void)bubbleFlagReview:(NSNumber*)eventID;
@optional
-(void)bubbleRememberMessage:(NSNumber*)eventID roomID:(NSNumber*)roomID personID:(NSNumber*)personID body:(NSString*)body;
-(void)bubbleAddWorkItem:(NSNumber*)eventID roomID:(NSNumber*)roomID personID:(NSNumber*)personID body:(NSString*)body;
-(void)bubbleMarkSelfCommitment:(NSNumber*)eventID roomID:(NSNumber*)roomID personID:(NSNumber*)personID body:(NSString*)body;
-(void)bubbleMarkImportant:(NSNumber*)eventID roomID:(NSNumber*)roomID;
-(void)bubbleExcludeFromAI:(NSNumber*)eventID roomID:(NSNumber*)roomID;
-(void)bubbleExcludeFromStyle:(NSNumber*)eventID roomID:(NSNumber*)roomID;
-(void)bubbleViewLinkedMemories:(NSNumber*)personID;
@end

@interface BubbleView:ThemedView
@property (nonatomic,strong) NSNumber *eventID;
@property (nonatomic,strong) NSNumber *personID;
@property (nonatomic,strong) NSNumber *roomID;
@property (nonatomic,copy) NSString *roomTitle;
@property (nonatomic,copy) NSString *bodyText;
@property (nonatomic,copy) NSString *senderDisplay;
@property (nonatomic,weak) id<BubbleMenuDelegate> menuDelegate;
@end
@implementation BubbleView
-(NSMenu*)menuForEvent:(NSEvent*)event{
 if(!self.menuDelegate)return nil;
 NSMenu *m=[[NSMenu alloc]initWithTitle:@"消息操作"];
 NSMenuItem *c1=[[NSMenuItem alloc]initWithTitle:@"复制消息正文" action:@selector(actCopy:) keyEquivalent:@""];
 c1.target=self;[m addItem:c1];
 if(self.personID){
  NSString *t=self.senderDisplay.length?[NSString stringWithFormat:@"查看发言人「%@」资料",self.senderDisplay]:@"查看发言人资料";
  NSMenuItem *c2=[[NSMenuItem alloc]initWithTitle:t action:@selector(actInspect:) keyEquivalent:@""];
  c2.target=self;[m addItem:c2];
 }
 if((self.roomID||self.roomTitle.length)&&self.eventID){
  NSMenuItem *c3=[[NSMenuItem alloc]initWithTitle:@"回原会话定位该消息" action:@selector(actOpenRoom:) keyEquivalent:@""];
  c3.target=self;[m addItem:c3];
 }
 if(self.eventID){
  [m addItem:[NSMenuItem separatorItem]];
  NSMenuItem *m1=[[NSMenuItem alloc]initWithTitle:@"记住这条信息" action:@selector(actRemember:) keyEquivalent:@""];m1.target=self;[m addItem:m1];
  NSMenuItem *m2=[[NSMenuItem alloc]initWithTitle:@"添加为待办事项" action:@selector(actAddTodo:) keyEquivalent:@""];m2.target=self;[m addItem:m2];
  NSMenuItem *m3=[[NSMenuItem alloc]initWithTitle:@"标记为本人承诺" action:@selector(actMarkCommit:) keyEquivalent:@""];m3.target=self;[m addItem:m3];
  NSMenuItem *m4=[[NSMenuItem alloc]initWithTitle:@"标记为重要消息" action:@selector(actMarkImportant:) keyEquivalent:@""];m4.target=self;[m addItem:m4];
  NSMenuItem *m5=[[NSMenuItem alloc]initWithTitle:@"排除本次 AI 引用" action:@selector(actExcludeAI:) keyEquivalent:@""];m5.target=self;[m addItem:m5];
  NSMenuItem *m6=[[NSMenuItem alloc]initWithTitle:@"不用于沟通习惯学习" action:@selector(actExcludeStyle:) keyEquivalent:@""];m6.target=self;[m addItem:m6];
  if(self.personID){
   NSMenuItem *m7=[[NSMenuItem alloc]initWithTitle:@"查看关联记忆" action:@selector(actViewMem:) keyEquivalent:@""];m7.target=self;[m addItem:m7];
  }
  [m addItem:[NSMenuItem separatorItem]];
  NSMenuItem *c4=[[NSMenuItem alloc]initWithTitle:@"标记为待核对…" action:@selector(actFlag:) keyEquivalent:@""];
  c4.target=self;[m addItem:c4];
 }
 return m;
}
-(void)actCopy:(id)s{[self.menuDelegate bubbleCopyBody:self.bodyText?:@""];}
-(void)actInspect:(id)s{[self.menuDelegate bubbleInspectPerson:self.personID];}
-(void)actOpenRoom:(id)s{[self.menuDelegate bubbleOpenOriginalRoom:self.roomID roomTitle:self.roomTitle eventID:self.eventID];}
-(void)actFlag:(id)s{[self.menuDelegate bubbleFlagReview:self.eventID];}
-(void)actRemember:(id)s{if([self.menuDelegate respondsToSelector:@selector(bubbleRememberMessage:roomID:personID:body:)])[self.menuDelegate bubbleRememberMessage:self.eventID roomID:self.roomID personID:self.personID body:self.bodyText?:@""];}
-(void)actAddTodo:(id)s{if([self.menuDelegate respondsToSelector:@selector(bubbleAddWorkItem:roomID:personID:body:)])[self.menuDelegate bubbleAddWorkItem:self.eventID roomID:self.roomID personID:self.personID body:self.bodyText?:@""];}
-(void)actMarkCommit:(id)s{if([self.menuDelegate respondsToSelector:@selector(bubbleMarkSelfCommitment:roomID:personID:body:)])[self.menuDelegate bubbleMarkSelfCommitment:self.eventID roomID:self.roomID personID:self.personID body:self.bodyText?:@""];}
-(void)actMarkImportant:(id)s{if([self.menuDelegate respondsToSelector:@selector(bubbleMarkImportant:roomID:)])[self.menuDelegate bubbleMarkImportant:self.eventID roomID:self.roomID];}
-(void)actExcludeAI:(id)s{if([self.menuDelegate respondsToSelector:@selector(bubbleExcludeFromAI:roomID:)])[self.menuDelegate bubbleExcludeFromAI:self.eventID roomID:self.roomID];}
-(void)actExcludeStyle:(id)s{if([self.menuDelegate respondsToSelector:@selector(bubbleExcludeFromStyle:roomID:)])[self.menuDelegate bubbleExcludeFromStyle:self.eventID roomID:self.roomID];}
-(void)actViewMem:(id)s{if([self.menuDelegate respondsToSelector:@selector(bubbleViewLinkedMemories:)])[self.menuDelegate bubbleViewLinkedMemories:self.personID];}
@end

static NSString *roomKindBadgeCN(NSString *kind, NSString *conf){
 if([kind isEqual:@"group"])return @"群聊 · 已确认";
 if([kind isEqual:@"direct"]&&![conf isEqual:@"suspected"])return @"私聊 · 已确认";
 if([kind isEqual:@"suspected_direct"]||[conf isEqual:@"suspected"])return @"疑似私聊 · 待复核";
 return @"会话 · 类型未知";
}

static NSColor *roomKindColor(NSString *kind, NSString *conf){
 if([kind isEqual:@"group"])return xjDynColor(0x167a6d,0x4fd1be);
 if([kind isEqual:@"direct"]&&![conf isEqual:@"suspected"])return xjDynColor(0x176bec,0x64a5ff);
 if([kind isEqual:@"suspected_direct"]||[conf isEqual:@"suspected"])return xjDynColor(0xc16b36,0xf0a05f);
 return xjTextSecondary();
}

static NSTextField *pillBadgeDyn(NSView *parent, NSString *text, CGFloat x, CGFloat y, CGFloat h, NSColor *fg, NSColor *bg){
 NSTextField *lbl=[NSTextField labelWithString:text?:@""];
 lbl.font=[NSFont fontWithName:@"PingFangSC-Medium" size:11]?:[NSFont systemFontOfSize:11 weight:NSFontWeightMedium];
 lbl.textColor=fg?:xjTextPrimary();
 lbl.alignment=NSTextAlignmentCenter;
 CGFloat w=ceil(lbl.intrinsicContentSize.width)+16;
 ThemedView *box=[[ThemedView alloc]initWithFrame:NSMakeRect(x,y,w,h)];
 box.wantsLayer=YES;
 box.bgColor=bg?:xjBgPill();
 box.cornerRadius=h/2.0;
 lbl.frame=NSMakeRect(0,(h-15)/2.0,w,15);
 [box addSubview:lbl];
 [parent addSubview:box];
 return lbl;
}

static NSView *avatarView(NSView *parent, NSString *name, NSString *avatarPath, CGFloat x, CGFloat y, CGFloat sz){
 // P1-01: Render actual avatar image when avatarPath exists and is a readable image; fallback to clean initials badge.
 if([avatarPath isKindOfClass:NSString.class]&&avatarPath.length&&[NSFileManager.defaultManager isReadableFileAtPath:avatarPath]){
  NSImage *img=[[NSImage alloc]initWithContentsOfFile:avatarPath];
  if(img&&img.isValid){
   NSImageView *iv=[[NSImageView alloc]initWithFrame:NSMakeRect(x,y,sz,sz)];
   iv.image=img;
   iv.imageScaling=NSImageScaleProportionallyUpOrDown;
   iv.wantsLayer=YES;
   iv.layer.cornerRadius=sz*0.33;
   iv.layer.masksToBounds=YES;
   [parent addSubview:iv];
   return iv;
  }
 }
 unsigned colors[]={0x246bea,0x198778,0xc16b36,0x5467ae};
 unsigned hex=colors[(name?:@"").hash%4];
 ThemedView *v=[[ThemedView alloc]initWithFrame:NSMakeRect(x,y,sz,sz)];
 v.wantsLayer=YES;
 v.bgColor=[NSColor colorWithRed:(hex>>16)/255. green:((hex>>8)&255)/255. blue:(hex&255)/255. alpha:1.0];
 v.cornerRadius=sz*0.33;
 NSString *ch=name.length?[name substringWithRange:[name rangeOfComposedCharacterSequenceAtIndex:0]]:@"?";
 NSTextField *lbl=[NSTextField labelWithString:ch];
 lbl.font=[NSFont fontWithName:@"PingFangSC-Semibold" size:MAX(13,sz*0.44)]?:[NSFont boldSystemFontOfSize:MAX(13,sz*0.44)];
 lbl.textColor=NSColor.whiteColor;
 lbl.alignment=NSTextAlignmentCenter;
 lbl.frame=NSMakeRect(0,(sz-(sz*0.58))/2.0,sz,sz*0.58);
 [v addSubview:lbl];
 [parent addSubview:v];
 return v;
}

static BOOL isSafeIsolatedTestDB(void){
 // P1-04 & P1 #6: Strictly refuse any write-capable UI test against official production storage,
 // while supporting BOTH legacy XINJIAN_CONTACTS_DB and multi-account XINJIAN_DATA_ROOT in temp dirs!
 NSString *envDB=NSProcessInfo.processInfo.environment[@"XINJIAN_CONTACTS_DB"];
 NSString *envRoot=NSProcessInfo.processInfo.environment[@"XINJIAN_DATA_ROOT"];
 NSString *target=envDB.length?envDB:envRoot;
 if(!target.length)return NO;
 NSString *resolved=[[target stringByExpandingTildeInPath] stringByStandardizingPath];
 // Block official production storage directory unconditionally
 NSString *real=resolved.stringByResolvingSymlinksInPath;
 NSString *prod=[NSHomeDirectory() stringByAppendingPathComponent:@"Library/Application Support/ReplyPilot"].stringByResolvingSymlinksInPath;
 if([real isEqual:prod]||[real hasPrefix:[prod stringByAppendingString:@"/"]])return NO;
 if([real hasPrefix:[rpDatabaseRoot().stringByResolvingSymlinksInPath stringByAppendingString:@"/"]])return NO;
 if([real.lastPathComponent isEqualToString:rpDatabasePath().lastPathComponent])return NO;
 // Require temp directory OR explicit opt-in env var
 BOOL inTemp=([resolved hasPrefix:@"/tmp/"]||[resolved hasPrefix:@"/private/tmp/"]||
              [resolved hasPrefix:@"/var/folders/"]||[resolved hasPrefix:@"/private/var/folders/"]||
              [resolved hasPrefix:NSTemporaryDirectory()]);
 if(inTemp)return YES;
 NSString *allow=NSProcessInfo.processInfo.environment[@"XINJIAN_ALLOW_TEST_WRITE"];
 return [allow isEqual:@"1"];
}
