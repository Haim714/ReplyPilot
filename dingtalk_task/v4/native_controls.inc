// Use the same native transcript, selected row, header and editor checks as the reader.
static id attr(AXUIElementRef e,CFStringRef k){return av(e,k);}
static NSArray *children(id e){id a=av((__bridge AXUIElementRef)e,kAXChildrenAttribute);return [a isKindOfClass:NSArray.class]?a:@[];}
static NSString *roleOf(id e){return av((__bridge AXUIElementRef)e,kAXRoleAttribute)?:@"";}
static NSString *trim(NSString *s){return [s stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];}
static BOOL timeLabel(NSString *s){return NO;}
#import "native_table_reader.inc"
