#import <Foundation/Foundation.h>
#import <spawn.h>
#include <signal.h>
#include <sys/wait.h>
#include <sys/stat.h>
#include <fcntl.h>
#include <unistd.h>

extern char **environ;
static pid_t g_child=-1;
static void forward(int sig){if(g_child>0)kill(g_child,sig);}

int main(int argc,char **argv){@autoreleasepool{
    umask(077);
    NSDictionary *info=[[NSBundle mainBundle] infoDictionary];
    NSString *dir=info[@"XJServiceDir"];
    NSString *python=info[@"XJPython"];
    if(!dir.length||!python.length)return 64;
    if(chdir(dir.fileSystemRepresentation)!=0)return 65;
    NSString *script=[dir stringByAppendingPathComponent:@"listener_service.py"];
    if(![[NSFileManager defaultManager] isExecutableFileAtPath:python])return 66;
    NSString *log=[dir stringByAppendingPathComponent:@".service.log"];
    posix_spawn_file_actions_t fa;
    posix_spawn_file_actions_init(&fa);
    posix_spawn_file_actions_addopen(&fa,STDIN_FILENO,"/dev/null",O_RDONLY,0);
    posix_spawn_file_actions_addopen(&fa,STDOUT_FILENO,log.fileSystemRepresentation,O_WRONLY|O_CREAT|O_APPEND,0600);
    posix_spawn_file_actions_addopen(&fa,STDERR_FILENO,log.fileSystemRepresentation,O_WRONLY|O_CREAT|O_APPEND,0600);
    char *args[] = {(char*)python.fileSystemRepresentation,(char*)"-B",(char*)script.fileSystemRepresentation,(char*)"supervise",NULL};
    signal(SIGTERM,forward);signal(SIGINT,forward);
    int rc=posix_spawn(&g_child,python.fileSystemRepresentation,&fa,NULL,args,environ);
    posix_spawn_file_actions_destroy(&fa);
    if(rc!=0)return 67;
    int st=0;
    while(waitpid(g_child,&st,0)<0){if(errno!=EINTR)return 68;}
    if(WIFEXITED(st))return WEXITSTATUS(st);
    return 1;
}}
