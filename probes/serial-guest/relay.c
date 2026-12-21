/* One request per stream on a private second UART. No shared console output. */
#include <fcntl.h>
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <unistd.h>

static char line[8 << 20];

static void sendall(int fd, const char *buf, size_t len)
{
    while (len) {
        ssize_t n = write(fd, buf, len);
        if (n <= 0) exit(3);
        buf += n;
        len -= n;
    }
}

int main(int argc, char **argv)
{
    if (argc != 4 || strlen(argv[1]) > 96 || strlen(argv[2]) > 96 ||
        strlen(argv[3]) > 3072 || strpbrk(argv[3], "\n\r")) return 2;
    alarm(135);
    int in = open("input", O_WRONLY | O_NONBLOCK | O_NOFOLLOW);
    int out = open("console", O_RDONLY | O_NOFOLLOW | O_NONBLOCK);
    struct stat fifo, log;
    if (in < 0 || out < 0 || fstat(in, &fifo) || !S_ISFIFO(fifo.st_mode) ||
        fstat(out, &log) || !S_ISREG(log.st_mode) || flock(in, LOCK_EX | LOCK_NB) ||
        lseek(out, 0, SEEK_END) < 0) return 3;
    sendall(in, "\r", 1);
    sendall(in, argv[3], strlen(argv[3]));
    sendall(in, "\r", 1);
    struct pollfd ctl = { .fd = STDIN_FILENO, .events = POLLIN };
    int active = 0;
    size_t pos = 0;
    for (;;) {
        char buf[8192];
        if (ctl.fd >= 0 && poll(&ctl, 1, 0) > 0) {
            ssize_t n = read(ctl.fd, buf, sizeof(buf));
            if (n <= 0) ctl.fd = -1;
            else {
                for (ssize_t i = 0; i < n; i++)
                    if (buf[i] == '\n') buf[i] = '\r';
                sendall(in, buf, n);
            }
        }
        ssize_t n = read(out, buf, sizeof(buf));
        if (n < 0) return 5;
        if (!n) {
            usleep(150);
            continue;
        }
        for (ssize_t i = 0; i < n; i++) {
            if (buf[i] == '\r') continue;
            if (buf[i] != '\n') {
                if (!buf[i] || pos >= sizeof(line) - 1) return 6;
                line[pos++] = buf[i];
                continue;
            }
            line[pos] = 0;
            if (!active) {
                if (!strcmp(line, argv[1])) active = 1;
            } else if (!strncmp(line, argv[2], strlen(argv[2]))) {
                return strcmp(line + strlen(argv[2]), "0") ? 7 : 0;
            } else {
                line[pos++] = '\n';
                sendall(STDOUT_FILENO, line, pos);
            }
            pos = 0;
        }
    }
}
