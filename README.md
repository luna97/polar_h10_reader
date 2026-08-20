# ECG recording with Polar H10

Three files:

- `polar_ecg.py` — library: BLE connection to the Polar H10 and parsing of the raw ECG stream (PMD protocol).
- `recorder_cli.py` — command-line script to record an ECG session to .npz.
- `streamlit_app.py` — debug UI to view the signal in real time.

## Setup

With [uv](https://docs.astral.sh/uv/):

```bash
uv sync
```

This creates a local virtualenv in `.venv` and installs the dependencies from
`pyproject.toml` (versions pinned in `uv.lock`). Then run the commands with
`uv run`, for example:

```bash
uv run streamlit run streamlit_app.py
uv run python recorder_cli.py --output ecg_001.npz --duration 60
```

(Alternatively, activate the venv with `source .venv/bin/activate` and use
`streamlit` / `python` directly, without `uv run`.)

You need working Bluetooth LE on the PC. On macOS you may need to
authorize Bluetooth access for the terminal/IDE in System Preferences.
On Linux make sure the user has permission to use BlueZ (usually it's
enough to be part of the `bluetooth` group or run with appropriate permissions).

The Polar H10 only transmits data reliably when it's **worn** (skin
contact with the electrode is required).

## Command-line usage

```bash
uv run python recorder_cli.py --output ecg_001.npz --duration 60
```

```bash
pkill -INT -f recorder_cli.py
```

Without `--duration` it records until you press Ctrl+C. If auto-discovery by
name doesn't find the device, you can pass the BLE address explicitly
with `--address`.

Additional flags meant for long/unattended sessions:

- `--checkpoint-minutes N` (default 5) — saves a checkpoint to the
  output file every N minutes, so if the script is interrupted you don't lose
  the whole recording. `0` disables checkpoints (saves only at the end).
- `--reconnect-wait N` (default 5) — seconds to wait before retrying the
  connection if BLE disconnects mid-session.
- `--max-reconnect-attempts N` (default 0 = unlimited) — after N consecutive
  failed reconnection attempts, the script stops instead of
  retrying forever.

The script keeps track of total duration and sample count
across any reconnections: `--duration` counts the total session
time, not that of each individual connection.

### Overnight/long recordings on macOS

```bash
nohup caffeinate -i -s uv run python recorder_cli.py \
    --output overnight.npz --duration 28800 --checkpoint-minutes 5 \
    > overnight.log 2>&1 &
disown
```

- `caffeinate -i -s` prevents the Mac from going to sleep automatically while
  the script runs (it has no effect if you close the lid without an external
  monitor connected: in that case the system suspends anyway at the
  hardware level — leave the lid open, or use clamshell mode
  with an external monitor/keyboard).
- `nohup ... &` + `disown` lets you close the terminal without killing
  the process.
- `--duration 28800` = 8 hours; the script stops on its own instead of
  needing Ctrl+C in the morning.
- In the morning: `cat overnight.log` to see how many samples were
  received and how many reconnections occurred.

The resulting `.npz` file is a continuous stream (no per-sample
timestamps, uniform sampling at 130 Hz is assumed) and contains:

- `ecg` — numpy `int32` array with ECG values in microvolts
- `datetime_acquisition` — ISO 8601 string of the first sample's timestamp
- `frequency` — sampling frequency in Hz (130)

To reload it:

```python
import numpy as np
d = np.load("ecg_001.npz")
ecg = d["ecg"]
freq = int(d["frequency"])
dt_acq = str(d["datetime_acquisition"])
```

## Debug UI (Streamlit)

```bash
uv run streamlit run streamlit_app.py
```

Lets you:
- connect to the sensor and watch the ECG waveform update every ~0.5 s;
- enable/disable in-memory recording;
- download the recorded samples as `.npz`.

## Technical notes

- The Polar H10 transmits raw ECG at **130 Hz**, 14-bit resolution, values
  in microvolts. These parameters are fixed (not configurable) for this
  sensor.
- The parsing only handles the "raw" frame type (uncompressed 24-bit
  samples), which is the one actually used by the Polar H10 for ECG.
- Each sample carries both a host-side timestamp (`time.time()` at the
  moment of BLE reception) and the sensor's internal timestamp in nanoseconds
  (`device_timestamp_ns`), useful for more precise alignment if you need to
  sync with other signals. The Polar H10 groups several samples per
  BLE notification (typically 10-16): host timestamps are reconstructed
  by distributing them evenly at 130 Hz within the packet, rather than
  assigning the same instant to all of them (otherwise the plot would show
  unnatural vertical lines).
- The saved `.npz` file does **not** contain per-sample timestamps: a
  continuous, uniform 130 Hz stream starting from
  `datetime_acquisition` is assumed, which greatly reduces the file size compared to a
  CSV with a repeated timestamp on every row. In case of a BLE disconnection
  during a recording, `recorder_cli.py` reconnects
  automatically and keeps appending samples to the same stream — but
  any small time gap from the disconnection is **not**
  represented in the array (it remains a uniform 130 Hz stream); the
  number of reconnections that occurred is still reported in the log at the end
  of the session.
- Periodic checkpoints and the final save use an atomic
  write (temp file + rename) to avoid a mid-write interruption
  corrupting the existing `.npz`.
- The Streamlit UI runs the BLE connection in a separate thread with its
  own asyncio event loop. The BLE thread does **not** have access to Streamlit's
  session context, so samples are never written into
  `st.session_state` from the callback: they're accumulated directly in the
  `buffer` / `recording` attributes of the `PolarH10ECGStreamer` object (a
  plain Python object, safe to touch from any thread). Only the
  reference to the streamer object is kept in `session_state`,
  assigned exclusively by Streamlit's main thread when clicking
  "Connect". The UI then reads `streamer.buffer` / `streamer.recording` on
  every fragment refresh.
- This is fine for local debugging/monitoring; if in the future a
  more robust recording pipeline is needed (multi-session, incremental
  saving to disk, reconnection handling), it would be better to move the
  acquisition logic out of Streamlit and have the two processes talk
  via a file or a shared queue.
