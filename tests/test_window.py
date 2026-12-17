"""Exercise acquisition and persistence through the desktop controls."""

import csv
import math
import os
import time
from threading import Event, get_ident
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from PySide6.QtCore import QPoint, QSettings, Qt, QTimer
from PySide6.QtGui import QColor, QContextMenuEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QColorDialog, QDialogButtonBox

from spectrometer_app import hardware, recording
from spectrometer_app.core import InstrumentInfo
from spectrometer_app.dialogs import DarkLibrariesDialog, DarkSessionDialog, WavelengthRangeDialog
from spectrometer_app.fields import QuantityField
from spectrometer_app.window import SpectrumWindow


def until(app, predicate, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("Timed out waiting for the application")


def metadata(path):
    with path.open(encoding="utf-8", newline="") as stream:
        return {row[0][2:]: row[1] for row in csv.reader(stream) if row[0].startswith("# ")}


def summary_rows(folder):
    with (folder / "Series_summary.csv").open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def close_window(app, window):
    for dialog in tuple(window.dialogs):
        dialog.reject()
    window.close()
    until(app, lambda: not window.thread.isRunning() and not window.isVisible())


def enter_with_return(field, text):
    editor = field.lineEdit()
    editor.setFocus()
    editor.selectAll()
    QTest.keyClicks(editor, text)
    QTest.keyClick(editor, Qt.Key.Key_Return)


def set_timing(window, text, *, cancel=False):
    def edit():
        dialog = QApplication.activeModalWidget()
        field = dialog.findChild(QuantityField)
        buttons = dialog.findChild(QDialogButtonBox)
        field.setText(text)
        action = QDialogButtonBox.StandardButton.Cancel if cancel else QDialogButtonBox.StandardButton.Ok
        buttons.button(action).click()
        if dialog.isVisible():
            dialog.reject()

    QTimer.singleShot(0, edit)
    window.timing_action.trigger()


def test_demo_capture_dark_and_display(tmp_path):
    app = QApplication.instance() or QApplication([])
    window = SpectrumWindow(tmp_path, "Maya2000Pro")
    window.show()
    try:
        until(app, lambda: window.plot.latest is not None and len(window.plot.frames) >= 2)
        assert window.windowTitle() == "CzernyScope"
        assert window.live_state.text() == "Simulation · Live"
        assert (window.count.value(), window.averages.value()) == (10, 1)
        assert window.interval_s == 0 and window.timing_notice.isHidden()
        assert window.repeat_button.text() == "Start measurements" and window.series_mode.currentData() == "count"
        assert window.persistence.value() == window.plot.persistence_s == 1
        assert not window.auto_y_button.isChecked()
        window.auto_y_button.click()
        assert window.plot.auto_scale_y_action.isChecked()
        window.plot.auto_scale_y_action.trigger()
        assert not window.auto_y_button.isChecked()
        window.fit_y_button.click()
        window.fit_both_button.click()
        assert len(window.plot.history.get_segments()) > 0
        before = window.persistence.value()
        QTest.mouseClick(window.persistence_up, Qt.MouseButton.LeftButton, pos=QPoint(3, 3))
        assert window.persistence.value() == before + 1
        window.persistence.setValue(0)
        assert len(window.plot.history.get_segments()) == 0

        def set_manual_limits():
            dialog = app.activeModalWidget()
            assert isinstance(dialog, WavelengthRangeDialog)
            dialog.lower.setText("0.4 µm")
            dialog.upper.setText("7,000 Å")
            dialog.buttons.button(QDialogButtonBox.StandardButton.Ok).click()

        QTimer.singleShot(50, set_manual_limits)
        window.range_actions["manual"].trigger()
        assert window.plot.axes.get_xlim() == (400, 700)
        window.color_action.trigger()
        assert window.color_action.isChecked()
        window.range_actions["auto"].trigger()
        assert window.plot.axes.get_xlim() == (200, 1120)

        window.title.setText("Quick check")
        window.save_button.click()
        until(app, lambda: window.last_saved is not None and not window.capturing)
        quick = metadata(window.last_saved.details)
        assert quick["title"] == "Quick check"
        assert quick["backend"] == "demo"
        assert quick["dark_subtraction"] == "off"
        assert window.last_saved.raw.read_bytes().startswith(b"Wavelength (nm),Amplitude\r\n")
        assert window.last_saved.corrected.name.endswith("_corrected_identity.csv")
        assert window.last_saved.raw.read_bytes() == window.last_saved.corrected.read_bytes()

        window.title.setText("Repeat check")
        window.count.setText("2.5 spectra")
        assert not window.repeat_button.isEnabled()
        window.count.setText("3 spectra")
        set_timing(window, "2.225e2 ms")
        assert window.timing_notice.isVisible()
        window.repeat_button.click()
        assert window.capturing and window.repeat_button.text() == "Stop measurements"
        assert not window.save_button.isEnabled() and not window.live_button.isEnabled()
        assert window.interval_s == pytest.approx(0.2225)
        assert window.is_live
        until(app, lambda: not window.capturing and window.capture_status.text().startswith("Saved 3"))
        folder = window.last_saved.raw.parent
        assert folder.parent == window.directory and (folder / "Series_summary.csv").exists()
        assert window.open_series.isVisible() and window.series_folder == folder
        assert not window.in_series and window.repeat_button.isEnabled()
        series = sorted((metadata(path) for path in (folder / "Details").glob("*Repeat_check*.csv")),
                        key=lambda row: int(row["sequence"]))
        assert len(list(folder.glob("*Repeat_check*.csv"))) == 6
        assert len(series) == 3 and len({row["run_id"] for row in series}) == 1
        assert math.isclose(float(series[-1]["nominal_run_offset_s"]), 0.445)
        assert all(float(row["read_start_delay_from_due_s"]) >= 0 for row in series)
        starts = [float(row["read_start_offset_from_run_s"]) for row in series]
        assert all(second - first >= 0.2225 - 1e-8 for first, second in zip(starts, starts[1:]))

        def start_dark():
            dialog = app.activeModalWidget()
            assert isinstance(dialog, DarkSessionDialog)
            dialog.label.setText("Room check")
            dialog.temperature.setText("70.7 °F")
            dialog.source.setCurrentIndex(dialog.source.findData("ambient"))
            dialog.buttons.button(QDialogButtonBox.StandardButton.Ok).click()

        QTimer.singleShot(50, start_dark)
        window.dark_options_action.trigger()
        until(app, lambda: window.calibrating and window.dark_progress_group.isVisible())
        until(app, lambda: window.dark_progress.value() > 0)
        assert "/300 scans" in window.dark_progress_text.text()
        until(app, lambda: not window.calibrating and "Dark library saved" in window.statusBar().currentMessage(),
              timeout=32)
        assert not window.dark_progress_group.isVisible()
        active = window.dark_inventory.active
        assert active.label == "Room check"
        assert active.temperature_c == 21.5 and active.temperature_source == "ambient"
        assert window.dark_profile_label.text() == "Saved dark · Room check"

        def pin_dark():
            dialog = app.activeModalWidget()
            assert isinstance(dialog, DarkLibrariesDialog)
            dialog.profile.setCurrentIndex(dialog.profile.findData(active.profile_id))
            assert "21.5 °C (ambient)" in dialog.summary.text()
            dialog.buttons.button(QDialogButtonBox.StandardButton.Ok).click()

        QTimer.singleShot(50, pin_dark)
        window.dark_libraries_action.trigger()
        until(app, lambda: window.dark_inventory.selected_id == active.profile_id)
        window.full_scale_button.click()
        full_ceiling = window.plot.axes.get_ylim()[1]
        window.subtract.click()
        until(app, lambda: window.plot.latest.corrected_counts is not None)
        assert window.full_scale_button.isChecked()
        assert window.plot.axes.get_ylim()[1] == full_ceiling
        flags = window.plot.latest.pixel_flags
        assert flags[177] == 1 and flags[1680] == -1
        assert window.interpolate.isChecked() and window.plot.interpolate_pixels
        window.plot.show_pixel_triangles_action.trigger()
        assert window.plot.interpolate_pixels
        assert not window.plot.hot.get_offsets().size and not window.plot.cold.get_offsets().size
        window.interpolate.click()
        assert not window.plot.interpolate_pixels
        assert window.full_scale_button.isChecked()
        assert window.plot.axes.get_ylim()[1] == full_ceiling
        window.pixels.click()
        window.pixels.click()
        assert window.interpolate.isChecked() and window.plot.interpolate_pixels
        assert window.dark_status.text().startswith("Subtraction active")
        window.title.setText("Corrected check")
        window.save_button.click()
        until(app, lambda: not window.capturing and "Corrected_check" in window.last_saved.raw.name)
        details = metadata(window.last_saved.details)
        assert details["dark_subtraction"] == "raw_counts - dark_counts"
        assert int(details["interpolated_channels"]) > 0
        assert window.last_saved.corrected.name.endswith("_corrected.csv")
        assert window.last_saved.raw.read_bytes() != window.last_saved.corrected.read_bytes()

        enter_with_return(window.integration, "1.00001e-1 s")
        until(app, lambda: bool(window.dialogs))
        dialog = next(iter(window.dialogs))
        assert "No saved dark" in dialog.windowTitle() and "100,001 µs" in dialog.text()
        assert window.plot.latest.integration_us == 100_001
        assert window.plot.latest.corrected_counts is None
        assert window.full_scale_button.isChecked()
        assert window.plot.axes.get_ylim()[1] == full_ceiling
        dialog.reject()
        assert window.integration.text() == "100 ms"
        QTest.keyClick(window.integration.lineEdit(), Qt.Key.Key_Return)
        assert window.integration.value() == 100.001
        window.subtract.setChecked(False)
        window.title.setText("Exact microseconds")
        window.save_button.click()
        until(app, lambda: not window.capturing and "Exact_microseconds" in window.last_saved.raw.name)
        assert metadata(window.last_saved.details)["integration_time_us"] == "100001"
        for notice in tuple(window.dialogs):
            notice.reject()
        window.auto_button.click()
        until(app, lambda: not window.auto_pending and window.plot.latest.integration_us % 10_000 == 0)
        assert window.plot.latest.integration_us in active.integration_us
        assert "." not in window.integration.text()
    finally:
        close_window(app, window)

    reopened = SpectrumWindow(tmp_path, "Maya2000Pro")
    reopened.show()
    try:
        until(app, lambda: reopened.plot.latest is not None and reopened.dark_inventory.active is not None)
        assert reopened.dark_inventory.active.profile_id == active.profile_id
        assert reopened.dark_inventory.selected_id == active.profile_id
        assert reopened.plot.latest.dark_record.profile_id == active.profile_id
    finally:
        close_window(app, reopened)


@pytest.mark.parametrize("initially_live", [True, False], ids=["live", "paused"])
def test_one_click_dark_collection_preserves_live_state(tmp_path, monkeypatch, initially_live):
    app = QApplication.instance() or QApplication([])
    window = SpectrumWindow(tmp_path, "Maya2000Pro")
    window.show()
    unexpected_dialogs = []

    def reject_dialog(dialog):
        unexpected_dialogs.append(dialog.windowTitle())
        return 0

    monkeypatch.setattr(DarkSessionDialog, "exec", reject_dialog)
    try:
        until(app, lambda: window.is_live and window.plot.latest is not None)
        enter_with_return(window.integration, "80 ms")
        until(app, lambda: window.plot.latest.integration_us == 80_000)
        if not initially_live:
            window.live_button.click()
            until(app, lambda: not window.is_live)
        before = window.plot.latest

        window.dark_button.click()
        assert not unexpected_dialogs
        assert window.calibrating
        until(app, lambda: not window.calibrating and "Dark library saved" in window.statusBar().currentMessage(),
              timeout=32)
        assert "Uncover" in window.statusBar().currentMessage()
        assert app.activeModalWidget() is None
        profile = window.dark_inventory.active
        assert profile.integration_us == tuple(range(10_000, 3_000_001, 10_000))
        assert profile.averages == 1
        assert profile.label is profile.temperature_c is profile.temperature_source is None

        if initially_live:
            completed = time.perf_counter()
            until(app, lambda: window.plot.latest.started_monotonic >= completed)
            assert window.is_live and window.plot.latest.integration_us == 80_000
        else:
            assert not window.is_live and window.plot.latest is before
    finally:
        close_window(app, window)


def test_display_controls_follow_each_attached_simulator(tmp_path):
    app = QApplication.instance() or QApplication([])
    window = SpectrumWindow(tmp_path, "Maya2000Pro")
    assert not window.full_scale_button.isEnabled()
    assert not window.full_scale_button.isChecked()
    window.resize(900, 620)
    window.show()
    try:
        until(app, lambda: window.plot.latest is not None and window.is_live)
        assert window.peak_status.isVisible()
        assert window.peak_status.width() >= window.peak_status.sizeHint().width()
        assert window.full_scale_button.defaultAction() is window.full_scale_action
        assert window.full_scale_action in window.plot.context_menu.actions()
        view = next(action.menu() for action in window.menuBar().actions() if action.text() == "&View")
        assert window.full_scale_action in view.actions()
        assert window.trace_color_action.isChecked()
        assert window.plot.wavelength_trace.get_visible()
        assert window.trace_color_action in window.display_menu.actions()
        assert window.trace_color_picker_action in view.actions()
        assert window.color_action in window.display_menu.actions()
        assert window.width() == 900
        for button in (window.full_scale_button, window.display_button):
            assert button.isVisible() and button.parentWidget().rect().contains(button.geometry())

        window.auto_y_button.click()
        window.full_scale_button.click()
        assert window.full_scale_action.isChecked() and not window.auto_y_button.isChecked()
        first_scale = window.plot.axes.get_ylim()
        assert first_scale == pytest.approx((0, 1.03 * 65_535))
        assert "65,535 counts" in window.full_scale_button.toolTip()

        window.live_button.click()
        until(app, lambda: not window.is_live)
        held = window.plot.latest
        assert window.plot.wavelength_trace.get_visible() and not window.plot.wavelength_strip.get_visible()
        window.color_action.trigger()
        window.trace_color_action.trigger()
        assert not window.plot.wavelength_trace.get_visible() and window.plot.wavelength_strip.get_visible()
        assert window.plot.latest is held and window.plot.axes.get_ylim() == first_scale
        window.live_button.click()
        until(app, lambda: window.is_live and window.plot.latest is not held)
        assert window.plot.axes.get_ylim() == first_scale

        window.connect_button.click()
        until(app, lambda: window.plot.latest is None and window.info is None)
        assert not window.full_scale_button.isEnabled() and window.full_scale_button.isChecked()
        usb_demo = next(action for action in window.demo_actions if "USB650" in action.text())
        usb_demo.trigger()
        until(app, lambda: window.plot.latest is not None)
        assert window.full_scale_button.isEnabled() and window.full_scale_button.isChecked()
        assert window.plot.axes.get_ylim() == pytest.approx((0, 1.03 * 4095))
        assert "4,095 counts" in window.full_scale_button.toolTip()
        window.fit_y_button.click()
        assert not window.full_scale_button.isChecked()
    finally:
        close_window(app, window)


def test_trace_color_swatch_and_plot_menu_save_display_preference(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    preference_file = str(tmp_path / "display.ini")

    def test_settings(*_):
        return QSettings(preference_file, QSettings.Format.IniFormat)

    responses = iter((QColor(), QColor("#facc81"), QColor("#adcfba")))
    picker_colors = []

    def choose_color(initial, _parent, _title):
        picker_colors.append(initial.name())
        return next(responses)

    monkeypatch.setattr("spectrometer_app.window.QSettings", test_settings)
    monkeypatch.setattr(QColorDialog, "getColor", choose_color)
    window = SpectrumWindow(tmp_path, "Maya2000Pro")
    window.show()
    try:
        until(app, lambda: window.plot.latest is not None)
        window.live_button.click()
        until(app, lambda: not window.is_live)
        held = window.plot.latest
        assert window.trace_color_action.isChecked()
        window.trace_color_swatch.click()
        assert window.trace_color_action.isChecked()
        assert not test_settings().contains("display/trace_color")
        QTest.mouseClick(window.trace_color_swatch, Qt.MouseButton.LeftButton)
        assert not window.trace_color_action.isChecked()
        assert window.plot.trace.get_color() == "#facc81"

        point = window.plot.rect().center()
        QApplication.sendEvent(window.plot, QContextMenuEvent(
            QContextMenuEvent.Reason.Mouse, point, window.plot.mapToGlobal(point),
        ))
        assert window.plot.context_menu.isVisible()
        assert window.trace_color_picker_action in window.plot.context_menu.actions()
        assert window.trace_color_picker_action in window.display_menu.actions()
        window.plot.context_menu.hide()
        window.trace_color_picker_action.trigger()
        assert window.plot.trace.get_color() == "#adcfba"
        assert window.plot.latest is held
        assert picker_colors == ["#57deff", "#57deff", "#facc81"]
        assert test_settings().value("display/trace_color") == "#adcfba"
    finally:
        close_window(app, window)

    reopened = SpectrumWindow(tmp_path, "USB650")
    reopened.show()
    try:
        until(app, lambda: reopened.plot.latest is not None)
        assert reopened.trace_color_action.isChecked()
        assert reopened.plot.wavelength_trace.get_visible()
        assert not reopened.plot.wavelength_strip.get_visible()
        reopened.trace_color_action.trigger()
        assert not reopened.plot.wavelength_trace.get_visible()
        assert reopened.plot.trace.get_color() == "#adcfba"
        actual_icon = reopened.trace_color_swatch.icon().pixmap(12, 12).toImage()
        assert actual_icon.pixelColor(6, 6).name() == "#adcfba"
    finally:
        close_window(app, reopened)


def test_maya_starts_in_documented_display_range(tmp_path, monkeypatch):
    wavelength = np.linspace(200, 1220, 2304)
    counts = np.full(wavelength.shape, 2700.0)
    counts[0], counts[2068:] = 3900, 0
    info = InstrumentInfo("Maya2000 Pro", "DUMMY", "pyseabreeze", 8000, 3_000_000, 65535)
    device = SimpleNamespace(
        info=info, wavelengths_nm=wavelength, set_integration_us=lambda value: value,
        read_counts=lambda: counts, close=lambda: None,
    )
    monkeypatch.setattr(hardware, "list_devices", lambda: [SimpleNamespace(label="Test fixture")])
    monkeypatch.setattr(hardware, "open_device", lambda _selection: device)
    app = QApplication.instance() or QApplication([])
    window = SpectrumWindow(tmp_path)
    window.show()
    try:
        until(app, lambda: window.connect_button.isEnabled())
        window.connect_button.click()
        until(app, lambda: window.plot.latest is not None)
        assert window.plot.axes.get_xlim() == (wavelength[10], wavelength[2057])
        assert window.plot.axes.get_ylim()[1] < counts[0]
        assert "3,900 / 65,535" in window.peak_status.text()  # Outside the displayed range.
        counts[0] = 65534
        until(app, lambda: "<100%" in window.peak_status.text())
        assert window.peak_status.property("role") == "warn" and window.saturation_status.isHidden()
        counts[0] = 3900
        until(app, lambda: "3,900 /" in window.peak_status.text())
        assert window.dark_inventory.active is None
        np.testing.assert_array_equal(window.plot.latest.raw_counts, counts)
        window.integration.setText("80 nm")
        assert not window.save_button.isEnabled()
        assert window.integration.value() == 100
        enter_with_return(window.integration, "0.08 s")
        until(app, lambda: window.plot.latest.integration_us == 80_000)
        assert window.integration.text() == "80 ms" and window.save_button.isEnabled()
        window.range_actions["full"].trigger()
        assert window.plot.axes.get_xlim() == (wavelength[0], wavelength[-1])
        window.range_actions["auto"].trigger()
        assert window.plot.axes.get_xlim() == (wavelength[10], wavelength[2057])
        counts[1150:1163] = info.max_counts
        until(app, lambda: window.saturation_status.isVisible())
        assert "13 channels" in window.saturation_status.text()
        counts[1150:1163] = 2700
        until(app, lambda: not window.saturation_status.isVisible())
    finally:
        close_window(app, window)


def test_averaged_series_and_cancel(tmp_path, monkeypatch):
    wavelength = np.linspace(400, 700, 16)
    info = InstrumentInfo("Array fixture", "AVERAGE-TEST", "test", 1000, 3_000_000, 65535)
    reads_started = []

    def read_counts():
        reads_started.append(time.monotonic())
        time.sleep(0.042)
        counts = np.full(wavelength.shape, 2000.0)
        if len(reads_started) % 3 == 0:
            counts[5] = info.max_counts
        return counts

    device = SimpleNamespace(
        info=info, wavelengths_nm=wavelength, set_integration_us=lambda value: value,
        read_counts=read_counts, close=lambda: None,
    )
    monkeypatch.setattr(hardware, "list_devices", lambda: [SimpleNamespace(label=info.model)])
    monkeypatch.setattr(hardware, "open_device", lambda _selection: device)
    app = QApplication.instance() or QApplication([])
    window = SpectrumWindow(tmp_path)
    window.show()
    try:
        until(app, window.connect_button.isEnabled)
        window.connect_button.click()
        until(app, lambda: window.plot.latest is not None)
        window.averages.setValue(3)
        until(app, lambda: window.plot.latest.scans_to_average == 3)
        assert "3-scan mean" in window.trace_status.text()
        assert window.plot.latest.raw_counts[5] < info.max_counts
        assert "1 of 3 scans" in window.saturation_status.toolTip()
        assert "65,535 / 65,535" in window.peak_status.text()
        assert "100.0%" in window.peak_status.text() and window.peak_status.property("role") == "clipped"

        window.title.setText("Default cadence")
        window.repeat_button.click()
        until(app, lambda: window.capture_status.text().startswith("Saved 10"), timeout=10)
        folder = window.last_saved.raw.parent
        assert len(list(folder.glob("*Default_cadence*.csv"))) == 20
        details = folder / "Details"
        records = sorted(
            (metadata(path) for path in details.glob("*Default_cadence*.csv")),
            key=lambda data: int(data["sequence"]),
        )
        assert [int(record["sequence"]) for record in records] == list(range(1, 11))
        assert all(record["scans_to_average"] == "3" for record in records)
        starts = [float(record["read_start_offset_from_run_s"]) for record in records]
        assert all("nominal_run_offset_s" not in record for record in records)
        assert starts[-1] - starts[0] < 4.5
        rows = summary_rows(folder)
        assert len(rows) == 10 and all(row["raw_saturated_scans"] == "1" for row in rows)
        assert rows[0]["start_to_start_s"] == "" and float(rows[0]["elapsed_s"]) == 0
        for i, row in enumerate(rows):
            assert row["run_id"] == records[i]["run_id"]
            assert row["scans_to_average"] == "3" and float(row["minimum_interval_s"]) == 0
            assert float(row["elapsed_s"]) == pytest.approx(starts[i] - starts[0])
            if i:
                assert float(row["start_to_start_s"]) == pytest.approx(starts[i] - starts[i - 1])

        window.title.setText("Readout limited")
        window.count.setValue(3)
        set_timing(window, "0.1 s")
        window.repeat_button.click()
        until(app, lambda: window.capture_status.text().startswith("Saved 3"))
        assert window.last_saved.raw.parent != folder
        assert len(list(window.last_saved.details.parent.glob("*Readout_limited*.csv"))) == 3

        window.averages.setValue(100)
        window.title.setText("Cancelled mean")
        window.save_button.click()
        until(app, lambda: window.capture_status.text().startswith("Saving Cancelled mean"))
        read_count = len(reads_started)
        until(app, lambda: len(reads_started) > read_count)
        assert window.save_button.text() == "Cancel save"
        assert window.recording_bar.isVisible() and not window.recording_bar.paths
        window.save_button.click()
        until(app, lambda: not window.capturing, timeout=1.5)
        assert not list(window.directory.glob("*Cancelled_mean*.csv"))
        assert window.recording_bar.state.text() == "Stopped"
        assert window.recording_bar.destination.text() == "No files saved"
        assert not any(button.isVisible() for button in window.recording_bar.links.values())
    finally:
        close_window(app, window)


@pytest.mark.parametrize("closing", [False, True])
def test_continuous_slow_disk_drains_before_stop_or_close(tmp_path, monkeypatch, closing):
    app = QApplication.instance() or QApplication([])
    window = SpectrumWindow(tmp_path, "USB650")
    window.show()
    release = Event()
    writer_threads = set()
    reader_threads = set()
    reads = []
    export = recording.save_spectrum_pair

    def slow_export(*args, **kwargs):
        writer_threads.add(get_ident())
        assert release.wait(10)
        return export(*args, **kwargs)

    monkeypatch.setattr(recording, "save_spectrum_pair", slow_export)
    try:
        until(app, lambda: window.plot.latest is not None)
        window.live_button.click()
        until(app, lambda: not window.is_live)
        device = window.worker.device
        original = device.read_counts

        def read():
            reader_threads.add(get_ident())
            reads.append(len(reads) + 1)
            return original()

        monkeypatch.setattr(device, "read_counts", read)
        window.count.setText("bad")
        window.series_mode.setCurrentText("Until stopped")
        assert not window.count.isEnabled() and window.repeat_button.isEnabled()
        window.repeat_button.click()
        until(app, lambda: "Waiting for disk" in window.capture_status.text())
        assert len(reads) == recording.Recording.capacity and window.last_saved is None
        bar = window.recording_bar
        assert bar.isVisible() and bar.progress.isVisible()
        assert bar.progress.minimum() == bar.progress.maximum() == 0
        assert f"{len(reads)} acquired" in bar.counts.text() and "0 saved" in bar.counts.text()
        assert not bar.paths
        assert len(reader_threads | writer_threads | {get_ident()}) == 3
        assert not window.timing_action.isEnabled() and not window.series_mode.isEnabled()
        if closing:
            window.close()
        else:
            window.repeat_button.click()
            assert not window.repeat_button.isEnabled()
        QTest.qWait(50)
        assert len(reads) == recording.Recording.capacity and window.capturing
        release.set()
        until(app, lambda: not window.capturing)
        if closing:
            until(app, lambda: not window.thread.isRunning())
        else:
            assert not window.is_live and window.repeat_button.text() == "Start measurements"
            assert bar.state.text() == "Stopped" and not bar.progress.isVisible()
            assert f"{len(reads)} spectra saved" in bar.counts.text()
            assert bar.paths["raw"] == window.last_saved.raw
            assert bar.paths["summary"].is_file()
            window.reset_action.trigger()
            assert window.series_mode.currentData() == "count" and window.count.value() == 10
        folder = window.last_saved.raw.parent
        rows = summary_rows(folder)
        assert [int(row["sequence"]) for row in rows] == reads
        assert all(float(row["read_elapsed_s"]) > 0 for row in rows)
        assert all(float(row["start_to_start_s"]) > 0 for row in rows[1:])
        assert len(list(folder.glob("*_raw.csv"))) == len(reads)
        assert len(list(folder.glob("*_corrected_identity.csv"))) == len(reads)
        assert len(list((folder / "Details").glob("*.csv"))) == len(reads)
    finally:
        release.set()
        close_window(app, window)


@pytest.mark.parametrize("summary_failure", [False, True])
def test_disk_failure_stops_series_and_reports_committed_pairs(tmp_path, monkeypatch, summary_failure):
    app = QApplication.instance() or QApplication([])
    window = SpectrumWindow(tmp_path, "USB650")
    window.show()
    target = "_append_summary" if summary_failure else "save_spectrum_pair"
    real_write = getattr(recording, target)
    calls = []

    def fail_second(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise OSError("Test disk full")
        return real_write(*args, **kwargs)

    monkeypatch.setattr(recording, target, fail_second)
    try:
        until(app, lambda: window.plot.latest is not None)
        window.repeat_button.click()
        until(app, lambda: not window.capturing and bool(window.dialogs))
        assert "Test disk full" in next(iter(window.dialogs)).text()
        assert len(calls) == 2 and window.is_live
        folder = window.last_saved.raw.parent
        assert len(summary_rows(folder)) == 1
        saved = 2 if summary_failure else 1
        assert len(list(folder.glob("*_raw.csv"))) == saved
        assert f"{saved} saved" in window.capture_status.text()
        assert "Export error" in window.capture_status.text()
        bar = window.recording_bar
        assert bar.state.text() == "Recording error" and f"{saved} spectr" in bar.counts.text()
        assert not bar.links["summary"].isVisible()
        assert bar.paths["corrected"] == window.last_saved.corrected
    finally:
        close_window(app, window)


def test_recording_bar_tracks_committed_files_and_survives_live_view(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    opened = []
    monkeypatch.setattr(os, "startfile", opened.append, raising=False)
    window = SpectrumWindow(tmp_path, "Maya2000Pro")
    window.resize(900, 620)
    window.show()
    try:
        until(app, lambda: window.plot.latest is not None)
        bar = window.recording_bar
        assert not bar.isVisible()
        title = "A & B <test> " + "Long name " * 12
        window.title.setText(title)
        window.count.setValue(3)
        set_timing(window, "350 ms")
        window.repeat_button.click()
        assert bar.isVisible() and "Recording" in bar.state.text()
        assert bar.title.full_text == title.strip()
        assert not bar.dismiss.isVisible() and bar.progress.maximum() == 3
        until(app, lambda: bar.progress.value() == 1)
        assert "1 saved" in bar.counts.text()
        assert not bar.paths
        until(app, lambda: not window.capturing)
        files = window.last_saved
        folder = files.raw.parent
        assert "Saved" in bar.state.text() and "3 spectra" in bar.counts.text()
        assert bar.destination.toolTip() == str(folder)
        assert not bar.progress.isVisible()
        assert window.width() == 900 and bar.destination.width() > 250
        window.title.setText("New measurement")
        window.directory = tmp_path / "Changed"
        window.statusBar().clearMessage()
        assert bar.isVisible() and bar.title.full_text == title.strip()
        for key in ("folder", "raw", "corrected", "summary"):
            assert bar.links[key].isVisible()
            bar.links[key].click()
        assert opened == [folder, files.raw, files.corrected, folder / "Series_summary.csv"]
        assert all(path.exists() for path in opened)

        window.save_button.click()
        assert not bar.paths and not bar.links["summary"].isVisible()
        until(app, lambda: not window.capturing)
        assert bar.title.full_text == "New measurement" and "1 spectrum" in bar.counts.text()
        assert bar.paths["folder"] == window.directory
        assert not bar.links["summary"].isVisible()
        bar.links["corrected"].click()
        assert opened[-1] == window.last_saved.corrected and opened[-1] != files.corrected
        window.connect_button.click()
        until(app, lambda: window.info is None)
        assert bar.isVisible() and bar.paths["raw"].is_file()
        bar.dismiss.click()
        assert not bar.isVisible()
    finally:
        close_window(app, window)


def test_start_measurements_defaults_to_consecutive_saves(tmp_path):
    app = QApplication.instance() or QApplication([])
    window = SpectrumWindow(tmp_path, "USB650")
    window.show()
    try:
        until(app, lambda: window.plot.latest is not None)
        edit = next(action.menu() for action in window.menuBar().actions() if action.text() == "&Edit")
        assert window.timing_action in edit.actions()
        assert window.interval_s == 0 and window.timing_notice.isHidden()
        file_menu = next(a.menu() for a in window.menuBar().actions() if a.text() == "&File")
        assert not any("arm" in action.text().lower() for action in file_menu.actions())
        window.integration.setValue(20)
        window.repeat_button.click()
        assert window.capturing and not window.timing_action.isEnabled()
        until(app, lambda: not window.capturing)
        rows = summary_rows(window.last_saved.raw.parent)
        assert len(rows) == 10
        assert all(r["requested_duration_s"] == "" for r in rows)
        assert all(float(r["minimum_interval_s"]) == 0 and r["integration_time_us"] == "20000" for r in rows)
        set_timing(window, "1 s")
        assert window.interval_s == 1 and window.timing_notice.isVisible()
        set_timing(window, "0.01 s")
        set_timing(window, "3 s", cancel=True)
        assert window.interval_s == 1
        set_timing(window, "0 s")
        assert window.interval_s == 0 and window.timing_notice.isHidden()
        set_timing(window, "2 s")
        window.reset_action.trigger()
        assert window.interval_s == 0 and window.timing_notice.isHidden()
    finally:
        close_window(app, window)


def test_duration_mode_and_interval_from_pause(tmp_path):
    app = QApplication.instance() or QApplication([])
    window = SpectrumWindow(tmp_path, "USB650")
    window.show()
    try:
        until(app, lambda: window.plot.latest is not None)
        assert "/ 4,095" in window.peak_status.text()
        window.live_button.click()
        until(app, lambda: not window.is_live)
        window.count.setText("bad")
        window.series_mode.setCurrentText("Duration")
        assert window.duration.isVisible() and window.count.isHidden()
        for invalid in ("0", "-1 s", "25 h", "5 nm"):
            window.duration.setText(invalid)
            assert not window.repeat_button.isEnabled()
        enter_with_return(window.duration, "2 min")
        assert window.duration.value() == 120
        window.duration.setText("750 ms")
        window.averages.setValue(2)
        window.repeat_button.click()
        bar = window.recording_bar
        until(app, lambda: bar.remaining.isVisible() and bar.progress.value() > 0)
        assert "left" in bar.remaining.text() and bar.progress.maximum() == 1000
        assert not window.duration.isEnabled() and not window.series_mode.isEnabled()
        until(app, lambda: not window.capturing)
        assert not window.is_live and bar.state.text().endswith("Saved")
        assert not bar.clock.isActive() and bar.remaining.isHidden()
        rows = summary_rows(window.last_saved.raw.parent)
        assert len(rows) >= 2 and float(rows[0]["elapsed_s"]) == 0
        for row in rows:
            assert row["requested_count"] == "" and float(row["requested_duration_s"]) == 0.75
            assert float(row["elapsed_s"]) < 0.75 and row["scans_to_average"] == "2"
            assert float(row["minimum_interval_s"]) == 0
            assert float(row["raw_peak_percent"]) == pytest.approx(100 * float(row["raw_peak_counts"]) / 4095)

        set_timing(window, "10 s")
        window.duration.setText("0.3 s")
        window.repeat_button.click()
        until(app, lambda: not window.capturing, timeout=4)
        assert len(summary_rows(window.last_saved.raw.parent)) == 1
        window.duration.setText("1 h")
        window.repeat_button.click()
        until(app, lambda: bar.clock.isActive() and bar.files is not None)
        window.repeat_button.click()
        until(app, lambda: not window.capturing)
        assert not bar.clock.isActive() and bar.state.text() == "Stopped"
        window.reset_action.trigger()
        assert window.count.isVisible() and window.duration.isHidden() and window.interval_s == 0
    finally:
        close_window(app, window)


@pytest.mark.parametrize("fill_queue", [False, True])
def test_duration_in_flight_batch_and_slow_writer(tmp_path, monkeypatch, fill_queue):
    app = QApplication.instance() or QApplication([])
    window = SpectrumWindow(tmp_path, "Maya2000Pro")
    window.show()
    release = Event()
    original = recording.save_spectrum_pair

    def slow_export(*args, **kwargs):
        assert release.wait(10)
        return original(*args, **kwargs)

    monkeypatch.setattr(recording, "save_spectrum_pair", slow_export)
    try:
        until(app, lambda: window.plot.latest is not None)
        window.series_mode.setCurrentText("Duration")
        if fill_queue:
            window.duration.setValue(1.5)
        else:
            window.duration.setValue(0.1)
            window.averages.setValue(6)  # Simulated 40 ms per read, spans the deadline.
        window.repeat_button.click()
        bar = window.recording_bar
        if fill_queue:
            until(app, lambda: "Waiting for disk" in window.capture_status.text())
        until(app, lambda: bar.state.text() == "Finishing writes")
        assert window.capturing and not bar.clock.isActive()
        release.set()
        until(app, lambda: not window.capturing)
        rows = summary_rows(window.last_saved.raw.parent)
        if fill_queue:
            assert len(rows) == recording.Recording.capacity
        else:
            assert len(rows) == 1 and float(rows[0]["read_elapsed_s"]) >= 0.1
            assert rows[0]["scans_to_average"] == "6"
        assert bar.paths["summary"].is_file()
        assert window.is_live
    finally:
        release.set()
        close_window(app, window)
