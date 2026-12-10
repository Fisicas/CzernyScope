"""Check that the startup splash reports completion from application events."""

import os
from pathlib import Path
import subprocess
import sys
from threading import Event
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from spectrometer_app import hardware, startup
from spectrometer_app.splash_art import pulse_positions
from spectrometer_app.updates import UpdateController
from spectrometer_app.window import SpectrumWindow


@pytest.fixture
def app():
    instance = QApplication.instance() or QApplication([])
    quit_on_close = instance.quitOnLastWindowClosed()
    yield instance
    instance.setQuitOnLastWindowClosed(quit_on_close)


def wait_for(predicate, timeout=15):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        QTest.qWait(10)
    assert predicate(), "Startup did not reach the expected state"


def close_startup(controller):
    assert controller.loader.wait(5_000)
    if controller.failure_dialog is not None:
        controller.failure_dialog.reject()
    if controller.window is not None:
        window = controller.window
        window.close()
        thread = window.thread
        wait_for(lambda: not window.isVisible() and (thread is None or not thread.isRunning()))
        window.deleteLater()
    controller.splash.hide()
    controller.splash.deleteLater()
    controller.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_startup_can_show_before_importing_plotting_stack():
    commands = (
        "import sys; from spectrometer_app.startup import Startup; "
        "assert not {'numpy', 'matplotlib', 'spectrometer_app.window'} & sys.modules.keys()"
    )
    completed = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", commands],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=20,
    )
    assert completed.returncode == 0, completed.stderr


def test_checkmarks_wait_for_startup_events_and_demo_opens(app, tmp_path, monkeypatch):
    release_import, import_entered = Event(), Event()
    observations = []
    waypoints = []
    ready = []
    timer = QTimer()
    timer.setInterval(20)
    ticks = []
    timer.timeout.connect(lambda: ticks.append(controller.splash.progress))

    class DelayedWindow(SpectrumWindow):
        def __init__(self, *args, **kwargs):
            observations.append(("building", controller.splash.completed))
            super().__init__(*args, **kwargs)
            self.setUpdatesEnabled(False)
            self.start_requested = False
            self.acquisition_started.connect(self.observe_worker_start)

        def start_acquisition(self):
            self.start_requested = True

        def allow_worker_start(self):
            super().start_acquisition()

        def observe_worker_start(self):
            observations.append(("worker started", controller.splash.completed))

        def paintEvent(self, event):
            observations.append(("main window paint", controller.splash.completed))
            super().paintEvent(event)

    def delayed_import():
        import_entered.set()
        if not release_import.wait(15):
            raise TimeoutError("The test did not release the startup loader")
        return DelayedWindow

    monkeypatch.setattr(startup, "load_window", delayed_import)
    controller = startup.Startup(app, tmp_path, "Maya2000Pro")
    controller.ready.connect(lambda: ready.append(True))
    controller.splash.waypoint.connect(
        lambda number: waypoints.append((number, controller.splash.progress, controller.splash.completed))
    )

    try:
        controller.start()
        timer.start()
        wait_for(lambda: import_entered.is_set() and len(ticks) >= 3)
        assert controller.splash.isVisible()
        assert controller.splash.completed == 0
        assert controller.window is None
        assert max(ticks) < 1
        assert waypoints == []

        release_import.set()
        wait_for(lambda: controller.window is not None and controller.window.start_requested)
        window = controller.window
        wait_for(lambda: len(waypoints) == 2)
        assert controller.splash.completed == 2
        assert 2 <= controller.splash.progress < 3
        assert observations == [("building", 1)]
        assert ready == []

        window.allow_worker_start()
        wait_for(lambda: window.isVisible() and len(waypoints) == 3)
        assert controller.splash.completed == 3
        assert 3 <= controller.splash.progress < 4
        assert observations == [("building", 1), ("worker started", 2)]
        assert ready == []

        window.setUpdatesEnabled(True)
        window.update()
        wait_for(lambda: ready and window.plot.latest is not None)
        assert observations[2] == ("main window paint", 3)
        assert len(ready) == 1
        assert window.plot.latest.info.backend == "demo"
        assert not controller.splash.isVisible()
        assert controller.splash.completed == 4
        assert controller.splash.progress == 4
        assert [number for number, _, _ in waypoints] == [1, 2, 3, 4]
        assert all(number <= progress < number+1 and number <= completed
                   for number, progress, completed in waypoints)
    finally:
        timer.stop()
        release_import.set()
        close_startup(controller)


