/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Synthetic by default. --loopback uses only a port held by this process. */
#include <winsock2.h>
#include <glib.h>
#include <assert.h>
#include <stdbool.h>
#include <stdio.h>

static unsigned calls, fail_at, peer_checks;
static bool exceptional;
static int peer_error;
static SOCKET base = (SOCKET)1 << 34;
static int mock_peer(SOCKET sock, struct sockaddr *addr, int *size)
{
    assert(sock == base && addr && *size >= (int)sizeof(struct sockaddr_in));
    peer_checks++;
    return peer_error ? SOCKET_ERROR : 0;
}
static int mock_select(int nfds, fd_set *r, fd_set *w, fd_set *x, struct timeval *wait)
{
    assert(!nfds && !wait->tv_sec && !wait->tv_usec);
    if (exceptional) {
        assert(!r->fd_count && w->fd_count == 1 && x->fd_count == 1);
        assert(FD_ISSET(base, w) && FD_ISSET(base, x));
        FD_ZERO(w); /* connect failed or out-of-band data only */
        return 1;
    }
    assert(r->fd_count > 0 && r->fd_count <= FD_SETSIZE);
    assert(r->fd_count == w->fd_count && x->fd_count == 1);
    assert(r->fd_array[0] == base + calls * FD_SETSIZE);
    if (++calls == fail_at) { return SOCKET_ERROR; }
    SOCKET last = r->fd_array[r->fd_count - 1];
    FD_ZERO(r); FD_ZERO(w);
    FD_SET(last, r);
    return 2;
}
static bool real_io;
static int check_select(int nfds, fd_set *r, fd_set *w, fd_set *x, struct timeval *wait)
{
    return real_io ? select(nfds, r, w, x, wait) : mock_select(nfds, r, w, x, wait);
}
static int check_peer(SOCKET sock, struct sockaddr *peer, int *length)
{
    return real_io ? getpeername(sock, peer, length) : mock_peer(sock, peer, length);
}
static int check_error(void)
{
    return real_io ? WSAGetLastError() : peer_error;
}
#define select check_select
#define getpeername check_peer
#define WSAGetLastError() check_error()
#include "morph_win_poll.inc"
#undef WSAGetLastError
#undef getpeername
#undef select

static void test_connect_exception(void)
{
    GPollFD fd = {base, G_IO_OUT | G_IO_ERR, 0};
    exceptional = true;
    peer_error = WSAENOTCONN;
    assert(morph_poll_sockets(&fd, 1) == 1 && fd.revents == G_IO_ERR);
    peer_error = 0; /* connected but no room to receive OOB yet */
    assert(!morph_poll_sockets(&fd, 1) && !fd.revents);
    peer_error = WSAENOTSOCK; /* unknown errors aren't connect failures */
    assert(!morph_poll_sockets(&fd, 1) && !fd.revents);
    assert(peer_checks == 3);
    fd.events |= G_IO_PRI;
    assert(morph_poll_sockets(&fd, 1) == 1 && fd.revents == G_IO_PRI && peer_checks == 3);
}

static void test_loopback(void)
{
    WSADATA wsa;
    assert(WSAStartup(MAKEWORD(2, 2), &wsa) == 0);
    real_io = true;
    SOCKET server = socket(AF_INET, SOCK_STREAM, 0);
    assert(server != INVALID_SOCKET);
    int exclusive = 1;
    assert(!setsockopt(server, SOL_SOCKET, SO_EXCLUSIVEADDRUSE,
                       (const char *)&exclusive, sizeof(exclusive)));
    struct sockaddr_in addr = { .sin_family = AF_INET };
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    int len = sizeof(addr);
    assert(!bind(server, (struct sockaddr *)&addr, len));
    assert(!getsockname(server, (struct sockaddr *)&addr, &len));
    for (int success = 0; success <= 1; success++) {
        if (success) { assert(!listen(server, 1)); }
        SOCKET client = socket(AF_INET, SOCK_STREAM, 0);
        assert(client != INVALID_SOCKET);
        u_long nonblocking = 1;
        assert(!ioctlsocket(client, FIONBIO, &nonblocking));
        int rc = connect(client, (struct sockaddr *)&addr, len);
        assert((success && !rc) || (rc == SOCKET_ERROR && WSAGetLastError() == WSAEWOULDBLOCK));
        fd_set w, x;
        FD_ZERO(&w); FD_ZERO(&x);
        FD_SET(client, &w); FD_SET(client, &x);
        struct timeval timeout = {6, 0};
        assert(select(0, NULL, &w, &x, &timeout) == 1);
        assert(!!FD_ISSET(client, &x) == !success);
        GPollFD fd = {client, G_IO_OUT | G_IO_ERR, 0};
        assert(morph_poll_sockets(&fd, 1) == 1);
        assert(fd.revents == (success ? G_IO_OUT : G_IO_ERR));
        int error = 0, bytes = sizeof(error);
        assert(!getsockopt(client, SOL_SOCKET, SO_ERROR, (char *)&error, &bytes));
        assert(error == (success ? 0 : WSAECONNREFUSED));
        closesocket(client);
    }
    closesocket(server);
    WSACleanup();
    puts("PASS: loopback refused and successful TCP connects, SO_ERROR preserved");
}

int main(int argc, char **argv)
{
    GPollFD fds[2 * FD_SETSIZE + 3];
    for (unsigned i = 0; i < G_N_ELEMENTS(fds); i++) {
        fds[i] = (GPollFD){base + i, G_IO_IN | G_IO_OUT | (i % FD_SETSIZE ? 0 : G_IO_PRI), 99};
    }
    assert(!morph_poll_sockets(NULL, 0) && !calls);
    assert(morph_poll_sockets(fds, G_N_ELEMENTS(fds)) == 1 && calls == 3);
    for (unsigned i = 0; i < G_N_ELEMENTS(fds); i++) {
        unsigned end = i + 1;
        assert(fds[i].revents == ((i % FD_SETSIZE ? 0 : G_IO_PRI) |
               (end % FD_SETSIZE == 0 || end == G_N_ELEMENTS(fds) ? G_IO_IN : 0)));
    }
    calls = 0; fail_at = 2;
    assert(morph_poll_sockets(fds, G_N_ELEMENTS(fds)) == -1 && calls == 2);
    fds[0].events = 0;
    assert(!morph_poll_sockets(fds, 1) && !fds[0].revents && calls == 2);
    test_connect_exception();
    printf("PASS: %u simulated sockets, failed connects, urgent data and polling errors\n",
           (unsigned)G_N_ELEMENTS(fds));
    if (argc == 2 && !strcmp(argv[1], "--loopback")) { test_loopback(); }
    return 0;
}
