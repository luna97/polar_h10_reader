"""
recorder_cli.py

Command-line script to record Polar H10 ECG to an .npz file,
also designed for long/unattended sessions (e.g. overnight recordings):

  - automatic reconnection if BLE disconnects mid-session
    (range, interference, sensor battery...), instead of stopping
    silently;
  - periodic checkpoint saves to the output file, so if something
    goes wrong (crash, Mac going to sleep anyway, process kill), you don't
    lose the whole recording, only the last checkpoint interval.

Usage:
    uv run python recorder_cli.py --output ecg_001.npz --duration 60
    uv run python recorder_cli.py --output ecg_001.npz          # until Ctrl+C
    uv run python recorder_cli.py --address AA:BB:CC:DD:EE:FF --output ecg_001.npz

Example for an 8-hour overnight recording, with checkpoints every 5 minutes,
keeping the Mac awake and the script alive even if the terminal is closed:

    nohup caffeinate -i -s uv run python recorder_cli.py \
        --output overnight.npz --duration 28800 --checkpoint-minutes 5 \
        > overnight.log 2>&1 &
    disown

The resulting .npz file contains (continuous stream, no per-sample
timestamps: assumes uniform sampling at 'frequency' Hz starting
from 'datetime_acquisition'):
    ecg                  -> np.ndarray int32, ECG values in microvolts
    datetime_acquisition -> ISO 8601 string of the recording start
    frequency             -> sampling frequency in Hz (130)

Note: in case of reconnection, any small gap of samples lost
during the disconnection is not represented in the array (which remains a
uniform 130 Hz stream) -- see the log for the number of reconnections
that occurred during the session.

Loading it later:
    import numpy as np
    d = np.load("ecg_001.npz")
    ecg = d["ecg"]
    freq = int(d["frequency"])
    dt_acq = str(d["datetime_acquisition"])
"""

import argparse
import signal
import sys
import time
from datetime import datetime

from polar_ecg import (
    ECGSample,
    ECG_SAMPLING_FREQ_HZ,
    PolarH10ECGStreamer,
    save_ecg_npz_from_values,
)


def log(message: str, *, file=None) -> None:
    """Prints a timestamped message, always flushed immediately.

    This matters especially when stdout is redirected to a file (e.g.
    overnight sessions with 'nohup ... > overnight.log'): in that case Python
    switches to block buffering instead of line buffering, so without
    flush=True the messages stay invisible in the file until the buffer fills up
    or the process terminates.
    """
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{timestamp}] {message}", file=file or sys.stdout, flush=True)


