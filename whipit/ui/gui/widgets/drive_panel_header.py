"""Hero backdrop header banner widget with cached blurred artwork rendering."""

from __future__ import annotations

import logging
import math
from pathlib import Path
from typing import Dict, Optional, Tuple, Union

import numpy as np
from PyQt6.QtCore import QRect, QSize, Qt, QThread, pyqtSignal
from PyQt6.QtGui import (
    QColor,
    QImage,
    QImageReader,
    QLinearGradient,
    QPainter,
    QPaintEvent,
    QPixmap,
)
from PyQt6.QtWidgets import QWidget

logger = logging.getLogger(__name__)

HERO_BASE_COLOR = QColor(27, 28, 32)  # #1b1c20
_MAX_BACKDROP_DIM = 600
_NUMPY_WORK_DIM = 160
_BLUR_RADIUS = 20.0
_BRIGHTNESS_FACTOR = 0.55
_MAX_IMAGE_PIXELS = 50_000_000
_MAX_CACHE_ENTRIES = 12


def _gaussian_kernel_1d(sigma: float) -> np.ndarray:
    eff_sigma = max(1.0, float(sigma))
    half = max(1, int(math.ceil(3.0 * eff_sigma)))
    x = np.arange(-half, half + 1, dtype=np.float32)
    kernel = np.exp(-0.5 * (x / eff_sigma) ** 2)
    kernel /= kernel.sum()
    return kernel


def _convolve_1d(arr: np.ndarray, kernel: np.ndarray, axis: int) -> np.ndarray:
    half = len(kernel) // 2
    pad_width = [(0, 0)] * arr.ndim
    pad_width[axis] = (half, half)
    padded = np.pad(arr, pad_width, mode="edge")
    out = np.zeros_like(arr, dtype=np.float32)
    length = arr.shape[axis]
    for i, weight in enumerate(kernel):
        sl = [slice(None)] * arr.ndim
        sl[axis] = slice(i, i + length)
        out += padded[tuple(sl)] * weight
    return out


def _blur_and_darken_with_pil(art_path: Path) -> Optional[QImage]:
    try:
        from PIL import Image, ImageEnhance, ImageFilter  # type: ignore[import-not-found]
    except ImportError:
        return None
    try:
        with Image.open(art_path) as raw_img:
            img = raw_img.convert("RGBA")
            img.thumbnail((_MAX_BACKDROP_DIM, _MAX_BACKDROP_DIM))
            blurred = img.filter(ImageFilter.GaussianBlur(radius=_BLUR_RADIUS))
            darkened = ImageEnhance.Brightness(blurred).enhance(_BRIGHTNESS_FACTOR)
            raw_bytes = darkened.tobytes("raw", "RGBA")
            return QImage(
                raw_bytes,
                darkened.width,
                darkened.height,
                darkened.width * 4,
                QImage.Format.Format_RGBA8888,
            ).copy()
    except Exception as exc:
        logger.debug("PIL backdrop blur failed for %s: %s", art_path, exc)
        return None


def _blur_and_darken_with_numpy(qimg: QImage) -> Optional[QImage]:
    if qimg.isNull():
        return None
    scaled = qimg.scaled(
        QSize(_NUMPY_WORK_DIM, _NUMPY_WORK_DIM),
        Qt.AspectRatioMode.KeepAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )
    rgba = scaled.convertToFormat(QImage.Format.Format_RGBA8888)
    w, h = rgba.width(), rgba.height()
    if w <= 0 or h <= 0:
        return None
    bpl = rgba.bytesPerLine()
    ptr = rgba.constBits()
    if ptr is None:
        return None
    ptr.setsize(h * bpl)
    buf = np.frombuffer(ptr, dtype=np.uint8).reshape((h, bpl))
    pixels = buf[:, : w * 4].reshape((h, w, 4))

    rgb = pixels[:, :, :3].astype(np.float32)
    sigma = max(1.0, _BLUR_RADIUS * (max(w, h) / float(_MAX_BACKDROP_DIM)))
    kernel = _gaussian_kernel_1d(sigma)
    blurred = _convolve_1d(_convolve_1d(rgb, kernel, axis=0), kernel, axis=1)
    darkened = np.clip(blurred * _BRIGHTNESS_FACTOR, 0.0, 255.0).astype(np.uint8)

    out = np.empty((h, w, 4), dtype=np.uint8)
    out[:, :, :3] = darkened
    out[:, :, 3] = 255
    return QImage(out.tobytes(), w, h, w * 4, QImage.Format.Format_RGBA8888).copy()


def _build_backdrop_image(art_path: Path) -> Optional[QImage]:
    """Loads, downscales, Gaussian-blurs, and darkens cover art into a thread-safe QImage."""
    if not art_path.is_file():
        return None
    if hasattr(QImageReader, "setAllocationLimit"):
        QImageReader.setAllocationLimit(128)
    reader = QImageReader(str(art_path))
    sz = reader.size()
    if not sz.isValid() or sz.width() <= 0 or sz.height() <= 0:
        return None
    if sz.width() * sz.height() > _MAX_IMAGE_PIXELS:
        return None

    pil_img = _blur_and_darken_with_pil(art_path)
    if pil_img is not None and not pil_img.isNull():
        return pil_img

    max_dim = max(sz.width(), sz.height())
    if max_dim > _MAX_BACKDROP_DIM:
        scaled_sz = sz.scaled(QSize(_MAX_BACKDROP_DIM, _MAX_BACKDROP_DIM), Qt.AspectRatioMode.KeepAspectRatio)
        reader.setScaledSize(scaled_sz)
    qimg = reader.read()
    if qimg.isNull():
        return None
    return _blur_and_darken_with_numpy(qimg)


