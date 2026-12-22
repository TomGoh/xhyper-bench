/* Diagnostic netserver link guard for a single explicitly assigned IPv4 pair.
 * Build only into netserver with -Wl,--wrap=bind,--wrap=accept. Both the
 * control and dynamically selected data ports must use the same pair. */
#include <arpa/inet.h>
#include <errno.h>
#include <stdlib.h>
#include <sys/socket.h>
#include <unistd.h>

/* Hard local deadline even if the control transport disappears. */
__attribute__((constructor)) static void server_deadline(void)
{
    alarm(25);
}

extern int __real_bind(int, const struct sockaddr *, socklen_t);
extern int __real_accept(int, struct sockaddr *, socklen_t *);

static int address(const char *key, struct in_addr *out)
{
    const char *ip = getenv(key);
    return ip && inet_pton(AF_INET, ip, out) == 1 && out->s_addr &&
           !IN_MULTICAST(ntohl(out->s_addr)) && out->s_addr != INADDR_BROADCAST;
}

int __wrap_bind(int fd, const struct sockaddr *addr, socklen_t size)
{
    struct in_addr local;
    if (!addr || size != sizeof(struct sockaddr_in) || addr->sa_family != AF_INET ||
        !address("XHB_LOCAL_ADDR", &local)) {
        errno = EADDRNOTAVAIL;
        return -1;
    }
    struct sockaddr_in bound = *(const struct sockaddr_in *)addr;
    if (bound.sin_addr.s_addr && bound.sin_addr.s_addr != local.s_addr) {
        errno = EADDRNOTAVAIL;
        return -1;
    }
    bound.sin_addr = local;
    return __real_bind(fd, (struct sockaddr *)&bound, sizeof(bound));
}

int __wrap_accept(int fd, struct sockaddr *addr, socklen_t *size)
{
    struct in_addr peer;
    struct sockaddr_in from, local;
    socklen_t n = sizeof(from), m = sizeof(local);
    struct in_addr own;
    int client = __real_accept(fd, addr, size);
    if (client < 0) return client;
    if (address("XHB_REMOTE_ADDR", &peer) && address("XHB_LOCAL_ADDR", &own) &&
        !getpeername(client, (struct sockaddr *)&from, &n) && n == sizeof(from) &&
        !getsockname(client, (struct sockaddr *)&local, &m) && m == sizeof(local) &&
        from.sin_family == AF_INET && local.sin_family == AF_INET &&
        from.sin_addr.s_addr == peer.s_addr && local.sin_addr.s_addr == own.s_addr)
        return client;
    close(client);
    errno = EACCES;
    return -1;
}
