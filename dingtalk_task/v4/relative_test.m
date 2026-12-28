#define main ignored_probe
#import "relative_reader.inc"
#undef main
static NSDictionary *line3(int x,int y,NSString *s){return @{@"row":@(y),@"image":@(!s.length),@"box":[NSValue valueWithRect:NSMakeRect(x,y,s.length?60:32,s.length?18:32)],@"text":s};}
int main(){@autoreleasepool{NSArray *v=@[line3(214,20,@""),line3(252,21,@"甲"),line3(265,46,@"收到"),line3(778,100,@""),line3(700,110,@"回复"),line3(480,120,@"工具栏")];NSArray *r=relativeRows(v,CGRectMake(100,0,800,400));assert(r.count==2&&[r[0][@"sender"] isEqual:@"甲"]&&[r[0][@"text"] isEqual:@"收到"]&&[r[1][@"own"] boolValue]);}}