class _BackdropBlurWorker(QThread):
    image_ready = pyqtSignal(int, object, object)

    def __init__(
        self,
        generation: int,
        cache_key: Tuple[str, int],
        art_path: Path,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._generation = generation
        self._cache_key = cache_key
        self._art_path = art_path

    def run(self) -> None:
        try:
            qimg = _build_backdrop_image(self._art_path)
        except Exception as exc:
            logger.debug("Backdrop generation failed for %s: %s", self._art_path, exc)
            qimg = None
        self.image_ready.emit(self._generation, self._cache_key, qimg)


class DrivePanelHeader(QWidget):
    """Hero header container painting ambient blurred album art under a dark fade gradient."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("drivePanelHeader")
        self._backdrop_pixmap: Optional[QPixmap] = None
        self._cache: Dict[Tuple[str, int], QPixmap] = {}
        self._current_key: Optional[Tuple[str, int]] = None
        self._generation: int = 0
        self._worker: Optional[_BackdropBlurWorker] = None
        self.destroyed.connect(self._cleanup_worker)

    @property
    def has_backdrop(self) -> bool:
        return self._backdrop_pixmap is not None and not self._backdrop_pixmap.isNull()

    def _cleanup_worker(self) -> None:
        self._generation += 1
        worker = self._worker
        self._worker = None
        if worker is not None and worker.isRunning():
            try:
                worker.image_ready.disconnect(self._on_backdrop_ready)
            except (TypeError, RuntimeError):
                pass
            worker.wait(500)

    def _store_cache(self, cache_key: Tuple[str, int], pixmap: QPixmap) -> None:
        if cache_key in self._cache:
            del self._cache[cache_key]
        self._cache[cache_key] = pixmap
        while len(self._cache) > _MAX_CACHE_ENTRIES:
            oldest = next(iter(self._cache))
            del self._cache[oldest]

    def _on_backdrop_ready(
        self,
        generation: int,
        cache_key: Tuple[str, int],
        qimg: Optional[QImage],
    ) -> None:
        if self.sender() is self._worker:
            self._worker = None
        if generation != self._generation:
            return
        if qimg is None or qimg.isNull():
            self._backdrop_pixmap = None
            self.update()
            return
        pixmap = QPixmap.fromImage(qimg)
        if pixmap.isNull():
            self._backdrop_pixmap = None
            self.update()
            return
        self._store_cache(cache_key, pixmap)
        self._backdrop_pixmap = pixmap
        self.update()

    def set_backdrop_art(
        self,
        art_path: Optional[Union[str, Path]],
        *,
        sync: bool = False,
    ) -> None:
        """Sets or clears the ambient blurred backdrop artwork asynchronously (or synchronously)."""
        if not art_path:
            self._generation += 1
            self._current_key = None
            self._backdrop_pixmap = None
            self.update()
            return

        path = Path(art_path)
        try:
            st = path.stat()
            if not path.is_file():
                raise OSError("Not a regular file")
            cache_key = (str(path.resolve()), st.st_mtime_ns)
        except OSError:
            self._generation += 1
            self._current_key = None
            self._backdrop_pixmap = None
            self.update()
            return

        if cache_key == self._current_key and self.has_backdrop:
            return

        self._current_key = cache_key
        cached = self._cache.get(cache_key)
        if cached is not None and not cached.isNull():
            self._generation += 1
            self._backdrop_pixmap = cached
            self.update()
            return

        self._generation += 1
        gen = self._generation
        if sync:
            qimg = _build_backdrop_image(path)
            self._on_backdrop_ready(gen, cache_key, qimg)
            return

        prev_worker = self._worker
        if prev_worker is not None and prev_worker.isRunning():
            try:
                prev_worker.image_ready.disconnect(self._on_backdrop_ready)
            except (TypeError, RuntimeError):
                pass
        worker = _BackdropBlurWorker(gen, cache_key, path, parent=self)
        self._worker = worker
        worker.image_ready.connect(self._on_backdrop_ready)
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        rect = self.rect()
        painter.fillRect(rect, HERO_BASE_COLOR)

        pix = self._backdrop_pixmap
        if pix is not None and not pix.isNull() and rect.width() > 0 and rect.height() > 0:
            scaled = pix.scaled(
                rect.size(),
                Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                Qt.TransformationMode.SmoothTransformation,
            )
            sx = max(0, (scaled.width() - rect.width()) // 2)
            sy = max(0, (scaled.height() - rect.height()) // 2)
            painter.drawPixmap(rect, scaled, QRect(sx, sy, rect.width(), rect.height()))

            grad = QLinearGradient(0.0, float(rect.top()), 0.0, float(rect.bottom()))
            grad.setColorAt(0.0, QColor(27, 28, 32, 100))
            grad.setColorAt(0.7, QColor(27, 28, 32, 210))
            grad.setColorAt(1.0, QColor(27, 28, 32, 255))
            painter.fillRect(rect, grad)

        painter.end()
