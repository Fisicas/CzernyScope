import hashlib
import io
import json
import os
import threading
import time
from types import SimpleNamespace
from urllib.error import URLError
from urllib.request import Request

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QMainWindow, QPlainTextEdit, QPushButton

from spectrometer_app import updates


@pytest.fixture
def setup(tmp_path):
    app = QApplication.instance() or QApplication([])
    window = QMainWindow()
    window.capturing = False
    window.calibrating = False
    window.armed = None
    window.dialogs = set()
    settings = QSettings(str(tmp_path / "prefs.ini"), QSettings.Format.IniFormat)
    controller = updates.UpdateController(window, settings)
    window.show()
    try:
        yield app, window, settings, controller
    finally:
        controller.shutdown()
        window.close()
        app.processEvents()


def until(app, predicate):
    end = time.monotonic() + 3
    while time.monotonic() < end:
        app.processEvents()
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("Timed out waiting for the update controller")


def test_public_release_metadata_and_stable_versions(monkeypatch):
    payload = {
        "tag_name": "v0.10.1",
        "html_url": "https://github.com/Fisicas/czernyscope/releases/tag/v0.10.1",
        "body": "Changes",
    }

    def mock_urlopen(request, *, timeout):
        assert request.full_url == "https://api.github.com/repos/Fisicas/CzernyScope/releases/latest"
        assert request.get_header("Authorization") is None
        assert timeout == 6
        return io.BytesIO(json.dumps(payload).encode())

    monkeypatch.setattr(updates, "urlopen", mock_urlopen)
    result = updates.fetch_latest_release()
    assert result == updates.Release("0.10.1", "https://github.com/Fisicas/CzernyScope/releases/tag/v0.10.1", "Changes")
    assert result.newer_than("0.9.9")
    assert not result.newer_than("0.10.1")
    payload["draft"] = True
    assert updates.fetch_latest_release() is None
    payload["draft"] = False
    payload["prerelease"] = True
    assert updates.fetch_latest_release() is None
    payload["prerelease"] = False
    payload["tag_name"] = "v0.10.1-rc1"
    assert updates.fetch_latest_release() is None
    payload["tag_name"] = "v0.10.1"
    payload["html_url"] = "https://example.org/Fisicas/CzernyScope/releases/tag/v0.10.1"
    with pytest.raises(updates.UpdateCheckError, match="unexpected"):
        updates.fetch_latest_release()


def installer_metadata(version, data, *, digest=True, checksum=True):
    tag = f"v{version}"
    filename = f"CzernyScope-{version}-setup.exe"
    base = f"{updates.REPOSITORY_URL}/releases/download/{tag}"
    setup = {"name": filename, "browser_download_url": f"{base}/{filename}", "size": len(data)}
    if digest:
        setup["digest"] = f"sha256:{hashlib.sha256(data).hexdigest()}"
    assets = [setup]
    if checksum:
        assets.append({"name": f"{filename}.sha256", "browser_download_url": f"{base}/{filename}.sha256"})
    return {
        "tag_name": tag,
        "html_url": f"{updates.REPOSITORY_URL}/releases/tag/{tag}",
        "body": "Stable release",
        "assets": assets,
    }


@pytest.mark.parametrize("digest,checksum", [(True, False), (False, True), (True, True), (False, False)])
def test_only_canonical_release_installers_with_published_hash_are_offered(monkeypatch, digest, checksum):
    payload = installer_metadata("0.10.1", b"setup", digest=digest, checksum=checksum)
    monkeypatch.setattr(updates, "urlopen", lambda *a, **kw: io.BytesIO(json.dumps(payload).encode()))
    installer = updates.fetch_latest_release().installer
    if digest or checksum:
        assert installer.filename == "CzernyScope-0.10.1-setup.exe"
        assert installer.size == 5
        assert bool(installer.sha256) is digest
        assert bool(installer.checksum_url) is checksum
    else:
        assert installer is None
    payload["assets"][0]["browser_download_url"] = "https://example.org/CzernyScope-0.10.1-setup.exe"
    assert updates.fetch_latest_release().installer is None


@pytest.mark.parametrize("redirect", ["http://github.com/file", "https://example.org/setup.exe"])
def test_installer_redirects_require_https_and_a_github_host(redirect):
    with pytest.raises(updates.UpdateInstallError, match="unexpected address"):
        updates._AssetRedirect().redirect_request(
            Request(updates.REPOSITORY_URL), None, 302, "Found", {}, redirect,
        )


