"""Ordered, bounded exports. Only the writer thread touches the run folder."""

from __future__ import annotations

import csv
import math
import os
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import timezone
from pathlib import Path
from typing import Literal

from .core import Frame, RepeatSchedule, SpectrumFiles, _iso_utc, export_slug, save_spectrum_pair


@dataclass(frozen=True)
class Capture:
    directory: Path
    title: str
    count: int | None
    interval_s: float = 0.0
    interpolate_pixels: bool = False
    scans_to_average: int = 1
    duration_s: float | None = None

    def __post_init__(self):
        if self.duration_s is not None:
            if self.count is not None or not math.isfinite(self.duration_s) or self.duration_s <= 0:
                raise ValueError("A duration requires positive finite seconds and no count limit.")

    @property
    def series(self):
        return self.count != 1


@dataclass(frozen=True)
class CaptureUpdate:
    status: str
    phase: Literal["recording", "finishing", "saved", "stopped", "failed"] = "recording"
    acquired: int = 0
    saved: int = 0
    deadline: float | None = None

    @property
    def active(self):
        return self.phase in ("recording", "finishing")


def _append_summary(directory, row):
    with (directory / "Series_summary.csv").open("a", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=row.keys())
        if row["sequence"] == 1:
            writer.writeheader()
        writer.writerow(row)
        stream.flush()
        os.fsync(stream.fileno())


@dataclass(frozen=True)
class WriteResult:
    files: SpectrumFiles | None
    error: str = ""


class Recording:
    """Submit only from the acquisition thread. Poll between reads and join on exit."""

    capacity = 8

    def __init__(self, capture: Capture):
        self.capture = capture
        self.schedule = RepeatSchedule(capture.count, capture.interval_s)
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="spectrum-export")
        self._pending = deque()
        self.saved = 0
        self.error = ""
        self.first_start = self.last_start = None
        self.deadline = None
        # Only the serial writer reads or sets these fields.
        self._directory = capture.directory
        self._failed = False

    @property
    def pending(self):
        return len(self._pending)

    @property
    def full(self):
        return self.pending >= self.capacity

    def expired(self, now: float) -> bool:
        return self.deadline is not None and now >= self.deadline

    def allow_start(self, started: float) -> bool:
        """Anchor the time window to the first host read, excluding setup and preview."""
        if self.deadline is None and self.capture.duration_s is not None:
            self.deadline = started + self.capture.duration_s
        return not self.expired(started)

    def submit(self, frame: Frame):
        if self.full or self.error:
            raise RuntimeError("Recording cannot accept another spectrum.")
        schedule = self.schedule
        due = schedule.next_due_monotonic if schedule.interval_s else None
        nominal = schedule.scheduled_offset_s if schedule.interval_s else None
        started = frame.started_monotonic
        schedule.record_acquired(started)
        if self.first_start is None:
            self.first_start = started
        spacing = None if self.last_start is None else started - self.last_start
        self.last_start = started
        self._pending.append(self._executor.submit(
            self._write, frame, schedule.acquired, nominal, due, started - self.first_start, spacing,
        ))

    def _write(self, frame, sequence, nominal, due, elapsed, spacing):
        if self._failed:
            return WriteResult(None)
        options = self.capture
        run_id = self.schedule.run_id
        files = None
        try:
            if options.series and sequence == 1:
                stamp = frame.started_at.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                name = f"{stamp}_{export_slug(options.title)[:24]}_{run_id[:8]}"
                self._directory = options.directory / name
                self._directory.mkdir(parents=True, exist_ok=False)
            files = save_spectrum_pair(
                frame, self._directory, options.title, interpolate_pixels=options.interpolate_pixels,
                run_id=run_id, sequence=sequence, scheduled_offset_s=nominal,
                scheduled_monotonic=due, run_started_monotonic=self.schedule.start_monotonic,
            )
            if options.series:
                _append_summary(self._directory, {
                    "run_id": run_id, "sequence": sequence,
                    "raw_file": files.raw.name, "corrected_file": files.corrected.name,
                    "details_file": files.details.relative_to(self._directory).as_posix(),
                    "read_started_utc": _iso_utc(frame.started_at),
                    "read_finished_utc": _iso_utc(frame.acquired_at),
                    "elapsed_s": elapsed, "start_to_start_s": spacing,
                    "read_elapsed_s": frame.acquired_monotonic - frame.started_monotonic,
                    "requested_count": options.count, "minimum_interval_s": options.interval_s,
                    "instrument_serial": frame.info.serial, "detector_max_counts": frame.info.max_counts,
                    "dark_profile_id": frame.dark_record.profile_id if frame.dark_record is not None else None,
                    "integration_time_us": frame.integration_us, "scans_to_average": frame.scans_to_average,
                    "dark_subtracted": frame.corrected_counts is not None,
                    "pixel_interpolation_requested": options.interpolate_pixels,
                    "raw_saturated_pixels": frame.saturated_pixels,
                    "raw_saturated_scans": frame.saturated_scans,
                    "raw_peak_counts": frame.raw_peak_counts,
                    "raw_peak_percent": frame.raw_peak_percent,
                    "requested_duration_s": options.duration_s,
                })
            return WriteResult(files)
        except Exception as exc:
            self._failed = True
            role = "Pair saved but Series_summary.csv incomplete" if files else "Export failed"
            return WriteResult(files, f"{role} at spectrum {sequence} in {self._directory}: {exc}")

    def collect(self):
        while self._pending and self._pending[0].done():
            result = self._pending.popleft().result()
            if result.error:
                self.error = result.error
            if result.files is not None:
                self.saved += 1
                yield result.files

    def finish(self):
        self._executor.shutdown(wait=True)
        return self.collect()

    def update(self, phase="recording", prefix=""):
        status = self.progress(completed=phase == "saved")
        if prefix:
            status = f"{prefix} · {status}"
        return CaptureUpdate(status, phase, self.schedule.acquired, self.saved, self.deadline)

    def progress(self, *, completed=False):
        n = self.schedule.acquired
        target = "" if self.capture.count is None else f"/{self.capture.count}"
        status = (f"Saved {self.saved} · {self.capture.title}" if completed
                  else f"{n}{target} acquired · {self.saved} saved")
        if self.pending:
            status += f" · {self.pending} pending"
        if n > 1 and self.last_start > self.first_start:
            mean = (self.last_start - self.first_start) / (n - 1)
            status += f" · {1 / mean:.2f} spectra/s · mean {mean * 1000:.2f} ms"
        return status
