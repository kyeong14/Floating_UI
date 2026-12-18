"""X11 XShape click-through and synchronization utilities for GTK3 XWayland overlays.

Applies empty input shape (ShapeInput=2, n_rects=0) via libXext so that all
pointer events pass directly through overlay windows to underlying applications.
"""

from __future__ import annotations

import atexit
import ctypes
import logging
from typing import Optional

import cairo
from PIL import Image

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, GLib, Gtk  # noqa: E402

logger = logging.getLogger(__name__)

# XShape constants
SHAPE_SET = 0
SHAPE_INPUT = 2
SHAPE_UNSORTED = 0


class _X11Bridge:
    """Lazy ctypes wrapper around libX11.so.6 and libXext.so.6."""

    def __init__(self) -> None:
        self._libx11: Optional[ctypes.CDLL] = None
        self._libxext: Optional[ctypes.CDLL] = None
        self._display: Optional[ctypes.c_void_p] = None
        self._initialized: bool = False

    def _ensure_init(self) -> bool:
        if self._initialized:
            return self._display is not None
        self._initialized = True
        try:
            self._libx11 = ctypes.CDLL("libX11.so.6")
            self._libxext = ctypes.CDLL("libXext.so.6")

            self._libx11.XOpenDisplay.argtypes = [ctypes.c_char_p]
            self._libx11.XOpenDisplay.restype = ctypes.c_void_p
            self._libx11.XCloseDisplay.argtypes = [ctypes.c_void_p]
            self._libx11.XCloseDisplay.restype = ctypes.c_int
            self._libx11.XFlush.argtypes = [ctypes.c_void_p]
            self._libx11.XFlush.restype = ctypes.c_int
            self._libx11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
            self._libx11.XSync.restype = ctypes.c_int

            self._libxext.XShapeCombineRectangles.argtypes = [
                ctypes.c_void_p,  # Display*
                ctypes.c_ulong,   # Window (XID)
                ctypes.c_int,     # dest_kind (ShapeInput=2)
                ctypes.c_int,     # x_off
                ctypes.c_int,     # y_off
                ctypes.c_void_p,  # XRectangle*
                ctypes.c_int,     # n_rects
                ctypes.c_int,     # op (ShapeSet=0)
                ctypes.c_int,     # ordering
            ]
            self._libxext.XShapeCombineRectangles.restype = None

            dpy = self._libx11.XOpenDisplay(None)
            if not dpy:
                logger.warning("XOpenDisplay(None) returned NULL; XShape unavailable.")
                return False
            self._display = ctypes.c_void_p(dpy)
            atexit.register(self.close)
            return True
        except Exception as exc:
            logger.warning("Failed to initialize X11/Xext bridge: %s", exc)
            self._display = None
            return False

    def set_empty_input_shape(self, xid: int) -> bool:
        if not self._ensure_init() or self._display is None:
            return False
        assert self._libxext is not None and self._libx11 is not None
        try:
            self._libxext.XShapeCombineRectangles(
                self._display,
                ctypes.c_ulong(xid),
                SHAPE_INPUT,
                0,
                0,
                None,
                0,
                SHAPE_SET,
                SHAPE_UNSORTED,
            )
            self._libx11.XFlush(self._display)
            return True
        except Exception as exc:
            logger.error("XShapeCombineRectangles failed for XID %#x: %s", xid, exc)
            return False

    def sync(self) -> None:
        if not self._ensure_init() or self._display is None:
            return
        assert self._libx11 is not None
        try:
            self._libx11.XSync(self._display, 0)
        except Exception as exc:
            logger.debug("XSync failed: %s", exc)

    def close(self) -> None:
        if self._display is not None and self._libx11 is not None:
            try:
                self._libx11.XCloseDisplay(self._display)
            except Exception:
                pass
            self._display = None


_x11_bridge = _X11Bridge()


def configure_transparent_window(gtk_window: Gtk.Window) -> None:
    """Configure RGBA visual and non-focusable overlay hints before realize."""
    gtk_window.set_decorated(False)
    gtk_window.set_accept_focus(False)
    gtk_window.set_focus_on_map(False)
    gtk_window.set_skip_taskbar_hint(True)
    gtk_window.set_skip_pager_hint(True)
    gtk_window.set_keep_above(True)
    gtk_window.set_app_paintable(True)

    screen = gtk_window.get_screen()
    if screen is not None:
        visual = screen.get_rgba_visual()
        if visual is not None:
            gtk_window.set_visual(visual)

    ctx = gtk_window.get_style_context()
    ctx.add_class("floating-overlay-root")


def apply_click_through(gtk_window: Gtk.Window) -> bool:
    """Apply complete input passthrough (click-through) to a GTK3 window.

    Safe to call on both `realize` and `map-event` (Mutter/XWayland may reset
    input shapes when a POPUP window is unmapped and re-mapped).
    """
    gtk_window.set_accept_focus(False)
    gtk_window.set_focus_on_map(False)
    gtk_window.set_skip_taskbar_hint(True)
    gtk_window.set_skip_pager_hint(True)

    gdk_window = gtk_window.get_window()
    if gdk_window is None:
        return False

    if not hasattr(gdk_window, "get_xid"):
        logger.warning("GdkWindow has no get_xid(); ensure GDK_BACKEND=x11 is set.")
        return False

    try:
        xid = int(gdk_window.get_xid())
    except Exception as exc:
        logger.warning("Failed to get XID from GdkWindow: %s", exc)
        return False

    # Flush GDK queue so XWayland knows about the window before XShape call.
    Gdk.flush()
    return _x11_bridge.set_empty_input_shape(xid)


def xsync(gtk_window: Optional[Gtk.Window] = None) -> None:
    """Flush GDK and perform synchronous XSync to guarantee unmap/map completion."""
    Gdk.flush()
    if gtk_window is not None:
        display = gtk_window.get_display()
        if display is not None:
            display.sync()
    _x11_bridge.sync()


def cairo_surface_to_pixbuf(surface: cairo.ImageSurface) -> GdkPixbuf.Pixbuf:
    """Convert a pycairo ARGB32 ImageSurface (premultiplied BGRA) to GdkPixbuf.

    Avoids gi._gi_cairo dependency by converting via Pillow's C `BGRa` decoder.
    """
    surface.flush()
    width = surface.get_width()
    height = surface.get_height()
    img = Image.frombuffer(
        "RGBA",
        (width, height),
        bytes(surface.get_data()),
        "raw",
        "BGRa",
        0,
        1,
    )
    raw_rgba = img.tobytes()
    gbytes = GLib.Bytes.new(raw_rgba)
    return GdkPixbuf.Pixbuf.new_from_bytes(
        gbytes,
        GdkPixbuf.Colorspace.RGB,
        True,
        8,
        width,
        height,
        width * 4,
    )
