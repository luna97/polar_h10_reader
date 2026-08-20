"""
streamlit_app.py

UI di debug per vedere in tempo reale cosa sta registrando il Polar H10.

Avvio:
    uv run streamlit run streamlit_app.py

Richiede streamlit >= 1.33 (per st.fragment con run_every).

Nota importante: il callback che riceve i campioni ECG gira in un thread
BLE separato (gestito da bleak / CoreBluetooth su macOS), che NON ha
accesso al contesto di sessione di Streamlit. Per questo i campioni non
vengono mai scritti dentro st.session_state dal thread BLE: vengono invece
accumulati in attributi normali dell'oggetto PolarH10ECGStreamer
(streamer.buffer, streamer.recording), che è un semplice oggetto Python
sicuro da toccare da qualunque thread. In st.session_state teniamo solo il
riferimento all'oggetto streamer stesso (scritto esclusivamente dal thread
principale di Streamlit, cioè al click di "Connetti").
"""

import plotly.graph_objects as go
import streamlit as st

from polar_ecg import ECG_SAMPLING_FREQ_HZ, PolarH10ECGStreamer, ecg_npz_bytes

st.set_page_config(page_title="Polar H10 - Debug ECG", layout="wide")

WINDOW_SECONDS = 20
REFRESH_SECONDS = 0.1  # ~10 refresh/s: piu' fluido dei precedenti 0.5s

# Ammortizzamento dell'asse Y: invece di riscalare di scatto a ogni frame
# (che da' l'effetto "salto"), l'asse insegue gradualmente il nuovo
# min/max. Vive come variabile a livello di modulo: il codice del fragment
# gira sempre nel thread principale di Streamlit (mai nel thread BLE), e il
# modulo NON viene ri-eseguito dall'alto ad ogni rerun del solo fragment
# (solo ai rerun completi della pagina), quindi questo stato persiste
# correttamente tra un aggiornamento e l'altro del grafico.
_y_axis_state = {"lo": -500.0, "hi": 500.0}


def _smoothed_y_range(values, easing: float = 0.15):
    raw_lo, raw_hi = min(values), max(values)
    pad = max(50.0, (raw_hi - raw_lo) * 0.15)
    target_lo, target_hi = raw_lo - pad, raw_hi + pad
    _y_axis_state["lo"] += (target_lo - _y_axis_state["lo"]) * easing
    _y_axis_state["hi"] += (target_hi - _y_axis_state["hi"]) * easing
    return _y_axis_state["lo"], _y_axis_state["hi"]


# ---------------- stato di sessione ----------------
# Solo il riferimento allo streamer vive in session_state: viene assegnato
# unicamente dal thread principale di Streamlit (al click di "Connetti").
if "streamer" not in st.session_state:
    st.session_state.streamer = None

# ---------------- header / controlli ----------------
st.title("Polar H10 — vista live per debug")

with st.sidebar:
    st.header("Connessione")
    name_prefix = st.text_input("Prefisso nome dispositivo", value="Polar H10")
    address = st.text_input("Indirizzo BLE (opzionale)", value="")

    col_a, col_b = st.columns(2)
    with col_a:
        connect_disabled = (
            st.session_state.streamer is not None
            and st.session_state.streamer.is_running()
        )
        if st.button("Connetti", disabled=connect_disabled, use_container_width=True):
            streamer = PolarH10ECGStreamer(
                device_name_prefix=name_prefix,
                address=address or None,
                buffer_seconds=WINDOW_SECONDS,
            )
            streamer.start()
            st.session_state.streamer = streamer
    with col_b:
        if st.button("Disconnetti", use_container_width=True):
            if st.session_state.streamer:
                st.session_state.streamer.stop()

    st.divider()
    st.header("Registrazione")
    record_toggle = st.toggle(
        "Salva campioni in memoria",
        value=(
            st.session_state.streamer.record_enabled
            if st.session_state.streamer
            else False
        ),
    )
    if st.session_state.streamer is not None:
        st.session_state.streamer.record_enabled = record_toggle

    if st.button("Svuota registrazione"):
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
        status_placeholder.info("Non connesso. Premi 'Connetti' nella barra laterale.")
        chart_placeholder.empty()
        stats_placeholder.empty()
        download_placeholder.empty()
        return

    if streamer.last_error:
        status_placeholder.error(f"Errore: {streamer.last_error}")
    elif streamer.streaming:
        status_placeholder.success(
            f"Streaming attivo — buffer: {len(streamer.buffer)} campioni "
            f"— registrati: {len(streamer.recording)}"
        )
    elif streamer.connected:
        status_placeholder.warning("Connesso, avvio dello stream ECG in corso...")
    else:
        status_placeholder.info("Connessione in corso...")

    # list(...) su una deque popolata da un altro thread è sicura in CPython
    # (il GIL protegge la singola operazione), ma può includere/escludere
    # l'ultimissimo campione appena scritto: non è un problema per una vista
    # di debug.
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
            # uirevision fisso: dice a Plotly "e' sempre lo stesso grafico",
            # cosi' aggiorna solo i dati invece di ridisegnare/animare da
            # zero ad ogni frame -> transizione molto piu' fluida.
            uirevision="polar-h10-ecg-live",
        )
        chart_placeholder.plotly_chart(
            fig,
            use_container_width=True,
            config={"displayModeBar": False, "staticPlot": False},
            # key fissa: senza questa, Streamlit smonta e rimonta il
            # componente (un iframe) ad ogni refresh del fragment invece di
            # limitarsi ad aggiornarne i dati -> e' la causa principale del
            # flickering visivo.
            key="ecg_live_chart",
        )
        stats_placeholder.caption(
            f"Ultimo valore: {buf[-1].microvolts} µV · "
            f"frequenza nominale: {ECG_SAMPLING_FREQ_HZ} Hz · "
            f"finestra mostrata: {WINDOW_SECONDS} s"
        )
    else:
        chart_placeholder.empty()
        stats_placeholder.empty()

    recording = streamer.recording
    if recording:
        npz_bytes = ecg_npz_bytes(recording)
        download_placeholder.download_button(
            "Scarica .npz registrazione",
            data=npz_bytes,
            file_name="polar_h10_ecg.npz",
            mime="application/octet-stream",
        )
    else:
        download_placeholder.empty()


live_view()