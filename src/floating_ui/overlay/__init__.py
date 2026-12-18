"""Transparent click-through overlay subsystem for Floating_UI."""

from .annotation_window import AnnotationItem, AnnotationWindow
from .cursor_window import VALID_STATES, CursorWindow
from .manager import VALID_ANNOTATE_OPS, OverlayManager
from .xshape import (
    apply_click_through,
    cairo_surface_to_pixbuf,
    configure_transparent_window,
    xsync,
)

__all__ = [
    "AnnotationItem",
    "AnnotationWindow",
    "CursorWindow",
    "OverlayManager",
    "VALID_ANNOTATE_OPS",
    "VALID_STATES",
    "apply_click_through",
    "cairo_surface_to_pixbuf",
    "configure_transparent_window",
    "xsync",
]
