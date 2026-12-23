/* SPDX-License-Identifier: GPL-2.0-or-later */
/* BQL-owned adapter. Only public CPU-readable linear pixman DisplaySurface
 * data is accepted. No retained guest pointer, DMA-BUF/handle or GPU console. */
static bool morph_consume_surface(MorphFrame *frame, DisplaySurface *surface)
{
    if (surface) {
        unsigned f=surface_format(surface);
        if (f==PIXMAN_x8r8g8b8 || f==PIXMAN_a8r8g8b8) {
            morph_add(frame->stats,MS_RECEIVE,1);
            return morph_frame_publish_format(frame,surface_data(surface),
               surface_width(surface),surface_height(surface),surface_stride(surface),
               f==PIXMAN_x8r8g8b8 ? MORPH_BGRX : MORPH_BGRA);
        }
    }
    return morph_frame_publish(frame,NULL,0,0,0);
}
