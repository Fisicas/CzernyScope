"""Recording progress and the most recent capture in the current window."""

from __future__ import annotations

import math
import time
from datetime import datetime

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QBoxLayout, QFrame, QHBoxLayout, QLabel, QProgressBar, QPushButton, QSizePolicy, QVBoxLayout,
)

from .core import SpectrumFiles
from .recording import Capture, CaptureUpdate


class _ShortLabel(QLabel):
    """Keep the full text available without widening the plot for a long path."""

    def __init__(self):
        super().__init__()
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.full_text = ""

    def display(self, value):
        self.full_text = value
        self.setToolTip(value)
        self.setAccessibleName(value)
        self._fit()

    def _fit(self):
        self.setText(self.fontMetrics().elidedText(self.full_text, Qt.TextElideMode.ElideMiddle, self.width()))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()


class RecordingBar(QFrame):
    open_requested = Signal(object)

    def __init__(self):
        super().__init__()
        self.setObjectName("recordingBar")
        self.setAccessibleName("Spectrum recording")
        self.hide()
        self.capture = None
        self.files = None
        self.paths = {}
        self._tone = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 7, 10, 7)
        layout.setSpacing(4)
        top = QHBoxLayout()
        top.setSpacing(12)
        self.state = QLabel()
        self.state.setObjectName("recordingState")
        self.title = _ShortLabel()
        self.counts = QLabel()
        self.remaining = QLabel()
        self.remaining.hide()
        self.clock = QTimer(self)
        self.clock.setInterval(100)
        self.clock.timeout.connect(self._refresh_time)
        self.deadline = None
        self.dismiss = QPushButton("×")
        self.dismiss.setToolTip("Dismiss recording result")
        self.dismiss.setAccessibleName("Dismiss recording result")
        self.dismiss.clicked.connect(self.hide)
        top.addWidget(self.state)
        top.addWidget(self.title, 1)
        top.addWidget(self.remaining)
        top.addWidget(self.counts)
        top.addWidget(self.dismiss)
        layout.addLayout(top)
        self.progress = QProgressBar()
        self.progress.setFixedHeight(6)
        self.progress.setTextVisible(False)
        self.progress.setAccessibleName("Spectra saved")
        layout.addWidget(self.progress)
        self.bottom = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self.bottom.setSpacing(5)
        self.destination = _ShortLabel()
        self.destination.setObjectName("destination")
        self.bottom.addWidget(self.destination, 1)
        actions = QHBoxLayout()
        actions.setSpacing(6)
        actions.addStretch()
        self.links = {}
        for key, caption in (("folder", "Open folder"), ("raw", "Raw CSV"),
                             ("corrected", "Corrected CSV"), ("summary", "Summary CSV")):
            button = QPushButton(caption)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.clicked.connect(lambda checked=False, key=key: self.open_requested.emit(self.paths[key]))
            actions.addWidget(button)
            self.links[key] = button
        self.bottom.addLayout(actions)
        layout.addLayout(self.bottom)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        narrow = event.size().width() < 730
        self.bottom.setDirection(QBoxLayout.Direction.TopToBottom if narrow else QBoxLayout.Direction.LeftToRight)

    def _colors(self, background, accent):
        if self._tone == accent:
            return
        self._tone = accent
        self.setStyleSheet(f"""
            QFrame#recordingBar {{ background: {background}; border-radius: 7px;
                                  border-left: 4px solid {accent}; }}
            QLabel {{ background: transparent; }}
            QLabel#recordingState {{ color: {accent}; font-weight: 700; }}
            QLabel#destination {{ color: #c0cbd5; font-size: 9pt; }}
            QProgressBar {{ background: #10161d; border: none; border-radius: 3px; }}
            QProgressBar::chunk {{ background: {accent}; border-radius: 3px; }}
            QPushButton {{ min-height: 16px; padding: 2px 6px; border-radius: 4px; font-size: 9pt; }}
        """)

    def begin(self, capture: Capture):
        self.capture = capture
        self.files = None
        self.paths = {}
        self.title.display(capture.title)
        self.destination.display(str(capture.directory))
        self.deadline = None
        self.progress.setAccessibleName("Recording time" if capture.duration_s else "Spectra saved")
        self.progress.setRange(0, 1000 if capture.duration_s else capture.count or 0)
        self.progress.setValue(0)
        self.progress.show()
        self.dismiss.hide()
        for button in self.links.values():
            button.hide()
        self.show()

    def saved(self, files: SpectrumFiles):
        if self.files is None:
            self.destination.display(str(files.raw.parent))
        self.files = files

    def _refresh_time(self):
        seconds = max(0.0, self.deadline - time.perf_counter())
        self.progress.setValue(int(1000 * (1 - min(1, seconds / self.capture.duration_s))))
        if seconds <= 0:
            self.remaining.setText("Finishing…")
            self.clock.stop()
        elif seconds < 10:
            self.remaining.setText(f"{math.ceil(seconds * 10) / 10:.1f} s left")
        else:
            minutes, secs = divmod(math.ceil(seconds), 60)
            hours, mins = divmod(minutes, 60)
            prefix = f"{hours}:" if hours else ""
            self.remaining.setText(f"{prefix}{mins:02}:{secs:02} left")

    def _stop_clock(self):
        self.clock.stop()
        self.remaining.hide()

    def show_stopping(self):
        self._stop_clock()
        self._colors("#352c1e", "#f4c576")
        self.state.setText("Stopping")

    def report(self, update: CaptureUpdate):
        if update.phase != "recording":
            self._stop_clock()
        elif update.deadline is not None and self.deadline is None:
            self.deadline = update.deadline
            self.remaining.show()
            self.clock.start()
            self._refresh_time()
        if update.active:
            if update.phase == "finishing":
                self._colors("#352c1e", "#f4c576")
                self.state.setText("Finishing writes")
            else:
                self._colors("#361f26", "#ff9096")
                self.state.setText("●  Recording")
            target = f"/{self.capture.count}" if self.capture.count else ""
            self.counts.setText(f"{update.acquired}{target} acquired  ·  {update.saved} saved")
            if self.capture.count:
                self.progress.setValue(update.saved)
            return

        self.progress.hide()
        self.dismiss.show()
        if update.phase == "failed":
            self._colors("#361f26", "#ff9096")
            self.state.setText("Recording error")
        elif update.phase == "stopped":
            self._colors("#352c1e", "#f4c576")
            self.state.setText("Stopped")
        else:
            self._colors("#18332c", "#86dfb7")
            self.state.setText("✓  Saved")
        unit = "spectrum" if update.saved == 1 else "spectra"
        suffix = "" if update.phase == "saved" else " saved"
        self.counts.setText(f"{update.saved} {unit}{suffix}  ·  {datetime.now():%H:%M:%S}")
        if self.files is None:
            self.destination.display("No files saved")
            return
        folder = self.files.raw.parent
        self.paths = {"folder": folder, "raw": self.files.raw, "corrected": self.files.corrected}
        if self.capture.series and update.phase != "failed":
            self.paths["summary"] = folder / "Series_summary.csv"
        self.links["raw"].setText("Latest raw CSV" if self.capture.series else "Raw CSV")
        self.links["corrected"].setText("Latest corrected CSV" if self.capture.series else "Corrected CSV")
        for key, path in self.paths.items():
            button = self.links[key]
            button.setToolTip(str(path))
            button.setAccessibleName(f"{button.text()} {path.name}")
            button.show()
