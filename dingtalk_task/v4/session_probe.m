#import <ApplicationServices/ApplicationServices.h>
#import <AppKit/AppKit.h>
#include <stdio.h>
#include <string.h>

/* 只读提取钉钉左侧候选列表容器结构（AXTable/AXOutline）与其子节点几何。
   不输出任何聊天正文、会话标题之外的隐藏内容；仅提供定位所需的角色/坐标/文字长度值。 */
static id av(AXUIElementRef e, CFStringRef a){CFTypeRef v=NULL;if(e&&AXUIElementCopyAttributeValue(e,a,&v)==kAXErrorSuccess&&v)return CFBridgingRelease(v);return nil;}
static NSString *jsonEscape(NSString *s){NSMutableString *o=[NSMutableString string];for(NSUInteger i=0;i<s.length;i++){unichar c=[s characterAtIndex:i];if(c=='"'||c=='\\')[o appendFormat:@"\\%C",c];else if(c=='\n')[o appendFormat:@"\\n"];else if(c=='\r'||c=='\t')[o appendFormat:@" "];else if(c<32)[o appendFormat:@"\\u%04x",c];else [o appendFormat:@"%C",c];}return o;}
static CGRect frameOf(id w){AXUIElementRef e=(__bridge AXUIElementRef)w;CGPoint p=CGPointZero;CGSize s=CGSizeZero;CFTypeRef pv=NULL,sv=NULL;if(AXUIElementCopyAttributeValue(e,kAXPositionAttribute,&pv)==kAXErrorSuccess&&pv)AXValueGetValue((AXValueRef)pv,kAXValueCGPointType,&p);if(AXUIElementCopyAttributeValue(e,kAXSizeAttribute,&sv)==kAXErrorSuccess&&sv)AXValueGetValue((AXValueRef)sv,kAXValueCGSizeType,&s);return CGRectMake(p.x,p.y,s.width,s.height);}
static NSString *trim(NSString *s){if(![s isKindOfClass:NSString.class])return @"";return [s stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];}
// Some DingTalk versions expose the sidebar as a flat AXTable without AXRow.
static BOOL allowLongText(NSString *role, BOOL insideRow, BOOL flatTable) {
 return [role isEqual:@"AXStaticText"] && (insideRow || flatTable);
}
static NSString *previewValue(NSString *value, BOOL rowText) {
 if (!value.length || (!rowText && value.length>300)) return nil;
 if (value.length<=8192) return value;
 NSRange last=[value rangeOfComposedCharacterSequenceAtIndex:8191];
 return [[value substringToIndex:last.location] stringByAppendingString:@"…"];
}
static BOOL isContainerRole(NSString *r){return [@[@"AXTable",@"AXOutline",@"AXList"] containsObject:r];}
static BOOL isTextRole(NSString *r){return [@[@"AXStaticText",@"AXTextField",@"AXButton"] containsObject:r];}

static NSDictionary *nodeInfo(id node, CGRect win, const char *r){
 CGRect f=frameOf(node);
 return @{@"r":@(r),@"x":@(round((f.origin.x-win.origin.x)*10)/10),@"y":@(round((f.origin.y-win.origin.y)*10)/10),@"w":@(round(f.size.width*10)/10),@"h":@(round(f.size.height*10)/10)};
}
static void collectNode(id node, CGRect win, NSMutableArray *out, int depth, BOOL insideRow, BOOL flatTable){
 if(depth>18||!node||out.count>=800)return;
 AXUIElementRef e=(__bridge AXUIElementRef)node;
 NSString *role=av(e,kAXRoleAttribute)?:@"";
 if(isContainerRole(role))return; /* 不跨越到其它列表容器 */
 if([role isEqual:@"AXRow"]){
  if(insideRow)return;
  NSMutableArray *kids=[NSMutableArray array];
  id ch=av(e,kAXChildrenAttribute);
  if([ch isKindOfClass:NSArray.class])for(id k in (NSArray*)ch)collectNode(k,win,kids,depth+1,YES,flatTable);
  if(kids.count){
   CGRect f=frameOf(node);
   [out addObject:@{@"r":@"AXRow",@"x":@(round((f.origin.x-win.origin.x)*10)/10),@"y":@(round((f.origin.y-win.origin.y)*10)/10),@"w":@(round(f.size.width*10)/10),@"h":@(round(f.size.height*10)/10),@"nodes":kids}];
  }
  return;
 }
 if([role isEqual:@"AXImage"]){[out addObject:nodeInfo(node,win,"img")];}
 else if(isTextRole(role)){
  NSString *v=av(e,kAXValueAttribute);
  if(![v isKindOfClass:NSString.class]||!v.length){v=av(e,kAXTitleAttribute);}
  NSString *t=previewValue(trim(v),allowLongText(role,insideRow,flatTable));
  if(t.length){
   NSMutableDictionary *d=[nodeInfo(node,win,[role isEqual:@"AXStaticText"]?"text":([role isEqual:@"AXTextField"]?"field":"btn")) mutableCopy];
   d[@"v"]=t;
   [out addObject:d];
  }
 }
 id kids=av(e,kAXChildrenAttribute);
 if([kids isKindOfClass:NSArray.class])for(id k in (NSArray*)kids)collectNode(k,win,out,depth+1,insideRow,flatTable);
}
static void collectContainer(id node, CGRect win, NSMutableArray *containers, int depth){
 if(depth>20||!node||containers.count>=24)return;
 AXUIElementRef e=(__bridge AXUIElementRef)node;
 NSString *role=av(e,kAXRoleAttribute)?:@"";
 if(isContainerRole(role)){
  NSMutableArray *items=[NSMutableArray array];
  id ch=av(e,kAXChildrenAttribute);
  if([ch isKindOfClass:NSArray.class])for(id k in (NSArray*)ch)collectNode(k,win,items,0,NO,[role isEqual:@"AXTable"]);
  CGRect f=frameOf(node);
  if(items.count){
   NSDictionary *entry=@{@"role":role,@"x":@(round((f.origin.x-win.origin.x)*10)/10),@"y":@(round((f.origin.y-win.origin.y)*10)/10),@"w":@(round(f.size.width*10)/10),@"h":@(round(f.size.height*10)/10),@"items":items};
   [containers addObject:entry];
  }
  return; /* 不递归进入已收集的容器内部 */
 }
 id kids=av(e,kAXChildrenAttribute);
 if([kids isKindOfClass:NSArray.class])for(id k in (NSArray*)kids)collectContainer(k,win,containers,depth+1);
}

