#ifdef XHB_FIELD
/* Only an exclusive temporary file under the controller's private working
 * directory. Never open an existing file, device or VM disk. */
#include "probe.h"
#include <arpa/inet.h>
#include <fcntl.h>
#include <inttypes.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <time.h>
#include <unistd.h>

#define MB 1048576U
static unsigned char pattern[MB] __attribute__((aligned(4096)));
static unsigned char buffer[MB] __attribute__((aligned(4096)));
static uint64_t durations[2048];
static uint64_t process_ns(void)
{
    struct timespec t;
    CHECK(clock_gettime(CLOCK_PROCESS_CPUTIME_ID,&t));
    return t.tv_sec*1000000000ULL+t.tv_nsec;
}

int private_file(void)
{
    char path[]=".xhb-owned-XXXXXX";
    int fd=mkstemp(path);
    CHECK(fd);
    CHECK(unlink(path));
    return fd;
}

static void emit(const char *label, unsigned n, unsigned bytes, uint64_t cpu)
{
    printf(",\"%s\":{\"count\":%u,\"bytes\":%u,\"cpu_ns\":%" PRIu64 ",\"durations\":[",label,n,bytes,cpu);
    for (unsigned i=0;i<n;i++) printf("%s%" PRIu64,i?",":"",durations[i]);
    printf("]}");
}

static void io_read(int fd,unsigned n,int random,const char *label)
{
    unsigned block=random?4096:MB;
    uint64_t cpu=process_ns();
    unsigned x=83;
    for (unsigned i=0;i<n;i++) {
        x=x*1664525U+1013904223U;
        unsigned offset=random?(x%8192)*block:i*block;
        uint64_t t=now_ns();
        ssize_t result=pread(fd,buffer,block,offset);
        durations[i]=now_ns()-t;
        if (result!=block || memcmp(buffer,pattern+offset%MB,block)) errx(2,"file read validation");
    }
    emit(label,n,block,process_ns()-cpu);
}

void field_io(void)
{
    for (unsigned i=0;i<MB;i++) pattern[i]=(unsigned char)(i*73+(i>>9)+(i>>16));
    int fd=private_file();
    for (unsigned i=0;i<32;i++)
        if (write(fd,pattern,MB)!=MB) err(2,"prepare");
    CHECK(fdatasync(fd));
    io_read(fd,1024,1,"random");
    io_read(fd,32,0,"sequential");
    int flags=fcntl(fd,F_GETFL);
    CHECK(flags);
    if (!fcntl(fd,F_SETFL,flags|O_DIRECT)) {
        io_read(fd,256,1,"direct_random");
        io_read(fd,32,0,"direct_sequential");
        CHECK(fcntl(fd,F_SETFL,flags));
    }
    uint64_t cpu=process_ns();
    for (unsigned i=0;i<32;i++) {
        unsigned off=i*4096;
        pattern[off]^=255;
        uint64_t t=now_ns();
        if (pwrite(fd,pattern+off,4096,off)!=4096) err(2,"write");
        CHECK(fdatasync(fd));
        durations[i]=now_ns()-t;
        if (pread(fd,buffer,4096,off)!=4096 || memcmp(buffer,pattern+off,4096)) errx(2,"write validation");
    }
    emit("sync_write",32,4096,process_ns()-cpu);
    CHECK(close(fd));
    cpu=process_ns();
    for (unsigned i=0;i<64;i++) {
        uint64_t t=now_ns();
        int item=private_file();
        CHECK(close(item));
        durations[i]=now_ns()-t;
    }
    emit("create_unlink_close",64,0,process_ns()-cpu);
}

static uint32_t address(const char *name)
{
    struct in_addr ip;
    const char *s=getenv(name);
    if (!s || inet_pton(AF_INET,s,&ip)!=1 || !ip.s_addr || IN_MULTICAST(ntohl(ip.s_addr)))
        errx(2,"endpoint");
    return ip.s_addr;
}

static void transfer(int fd,unsigned length,int send_data)
{
    for (unsigned pos=0;pos<length;) {
        ssize_t n=send_data?send(fd,pattern+pos,length-pos,MSG_NOSIGNAL):recv(fd,buffer+pos,length-pos,0);
        if (n<=0) errx(2,"transfer");
        pos+=n;
    }
    if (!send_data && memcmp(pattern,buffer,length)) errx(2,"data mismatch");
}

void field_network(unsigned port, int server)
{
    if (port<1024 || port>65535) errx(2,"port");
    uint32_t remote=address("XHB_REMOTE_ADDR");
    int fd=socket(AF_INET,SOCK_STREAM|SOCK_CLOEXEC,0);
    CHECK(fd);
    struct sockaddr_in ep={.sin_family=AF_INET,.sin_port=server?htons(port):0,
                           .sin_addr={.s_addr=address("XHB_LOCAL_ADDR")}};
    CHECK(bind(fd,(struct sockaddr*)&ep,sizeof(ep)));
    if (server) {
        CHECK(listen(fd,1));
        struct pollfd pending={.fd=fd,.events=POLLIN};
        if (poll(&pending,1,7000)!=1) errx(2,"accept deadline");
        socklen_t len=sizeof(ep);
        int connection=accept(fd,(struct sockaddr*)&ep,&len);
        CHECK(connection);
        CHECK(close(fd));
        if (ep.sin_addr.s_addr!=remote) errx(2,"unexpected peer");
        fd=connection;
    } else {
        ep.sin_port=htons(port);
        ep.sin_addr.s_addr=remote;
        CHECK(connect(fd,(struct sockaddr*)&ep,sizeof(ep)));
    }
    struct timeval timeout={.tv_sec=5};
    CHECK(setsockopt(fd,SOL_SOCKET,SO_RCVTIMEO,&timeout,sizeof(timeout)));
    CHECK(setsockopt(fd,SOL_SOCKET,SO_SNDTIMEO,&timeout,sizeof(timeout)));
    int yes=1;
    CHECK(setsockopt(fd,IPPROTO_TCP,TCP_NODELAY,&yes,sizeof(yes)));
    for (unsigned i=0;i<65536;i++) pattern[i]=(unsigned char)(i*29+(i>>8));
    for (int sender=0;sender<=1;sender++) {
        uint64_t cpu=process_ns();
        for (unsigned i=0;i<256;i++) {
            memcpy(pattern,&i,sizeof(i));
            uint64_t begin=now_ns();
            transfer(fd,64,server==sender);
            transfer(fd,64,server!=sender);
            durations[i]=now_ns()-begin;
        }
        if (server==sender) emit("echo",256,64,process_ns()-cpu);
        cpu=process_ns();
        uint64_t begin=now_ns();
        for (unsigned i=0;i<128;i++) {
            memcpy(pattern,&i,sizeof(i));
            if (server==sender) {
                struct timespec delay={.tv_nsec=4000000};
                CHECK(nanosleep(&delay,NULL));
            }
            transfer(fd,65536,server==sender);
        }
        transfer(fd,64,server!=sender);
        durations[0]=now_ns()-begin;
        emit(server==sender?"send":"receive",1,128*65536,process_ns()-cpu);
    }
    CHECK(close(fd));
}
#endif
