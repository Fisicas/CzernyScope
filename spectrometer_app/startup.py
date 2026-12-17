"""Show CzernyScope startup and advance the optics only as work completes."""

from time import monotonic
from traceback import format_exc

from PySide6.QtCore import QEvent, QObject, QRectF, QSize, Qt, QThread, QTimer, Signal, Slot
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QLinearGradient, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QMessageBox, QWidget

from . import APP_NAME
from .splash_art import paint_optics


STAGES = (
    "Loading plotting libraries",
    "Building the spectrum workspace",
    "Starting the acquisition worker",
    "Opening CzernyScope",
)
DESIGN_WIDTH = 736
DESIGN_HEIGHT = 406
CYAN = QColor("#57deff")
MINT = QColor("#92dcb6")
TEXT = QColor("#e8ebee")
PENDING = QColor("#8998a8")


def load_window():
    # Keep the expensive imports after the splash's first paint. The static
    # import also lets PyInstaller discover the window and its dependencies.
    from .window import SpectrumWindow

    return SpectrumWindow


class WindowLoader(QThread):
    loaded = Signal(object)
    failed = Signal(str)

    def run(self):
        try:
            window_class = load_window()
        except Exception:
            self.failed.emit(format_exc())
        else:
            self.loaded.emit(window_class)


def _font(size, weight=QFont.Weight.Normal):
    font = QFont("Segoe UI")
    font.setPixelSize(size)
    font.setWeight(weight)
    return font