@pytest.mark.parametrize("damage", [None, "checksum", "content", "size"])
def test_installer_download_checks_exact_size_and_hash(tmp_path, monkeypatch, damage):
    setup = b"simulated Windows setup bytes"
    payload = installer_metadata("0.10.1", setup)
    asset = updates._release_installer(payload, payload["tag_name"])
    digest = "0" * 64 if damage == "checksum" else hashlib.sha256(setup).hexdigest()
    content = (b"!" + setup[1:] if damage == "content" else setup + b"!" if damage == "size" else setup)
    responses = {
        asset.checksum_url: f"{digest}  {asset.filename}\n".encode(),
        asset.url: content,
    }
    requests = []

    def mock_open(url, *, timeout):
        requests.append(url)
        return io.BytesIO(responses[url])

    folder = tmp_path / "update"

    def make_temp(*, prefix):
        folder.mkdir()
        return str(folder)

    monkeypatch.setattr(updates, "build_opener", lambda *handlers: SimpleNamespace(open=mock_open))
    monkeypatch.setattr(updates.tempfile, "mkdtemp", make_temp)
    cancelled = threading.Event()
    if damage:
        with pytest.raises(updates.UpdateInstallError, match="published"):
            updates.download_installer(asset, cancelled)
        assert not folder.exists()
    else:
        path = updates.download_installer(asset, cancelled)
        assert path.name == asset.filename
        assert path.read_bytes() == setup
        assert list(folder.iterdir()) == [path]
        updates._discard_installer(path)
        assert not folder.exists()
    assert requests == ([asset.checksum_url] if damage == "checksum" else [asset.checksum_url, asset.url])


def test_canceled_download_leaves_no_setup_file(monkeypatch):
    payload = installer_metadata("0.10.1", b"setup", checksum=False)
    asset = updates._release_installer(payload, payload["tag_name"])
    cancelled = threading.Event()

    class AbandonedResponse(io.BytesIO):
        def read1(self, size):
            cancelled.set()
            return super().read1(size)

    def unexpected_temp(*args, **kwargs):
        pytest.fail("A canceled download tried to create an executable")

    monkeypatch.setattr(updates, "build_opener", lambda *handlers: SimpleNamespace(
        open=lambda *args, **kwargs: AbandonedResponse(b"setup"),
    ))
    monkeypatch.setattr(updates.tempfile, "mkdtemp", unexpected_temp)
    assert updates.download_installer(asset, cancelled) is None


def test_detached_setup_has_its_own_environment_and_dll_directory(monkeypatch, tmp_path):
    path = tmp_path / "verified-setup.exe"
    calls = []
    process = SimpleNamespace(
        setProgram=lambda program: calls.append(("program", program)),
        setWorkingDirectory=lambda directory: calls.append(("cwd", directory)),
        setProcessEnvironment=lambda environment: calls.append(("reset", environment.value("PYINSTALLER_RESET_ENVIRONMENT"))),
        startDetached=lambda: calls.append("launch") or True,
    )
    monkeypatch.setattr(updates, "sys", SimpleNamespace(frozen=True, _MEIPASS="bundle"))
    monkeypatch.setattr(updates, "QProcess", lambda: process)
    monkeypatch.setattr(updates, "_set_dll_directory", lambda path: calls.append(("dll", path)))
    assert updates.launch_installer(path)
    assert calls == [
        ("program", str(path)), ("cwd", str(path.parent)), ("reset", "1"),
        ("dll", None), "launch", ("dll", "bundle"),
    ]


def test_daily_retry_and_quiet_offline_checks(setup, monkeypatch):
    app, window, settings, controller = setup
    calls = []
    window.statusBar().showMessage("Live status")

    def offline(*args, **kwargs):
        calls.append(threading.current_thread())
        raise URLError("fixture")

    monkeypatch.setattr(updates, "urlopen", offline)
    assert controller.automatic_action.isChecked()
    controller._check_scheduled()
    until(app, lambda: not controller.checking)
    assert calls and calls[0] is not threading.current_thread()
    assert controller.dialog is None
    assert window.statusBar().currentMessage() == "Live status"
    controller._check_scheduled()
    assert len(calls) == 1

    now = time.time()
    assert updates.check_due(now - updates.CHECK_INTERVAL_SECONDS, now)
    assert updates.check_due(now + 1, now)
    controller.automatic_action.trigger()
    assert settings.value("updates/automatic", type=bool) is False
    settings.setValue("updates/last_attempt", 0)
    controller._check_scheduled()
    assert len(calls) == 1

    controller.check_action.trigger()
    until(app, lambda: not controller.checking)
    assert controller.dialog is None
    assert "remains available offline" in window.statusBar().currentMessage()


