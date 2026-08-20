"""
polar_ecg.py

Minimal library to connect via Bluetooth LE to a Polar H10 and receive
the raw ECG stream using the PMD (Polar Measurement Data) protocol.

PMD UUID references (documented in the Polar BLE SDK, proprietary
"Polar Measurement Data" service):
  - PMD service:         fb005c80-02e7-f387-1cad-8acd2d8df0c8
  - PMD control point:   fb005c81-02e7-f387-1cad-8acd2d8df0c8
  - PMD data:             fb005c82-02e7-f387-1cad-8acd2d8df0c8

The ECG start command used below requires: measurement type ECG (0x00),
sampling frequency 130 Hz, resolution 14 bit -- these are the only
parameters supported by the Polar H10 for ECG.

Dependencies: bleak (pip install bleak)
"""

from __future__ import annotations

import asyncio
import io
import os
import struct
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, List, Optional

import numpy as np
from bleak import BleakClient, BleakScanner

PMD_SERVICE_UUID = "fb005c80-02e7-f387-1cad-8acd2d8df0c8"
PMD_CONTROL_UUID = "fb005c81-02e7-f387-1cad-8acd2d8df0c8"
PMD_DATA_UUID = "fb005c82-02e7-f387-1cad-8acd2d8df0c8"

# Fixed frequency of the Polar H10 ECG stream.
ECG_SAMPLING_FREQ_HZ = 130

# "Start measurement" command: [OP=2 START][measurement type=ECG]
# [setting id=SAMPLE_RATE][setting len=1][value=130 (0x0082 LE)]
# [setting id=RESOLUTION][setting len=1][value=14 (0x000E LE)]
ECG_START_CMD = bytearray(
    [0x02, 0x00, 0x00, 0x01, 0x82, 0x00, 0x01, 0x01, 0x0E, 0x00]
)
# "Stop measurement" command: [OP=3 STOP][measurement type=ECG]
ECG_STOP_CMD = bytearray([0x03, 0x00])


@dataclass
class ECGSample:
    """A single ECG sample."""

    host_timestamp: float  # time.time() on the host, for alignment/debug
    device_timestamp_ns: int  # sensor timestamp (Polar epoch, ns)
    microvolts: int  # ECG value in microvolts


def build_ecg_npz_payload_from_values(
    values: List[int],
    datetime_acquisition: str,
    frequency: int = ECG_SAMPLING_FREQ_HZ,
) -> dict:
    """
    Like build_ecg_npz_payload, but starts directly from a list of integers
    (microvolts) instead of ECGSample objects: uses much less memory for
    long recordings, since it doesn't need to keep a Python object
    (with its overhead) alive for every sample.
    """
    if not values:
        raise ValueError("No samples to save.")
    ecg = np.asarray(values, dtype=np.int32)
    return {
        "ecg": ecg,
        "datetime_acquisition": datetime_acquisition,
        "frequency": frequency,
    }


def build_ecg_npz_payload(samples: List[ECGSample]) -> dict:
    """
    Builds the dict to save to .npz, assuming 'samples' is a continuous
    stream sampled at ECG_SAMPLING_FREQ_HZ (no per-sample timestamp
    saved: only the acquisition start instant + frequency).

    Keys:
        'ecg'                  -> np.ndarray int32, values in microvolts
        'datetime_acquisition' -> ISO 8601 string of the first sample's instant
        'frequency'            -> sampling frequency in Hz (130)
    """
    if not samples:
        raise ValueError("No samples to save.")
    datetime_acquisition = datetime.fromtimestamp(samples[0].host_timestamp).isoformat()
    return build_ecg_npz_payload_from_values(
        [s.microvolts for s in samples], datetime_acquisition
    )


