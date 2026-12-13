/* SPDX-License-Identifier: MIT */
/* Experimental Windows CRT compatibility for libtpms diagnostic logging. */
#ifndef MORPH_LIBTPMS_WIN_LOG_H
#define MORPH_LIBTPMS_WIN_LOG_H
#ifdef _WIN32
#include <stdio.h>
#include <stdarg.h>
#include <io.h>
#include <errno.h>

static inline int morph_vdprintf(int fd, const char *format, va_list args)
{
    int copy = _dup(fd);
    if (copy < 0)
        return -1;
    FILE *stream = _fdopen(copy, "wb");
    if (!stream) {
        int saved = errno;
        _close(copy);
        errno = saved;
        return -1;
    }
    int result = vfprintf(stream, format, args);
    if (fclose(stream) != 0)
        return -1;
    return result;
}

static inline int morph_dprintf(int fd, const char *format, ...)
{
    va_list args;
    va_start(args, format);
    int result = morph_vdprintf(fd, format, args);
    va_end(args);
    return result;
}
#define dprintf morph_dprintf
#define vdprintf morph_vdprintf
#endif
#endif
