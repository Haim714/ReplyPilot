// clang -fobjc-arc -framework Cocoa -framework ApplicationServices verify_native_clip.m -o /tmp/verify_native_clip
#import <Cocoa/Cocoa.h>
#import <ApplicationServices/ApplicationServices.h>
#include <assert.h>
static id av(AXUIElementRef e,CFStringRef k){return nil;}
static CGRect boxOf(AXUIElementRef e){return CGRectZero;}
#import "native_controls.inc"
int main(void){
 CGRect view=CGRectMake(539,167,649,752);
 CGRect avatar=CGRectMake(1141,164,34,34);
 assert(!ntVisible(avatar,view));
 assert(ntAvatarVisible(avatar,view));
 assert(ntAvatarVisible(CGRectMake(1137,156,42,42),view));
 assert(ntVisible(CGRectMake(1023,177,91,19),view));
 assert(!ntVisible(CGRectMake(1023,164,91,19),view));
 assert(ntAvatarVisible(CGRectMake(552,151,34,34),view));
 assert(!ntAvatarVisible(CGRectMake(552,135,34,34),view));
 assert(!ntAvatarVisible(CGRectMake(528,164,34,34),view));
 assert(!ntAvatarVisible(CGRectMake(552,902,34,34),view));
 assert(!ntAvatarVisible(CGRectMake(548,186,42,12),view));
 return 0;
}