def _atomic_savez_compressed(path: str, payload: dict) -> None:
    """
    Writes the .npz to a temporary file in the same folder and then
    renames it over the final path (os.replace is atomic on the same
    filesystem). This way, if the process is interrupted mid-write
    (periodic checkpoint during a long recording), the previous
    file stays intact instead of ending up with a truncated/corrupted .npz.

    Note: np.savez_compressed appends '.npz' to the filename on its own
    if it doesn't already have it -- that's why the temp name below
    must explicitly end in '.npz', otherwise a file would be written
    with an unexpectedly appended '.npz' and the subsequent os.replace
    would fail because it looks for the name without that extension.
    """
    tmp_path = f"{path}.tmp-{os.getpid()}.npz"
    np.savez_compressed(tmp_path, **payload)
    os.replace(tmp_path, path)


def save_ecg_npz_from_values(
    values: List[int],
    datetime_acquisition: str,
    path: str,
    frequency: int = ECG_SAMPLING_FREQ_HZ,
) -> None:
    """Saves 'values' (list of integers in microvolts) as .npz, atomically."""
    payload = build_ecg_npz_payload_from_values(values, datetime_acquisition, frequency)
    _atomic_savez_compressed(path, payload)


def save_ecg_npz(samples: List[ECGSample], path: str) -> None:
    """Saves 'samples' as compressed .npz at the given path (atomic write)."""
    payload = build_ecg_npz_payload(samples)
    _atomic_savez_compressed(path, payload)


def ecg_npz_bytes(samples: List[ECGSample]) -> bytes:
    """Like save_ecg_npz, but returns the bytes in memory (for UI download)."""
    payload = build_ecg_npz_payload(samples)
    buf = io.BytesIO()
    np.savez_compressed(buf, **payload)
    return buf.getvalue()