class StartupSplash(QWidget):
    first_painted = Signal()
    waypoint = Signal(int)

    def __init__(self, app):
        super().__init__(
            None, Qt.WindowType.SplashScreen | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setWindowTitle(f"Starting {APP_NAME}")
        self.setAccessibleName(f"{APP_NAME} startup")
        self.setAccessibleDescription(STAGES[0])
        self.logo = app.windowIcon().pixmap(QSize(62, 62), self.devicePixelRatioF())
        self.completed = 0
        self.progress = 0.0
        self._painted = False
        self._reported = 0
        self._last_tick = monotonic()
        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._advance)
        self.resize(DESIGN_WIDTH, DESIGN_HEIGHT)
        screen = app.primaryScreen()
        if screen is not None:
            area = screen.availableGeometry()
            scale = min(1.0, (area.width()-24) / DESIGN_WIDTH, (area.height()-24) / DESIGN_HEIGHT)
            self.resize(round(DESIGN_WIDTH * scale), round(DESIGN_HEIGHT * scale))
            self.move(area.center() - self.rect().center())

    def begin(self):
        self._last_tick = monotonic()
        self._timer.start()
        self.show()

    def finish_stage(self, milestone):
        self.completed = milestone

    def stop(self):
        self._timer.stop()

    def closeEvent(self, event):
        if self._timer.isActive():
            event.ignore()
        else:
            super().closeEvent(event)

    @Slot()
    def _advance(self):
        now = monotonic()
        # A blocked GUI tick must never skip through the visible transit.
        elapsed = min(now - self._last_tick, 0.050)
        self._last_tick = now
        stage = int(self.progress)
        if stage < len(STAGES):
            finished = self.completed > stage
            limit = stage + (1.0 if finished else 0.87)
            speed = 6.0 if finished else 2.1
            self.progress = min(limit, self.progress + elapsed * speed)
        self.update()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            painter.scale(self.width() / DESIGN_WIDTH, self.height() / DESIGN_HEIGHT)

            background = QLinearGradient(0, 0, DESIGN_WIDTH, DESIGN_HEIGHT)
            background.setColorAt(0.0, QColor("#141a22"))
            background.setColorAt(0.68, QColor("#1a2733"))
            background.setColorAt(1.0, QColor("#141e28"))
            painter.setPen(QPen(QColor("#354451"), 1))
            painter.setBrush(background)
            painter.drawRoundedRect(QRectF(0.5, 0.5, 735, 405), 17, 17)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor("#202832"))
            painter.drawRoundedRect(QRectF(36, 34, 62, 62), 14, 14)
            if not self.logo.isNull():
                painter.save()
                badge = QPainterPath()
                badge.addRoundedRect(QRectF(36, 34, 62, 62), 14, 14)
                painter.setClipPath(badge)
                painter.drawPixmap(QRectF(36, 34, 62, 62), self.logo, QRectF(self.logo.rect()))
                painter.restore()
            painter.setPen(QPen(QColor("#3c4b59"), 1))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(QRectF(36, 34, 62, 62), 14, 14)

            painter.setPen(TEXT)
            title = _font(49, QFont.Weight.Bold)
            # Different Windows font fallbacks have different advance widths.
            width = QFontMetricsF(title, self).horizontalAdvance(APP_NAME)
            if width > 316:
                title.setPixelSize(int(49 * 316 / width))
            painter.setFont(title)
            painter.drawText(QRectF(33, 102, 328, 64), Qt.AlignmentFlag.AlignVCenter, APP_NAME)
            painter.setFont(_font(18))
            painter.setPen(CYAN)
            painter.drawText(QRectF(36, 164, 303, 26), Qt.AlignmentFlag.AlignVCenter,
                             "Live spectrometer control")
            painter.setPen(QColor("#303d4a"))
            painter.drawLine(36, 199, 339, 199)
            self._paint_checklist(painter)
            paint_optics(painter, self.progress)

        if not self._painted:
            self._painted = True
            self.first_painted.emit()
        displayed = int(self.progress)
        if displayed > self._reported:
            self._reported = displayed
            self.setAccessibleDescription(STAGES[displayed] if displayed < len(STAGES) else "Ready")
            self.waypoint.emit(displayed)

    def _paint_checklist(self, painter):
        displayed = int(self.progress)
        angle = int(monotonic() * 330) % 360
        for index, description in enumerate(STAGES):
            y = 224 + index * 40
            done = index < displayed
            active = index == displayed
            if active:
                painter.setBrush(QColor("#1b2c38"))
                painter.setPen(QColor("#2d495a"))
                painter.drawRoundedRect(QRectF(31, y-14, 308, 28), 7, 7)
            circle = QRectF(37, y-9, 18, 18)
            painter.setBrush(QColor("#223b38" if done else "#18222b"))
            painter.setPen(QColor("#457263" if done else "#596b7b"))
            painter.drawEllipse(circle)
            if done:
                painter.setPen(QPen(MINT, 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                painter.drawLine(42, y, 45, y+3)
                painter.drawLine(45, y+3, 50, y-3)
            elif active:
                painter.setPen(QPen(CYAN, 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                painter.drawArc(circle, -angle * 16, -248 * 16)
            painter.setPen(CYAN if active else TEXT if done else PENDING)
            painter.setFont(_font(15, QFont.Weight.DemiBold if active else QFont.Weight.Normal))
            painter.drawText(QRectF(66, y-12, 270, 24), Qt.AlignmentFlag.AlignVCenter, description)


class Startup(QObject):
    """Advance from imports to first paint, with each check tied to a real event."""

    ready = Signal()
    failed = Signal(str)

    def __init__(self, app, data_directory, demo):
        super().__init__(app)
        self.app = app
        self.data_directory = data_directory
        self.demo = demo
        self.window = None
        self.failure_dialog = None
        self._window_class = None
        self._quit_on_close = app.quitOnLastWindowClosed()
        self.splash = StartupSplash(app)
        self.loader = WindowLoader(self)
        queued = Qt.ConnectionType.QueuedConnection
        self.splash.first_painted.connect(self.loader.start, queued)
        self.splash.waypoint.connect(self._next_stage, queued)
        self.loader.loaded.connect(self._imported, queued)
        self.loader.failed.connect(self._show_failure, queued)

    def start(self):
        self.app.setQuitOnLastWindowClosed(False)
        self.splash.begin()

    @Slot(object)
    def _imported(self, window_class):
        self._window_class = window_class
        self.splash.finish_stage(1)

    @Slot(int)
    def _next_stage(self, milestone):
        try:
            if milestone == 1:
                self.window = self._window_class(
                    self.data_directory.resolve(), self.demo, defer_acquisition=True,
                )
                self.splash.finish_stage(2)
            elif milestone == 2:
                self.window.acquisition_started.connect(self._acquisition_started)
                self.window.start_acquisition()
            elif milestone == 3:
                self.window.installEventFilter(self)
                self.window.show()
            elif milestone == 4:
                self.splash.stop()
                self.splash.hide()
                self.app.setQuitOnLastWindowClosed(self._quit_on_close)
                self.window.activateWindow()
                self.ready.emit()
        except Exception:
            self._show_failure(format_exc())

    @Slot()
    def _acquisition_started(self):
        if self.failure_dialog is None:
            self.splash.finish_stage(3)

    def eventFilter(self, watched, event):
        if watched is self.window and event.type() == QEvent.Type.Paint:
            watched.removeEventFilter(self)
            # Mark it only once the Paint event has been dispatched.
            QTimer.singleShot(0, self, self._window_painted)
        return False

    @Slot()
    def _window_painted(self):
        if self.failure_dialog is None:
            self.splash.finish_stage(4)

    @Slot(str)
    def _show_failure(self, details):
        self.splash.stop()
        stage = STAGES[min(self.splash.completed, len(STAGES)-1)]
        self.failure_dialog = QMessageBox(
            QMessageBox.Icon.Critical, f"{APP_NAME} could not start",
            f"Startup stopped while {stage.lower()}.",
            QMessageBox.StandardButton.Close, self.splash,
        )
        self.failure_dialog.setDetailedText(details)
        self.failure_dialog.finished.connect(self._close_after_failure)
        self.failure_dialog.open()
        self.failed.emit(details)

    @Slot()
    def _close_after_failure(self):
        self.splash.hide()
        if self.window is not None and self.window.thread is not None and self.window.thread.isRunning():
            self.window.thread.finished.connect(self._exit_failure)
            self.window.close()
        else:
            self._exit_failure()

    @Slot()
    def _exit_failure(self):
        self.app.setQuitOnLastWindowClosed(self._quit_on_close)
        self.app.exit(1)