def test_update_dialog_defers_and_respects_skip(setup, monkeypatch):
    app, window, settings, controller = setup
    release = updates.Release("99.0.0", f"{updates.REPOSITORY_URL}/releases/tag/v99.0.0", "<b>Plain notes</b>")
    monkeypatch.setattr(updates, "fetch_latest_release", lambda: release)
    opened = []
    monkeypatch.setattr(updates.QDesktopServices, "openUrl", lambda url: opened.append(url.toString()) or True)

    window.capturing = True
    controller._check_scheduled()
    until(app, lambda: controller.pending is not None)
    assert controller.dialog is None
    window.capturing = False
    window.calibrating = True
    controller._deliver()
    assert controller.dialog is None
    window.calibrating = False
    window.armed = object()
    controller._deliver()
    assert controller.dialog is None
    window.armed = None
    controller._deliver()
    assert controller.dialog is not None and not controller.dialog.isModal()
    assert controller.dialog.findChild(QPlainTextEdit).toPlainText() == "<b>Plain notes</b>"
    next(button for button in controller.dialog.findChildren(QPushButton)
         if button.text() == "Skip this version").click()
    assert settings.value("updates/skipped_version") == release.version
    settings.setValue("updates/last_attempt", 0)
    controller._check_scheduled()
    until(app, lambda: not controller.checking)
    assert controller.dialog is None and opened == []

    controller.check_action.trigger()
    until(app, lambda: controller.dialog is not None)
    next(button for button in controller.dialog.findChildren(QPushButton)
         if button.text() == "View release…").click()
    assert opened == [release.page_url]


@pytest.mark.parametrize("outcome", ["started", "busy", "launch_error", "later"])
def test_install_requires_click_and_keeps_active_work_safe(setup, monkeypatch, tmp_path, outcome):
    app, window, settings, controller = setup
    payload = installer_metadata("99.0.0", b"setup")
    asset = updates._release_installer(payload, payload["tag_name"])
    release = updates.Release("99.0.0", payload["html_url"], payload["body"], asset)
    monkeypatch.setattr(updates, "sys", SimpleNamespace(platform="win32"))
    folder = tmp_path / "verified"
    folder.mkdir()
    path = folder / asset.filename
    path.write_bytes(b"setup")
    download_started = threading.Event()
    return_download = threading.Event()
    launched = []

    def download(requested, cancelled):
        assert requested == asset
        download_started.set()
        assert return_download.wait(3)
        return path

    monkeypatch.setattr(updates, "download_installer", download)
    monkeypatch.setattr(updates, "launch_installer",
                        lambda installer: launched.append(installer) or outcome != "launch_error")
    controller._show_release(release)
    app.processEvents()
    assert window.isVisible() and not download_started.is_set() and not launched
    window.connecting = True
    controller.install_button.click()
    assert not download_started.is_set()
    assert "Finish the active work" in controller.hint.text()
    window.connecting = False
    controller.install_button.click()
    until(app, download_started.is_set)
    assert not controller.install_button.isEnabled() and "Downloading" in controller.hint.text()
    if outcome == "busy":
        window.capturing = True
    if outcome == "later":
        cancel_event = controller.install_cancel
        next(button for button in controller.dialog.findChildren(QPushButton) if button.text() == "Later").click()
        assert cancel_event.is_set()
    return_download.set()
    until(app, lambda: controller.install_cancel is None)
    if outcome == "started":
        assert launched == [path]
        assert not window.isVisible()
    else:
        until(app, lambda: not folder.exists())
        assert window.isVisible()
        assert launched == ([path] if outcome == "launch_error" else [])
        if outcome == "busy":
            assert "busy" in controller.hint.text()
        if outcome == "launch_error":
            assert "Could not start" in controller.hint.text() and controller.install_button.isEnabled()
        if outcome == "later":
            assert controller.dialog is None
