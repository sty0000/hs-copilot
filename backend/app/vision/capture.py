"""Read-only capture boundaries. Discovering a backend never starts it."""
from __future__ import annotations

import sys
from importlib.util import find_spec
from typing import Protocol, runtime_checkable

from PIL import Image

from .pipeline import CaptureMapping, WindowCaptureAdapter

__all__ = [
    "CaptureMapping", "WindowCaptureAdapter", "ReadOnlyWindowCapturer",
    "detect_capture_backend", "capture_client_image",
]


@runtime_checkable
class ReadOnlyWindowCapturer(Protocol):
    """A provider bound by the caller to a single window's client area."""

    def capture(self) -> Image.Image: ...


def detect_capture_backend() -> str | None:
    """Return a discoverable backend name, not a guarantee of capture access."""
    if sys.platform == "win32":
        try:
            if find_spec("windows_capture") is not None:
                return "windows_capture"
        except (ImportError, ValueError, OSError):
            pass
    return None


def capture_client_image(
    image: Image.Image | None = None, *, capturer: ReadOnlyWindowCapturer | None = None,
) -> Image.Image:
    """Prefer supplied pixels; never select a window or start a backend implicitly."""
    if image is None:
        if capturer is None:
            raise ValueError("请提供 PIL 客户区图片或显式指定只读截屏适配器")
        image = capturer.capture()
    if not isinstance(image, Image.Image):
        raise ValueError("截屏必须是 PIL 图片")
    return image
