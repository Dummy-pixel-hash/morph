/* SPDX-License-Identifier: GPL-2.0-or-later */
/* libslirp 4.9.8 asks for OUT | ERR during a nonblocking connect.
 * Winsock signals failure in exceptfds, NOT writefds. A connected socket
 * under backpressure can request the same mask, so exclude urgent data
 * without consuming the backend's pending SO_ERROR. */
static bool morph_connect_watch(int events)
{
    return events == (G_IO_OUT | G_IO_ERR);
}

static int morph_exception(SOCKET sock, int events)
{
    if (events & G_IO_PRI) { return G_IO_PRI; }
    if (morph_connect_watch(events)) {
        struct sockaddr_storage peer;
        int size = sizeof(peer);
        if (getpeername(sock, (struct sockaddr *)&peer, &size) == SOCKET_ERROR &&
            WSAGetLastError() == WSAENOTCONN) {
            return G_IO_ERR;
        }
    }
    return 0;
}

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
            if ((fds[i].events & G_IO_PRI) || morph_connect_watch(fds[i].events)) {
                FD_SET(sock, &exceptions);
            }
        }
        if (reads.fd_count || writes.fd_count || exceptions.fd_count) {
            struct timeval now = {0};
            int n = select(0, &reads, &writes, &exceptions, &now);
            if (n == SOCKET_ERROR) {
                return -1;
            }
            if (n) {
                for (unsigned i = 0; i < size; i++) {
                    SOCKET sock = (SOCKET)fds[i].fd;
                    int events = (FD_ISSET(sock, &reads) ? G_IO_IN : 0) |
                                 (FD_ISSET(sock, &writes) ? G_IO_OUT : 0) |
                                 (FD_ISSET(sock, &exceptions) ? morph_exception(sock, fds[i].events) : 0);
                    fds[i].revents = events & fds[i].events;
                    /* An unrequested OOB event alone must not spin the main loop. */
                    ready |= fds[i].revents != 0;
                }
            }
        }
        fds += size;
        count -= size;
    }
    return ready;
}
