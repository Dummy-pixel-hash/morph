/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Real Winsock sets, fake readiness. No socket creation or network I/O. */
#include <winsock2.h>
#include <glib.h>
#include <assert.h>
#include <stdbool.h>
#include <stdio.h>

static unsigned calls, fail_at;
static SOCKET base = (SOCKET)1 << 34;
static int mock_select(int nfds, fd_set *r, fd_set *w, fd_set *x, struct timeval *wait)
{
    assert(!nfds && !wait->tv_sec && !wait->tv_usec);
    assert(r->fd_count > 0 && r->fd_count <= FD_SETSIZE);
    assert(r->fd_count == w->fd_count && x->fd_count == 1);
    assert(r->fd_array[0] == base + calls * FD_SETSIZE);
    if (++calls == fail_at) { return SOCKET_ERROR; }
    SOCKET last = r->fd_array[r->fd_count - 1];
    FD_ZERO(r); FD_ZERO(w);
    FD_SET(last, r);
    return 2;
}
#define select mock_select
#include "morph_win_poll.inc"
#undef select

int main(void)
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
    printf("PASS: %u simulated sockets across three Winsock sets, full-width handles and errors\n",
           (unsigned)G_N_ELEMENTS(fds));
    return 0;
}
