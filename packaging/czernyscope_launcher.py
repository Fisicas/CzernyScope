"""Share the source app entry point and provide an opt-in frozen-build smoke check."""

from __future__ import annotations

import csv
import json
import os
from pathlib import Path
import sys

from spectrometer_app.__main__ import main


def _smoke(report: Path) -> int:
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication
    import libusb_package
    import seabreeze
    import usb

    from spectrometer_app import APP_NAME, __version__, window
    from spectrometer_app.hardware import _usb_backend
    from spectrometer_app import startup

    milestones = []

    class SmokeSplash(startup.StartupSplash):
        def __init__(self, app):
            super().__init__(app)
            self.waypoint.connect(milestones.append)

    startup.StartupSplash = SmokeSplash

    class SmokeWindow(window.SpectrumWindow):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.started_series = False
            self.smoke_timer = QTimer(self)
            self.smoke_timer.setInterval(40)
            self.smoke_timer.timeout.connect(self._record_frame)
            self.smoke_timer.start()
            QTimer.singleShot(15_000, self, self._timeout)

        def _timeout(self):
            if self.smoke_timer.isActive():
                self.smoke_timer.stop()
                report.write_text(json.dumps({"error": "Demo startup or one-click recording timed out."}), encoding="utf-8")
                self.close()

        def _record_frame(self):
            frame = self.plot.latest
            if frame is None or not self.isVisible() or any(
                isinstance(widget, SmokeSplash) and widget.isVisible()
                for widget in QApplication.topLevelWidgets()
            ):
                return
            if not self.started_series:
                self.started_series = True
                if self.repeat_button.text() == "Start measurements":
                    self.repeat_button.click()
                return
            if self.capturing:
                return
            self.smoke_timer.stop()
            try:
                stats = self._checks(frame)
            except Exception as error:
                stats = {"error": str(error)}
            report.write_text(json.dumps(stats, indent=2) + "\n", encoding="utf-8")
            self.close()

        def _checks(self, frame):
            bundle = Path(sys._MEIPASS)
            native = libusb_package.get_library_path()
            hardware_paths = [Path(module.__file__) for module in (libusb_package, seabreeze, usb)]
            bundled_hardware = native is not None and all(
                path.is_relative_to(bundle) for path in [native, *hardware_paths]
            )
            backend, *_ = _usb_backend()
            if self.last_saved is None:
                raise RuntimeError("The demo did not save a spectrum.")
            folder = self.last_saved.raw.parent
            with (folder / "Series_summary.csv").open(encoding="utf-8", newline="") as stream:
                rows = list(csv.DictReader(stream))
            consecutive = all(
                int(row["sequence"]) == i and float(row["minimum_interval_s"]) == 0
                and int(row["integration_time_us"]) == frame.integration_us
                and (folder / row["details_file"]).is_file()
                and all((folder / row[key]).read_bytes().startswith(b"Wavelength (nm),Amplitude\r\n")
                        for key in ("raw_file", "corrected_file"))
                for i, row in enumerate(rows, 1)
            )
            return {
                "splash_stages_painted": milestones,
                "one_click_spectra": len(rows),
                "consecutive_pairs": consecutive,
                "name": APP_NAME,
                "version": __version__,
                "title": self.windowTitle(),
                "visible": self.isVisible(),
                "icon": not self.windowIcon().isNull(),
                "pixels": frame.wavelengths_nm.size,
                "synthetic": frame.info.backend == "demo",
                "bundled_hardware": bundled_hardware and backend is not None,
            }

    window.SpectrumWindow = SmokeWindow
    sys.argv[1:] = ["--demo", "Maya2000Pro", "--data-dir", str(report.parent / "smoke-data")]
    return main()


if __name__ == "__main__":
    report_path = os.environ.get("CZERNYSCOPE_BUILD_SMOKE")
    raise SystemExit(_smoke(Path(report_path)) if report_path else main())
