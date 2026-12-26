/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Windows select ignores nfds, but silently drops FD_SET entries past
 * FD_SETSIZE. Keep libslirp's original indices and sample every socket, even
 * when an early batch is ready. There is still only one blocking wait (GLib). */
static int morph_poll_sockets(GPollFD *fds, unsigned count)
{
    static bool reported;
    if (count > FD_SETSIZE && !reported) {
        reported = true;
        fprintf(stderr, "MORPH: Winsock multi-batch poll\n");
    }
    int ready = 0;
    while (count) {
        unsigned size = MIN(count, FD_SETSIZE);
        fd_set reads, writes, exceptions;
        FD_ZERO(&reads);
        FD_ZERO(&writes);
        FD_ZERO(&exceptions);
        for (unsigned i = 0; i < size; i++) {
            SOCKET sock = (SOCKET)fds[i].fd;
            fds[i].revents = 0;
            if (fds[i].events & G_IO_IN)  { FD_SET(sock, &reads); }
            if (fds[i].events & G_IO_OUT) { FD_SET(sock, &writes); }
            if (fds[i].events & G_IO_PRI) { FD_SET(sock, &exceptions); }
        }
        if (reads.fd_count || writes.fd_count || exceptions.fd_count) {
            struct timeval now = {0};
            int n = select(0, &reads, &writes, &exceptions, &now);
            if (n == SOCKET_ERROR) {
                return -1;
            }
            if (n) {
                ready = 1;
                for (unsigned i = 0; i < size; i++) {
                    SOCKET sock = (SOCKET)fds[i].fd;
                    int events = (FD_ISSET(sock, &reads) ? G_IO_IN : 0) |
                                 (FD_ISSET(sock, &writes) ? G_IO_OUT : 0) |
                                 (FD_ISSET(sock, &exceptions) ? G_IO_PRI : 0);
                    fds[i].revents = events & fds[i].events;
                }
            }
        }
        fds += size;
        count -= size;
    }
    return ready;
}
