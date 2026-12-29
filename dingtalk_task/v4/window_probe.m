#import "storage_paths.inc"
// Build 4032 (P0-03, P0-10): 7-State Window Classifier + True CGWindowID Resolver + Composer/IME Probe
#import <ApplicationServices/ApplicationServices.h>
#import <AppKit/AppKit.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <math.h>
#include <sqlite3.h>

static id av(AXUIElementRef e,CFStringRef a){CFTypeRef v=NULL;if(e&&AXUIElementCopyAttributeValue(e,a,&v)==kAXErrorSuccess&&v)return CFBridgingRelease(v);return nil;}
#define WINDOW_NUMBER_ATTR CFSTR("AXWindowNumber")
#define MARKED_TEXT_RANGE_ATTR CFSTR("AXMarkedTextRange")

static CGRect boxOf(AXUIElementRef e){
 CGPoint p=CGPointZero;CGSize s=CGSizeZero;CFTypeRef pv=NULL,sv=NULL;
 if(AXUIElementCopyAttributeValue(e,kAXPositionAttribute,&pv)==kAXErrorSuccess&&pv){AXValueGetValue((AXValueRef)pv,kAXValueCGPointType,&p);CFRelease(pv);}
 if(AXUIElementCopyAttributeValue(e,kAXSizeAttribute,&sv)==kAXErrorSuccess&&sv){AXValueGetValue((AXValueRef)sv,kAXValueCGSizeType,&s);CFRelease(sv);}
 return CGRectMake(p.x,p.y,s.width,s.height);
}
static int resolveCGWindowInfo(pid_t pid,CGRect axBox,int *outOnscreen){
 if(outOnscreen)*outOnscreen=0;
 CFArrayRef list=CGWindowListCopyWindowInfo(kCGWindowListOptionAll,kCGNullWindowID);
 if(!list)return 0;
 int bestNum=0;double bestDist=1e18;int bestOn=0;
 for(NSDictionary *d in (__bridge NSArray*)list){
  if([d[(id)kCGWindowOwnerPID] intValue]!=(int)pid)continue;
  if([d[(id)kCGWindowLayer] intValue]!=0)continue;
  CGRect r=CGRectZero;
  if(!CGRectMakeWithDictionaryRepresentation((__bridge CFDictionaryRef)d[(id)kCGWindowBounds],&r))continue;
  if(r.size.width<100||r.size.height<100)continue;
  double dist=fabs(r.origin.x-axBox.origin.x)+fabs(r.origin.y-axBox.origin.y)+fabs(r.size.width-axBox.size.width)+fabs(r.size.height-axBox.size.height);
  if(dist<bestDist){bestDist=dist;bestNum=[d[(id)kCGWindowNumber] intValue];bestOn=[d[(id)kCGWindowIsOnscreen] boolValue]?1:0;}
 }
 CFRelease(list);
 if(outOnscreen)*outOnscreen=bestOn;
 return bestNum;
}
static NSString *stripInvisible(NSString *raw){
 if(![raw isKindOfClass:NSString.class]||!raw.length)return @"";
 NSString *t=[raw stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
 NSMutableString *clean=[NSMutableString stringWithCapacity:t.length];
 for(NSUInteger i=0;i<t.length;i++){
  unichar ch=[t characterAtIndex:i];
  if(ch==0x200B||ch==0x200C||ch==0x200D||ch==0xFEFF||ch==0xFFFC||ch==0x00A0)continue;
  [clean appendFormat:@"%C",ch];
 }
 return clean;
}
static void collectDescendantTextLen(id node,int depth,int *budget,NSString *placeholder,int *outLen){
 if(depth>8||!node||--*budget<0||*outLen>0)return;
 AXUIElementRef e=(__bridge AXUIElementRef)node;
 NSString *role=av(e,kAXRoleAttribute)?:@"";
 if([role isEqual:@"AXStaticText"]){
  NSString *v=stripInvisible(av(e,kAXValueAttribute));
  if(v.length&&(!placeholder.length||![v isEqualToString:placeholder])){*outLen+=(int)v.length;return;}
 }
 id kids=av(e,kAXChildrenAttribute);
 if([kids isKindOfClass:NSArray.class])for(id k in (NSArray*)kids){if(*outLen>0||*budget<=0)break;collectDescendantTextLen(k,depth+1,budget,placeholder,outLen);}
}
static int checkImeComposing(AXUIElementRef e){
 CFTypeRef mv=NULL;
 if(AXUIElementCopyAttributeValue(e,MARKED_TEXT_RANGE_ATTR,&mv)==kAXErrorSuccess&&mv){
  CFRange mr=CFRangeMake(0,0);
  BOOL ok=(CFGetTypeID(mv)==AXValueGetTypeID()&&AXValueGetValue((AXValueRef)mv,kAXValueCFRangeType,&mr));
  CFRelease(mv);
  if(ok&&mr.length>0)return 1;
 }
 return 0;
}
typedef struct {
 int hasChatArea;
 int foundArea;
 int foundField;
 int verified;
 int isEmpty;
 int textLen;
 int focused;
 int imeComposing;
 __strong NSString *composerValue;
 double bestAreaY;
} WinInspect;

#import "native_controls.inc"
static void inspectWindowTree(id node,CGRect wbox,int depth,int *budget,WinInspect *out){
 if(depth>28||!node||--*budget<0)return;
 AXUIElementRef e=(__bridge AXUIElementRef)node;
 NSString *role=av(e,kAXRoleAttribute)?:@"";
 if([role isEqual:@"AXWebArea"]){
  CGRect rb=boxOf(e);
  if(rb.size.width>=220&&rb.size.height>=160)out->hasChatArea=1;
 }
 if([role isEqual:@"AXTextArea"]){
  CGRect tb=boxOf(e);
  BOOL inLowerPane=(wbox.size.height<=10)||(tb.size.height<=0)||((tb.origin.y-wbox.origin.y)>=wbox.size.height*0.42);
  if(inLowerPane&&(!out->foundArea||tb.origin.y>=out->bestAreaY)){
   out->foundArea=1;
   out->bestAreaY=tb.origin.y;
   out->focused=[av(e,kAXFocusedAttribute) boolValue]?1:0;
   out->imeComposing=checkImeComposing(e);
   NSString *ph=stripInvisible(av(e,kAXPlaceholderValueAttribute));
   id val=av(e,kAXValueAttribute);
   out->composerValue=[val isKindOfClass:NSString.class]?val:nil;
   id nc=av(e,kAXNumberOfCharactersAttribute);
   int childLen=0;int cb=120;collectDescendantTextLen(node,0,&cb,ph,&childLen);
   if([val isKindOfClass:NSString.class]){
    NSString *clean=stripInvisible((NSString*)val);
    int vlen=(int)clean.length;
    if(ph.length&&[clean isEqualToString:ph])vlen=0;
    int effLen=vlen>childLen?vlen:childLen;
    out->verified=1;out->textLen=effLen;out->isEmpty=(effLen==0&&!out->imeComposing)?1:0;
   }else if([nc isKindOfClass:NSNumber.class]){
    int n=[nc intValue];
    int effLen=n>childLen?n:childLen;
    out->verified=1;out->textLen=effLen;out->isEmpty=(effLen==0&&!out->imeComposing)?1:0;
   }else if(childLen>0||out->imeComposing){
    out->verified=1;out->textLen=childLen;out->isEmpty=0;
   }else{
    out->verified=0;out->textLen=-1;out->isEmpty=0;
   }
  }
  return;
 }
 if([role isEqual:@"AXTextField"])out->foundField=1;
 id kids=av(e,kAXChildrenAttribute);
 if([kids isKindOfClass:NSArray.class])for(id k in (NSArray*)kids){if(*budget<=0)break;inspectWindowTree(k,wbox,depth+1,budget,out);}
}

// An inactive DingTalk window retains AX focus after a targeted write.
// The executor consumes the one-shot token before its final window read.
// Recognize the same draft across that transition, never a reusable token.
static BOOL preparedAck(sqlite3 *db,int pid,int window,NSString *value){
 if(!db || !value.length || value.length>32)return NO;
 BOOL ack=[@[@"收到",@"收到。",@"谢谢，收到。",@"收到，谢谢。"] containsObject:value];
 const char *sql="SELECT 1 FROM real_send_receipts r JOIN real_send_authorizations a ON a.confirmation_id=r.confirmation_id "
  "JOIN ack_claims k ON k.task=r.task_id AND k.outcome='claimed' "
  "JOIN ack_grants g ON g.grant_id=k.grant_id AND g.room=r.room_id AND g.person=r.person_id "
  "JOIN inbox_draft_jobs j ON j.tail=k.tail AND j.room=g.room AND j.status='draft_ready' "
  "JOIN ai_reply_drafts d ON d.id=j.draft_id AND d.room_id=g.room AND d.id=a.draft_id "
  "WHERE r.reply_kind='scoped_ack' AND r.is_simulated=0 AND r.room_kind='direct' "
  "AND r.bound_dingtalk_pid=? AND r.bound_window_number=? AND a.body_hash=r.body_hash "
  "AND a.mode='scoped_ack' AND a.confirmed_by='scoped_reply' AND a.max_uses=1 "
  "AND a.room_id=g.room AND a.person_id=g.person AND d.person_id=g.person "
  "AND a.bound_dingtalk_pid=r.bound_dingtalk_pid AND a.bound_window_number=r.bound_window_number "
  "AND a.context_version=g.grant_id AND r.context_version=g.grant_id AND j.consent_epoch=g.epoch "
  "AND j.source='current' AND a.trigger_event_ids_json=j.event_ids AND r.trigger_event_ids_json=j.event_ids "
  "AND r.anomaly=0 AND r.needs_manual_check=0 AND r.self_event_id IS NULL "
  "AND ((r.final_status='PREPARED' AND a.status='pending' AND a.use_count=0 AND r.submitted_at_ts IS NULL) "
  "OR (r.final_status='SUBMITTING' AND a.status='consumed' AND a.use_count=1 AND a.consumed_task_id=r.task_id "
  "AND r.pre_max_event_id=k.tail AND unixepoch()-CAST(r.submitted_at_ts AS INTEGER) BETWEEN 0 AND 5)) "
  "AND a.expires_at_ts>unixepoch() AND g.expires>unixepoch() "
  "AND unixepoch()-unixepoch(r.updated_at) BETWEEN 0 AND 5 AND d.is_mock=0 AND d.user_edited=0 "
  "AND d.validity_state='valid' AND d.original_text=d.edited_text AND d.original_text=? ";
 NSString *query=[NSString stringWithUTF8String:sql];
 if(!ack)query=[query stringByAppendingString:
  @"AND (g.grant_id GLOB 'test-nl-*' OR g.grant_id GLOB 'nl-*') AND EXISTS ("
   "SELECT 1 FROM dm_preferences p JOIN dm_job_rules b ON b.revision=p.revision "
   "WHERE p.room=g.room AND p.person=g.person AND p.grant_id=g.grant_id AND p.mode='natural' "
   "AND b.tail=j.tail AND p.style=d.style_code AND d.risk_level='low' AND d.risk_codes_json='[]') "];
 sqlite3_stmt *stmt=NULL;BOOL found=NO;
 if(sqlite3_prepare_v2(db,query.UTF8String,-1,&stmt,NULL)==SQLITE_OK){
  sqlite3_bind_int(stmt,1,pid);sqlite3_bind_int(stmt,2,window);
  sqlite3_bind_text(stmt,3,value.UTF8String,-1,SQLITE_TRANSIENT);
  found=sqlite3_step(stmt)==SQLITE_ROW;
 }
 sqlite3_finalize(stmt);return found;
}
static BOOL ownPrepared(int pid,int window,NSString *value){
 NSString *path=rpDatabasePath();
 if(![path isAbsolutePath] || ![NSFileManager.defaultManager isReadableFileAtPath:path])return NO;
 sqlite3 *db=NULL;
 BOOL found=sqlite3_open_v2(path.fileSystemRepresentation,&db,SQLITE_OPEN_READONLY,NULL)==SQLITE_OK
             && preparedAck(db,pid,window,value);
 if(db)sqlite3_close(db);return found;
}

int main(int argc,char **argv){@autoreleasepool{
 int targetWinNum=0;
 for(int i=1;i+1<argc;i++){if(strcmp(argv[i],"--window-number")==0)targetWinNum=atoi(argv[i+1]);}
 if(!AXIsProcessTrusted()){printf("{\"ok\":false,\"state\":\"accessibility_not_trusted\",\"window_mode_7\":\"accessibility_not_trusted\"}\n");return 0;}
 NSArray *apps=[NSRunningApplication runningApplicationsWithBundleIdentifier:@"com.alibaba.DingTalkMac"];
 if(apps.count!=1){printf("{\"ok\":false,\"state\":\"app_not_running\",\"window_mode_7\":\"app_not_running\"}\n");return 0;}
 NSRunningApplication *app=apps.firstObject;
 int dtPid=(int)app.processIdentifier;
 AXUIElementRef root=AXUIElementCreateApplication(app.processIdentifier);AXUIElementSetMessagingTimeout(root,1.0);
 NSMutableArray *allWins=[NSMutableArray array];
 id wins=av(root,kAXWindowsAttribute);
 if([wins isKindOfClass:NSArray.class])[allWins addObjectsFromArray:(NSArray*)wins];
 for(id extraW in @[av(root,kAXMainWindowAttribute)?:NSNull.null, av(root,kAXFocusedWindowAttribute)?:NSNull.null]){
  if(extraW==NSNull.null)continue;
  BOOL dup=NO;
  for(id ex in allWins){if(CFEqual((__bridge CFTypeRef)ex,(__bridge CFTypeRef)extraW)){dup=YES;break;}}
  if(!dup)[allWins addObject:extraW];
 }
 int minimized=0,visibleCount=0,chatWinCount=0,selectedNum=0,matchedTarget=0,selOnscreen=0;
 CGRect selBox=CGRectZero;
 WinInspect sel={0};
 if(allWins.count){
  for(id w in allWins){
   AXUIElementRef we=(__bridge AXUIElementRef)w;
   if([av(we,kAXMinimizedAttribute) boolValue]){minimized++;continue;}
   CGRect wb=boxOf(we);
   int wnum=0;id n=av(we,WINDOW_NUMBER_ATTR);if([n isKindOfClass:NSNumber.class])wnum=[n intValue];
   int onscreen=0;
   int cgNum=resolveCGWindowInfo(app.processIdentifier,wb,&onscreen);
   if(wnum<=0&&cgNum>0)wnum=cgNum;
   WinInspect wi={0};int budget=6000;
   NSDictionary *nt=ntPage(w);
   if(nt){wi.hasChatArea=1;inspectWindowTree(nt[@"editor"],wb,0,&budget,&wi);}else inspectWindowTree(w,wb,0,&budget,&wi);
   if(onscreen||wi.hasChatArea||wi.foundArea)visibleCount++;
   if(wi.hasChatArea&&wi.foundArea)chatWinCount++;
   BOOL pick=NO;
   if(targetWinNum>0){
    if(wnum==targetWinNum){pick=YES;matchedTarget=1;}
   }else if(!selectedNum&&(wi.hasChatArea||wi.foundArea||visibleCount==1)){
    pick=YES;
   }else if((!sel.hasChatArea||!sel.foundArea)&&(wi.hasChatArea&&wi.foundArea)){
    pick=YES;
   }
   if(pick){selectedNum=wnum;selBox=wb;sel=wi;selOnscreen=onscreen;}
  }
 }
 CFRelease(root);
 if(app.hidden){
  printf("{\"ok\":true,\"state\":\"app_hidden\",\"window_mode_7\":\"app_hidden\",\"dingtalk_pid\":%d,\"hidden\":1,\"minimized\":%d,\"window_count\":%d,\"chat_window_count\":%d,\"window_bound\":0}\n",dtPid,minimized,visibleCount,chatWinCount);
  return 0;
 }
 if(visibleCount==0){
  if(allWins.count>0 && minimized==0){
   printf("{\"ok\":true,\"state\":\"other_space\",\"window_mode_7\":\"other_space\",\"dingtalk_pid\":%d,\"minimized\":0,\"window_count\":%lu,\"chat_window_count\":0,\"window_bound\":0}\n",dtPid,(unsigned long)allWins.count);
   return 0;
  }
  printf("{\"ok\":true,\"state\":\"window_minimized\",\"window_mode_7\":\"window_minimized\",\"dingtalk_pid\":%d,\"minimized\":%d,\"window_count\":0,\"chat_window_count\":0,\"window_bound\":0}\n",dtPid,minimized);
  return 0;
 }
 int occluded=0,fullyCovered=0;
 double coveredRatio=0.0;
 if(selectedNum&&selBox.size.width>0&&selBox.size.height>0){
  double winArea=selBox.size.width*selBox.size.height;
  double maxCover=0.0;
  CFArrayRef above=CGWindowListCopyWindowInfo(kCGWindowListOptionOnScreenAboveWindow,(CGWindowID)selectedNum);
  if(above){
   for(NSDictionary *d in (__bridge NSArray*)above){
    if([d[(id)kCGWindowLayer] intValue]!=0)continue;
    if([d[(id)kCGWindowOwnerPID] intValue]==dtPid)continue;
    CGRect r=CGRectZero;CGRectMakeWithDictionaryRepresentation((__bridge CFDictionaryRef)d[(id)kCGWindowBounds],&r);
    CGRect inter=CGRectIntersection(r,selBox);
    if(!CGRectIsEmpty(inter)&&inter.size.width>4&&inter.size.height>4){
     occluded++;
     double ratio=(inter.size.width*inter.size.height)/winArea;
     if(ratio>maxCover)maxCover=ratio;
    }
   }
   CFRelease(above);
  }
  coveredRatio=maxCover;
  if(maxCover>=0.85)fullyCovered=1;
 }
 const char *mode7="background_visible";
 const char *legacyState="background";
 if(!selOnscreen&&!app.active){mode7="other_space";legacyState="other_space";}
 else if(app.active){mode7="foreground_visible";legacyState="foreground";}
 else if(fullyCovered){mode7="background_occluded";legacyState="occluded";}
 else if(occluded>0){mode7="background_visible";legacyState="occluded";}
 else {mode7="background_visible";legacyState="background";}

 int windowBound=(sel.hasChatArea&&sel.foundArea&&((targetWinNum>0&&matchedTarget)||(targetWinNum==0&&chatWinCount==1)))?1:0;
 int hasInput=(sel.foundArea||sel.foundField)?1:0;
 BOOL prepared=!app.active && windowBound && chatWinCount==1 && selOnscreen && sel.verified
   && sel.focused && !sel.imeComposing && sel.textLen>0 && sel.textLen==sel.composerValue.length
   && ownPrepared(dtPid,selectedNum,sel.composerValue);
 int userTyping=(sel.imeComposing||(sel.focused&&sel.textLen>0&&!prepared))?1:0;
 const char *inputState="not_found";
 if(!sel.foundArea)inputState="not_found";
 else if(sel.imeComposing)inputState="ime_composing";
 else if(!sel.verified)inputState="unreadable_unknown";
 else if(userTyping)inputState="user_typing";
 else if(!sel.isEmpty)inputState="has_unsent_text";
 else inputState="empty_verified";
 printf("{\"ok\":true,\"state\":\"%s\",\"window_mode_7\":\"%s\",\"dingtalk_pid\":%d,\"active\":%d,\"hidden\":%d,\"minimized\":%d,\"onscreen\":%d,\"occluded\":%d,\"fully_covered\":%d,\"covered_ratio\":%.2f,\"x\":%.0f,\"y\":%.0f,\"w\":%.0f,\"h\":%.0f,\"number\":%d,\"window_count\":%d,\"chat_window_count\":%d,\"window_bound\":%d,\"has_chat_area\":%d,\"input_box\":%d,\"input_box_area\":%d,\"input_box_verified\":%d,\"input_box_empty\":%d,\"input_box_len\":%d,\"input_box_focused\":%d,\"ime_composing\":%d,\"user_typing\":%d,\"input_state\":\"%s\"}\n",
        legacyState,mode7,dtPid,app.active?1:0,app.hidden?1:0,minimized,selOnscreen,occluded,fullyCovered,coveredRatio,
        selBox.origin.x,selBox.origin.y,selBox.size.width,selBox.size.height,selectedNum,
        visibleCount,chatWinCount,windowBound,sel.hasChatArea,hasInput,sel.foundArea,
        sel.verified,sel.isEmpty,sel.textLen,sel.focused,sel.imeComposing,userTyping,inputState);
 return 0;
}}
