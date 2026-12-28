#define main oldSessionMain
#include "session_probe.m"
#undef main
#include <assert.h>
int main(){@autoreleasepool{
 assert(allowLongText(@"AXStaticText",NO,YES));
 assert(allowLongText(@"AXStaticText",YES,NO));
 assert(!allowLongText(@"AXTextField",NO,YES));
 assert(!allowLongText(@"AXButton",YES,YES));
 assert(!allowLongText(@"AXStaticText",NO,NO));
 for(int n=299;n<9000;n+=100){NSString *v=[@"" stringByPaddingToLength:n withString:@"长" startingAtIndex:0];NSString *out=previewValue(v,YES);assert(out.length>0 && out.length<=8192);if(n<=8192)assert([v isEqual:out]);else assert([out hasSuffix:@"…"]);}
 assert(!previewValue([@"" stringByPaddingToLength:301 withString:@"a" startingAtIndex:0],NO));
 puts("preview bounds OK");}return 0;}
