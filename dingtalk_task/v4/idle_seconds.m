#include <ApplicationServices/ApplicationServices.h>
#include <stdio.h>
int main(void){
    CFTimeInterval s=CGEventSourceSecondsSinceLastEventType(kCGEventSourceStateCombinedSessionState,kCGAnyInputEventType);
    printf("%.2f\n",s);
    return 0;
}
