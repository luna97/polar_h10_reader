"""
recorder_cli.py

Script da riga di comando per registrare l'ECG del Polar H10 su file .npz,
pensato anche per sessioni lunghe/incustodite (es. registrazioni notturne):

  - riconnessione automatica se il BLE si disconnette a meta' sessione
    (portata, interferenze, batteria del sensore...), invece di fermarsi
    silenziosamente;
  - salvataggio a checkpoint periodici sul file di output, cosi' se qualcosa
    va storto (crash, Mac che va comunque in sleep, kill del processo) non
    si perde l'intera registrazione ma solo l'ultimo intervallo di checkpoint.

Uso:
    uv run python recorder_cli.py --output ecg_001.npz --duration 60
    uv run python recorder_cli.py --output ecg_001.npz          # fino a Ctrl+C
    uv run python recorder_cli.py --address AA:BB:CC:DD:EE:FF --output ecg_001.npz

Esempio per una registrazione notturna di 8 ore, con checkpoint ogni 5 minuti,
mantenendo il Mac sveglio e lo script vivo anche chiudendo il terminale:

    nohup caffeinate -i -s uv run python recorder_cli.py \
        --output overnight.npz --duration 28800 --checkpoint-minutes 5 \
        > overnight.log 2>&1 &
    disown

Il file .npz risultante contiene (stream continuo, nessun timestamp
per-campione: assume campionamento uniforme a 'frequency' Hz a partire
da 'datetime_acquisition'):
    ecg                  -> np.ndarray int32, valori ECG in microvolt
    datetime_acquisition -> stringa ISO 8601 dell'inizio registrazione
    frequency             -> frequenza di campionamento in Hz (130)

Nota: in caso di riconnessione, l'eventuale piccolo gap di campioni persi
durante la disconnessione non viene rappresentato nell'array (che resta uno
stream uniforme a 130 Hz) -- vedi il log per il numero di riconnessioni
avvenute durante la sessione.

Caricamento successivo:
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
    """Stampa un messaggio con timestamp, sempre flushato subito.

    Serve soprattutto quando lo stdout e' rediretto su file (es. sessioni
    overnight con 'nohup ... > overnight.log'): in quel caso Python passa
    a un buffering a blocchi invece che a riga, quindi senza flush=True i
    messaggi restano invisibili nel file finche' il buffer non si riempie
    o il processo termina.
    """
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{timestamp}] {message}", file=file or sys.stdout, flush=True)


def main():
    # Belt-and-suspenders: forza il line-buffering anche per output che non
    # passa da log() (es. eventuali print/warning di librerie terze come
    # bleak/asyncio), cosi' non restano bloccati nel buffer di processo.
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)

    parser = argparse.ArgumentParser(description="Registra ECG da Polar H10 su .npz")
    parser.add_argument("--output", "-o", required=True, help="Percorso del file .npz di output")
    parser.add_argument(
        "--duration", "-d", type=float, default=None,
        help="Durata totale della registrazione in secondi, riconnessioni incluse "
             "(default: finché non premi Ctrl+C)",
    )
    parser.add_argument(
        "--address", "-a", default=None,
        help="Indirizzo BLE del dispositivo (opzionale, altrimenti auto-discovery per nome)",
    )
    parser.add_argument(
        "--name-prefix", default="Polar H10",
        help="Prefisso del nome del dispositivo da cercare (default: 'Polar H10')",
    )
    parser.add_argument(
        "--checkpoint-minutes", type=float, default=5.0,
        help="Ogni quanti minuti salvare un checkpoint sul file di output (default: 5). "
             "Imposta 0 per disabilitare i checkpoint e salvare solo alla fine.",
    )
    parser.add_argument(
        "--reconnect-wait", type=float, default=5.0,
        help="Secondi di attesa prima di ritentare la connessione dopo una disconnessione "
             "(default: 5)",
    )
    parser.add_argument(
        "--max-reconnect-attempts", type=int, default=0,
        help="Numero massimo di tentativi di riconnessione consecutivi falliti prima di "
             "arrendersi. 0 = illimitati (default, consigliato per sessioni incustodite).",
    )
    args = parser.parse_args()

    output_path = args.output
    if not output_path.endswith(".npz"):
        output_path += ".npz"

    checkpoint_seconds = args.checkpoint_minutes * 60.0

    # Accumulo leggero: solo interi (microvolt), non oggetti ECGSample interi,
    # per tenere la memoria sotto controllo su registrazioni di molte ore.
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
        log(f"Checkpoint ({reason}): {len(values)} campioni salvati in {output_path}")

    session_start = time.time()
    last_checkpoint_at = session_start
    consecutive_failed_attempts = 0
    reconnections = 0
    total_attempts = 0

    log(
        f"Avvio registrazione: output={output_path}, "
        f"durata={'illimitata' if args.duration is None else f'{args.duration:.0f}s'}, "
        f"checkpoint ogni {args.checkpoint_minutes} min, "
        f"dispositivo={args.address or f'auto-discovery ({args.name_prefix})'}"
    )

    while True:
        if stop_requested["flag"]:
            break
        if args.duration is not None and (time.time() - session_start) >= args.duration:
            break

        total_attempts += 1
        log(f"Tentativo di connessione #{total_attempts} ({args.address or args.name_prefix})...")

        streamer = PolarH10ECGStreamer(
            device_name_prefix=args.name_prefix,
            address=args.address,
            on_sample=on_sample,
        )
        streamer.start()

        # Attende la connessione di questo tentativo
        t0 = time.time()
        while not streamer.streaming and not streamer.last_error:
            if time.time() - t0 > 20:
                streamer.last_error = "Timeout durante la connessione."
                break
            time.sleep(0.2)

        if streamer.last_error:
            consecutive_failed_attempts += 1
            log(f"Errore di connessione: {streamer.last_error}", file=sys.stderr)
            streamer.stop()
            if (
                args.max_reconnect_attempts
                and consecutive_failed_attempts >= args.max_reconnect_attempts
            ):
                log(
                    f"Raggiunto il numero massimo di tentativi "
                    f"({args.max_reconnect_attempts}); interrompo.",
                    file=sys.stderr,
                )
                break
            log(f"Ritento tra {args.reconnect_wait:.0f}s...")
            time.sleep(args.reconnect_wait)
            continue

        consecutive_failed_attempts = 0
        if reconnections == 0:
            log(f"Connesso. Streaming ECG a {ECG_SAMPLING_FREQ_HZ} Hz. Premi Ctrl+C per fermare.")
        else:
            log(f"Riconnesso (tentativo #{reconnections}). Streaming ripreso.")

        # Ciclo di streaming per questa connessione: resta qui finche' non
        # arriva uno stop richiesto, la durata totale scade, o la
        # connessione cade (streamer.last_error si popola).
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
                # Il thread BLE e' terminato senza settare last_error (caso
                # raro, ma trattato comunque come disconnessione).
                disconnected_unexpectedly = True
                break

            time.sleep(0.2)
            # print(f"\rCampioni ricevuti: {len(values)}", end="", flush=True)

            if checkpoint_seconds > 0 and (time.time() - last_checkpoint_at) >= checkpoint_seconds:
                print()  # a capo dopo il contatore in-place
                checkpoint("periodico")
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
                f"Connessione persa (errore: {streamer.last_error or 'sconosciuto'}). "
                f"Salvo un checkpoint e ritento tra {args.reconnect_wait:.0f}s..."
            )
            checkpoint(f"dopo disconnessione #{reconnections}")
            last_checkpoint_at = time.time()
            time.sleep(args.reconnect_wait)
            continue

        break  # uscita pulita non prevista da nessuno dei casi sopra

    if not values:
        log("Nessun campione ricevuto: nulla da salvare.", file=sys.stderr)
        sys.exit(1)

    checkpoint("finale")
    log(
        f"Registrazione terminata: {len(values)} campioni totali, "
        f"{reconnections} riconnessioni, salvati in {output_path}"
    )


if __name__ == "__main__":
    main()