int main(void){@autoreleasepool{
 NSArray *apps=[NSRunningApplication runningApplicationsWithBundleIdentifier:@"com.alibaba.DingTalkMac"];
 if(apps.count!=1){printf("{\"ok\":false,\"reason\":\"app_not_running\",\"containers\":[]}\n");return 0;}
 NSRunningApplication *app=apps.firstObject;AXUIElementRef root=AXUIElementCreateApplication(app.processIdentifier);AXUIElementSetMessagingTimeout(root,1.5);
 id windows=av(root,kAXWindowsAttribute);NSMutableArray *all=[NSMutableArray array];int visible=0;
 if([windows isKindOfClass:NSArray.class])for(id w in (NSArray*)windows){
  AXUIElementRef we=(__bridge AXUIElementRef)w;id mini=av(we,kAXMinimizedAttribute);CGRect f=frameOf(w);
  NSMutableArray *cs=[NSMutableArray array];collectContainer(w,f,cs,0);
  if(![mini boolValue])visible++;
  [all addObject:@{@"minimized":@([mini boolValue]),@"width":@(f.size.width),@"height":@(f.size.height),@"containers":cs}];
 }
 CFRelease(root);
 BOOL firstC=YES;
 printf("{\"ok\":true,\"active\":%d,\"hidden\":%d,\"windows\":%lu,\"visible_windows\":%d,\"containers\":[",app.active,app.hidden,(unsigned long)([windows isKindOfClass:NSArray.class]?((NSArray*)windows).count:0),visible);
 for(NSDictionary *w in all){
  for(NSDictionary *c in w[@"containers"]){
   if(!firstC)printf(",");firstC=NO;
   printf("{\"role\":\"%s\",\"x\":%.1f,\"y\":%.1f,\"w\":%.1f,\"h\":%.1f,\"items\":[",[c[@"role"] UTF8String],[c[@"x"] doubleValue],[c[@"y"] doubleValue],[c[@"w"] doubleValue],[c[@"h"] doubleValue]);
   BOOL firstI=YES;
   for(NSDictionary *it in c[@"items"]){
    if(!firstI)printf(",");firstI=NO;
    NSString *r=it[@"r"];
    if([r isEqual:@"AXRow"]){
     printf("{\"r\":\"row\",\"x\":%.1f,\"y\":%.1f,\"w\":%.1f,\"h\":%.1f,\"nodes\":[",[it[@"x"] doubleValue],[it[@"y"] doubleValue],[it[@"w"] doubleValue],[it[@"h"] doubleValue]);
     BOOL firstN=YES;
     for(NSDictionary *n in it[@"nodes"]){
      if(!firstN)printf(",");firstN=NO;
      NSString *v=n[@"v"];
      if(v)printf("{\"r\":\"%s\",\"x\":%.1f,\"y\":%.1f,\"w\":%.1f,\"h\":%.1f,\"v\":\"%s\"}",[n[@"r"] UTF8String],[n[@"x"] doubleValue],[n[@"y"] doubleValue],[n[@"w"] doubleValue],[n[@"h"] doubleValue],[jsonEscape(v) UTF8String]);
      else printf("{\"r\":\"%s\",\"x\":%.1f,\"y\":%.1f,\"w\":%.1f,\"h\":%.1f}",[n[@"r"] UTF8String],[n[@"x"] doubleValue],[n[@"y"] doubleValue],[n[@"w"] doubleValue],[n[@"h"] doubleValue]);
     }
     printf("]}");
    } else {
     NSString *v=it[@"v"];
     if(v)printf("{\"r\":\"%s\",\"x\":%.1f,\"y\":%.1f,\"w\":%.1f,\"h\":%.1f,\"v\":\"%s\"}",[r UTF8String],[it[@"x"] doubleValue],[it[@"y"] doubleValue],[it[@"w"] doubleValue],[it[@"h"] doubleValue],[jsonEscape(v) UTF8String]);
     else printf("{\"r\":\"%s\",\"x\":%.1f,\"y\":%.1f,\"w\":%.1f,\"h\":%.1f}",[r UTF8String],[it[@"x"] doubleValue],[it[@"y"] doubleValue],[it[@"w"] doubleValue],[it[@"h"] doubleValue]);
    }
   }
   printf("]}");
  }
 }
 printf("]}\n");return 0;
}}
