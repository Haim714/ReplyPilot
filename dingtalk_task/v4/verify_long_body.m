#define main oldReaderMain
#include "reader_trial.inc"
#undef main
#include <assert.h>
int main(){@autoreleasepool{
 NSArray *flow=@[@{@"x":@0,@"y":@0,@"h":@64,@"text":@"前段",@"strict":@YES},
                 @{@"x":@349,@"y":@46,@"h":@18,@"text":@"中间词",@"strict":@YES},
                 @{@"x":@0,@"y":@46,@"h":@155,@"text":@"末尾",@"strict":@YES},
                 @{@"x":@0,@"y":@205,@"h":@18,@"text":@"下一段",@"strict":@YES}];
 assert([structuredBody(flow,@[]) isEqual:@"前段中间词末尾\n下一段"]);
 BOOL partial=NO;
 NSString *tail=[@"" stringByPaddingToLength:10000 withString:@"长" startingAtIndex:0];NSString *whole=[NSString stringWithFormat:@"头部%@\n中段\n末尾99",tail];
 assert([fullBubbleText(@"头部…",whole,whole.length,&partial) isEqual:whole]&&!partial);
 fullBubbleText(@"错…",whole,whole.length,&partial);assert(partial);partial=NO;
 fullBubbleText(@"头部…",nil,whole.length,&partial);assert(partial);
 NSArray *tokens=@[@{@"x":@15,@"y":@1,@"text":@"头部",@"strict":@YES},@{@"x":@3,@"y":@35,@"text":tail,@"strict":@YES},@{@"x":@3,@"y":@70,@"text":@"末尾99",@"strict":@YES}];
 NSString *combined=structuredBody(tokens,@[]);assert(([combined isEqual:[NSString stringWithFormat:@"头部\n%@\n末尾99",tail]]));
 puts("multi-paragraph, range success/conflict/unavailable OK");}return 0;}