class PolarH10ECGStreamer:
    """
    Manages the BLE connection and ECG streaming in a dedicated thread
    with its own asyncio event loop, so it can be used from
    synchronous code (CLI script, Streamlit app) without handling asyncio by hand.
    """

    def __init__(
        self,
        device_name_prefix: str = "Polar H10",
        address: Optional[str] = None,
        on_sample: Optional[Callable[[ECGSample], None]] = None,
        buffer_seconds: float = 6.0,
        stall_timeout: float = 15.0,
    ):
        """
        device_name_prefix: used for auto-discovery if 'address' is not given.
        address: BLE address (MAC on Windows/Linux, UUID on macOS) known in advance.
        on_sample: optional callback (called from the BLE thread) for every sample
            received, in addition to the underlying internal buffering.
        buffer_seconds: how many seconds of recent samples to keep in 'self.buffer'
            for live display (sliding window).
        stall_timeout: seconds without new samples beyond which the stream is
            considered stalled and the connection is forcibly closed (needed because
            on macOS CoreBluetooth sometimes keeps reporting the device as
            connected even when BLE notifications have effectively stopped, without
            raising any exception: without this check the script would remain
            "streaming" forever without receiving or saving anything).

        Note: 'self.buffer' and 'self.recording' are plain attributes of this
        object (not st.session_state) precisely because the BLE callback runs in a
        separate thread without access to Streamlit's session context.
        The streamer object should be kept in session_state, but the data should be read
        directly from these attributes.
        """
        self.device_name_prefix = device_name_prefix
        self.address = address
        self.on_sample = on_sample
        self.stall_timeout = stall_timeout
        self._last_sample_at: Optional[float] = None

        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()

        self.connected = False
        self.streaming = False
        self.last_error: Optional[str] = None
        self.device_name: Optional[str] = None
        self.device_address: Optional[str] = None

        # Thread-safe storage (single append, protected by the GIL) for the UI.
        self.buffer: "deque[ECGSample]" = deque(
            maxlen=int(buffer_seconds * ECG_SAMPLING_FREQ_HZ)
        )
        self.recording: List[ECGSample] = []
        self.record_enabled = False

    # ---------------- discovery ----------------
    async def _resolve_device(self):
        if self.address:
            return self.address
        devices = await BleakScanner.discover(timeout=8.0)
        for d in devices:
            if d.name and self.device_name_prefix in d.name:
                return d.address
        return None

    # ---------------- PMD parsing ----------------
    def _handle_pmd_data(self, _handle, data: bytearray):
        # PMD frame: [measurement type][device timestamp (8B, uint64 LE ns)]
        # [frame type][payload]
        if len(data) < 10:
            return
        measurement_type = data[0]
        if measurement_type != 0x00:  # 0x00 = ECG
            return

        device_ts_ns = struct.unpack("<Q", data[1:9])[0]
        frame_type = data[9]
        payload = data[10:]

        if frame_type != 0x00:
            # 0x00 = raw 24-bit samples; other frame types (compressed) are
            # not handled by this minimal script.
            return

        self._last_sample_at = time.time()

        # The Polar H10 sends ECG samples grouped in batches (typically
        # 10-16 samples per BLE notification, not one at a time). If all
        # samples in the same packet were given the same host_timestamp
        # = time.time(), they'd overlap on the same point on the x-axis in the
        # plot, producing the unnatural vertical lines/plateaus that
        # appear if this isn't corrected.
        # We therefore distribute the timestamps within the packet according
        # to the known sampling frequency (130 Hz), assuming that the last
        # sample of the packet corresponds to "now".
        packet_received_at = time.time()
        n_samples = len(payload) // 3
        sample_period_s = 1.0 / ECG_SAMPLING_FREQ_HZ
        for i in range(n_samples):
            chunk = payload[i * 3 : i * 3 + 3]
            value = int.from_bytes(chunk, byteorder="little", signed=True)
            # i = n_samples - 1 (last sample) -> timestamp = packet_received_at
            # i = 0 (first sample) -> timestamp (n_samples-1) periods earlier
            sample_host_ts = packet_received_at - (n_samples - 1 - i) * sample_period_s
            sample = ECGSample(
                host_timestamp=sample_host_ts,
                # NB: device_timestamp_ns is that of the PMD frame (typically
                # referring to the last sample of the packet) and is therefore
                # identical for all samples in this same packet: this is
                # how the PMD protocol is defined, it's not a
                # bug. For an accurate sample-by-sample time axis
                # use host_timestamp (reconstructed above), not this field.
                device_timestamp_ns=device_ts_ns,
                microvolts=value,
            )
            self.buffer.append(sample)
            if self.record_enabled:
                self.recording.append(sample)
            if self.on_sample:
                self.on_sample(sample)

    # ---------------- BLE lifecycle (inside the thread) ----------------
    async def _run(self):
        try:
            address = await self._resolve_device()
            if address is None:
                self.last_error = (
                    f"No device found with a name containing "
                    f"'{self.device_name_prefix}'. Make sure the sensor "
                    f"is powered on and worn (Polar H10 units often only transmit "
                    f"if they detect skin contact)."
                )
                return

            async with BleakClient(address) as client:
                self.device_address = address
                self.device_name = self.device_name_prefix
                self.connected = True

                await client.start_notify(PMD_DATA_UUID, self._handle_pmd_data)
                await client.write_gatt_char(
                    PMD_CONTROL_UUID, ECG_START_CMD, response=True
                )
                self.streaming = True
                self._last_sample_at = time.time()

                while not self._stop_event.is_set():
                    await asyncio.sleep(0.1)
                    if time.time() - self._last_sample_at > self.stall_timeout:
                        self.last_error = (
                            f"No sample received for over {self.stall_timeout:.0f}s: "
                            f"BLE stream stalled (the device still shows as 'connected' but "
                            f"is no longer sending notifications)."
                        )
                        break

                try:
                    await client.write_gatt_char(
                        PMD_CONTROL_UUID, ECG_STOP_CMD, response=True
                    )
                    await client.stop_notify(PMD_DATA_UUID)
                except Exception:
                    pass  # during stop, ok if the device is already disconnected

        except Exception as exc:  # pragma: no cover - depends on hardware
            self.last_error = str(exc)
        finally:
            self.connected = False
            self.streaming = False

    def _thread_target(self):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loop.run_until_complete(self._run())
        loop.close()

    # ---------------- public (synchronous) API ----------------
    def start(self):
        """Starts connection and streaming in a background thread."""
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self.last_error = None
        self._thread = threading.Thread(target=self._thread_target, daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0):
        """Stops streaming and waits for a clean disconnect."""
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=timeout)

    def is_running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())
