"""
polar_ecg.py

Libreria minimale per connettersi via Bluetooth LE a un Polar H10 e ricevere
il flusso ECG grezzo usando il protocollo PMD (Polar Measurement Data).

Riferimenti UUID PMD (documentati nel Polar BLE SDK, servizio proprietario
"Polar Measurement Data"):
  - PMD service:         fb005c80-02e7-f387-1cad-8acd2d8df0c8
  - PMD control point:   fb005c81-02e7-f387-1cad-8acd2d8df0c8
  - PMD data:             fb005c82-02e7-f387-1cad-8acd2d8df0c8

Il comando di start ECG usato sotto richiede: tipo misura ECG (0x00),
frequenza di campionamento 130 Hz, risoluzione 14 bit -- che sono i soli
parametri supportati dal Polar H10 per l'ECG.

Dipendenze: bleak (pip install bleak)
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

# Frequenza fissa dello stream ECG del Polar H10.
ECG_SAMPLING_FREQ_HZ = 130

# Comando "start measurement": [OP=2 START][measurement type=ECG]
# [setting id=SAMPLE_RATE][setting len=1][value=130 (0x0082 LE)]
# [setting id=RESOLUTION][setting len=1][value=14 (0x000E LE)]
ECG_START_CMD = bytearray(
    [0x02, 0x00, 0x00, 0x01, 0x82, 0x00, 0x01, 0x01, 0x0E, 0x00]
)
# Comando "stop measurement": [OP=3 STOP][measurement type=ECG]
ECG_STOP_CMD = bytearray([0x03, 0x00])


@dataclass
class ECGSample:
    """Un singolo campione ECG."""

    host_timestamp: float  # time.time() lato host, per allineamento/debug
    device_timestamp_ns: int  # timestamp del sensore (epoch Polar, ns)
    microvolts: int  # valore ECG in microvolt


def build_ecg_npz_payload_from_values(
    values: List[int],
    datetime_acquisition: str,
    frequency: int = ECG_SAMPLING_FREQ_HZ,
) -> dict:
    """
    Come build_ecg_npz_payload, ma parte direttamente da una lista di interi
    (microvolt) invece che da oggetti ECGSample: usa molta meno memoria per
    registrazioni lunghe, dato che non deve tenere in vita un oggetto Python
    (con relativo overhead) per ogni campione.
    """
    if not values:
        raise ValueError("Nessun campione da salvare.")
    ecg = np.asarray(values, dtype=np.int32)
    return {
        "ecg": ecg,
        "datetime_acquisition": datetime_acquisition,
        "frequency": frequency,
    }


def build_ecg_npz_payload(samples: List[ECGSample]) -> dict:
    """
    Costruisce il dict da salvare in .npz, assumendo che 'samples' sia uno
    stream continuo campionato a ECG_SAMPLING_FREQ_HZ (nessun timestamp
    salvato per campione: solo l'istante di inizio acquisizione + frequenza).

    Chiavi:
        'ecg'                  -> np.ndarray int32, valori in microvolt
        'datetime_acquisition' -> stringa ISO 8601 dell'istante del primo campione
        'frequency'            -> frequenza di campionamento in Hz (130)
    """
    if not samples:
        raise ValueError("Nessun campione da salvare.")
    datetime_acquisition = datetime.fromtimestamp(samples[0].host_timestamp).isoformat()
    return build_ecg_npz_payload_from_values(
        [s.microvolts for s in samples], datetime_acquisition
    )


def _atomic_savez_compressed(path: str, payload: dict) -> None:
    """
    Scrive il .npz su un file temporaneo nella stessa cartella e poi lo
    rinomina sopra al percorso finale (os.replace e' atomico sullo stesso
    filesystem). Cosi', se il processo viene interrotto a meta' scrittura
    (checkpoint periodico durante una registrazione lunga), il file
    precedente resta intatto invece di ritrovarsi un .npz troncato/corrotto.

    Nota: np.savez_compressed aggiunge da solo '.npz' in coda al nome file
    se non ce l'ha gia' -- per questo il nome temporaneo qui sotto deve
    finire esplicitamente in '.npz', altrimenti verrebbe scritto un file
    con un '.npz' aggiunto a sorpresa e il successivo os.replace fallirebbe
    perche' cerca il nome senza quell'estensione.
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
    """Salva 'values' (lista di interi in microvolt) come .npz, in modo atomico."""
    payload = build_ecg_npz_payload_from_values(values, datetime_acquisition, frequency)
    _atomic_savez_compressed(path, payload)


def save_ecg_npz(samples: List[ECGSample], path: str) -> None:
    """Salva 'samples' come .npz compresso al percorso indicato (scrittura atomica)."""
    payload = build_ecg_npz_payload(samples)
    _atomic_savez_compressed(path, payload)


def ecg_npz_bytes(samples: List[ECGSample]) -> bytes:
    """Come save_ecg_npz, ma restituisce i byte in memoria (per download da UI)."""
    payload = build_ecg_npz_payload(samples)
    buf = io.BytesIO()
    np.savez_compressed(buf, **payload)
    return buf.getvalue()


class PolarH10ECGStreamer:
    """
    Gestisce la connessione BLE e lo streaming ECG in un thread dedicato
    con il proprio event loop asyncio, così può essere usato da codice
    sincrono (script CLI, app Streamlit) senza gestire asyncio a mano.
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
        device_name_prefix: usato per l'auto-discovery se 'address' non è dato.
        address: indirizzo BLE (MAC su Windows/Linux, UUID su macOS) noto a priori.
        on_sample: callback opzionale (chiamata dal thread BLE) per ogni campione
            ricevuto, in aggiunta al buffering interno sottostante.
        buffer_seconds: quanti secondi di campioni recenti tenere in 'self.buffer'
            per la visualizzazione live (finestra scorrevole).
        stall_timeout: secondi senza nuovi campioni oltre i quali lo stream viene
            considerato bloccato e la connessione forzata a chiudersi (serve perché
            su macOS CoreBluetooth a volte continua a segnalare il device come
            connesso anche quando le notifiche BLE si sono di fatto fermate, senza
            sollevare alcuna eccezione: senza questo controllo lo script resterebbe
            "in streaming" all'infinito senza ricevere ne' salvare nulla).

        Nota: 'self.buffer' e 'self.recording' sono attributi normali di questo
        oggetto (non st.session_state) proprio perché il callback BLE gira in un
        thread separato senza accesso al contesto di sessione di Streamlit.
        L'oggetto streamer va tenuto in session_state, ma i dati vanno letti
        direttamente da questi attributi.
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

        # Storage thread-safe (append singolo, protetto dal GIL) per la UI.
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

    # ---------------- parsing PMD ----------------
    def _handle_pmd_data(self, _handle, data: bytearray):
        # Frame PMD: [measurement type][device timestamp (8B, uint64 LE ns)]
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
            # 0x00 = campioni raw a 24 bit; altri frame type (compressi) non
            # sono gestiti da questo script minimale.
            return

        self._last_sample_at = time.time()

        # Il Polar H10 invia i campioni ECG raggruppati in batch (in genere
        # 10-16 campioni per notifica BLE, non uno alla volta). Se si desse a
        # tutti i campioni dello stesso pacchetto il medesimo timestamp
        # host_timestamp = time.time(), sul grafico si sovrapporrebbero sullo
        # stesso punto sull'asse x, producendo le linee verticali/plateau
        # innaturali che si vedono se non si corregge questo aspetto.
        # Distribuiamo quindi i timestamp all'interno del pacchetto secondo
        # la frequenza di campionamento nota (130 Hz), assumendo che l'ultimo
        # campione del pacchetto corrisponda a "adesso".
        packet_received_at = time.time()
        n_samples = len(payload) // 3
        sample_period_s = 1.0 / ECG_SAMPLING_FREQ_HZ
        for i in range(n_samples):
            chunk = payload[i * 3 : i * 3 + 3]
            value = int.from_bytes(chunk, byteorder="little", signed=True)
            # i = n_samples - 1 (ultimo campione) -> timestamp = packet_received_at
            # i = 0 (primo campione) -> timestamp piu' indietro di (n_samples-1) periodi
            sample_host_ts = packet_received_at - (n_samples - 1 - i) * sample_period_s
            sample = ECGSample(
                host_timestamp=sample_host_ts,
                # NB: device_timestamp_ns e' quello del frame PMD (riferito
                # tipicamente all'ultimo campione del pacchetto) ed e' quindi
                # identico per tutti i campioni di questo stesso pacchetto:
                # e' cosi' per come e' definito il protocollo PMD, non e' un
                # bug. Per un asse temporale accurato campione-per-campione
                # usa host_timestamp (ricostruito sopra), non questo campo.
                device_timestamp_ns=device_ts_ns,
                microvolts=value,
            )
            self.buffer.append(sample)
            if self.record_enabled:
                self.recording.append(sample)
            if self.on_sample:
                self.on_sample(sample)

    # ---------------- ciclo di vita BLE (dentro al thread) ----------------
    async def _run(self):
        try:
            address = await self._resolve_device()
            if address is None:
                self.last_error = (
                    f"Nessun dispositivo trovato con nome contenente "
                    f"'{self.device_name_prefix}'. Assicurati che il sensore "
                    f"sia acceso e indossato (i Polar H10 spesso trasmettono "
                    f"solo se rilevano contatto con la pelle)."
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
                            f"Nessun campione ricevuto da oltre {self.stall_timeout:.0f}s: "
                            f"stream BLE bloccato (il device risulta ancora 'connesso' ma "
                            f"non invia piu' notifiche)."
                        )
                        break

                try:
                    await client.write_gatt_char(
                        PMD_CONTROL_UUID, ECG_STOP_CMD, response=True
                    )
                    await client.stop_notify(PMD_DATA_UUID)
                except Exception:
                    pass  # in fase di stop, ok se il device è già disconnesso

        except Exception as exc:  # pragma: no cover - dipende dall'hardware
            self.last_error = str(exc)
        finally:
            self.connected = False
            self.streaming = False

    def _thread_target(self):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loop.run_until_complete(self._run())
        loop.close()

    # ---------------- API pubblica (sincrona) ----------------
    def start(self):
        """Avvia connessione e streaming in un thread background."""
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self.last_error = None
        self._thread = threading.Thread(target=self._thread_target, daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0):
        """Ferma lo streaming e attende la disconnessione pulita."""
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=timeout)

    def is_running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())