def main():
    # Belt-and-suspenders: force line-buffering even for output that doesn't
    # go through log() (e.g. any print/warning from third-party libraries
    # like bleak/asyncio), so it doesn't stay stuck in the process buffer.
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)

    parser = argparse.ArgumentParser(description="Record ECG from Polar H10 to .npz")
    parser.add_argument("--output", "-o", required=True, help="Path to the output .npz file")
    parser.add_argument(
        "--duration", "-d", type=float, default=None,
        help="Total recording duration in seconds, including reconnections "
             "(default: until you press Ctrl+C)",
    )
    parser.add_argument(
        "--address", "-a", default=None,
        help="BLE address of the device (optional, otherwise auto-discovery by name)",
    )
    parser.add_argument(
        "--name-prefix", default="Polar H10",
        help="Prefix of the device name to search for (default: 'Polar H10')",
    )
    parser.add_argument(
        "--checkpoint-minutes", type=float, default=5.0,
        help="How often (in minutes) to save a checkpoint to the output file (default: 5). "
             "Set to 0 to disable checkpoints and save only at the end.",
    )
    parser.add_argument(
        "--reconnect-wait", type=float, default=5.0,
        help="Seconds to wait before retrying the connection after a disconnection "
             "(default: 5)",
    )
    parser.add_argument(
        "--max-reconnect-attempts", type=int, default=0,
        help="Maximum number of consecutive failed reconnection attempts before "
             "giving up. 0 = unlimited (default, recommended for unattended sessions).",
    )
    args = parser.parse_args()

    output_path = args.output
    if not output_path.endswith(".npz"):
        output_path += ".npz"

    checkpoint_seconds = args.checkpoint_minutes * 60.0

    # Lightweight accumulation: only integers (microvolts), not full ECGSample
    # objects, to keep memory usage under control for recordings spanning many hours.
    values: list[int] = []
    first_sample_dt: "str | None" = None

    def on_sample(sample: ECGSample):
        nonlocal first_sample_dt
        if first_sample_dt is None:
            first_sample_dt = datetime.fromtimestamp(sample.host_timestamp).isoformat()
        values.append(sample.microvolts)

    stop_requested = {"flag": False}

    def handle_sigint(_signum, _frame):
        stop_requested["flag"] = True

    signal.signal(signal.SIGINT, handle_sigint)

    def checkpoint(reason: str):
        if not values:
            return
        save_ecg_npz_from_values(values, first_sample_dt, output_path)
        log(f"Checkpoint ({reason}): {len(values)} samples saved to {output_path}")

    session_start = time.time()
    last_checkpoint_at = session_start
    consecutive_failed_attempts = 0
    reconnections = 0
    total_attempts = 0

    log(
        f"Starting recording: output={output_path}, "
        f"duration={'unlimited' if args.duration is None else f'{args.duration:.0f}s'}, "
        f"checkpoint every {args.checkpoint_minutes} min, "
        f"device={args.address or f'auto-discovery ({args.name_prefix})'}"
    )

    while True:
        if stop_requested["flag"]:
            break
        if args.duration is not None and (time.time() - session_start) >= args.duration:
            break

        total_attempts += 1
        log(f"Connection attempt #{total_attempts} ({args.address or args.name_prefix})...")

        streamer = PolarH10ECGStreamer(
            device_name_prefix=args.name_prefix,
            address=args.address,
            on_sample=on_sample,
        )
        streamer.start()

        # Waits for this attempt's connection
        t0 = time.time()
        while not streamer.streaming and not streamer.last_error:
            if time.time() - t0 > 20:
                streamer.last_error = "Timeout while connecting."
                break
            time.sleep(0.2)

        if streamer.last_error:
            consecutive_failed_attempts += 1
            log(f"Connection error: {streamer.last_error}", file=sys.stderr)
            streamer.stop()
            if (
                args.max_reconnect_attempts
                and consecutive_failed_attempts >= args.max_reconnect_attempts
            ):
                log(
                    f"Reached the maximum number of attempts "
                    f"({args.max_reconnect_attempts}); stopping.",
                    file=sys.stderr,
                )
                break
            log(f"Retrying in {args.reconnect_wait:.0f}s...")
            time.sleep(args.reconnect_wait)
            continue

        consecutive_failed_attempts = 0
        if reconnections == 0:
            log(f"Connected. Streaming ECG at {ECG_SAMPLING_FREQ_HZ} Hz. Press Ctrl+C to stop.")
        else:
            log(f"Reconnected (attempt #{reconnections}). Streaming resumed.")

        # Streaming loop for this connection: stays here until a stop is
        # requested, the total duration expires, or the connection
        # drops (streamer.last_error gets populated).
        disconnected_unexpectedly = False
        while True:
            if stop_requested["flag"]:
                break
            if args.duration is not None and (time.time() - session_start) >= args.duration:
                break
            if streamer.last_error:
                disconnected_unexpectedly = True
                break
            if not streamer.streaming:
                # The BLE thread ended without setting last_error (a rare
                # case, but still treated as a disconnection).
                disconnected_unexpectedly = True
                break

            time.sleep(0.2)
            # print(f"\rSamples received: {len(values)}", end="", flush=True)

            if checkpoint_seconds > 0 and (time.time() - last_checkpoint_at) >= checkpoint_seconds:
                print()  # newline after the in-place counter
                checkpoint("periodic")
                last_checkpoint_at = time.time()

        print()
        streamer.stop()

        if stop_requested["flag"] or (
            args.duration is not None and (time.time() - session_start) >= args.duration
        ):
            break

        if disconnected_unexpectedly:
            reconnections += 1
            log(
                f"Connection lost (error: {streamer.last_error or 'unknown'}). "
                f"Saving a checkpoint and retrying in {args.reconnect_wait:.0f}s..."
            )
            checkpoint(f"after disconnection #{reconnections}")
            last_checkpoint_at = time.time()
            time.sleep(args.reconnect_wait)
            continue

        break  # clean exit not covered by any of the cases above

    if not values:
        log("No samples received: nothing to save.", file=sys.stderr)
        sys.exit(1)

    checkpoint("final")
    log(
        f"Recording finished: {len(values)} total samples, "
        f"{reconnections} reconnections, saved to {output_path}"
    )


if __name__ == "__main__":
    main()
