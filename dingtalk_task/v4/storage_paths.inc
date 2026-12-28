#import <Foundation/Foundation.h>
#import <CommonCrypto/CommonDigest.h>

// Match config.py. The explicit UI test path must never become the official DB.
static NSString *rpDatabaseRoot(void) {
    NSString *root = NSProcessInfo.processInfo.environment[@"XINJIAN_DB_ROOT"];
    if (root.length) return root.stringByExpandingTildeInPath.stringByStandardizingPath;
    return [NSHomeDirectory() stringByAppendingPathComponent:@"Library/Application Support/ReplyPilot/History"];
}
static NSString *rpDatabasePath(void) {
    NSString *profile = NSProcessInfo.processInfo.environment[@"XINJIAN_PROFILE"] ?: @"个人";
    NSData *data = [[profile stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet] dataUsingEncoding:NSUTF8StringEncoding];
    unsigned char digest[CC_SHA256_DIGEST_LENGTH];
    CC_SHA256(data.bytes, (CC_LONG)data.length, digest);
    NSMutableString *name = [NSMutableString stringWithString:@"统一历史-"];
    for (int i = 0; i < 10; i++) [name appendFormat:@"%02x", digest[i]];
    return [rpDatabaseRoot() stringByAppendingPathComponent:[name stringByAppendingString:@".sqlite3"]];
}