def test_import_failure_leaves_other_steps_uncompleted(app, tmp_path, monkeypatch):
    def fail_import():
        raise ImportError("Missing plotting library for test")

    monkeypatch.setattr(startup, "load_window", fail_import)
    exit_codes = []
    monkeypatch.setattr(app, "exit", exit_codes.append)
    controller = startup.Startup(app, tmp_path, "Maya2000Pro")
    failures, waypoints, ready = [], [], []
    controller.failed.connect(failures.append)
    controller.splash.waypoint.connect(waypoints.append)
    controller.ready.connect(lambda: ready.append(True))
    try:
        controller.start()
        wait_for(lambda: failures and controller.failure_dialog is not None)
        assert "Missing plotting library for test" in failures[0]
        assert controller.splash.completed == 0
        assert controller.splash.progress < 1
        assert controller.window is None
        assert waypoints == ready == []
    finally:
        close_startup(controller)
    assert exit_codes == [1]


def test_window_opens_while_usb_discovery_is_pending(app, tmp_path, monkeypatch):
    scan_entered, release_scan = Event(), Event()

    def blocked_scan():
        scan_entered.set()
        release_scan.wait(15)
        return []

    monkeypatch.setattr(hardware, "list_devices", blocked_scan)
    monkeypatch.setattr(UpdateController, "start", lambda self: None)
    controller = startup.Startup(app, tmp_path, None)
    ready = []
    controller.ready.connect(lambda: ready.append(True))
    try:
        controller.start()
        wait_for(lambda: scan_entered.is_set() and ready)
        assert controller.splash.completed == 4
        assert not controller.splash.isVisible()
        assert controller.window.devices.currentText() == "Searching USB devices…"
        release_scan.set()
        wait_for(lambda: controller.window.devices.currentText() == "No supported USB spectrometer")
    finally:
        release_scan.set()
        close_startup(controller)


def test_pulse_reflects_and_splits_at_the_grating():
    from tools.render_czerny_turner import trace_paths

    def projected(point):
        x, y = point
        return (541 + 55*x, 293 - 55*y)

    *_, incident, dispersed = trace_paths()
    for progress, point_in_model in enumerate(incident[1]):
        ((wavelength, point),) = pulse_positions(progress)
        assert wavelength is None
        assert point == pytest.approx(projected(point_in_model), abs=0.01)

    grating = pulse_positions(2)[0][1]
    mirror = pulse_positions(3)
    detector = pulse_positions(4)
    assert [wavelength for wavelength, _ in pulse_positions(2.0001)] == [450, 550, 650]
    assert [wavelength for wavelength, _ in mirror] == [450, 550, 650]
    assert [wavelength for wavelength, _ in detector] == [450, 550, 650]
    assert len({point for _, point in detector}) == 3
    for stage, model_position in ((mirror, 1), (detector, 2)):
        for wavelength, point in stage:
            assert point == pytest.approx(projected(dispersed[wavelength][1][model_position]), abs=0.01)
    for start, end, fraction in ((None, mirror, 2.5), (mirror, detector, 3.5)):
        for index, (wavelength, point) in enumerate(pulse_positions(fraction)):
            start_point = grating if start is None else start[index][1]
            end_wavelength, end_point = end[index]
            assert wavelength == end_wavelength
            assert point == pytest.approx(tuple((a+b)/2 for a, b in zip(start_point, end_point)))
