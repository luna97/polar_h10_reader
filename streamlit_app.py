"""
streamlit_app.py

Debug UI to watch in real time what the Polar H10 is recording.

Run:
    uv run streamlit run streamlit_app.py

Requires streamlit >= 1.33 (for st.fragment with run_every).

Important note: the callback that receives ECG samples runs on a separate
BLE thread (managed by bleak / CoreBluetooth on macOS), which does NOT have
access to Streamlit's session context. That's why samples are never written
into st.session_state from the BLE thread: instead they're
accumulated in plain attributes of the PolarH10ECGStreamer object
(streamer.buffer, streamer.recording), which is a plain Python object
safe to touch from any thread. In st.session_state we only keep the
reference to the streamer object itself (written exclusively by Streamlit's
main thread, i.e. on clicking "Connect").
"""

import plotly.graph_objects as go
import streamlit as st

from polar_ecg import ECG_SAMPLING_FREQ_HZ, PolarH10ECGStreamer, ecg_npz_bytes

st.set_page_config(page_title="Polar H10 - ECG Debug", layout="wide")

WINDOW_SECONDS = 20
REFRESH_SECONDS = 0.1  # ~10 refreshes/s: smoother than the previous 0.5s

# Y-axis damping: instead of rescaling abruptly on every frame
# (which gives a "jump" effect), the axis gradually eases toward the new
# min/max. Lives as a module-level variable: the fragment code
# always runs on Streamlit's main thread (never on the BLE thread), and the
# module is NOT re-executed from the top on every fragment-only rerun
# (only on full page reruns), so this state persists
# correctly between one chart update and the next.
_y_axis_state = {"lo": -500.0, "hi": 500.0}


def _smoothed_y_range(values, easing: float = 0.15):
    raw_lo, raw_hi = min(values), max(values)
    pad = max(50.0, (raw_hi - raw_lo) * 0.15)
    target_lo, target_hi = raw_lo - pad, raw_hi + pad
    _y_axis_state["lo"] += (target_lo - _y_axis_state["lo"]) * easing
    _y_axis_state["hi"] += (target_hi - _y_axis_state["hi"]) * easing
    return _y_axis_state["lo"], _y_axis_state["hi"]


# ---------------- session state ----------------
# Only the streamer reference lives in session_state: it's assigned
# solely by Streamlit's main thread (on clicking "Connect").
if "streamer" not in st.session_state:
    st.session_state.streamer = None

# ---------------- header / controls ----------------
st.title("Polar H10 — live debug view")

with st.sidebar:
    st.header("Connection")
    name_prefix = st.text_input("Device name prefix", value="Polar H10")
    address = st.text_input("BLE address (optional)", value="")

    col_a, col_b = st.columns(2)
    with col_a:
        connect_disabled = (
            st.session_state.streamer is not None
            and st.session_state.streamer.is_running()
        )
        if st.button("Connect", disabled=connect_disabled, use_container_width=True):
            streamer = PolarH10ECGStreamer(
                device_name_prefix=name_prefix,
                address=address or None,
                buffer_seconds=WINDOW_SECONDS,
            )
            streamer.start()
            st.session_state.streamer = streamer
    with col_b:
        if st.button("Disconnect", use_container_width=True):
            if st.session_state.streamer:
                st.session_state.streamer.stop()

    st.divider()
    st.header("Recording")
    record_toggle = st.toggle(
        "Save samples in memory",
        value=(
            st.session_state.streamer.record_enabled
            if st.session_state.streamer
            else False
        ),
    )
    if st.session_state.streamer is not None:
        st.session_state.streamer.record_enabled = record_toggle

    if st.button("Clear recording"):
        if st.session_state.streamer is not None:
            st.session_state.streamer.recording = []

status_placeholder = st.empty()
chart_placeholder = st.empty()
stats_placeholder = st.empty()
download_placeholder = st.empty()


@st.fragment(run_every=REFRESH_SECONDS)
def live_view():
    streamer = st.session_state.streamer

    if streamer is None:
        status_placeholder.info("Not connected. Press 'Connect' in the sidebar.")
        chart_placeholder.empty()
        stats_placeholder.empty()
        download_placeholder.empty()
        return

    if streamer.last_error:
        status_placeholder.error(f"Error: {streamer.last_error}")
    elif streamer.streaming:
        status_placeholder.success(
            f"Streaming active — buffer: {len(streamer.buffer)} samples "
            f"— recorded: {len(streamer.recording)}"
        )
    elif streamer.connected:
        status_placeholder.warning("Connected, starting the ECG stream...")
    else:
        status_placeholder.info("Connecting...")

    # list(...) on a deque populated by another thread is safe in CPython
    # (the GIL protects the single operation), but it may include/exclude
    # the very last sample just written: not an issue for a debug
    # view.
    buf = list(streamer.buffer)
    if buf:
        xs = [s.host_timestamp for s in buf]
        ys = [s.microvolts for s in buf]
        t_now = xs[-1]
        y_lo, y_hi = _smoothed_y_range(ys)

        fig = go.Figure()
        fig.add_trace(
            go.Scatter(
                x=xs,
                y=ys,
                mode="lines",
                line=dict(width=1.4, color="#00d4ff"),
                hoverinfo="skip",
            )
        )
        fig.update_layout(
            xaxis=dict(
                range=[t_now - WINDOW_SECONDS, t_now],
                showticklabels=False,
                showgrid=False,
                zeroline=False,
                fixedrange=True,
            ),
            yaxis=dict(
                range=[y_lo, y_hi],
                showgrid=True,
                gridcolor="rgba(128,128,128,0.15)",
                zeroline=False,
                fixedrange=True,
            ),
            margin=dict(l=10, r=10, t=10, b=10),
            height=350,
            showlegend=False,
            paper_bgcolor="rgba(0,0,0,0)",
            plot_bgcolor="rgba(0,0,0,0)",
            # fixed uirevision: tells Plotly "this is always the same chart",
            # so it only updates the data instead of redrawing/animating from
            # scratch on every frame -> much smoother transition.
            uirevision="polar-h10-ecg-live",
        )
        chart_placeholder.plotly_chart(
            fig,
            use_container_width=True,
            config={"displayModeBar": False, "staticPlot": False},
            # fixed key: without this, Streamlit unmounts and remounts the
            # component (an iframe) on every fragment refresh instead of
            # just updating its data -> this is the main cause of
            # visual flickering.
            key="ecg_live_chart",
        )
        stats_placeholder.caption(
            f"Latest value: {buf[-1].microvolts} µV · "
            f"nominal frequency: {ECG_SAMPLING_FREQ_HZ} Hz · "
            f"window shown: {WINDOW_SECONDS} s"
        )
    else:
        chart_placeholder.empty()
        stats_placeholder.empty()

    recording = streamer.recording
    if recording:
        npz_bytes = ecg_npz_bytes(recording)
        download_placeholder.download_button(
            "Download recording .npz",
            data=npz_bytes,
            file_name="polar_h10_ecg.npz",
            mime="application/octet-stream",
        )
    else:
        download_placeholder.empty()


live_view()
