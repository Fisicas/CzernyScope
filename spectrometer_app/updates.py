"""Check the stable release channel and offer a verified Windows installer."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

from PySide6.QtCore import QObject, QProcess, QProcessEnvironment, QSettings, QTimer, Qt, QUrl, Signal, Slot
from PySide6.QtGui import QAction, QDesktopServices
from PySide6.QtWidgets import QApplication, QDialog, QDialogButtonBox, QLabel, QPlainTextEdit, QVBoxLayout

from . import APP_NAME, __version__


REPOSITORY_URL = "https://github.com/Fisicas/CzernyScope"
RELEASE_API = "https://api.github.com/repos/Fisicas/CzernyScope/releases/latest"
CHECK_INTERVAL_SECONDS = 24 * 60 * 60
MAX_RESPONSE_BYTES = 1024 * 1024
MAX_INSTALLER_BYTES = 512 * 1024 * 1024
MAX_CHECKSUM_BYTES = 1024
DOWNLOAD_CHUNK_BYTES = 256 * 1024
ASSET_HOSTS = {"github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com"}
_STABLE_VERSION = re.compile(r"v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
_SHA256 = re.compile(r"[0-9a-f]{64}", re.IGNORECASE | re.ASCII)


class UpdateCheckError(RuntimeError):
    """A check could not determine the latest stable release."""


class UpdateInstallError(RuntimeError):
    """The installer could not be verified, downloaded, or started."""


def stable_version(value: str) -> tuple[int, int, int]:
    match = _STABLE_VERSION.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise ValueError("Expected a stable major.minor.patch version.")
    return tuple(int(part) for part in match.groups())


def check_due(last_attempt, now: float) -> bool:
    try:
        elapsed = now - float(last_attempt)
    except (TypeError, ValueError, OverflowError):
        return True
    return not 0 <= elapsed < CHECK_INTERVAL_SECONDS


@dataclass(frozen=True)
class InstallerAsset:
    filename: str
    url: str
    size: int
    sha256: str | None
    checksum_url: str | None


@dataclass(frozen=True)
class Release:
    version: str
    page_url: str
    notes: str
    installer: InstallerAsset | None = None

    def newer_than(self, installed: str = __version__) -> bool:
        return stable_version(self.version) > stable_version(installed)


def _release_installer(metadata: dict, tag: str) -> InstallerAsset | None:
    assets = metadata.get("assets")
    if not isinstance(assets, list):
        return None
    base = f"{REPOSITORY_URL}/releases/download/{tag}"
    filename = f"{APP_NAME}-{tag.removeprefix('v')}-setup.exe"
    canonical = {
        asset["name"]: asset for asset in assets
        if isinstance(asset, dict) and asset.get("name") in (filename, f"{filename}.sha256")
        and asset.get("browser_download_url") == f"{base}/{asset['name']}"
        and asset.get("state", "uploaded") == "uploaded"
    }
    setup = canonical.get(filename)
    if setup is None or type(setup.get("size")) is not int or not 0 < setup["size"] <= MAX_INSTALLER_BYTES:
        return None
    digest = setup.get("digest")
    if digest is not None:
        if not isinstance(digest, str) or not digest.startswith("sha256:") or not _SHA256.fullmatch(digest[7:]):
            return None
        digest = digest[7:].lower()
    checksum = canonical.get(f"{filename}.sha256")
    checksum_url = checksum["browser_download_url"] if checksum else None
    if digest is None and checksum_url is None:
        return None
    return InstallerAsset(filename, setup["browser_download_url"], setup["size"], digest, checksum_url)


def fetch_latest_release(timeout: float = 6.0) -> Release | None:
    """Read bounded metadata from the public GitHub release endpoint."""
    request = Request(RELEASE_API, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": f"{APP_NAME}/{__version__}",
        "X-GitHub-Api-Version": "2022-11-28",
    })
    try:
        with urlopen(request, timeout=timeout) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except HTTPError as error:
        if error.code == 404:
            message = "No published stable CzernyScope release was found."
        elif error.code in (403, 429):
            message = "GitHub refused or rate-limited the update check. Try again later."
        else:
            message = f"GitHub returned HTTP {error.code}. Try again later."
        raise UpdateCheckError(message) from None
    except (URLError, OSError):
        raise UpdateCheckError("Could not reach GitHub. CzernyScope remains available offline.") from None
    if len(raw) > MAX_RESPONSE_BYTES:
        raise UpdateCheckError("GitHub returned an oversized release response.")
    try:
        metadata = json.loads(raw)
    except (UnicodeError, ValueError):
        raise UpdateCheckError("GitHub returned invalid release information.") from None
    if not isinstance(metadata, dict):
        raise UpdateCheckError("GitHub returned invalid release information.")
    if metadata.get("draft") or metadata.get("prerelease"):
        return None
    tag = metadata.get("tag_name")
    try:
        stable_version(tag)
    except ValueError:
        return None
    canonical_url = f"{REPOSITORY_URL}/releases/tag/{tag}"
    reported_url = metadata.get("html_url")
    if not isinstance(reported_url, str) or reported_url.casefold() != canonical_url.casefold():
        raise UpdateCheckError("GitHub returned an unexpected release address.")
    notes = metadata.get("body")
    if notes is not None and not isinstance(notes, str):
        raise UpdateCheckError("GitHub returned invalid release notes.")
    return Release(tag.removeprefix("v"), canonical_url, notes or "No release notes were provided.",
                   _release_installer(metadata, tag))


class _AssetRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        address = urlsplit(newurl)
        if (address.scheme != "https" or address.hostname not in ASSET_HOSTS
                or address.port not in (None, 443) or address.username is not None):
            raise UpdateInstallError("GitHub redirected the installer to an unexpected address.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _installer_digest(asset: InstallerAsset, opener, timeout: float) -> str:
    if asset.checksum_url is None:
        if asset.sha256 is None:
            raise UpdateInstallError("This release has no published installer checksum.")
        return asset.sha256
    with opener.open(asset.checksum_url, timeout=timeout) as response:
        raw = response.read(MAX_CHECKSUM_BYTES + 1)
    try:
        fields = raw.decode("ascii").split()
    except UnicodeDecodeError:
        fields = []
    if (len(raw) > MAX_CHECKSUM_BYTES or len(fields) != 2 or not _SHA256.fullmatch(fields[0])
            or fields[1].removeprefix("*") != asset.filename):
        raise UpdateInstallError("GitHub returned an invalid installer checksum.")
    digest = fields[0].lower()
    if asset.sha256 is not None and asset.sha256 != digest:
        raise UpdateInstallError("The published installer checksums disagree.")
    return digest


def _discard_installer(path: Path):
    try:
        path.unlink(missing_ok=True)
        path.parent.rmdir()
    except OSError:
        pass  # Best effort if another process is reading the temporary file.


def download_installer(asset: InstallerAsset, cancelled: threading.Event, timeout: float = 15.0) -> Path | None:
    """Download the installer into an isolated temporary folder and validate its bytes."""
    if cancelled.is_set():
        return None
    opener = build_opener(_AssetRedirect())
    partial = None
    try:
        expected = _installer_digest(asset, opener, timeout)
        if cancelled.is_set():
            return None
        received, digest = 0, hashlib.sha256()
        # The OS closes the temporary stream if CzernyScope exits during a download.
        with tempfile.TemporaryFile() as stream:
            with opener.open(asset.url, timeout=timeout) as response:
                while not cancelled.is_set():
                    block = response.read1(DOWNLOAD_CHUNK_BYTES)
                    if not block:
                        break
                    received += len(block)
                    if received > asset.size:
                        raise UpdateInstallError("The installer download exceeds the published file size.")
                    stream.write(block)
                    digest.update(block)
            if cancelled.is_set():
                return None
            if received != asset.size or digest.hexdigest() != expected:
                raise UpdateInstallError("The installer download did not match the published size or SHA-256.")
            folder = Path(tempfile.mkdtemp(prefix="CzernyScope-update-"))
            partial = folder / f"{asset.filename}.part"
            stream.seek(0)
            with partial.open("xb") as installer:
                shutil.copyfileobj(stream, installer, length=DOWNLOAD_CHUNK_BYTES)
            if cancelled.is_set():
                return None
            verified = folder / asset.filename
            partial.replace(verified)
            return verified
    except (URLError, OSError) as exc:
        raise UpdateInstallError("Could not download the installer. Try again or open the release page.") from exc
    finally:
        if partial is not None:
            _discard_installer(partial)


def _set_dll_directory(path: str | None):
    from ctypes import WinDLL, WinError, get_last_error
    from ctypes.wintypes import BOOL, LPCWSTR

    setter = WinDLL("kernel32", use_last_error=True).SetDllDirectoryW
    setter.argtypes = [LPCWSTR]
    setter.restype = BOOL
    if not setter(path):
        raise WinError(get_last_error())


def launch_installer(path: Path) -> bool:
    process = QProcess()
    process.setProgram(str(path))
    process.setWorkingDirectory(str(path.parent))
    environment = QProcessEnvironment.systemEnvironment()
    # Setup may offer to restart the app after replacing the old frozen bundle.
    environment.insert("PYINSTALLER_RESET_ENVIRONMENT", "1")
    process.setProcessEnvironment(environment)
    bundle_directory = getattr(sys, "_MEIPASS", None) if getattr(sys, "frozen", False) else None
    if not bundle_directory:
        return process.startDetached()
    # Do not give the native installer the frozen application's DLL directory.
    _set_dll_directory(None)
    try:
        return process.startDetached()
    finally:
        _set_dll_directory(bundle_directory)


class UpdateController(QObject):
    completed = Signal(object, str, bool)
    install_completed = Signal(object, object, str)

    def __init__(self, window, settings=None):
        super().__init__(window)
        self.window = window
        self.settings = settings if settings is not None else QSettings(APP_NAME, APP_NAME)
        self.closed = False
        self.checking = False
        self.pending = None
        self.dialog = None
        self.completed.connect(self._completed)
        self.install_completed.connect(self._install_completed)
        self.install_cancel = None
        self.install_button = None
        self.hint = None

        self.check_action = QAction("Check for updates…", self)
        self.check_action.triggered.connect(lambda: self.check(manual=True))
        self.automatic_action = QAction("Check for updates automatically", self)
        self.automatic_action.setCheckable(True)
        self.automatic_action.setChecked(self.settings.value("updates/automatic", True, type=bool))
        self.automatic_action.toggled.connect(self._set_automatic)

        # A workstation can keep the application open across several days.
        self.schedule = QTimer(self)
        self.schedule.setInterval(60 * 60 * 1000)
        self.schedule.timeout.connect(self._check_scheduled)
        self.retry = QTimer(self)
        self.retry.setInterval(1000)
        self.retry.timeout.connect(self._deliver)

    def start(self):
        self.schedule.start()
        QTimer.singleShot(1500, self, self._check_scheduled)

    def _set_automatic(self, enabled):
        self.settings.setValue("updates/automatic", enabled)
        self.settings.sync()
        if enabled and self.schedule.isActive():
            self._check_scheduled()

    def _check_scheduled(self):
        if check_due(self.settings.value("updates/last_attempt"), time.time()):
            self.check()

    def check(self, *, manual=False):
        if self.closed or self.checking or self.pending is not None or self.dialog is not None:
            return
        if not manual and not self.automatic_action.isChecked():
            return
        self.checking = True
        self.check_action.setEnabled(False)
        self.settings.setValue("updates/last_attempt", time.time())
        self.settings.sync()
        if manual and not self._busy():
            self.window.statusBar().showMessage("Checking for a stable CzernyScope release…")

        def work():
            release, error = None, ""
            try:
                release = fetch_latest_release()
            except UpdateCheckError as exc:
                error = str(exc)
            except Exception:
                error = "The update check failed. Try again later."
            try:
                self.completed.emit(release, error, manual)
            except RuntimeError:
                pass  # The window may have closed during the network request.

        threading.Thread(target=work, name="CzernyScope-update-check", daemon=True).start()

    @Slot(object, str, bool)
    def _completed(self, release, error, manual):
        self.checking = False
        if self.closed:
            return
        newer = release is not None and release.newer_than()
        if not manual and (not newer or not self.automatic_action.isChecked()
                           or self.settings.value("updates/skipped_version") == release.version):
            self.check_action.setEnabled(True)
            return
        self.pending = (release if newer else None, error, manual)
        self._deliver()

    def _busy(self):
        return self._acquisition_busy() or bool(self.window.dialogs) or QApplication.activeModalWidget() is not None

    def _acquisition_busy(self):
        return (self.window.capturing or self.window.calibrating or self.window.armed is not None
                or getattr(self.window, "connecting", False) or getattr(self.window, "closing", False))

    def _deliver(self):
        if self.closed or self.pending is None:
            return
        if self._busy():
            if not self.retry.isActive():
                self.retry.start()
            return
        self.retry.stop()
        release, error, manual = self.pending
        self.pending = None
        if not manual and not self.automatic_action.isChecked():
            self.check_action.setEnabled(True)
            return
        if release is None:
            self.window.statusBar().showMessage(error or "No newer stable CzernyScope release is available.", 12000)
            self.check_action.setEnabled(True)
            return
        self._show_release(release)

    def _show_release(self, release):
        dialog = QDialog(self.window)
        self.dialog = dialog
        self.window.dialogs.add(dialog)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.setWindowTitle("CzernyScope update available")
        dialog.resize(520, 360)
        layout = QVBoxLayout(dialog)
        title = QLabel(f"CzernyScope {release.version} is available. You have {__version__}.")
        title.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(title)
        notes = QPlainTextEdit()
        notes.setReadOnly(True)
        notes.setPlainText(release.notes)
        layout.addWidget(notes, 1)
        can_install = sys.platform == "win32" and release.installer is not None
        hint = QLabel(
            "Install update downloads and verifies Windows Setup, then closes CzernyScope."
            if can_install else "View release opens GitHub in your browser."
        )
        self.hint = hint
        hint.setTextFormat(Qt.TextFormat.PlainText)
        hint.setWordWrap(True)
        layout.addWidget(hint)
        buttons = QDialogButtonBox()
        if can_install:
            self.install_button = buttons.addButton("Install update…", QDialogButtonBox.ButtonRole.ActionRole)
            self.install_button.clicked.connect(lambda: self._begin_install(release.installer))
        view = buttons.addButton("View release…", QDialogButtonBox.ButtonRole.AcceptRole)
        later = buttons.addButton("Later", QDialogButtonBox.ButtonRole.RejectRole)
        later.setDefault(True)
        skip = buttons.addButton("Skip this version", QDialogButtonBox.ButtonRole.ActionRole)
        layout.addWidget(buttons)

        def open_page():
            if QDesktopServices.openUrl(QUrl(release.page_url)):
                dialog.accept()
            else:
                self.window.statusBar().showMessage("Could not open the release page in your browser.", 12000)

        def skip_version():
            self.settings.setValue("updates/skipped_version", release.version)
            self.settings.sync()
            dialog.reject()

        def finished(_result):
            self._cancel_install()
            self.window.dialogs.discard(dialog)
            self.dialog = None
            self.install_button = self.hint = None
            if not self.closed:
                self.check_action.setEnabled(True)

        view.clicked.connect(open_page)
        later.clicked.connect(dialog.reject)
        skip.clicked.connect(skip_version)
        dialog.finished.connect(finished)
        dialog.show()

    def _begin_install(self, asset: InstallerAsset):
        if self.closed or self.install_cancel is not None:
            return
        if self._acquisition_busy() or self.window.dialogs.difference((self.dialog,)):
            self.hint.setText("Finish the active work in CzernyScope before installing an update.")
            return
        cancelled = self.install_cancel = threading.Event()
        self.install_button.setEnabled(False)
        self.hint.setText("Downloading and verifying Windows Setup. Choose Later to cancel the download.")

        def work():
            path, error = None, ""
            try:
                path = download_installer(asset, cancelled)
            except UpdateInstallError as exc:
                error = str(exc)
            except Exception:
                error = "The installer could not be prepared. Try again or open the release page."
            if cancelled.is_set():
                if path is not None:
                    _discard_installer(path)
                return
            try:
                self.install_completed.emit(cancelled, path, error)
            except RuntimeError:
                if path is not None:
                    _discard_installer(path)

        threading.Thread(target=work, name="CzernyScope-update-download", daemon=True).start()

    @Slot(object, object, str)
    def _install_completed(self, cancelled, path, error):
        if self.closed or self.install_cancel is not cancelled:
            if path is not None:
                _discard_installer(path)
            return
        self.install_cancel = None
        self.install_button.setEnabled(True)
        if error or path is None:
            self.hint.setText(error or "The installer download was canceled.")
            return
        if (self._acquisition_busy() or self.window.dialogs.difference((self.dialog,))
                or QApplication.activeModalWidget() is not None):
            _discard_installer(path)
            self.hint.setText("CzernyScope is busy. Finish the active work and try the update again.")
            return
        try:
            started = launch_installer(path)
        except (RuntimeError, OSError):
            started = False
        if not started:
            _discard_installer(path)
            self.hint.setText("Could not start Windows Setup. Try again or open the release page.")
            return
        self.dialog.accept()
        self.window.close()

    def _cancel_install(self):
        if self.install_cancel is not None:
            self.install_cancel.set()
            self.install_cancel = None

    def shutdown(self):
        self.closed = True
        self._cancel_install()
        self.schedule.stop()
        self.retry.stop()
        self.pending = None
        if self.dialog is not None:
            self.dialog.reject()
