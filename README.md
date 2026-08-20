# Registrazione ECG con Polar H10

Tre file:

- `polar_ecg.py` — libreria: connessione BLE al Polar H10 e parsing del flusso ECG grezzo (protocollo PMD).
- `recorder_cli.py` — script da riga di comando per registrare una sessione ECG su .npz.
- `streamlit_app.py` — UI di debug per vedere il segnale in tempo reale.

## Setup

Con [uv](https://docs.astral.sh/uv/):

```bash
uv sync
```

Questo crea un virtualenv locale in `.venv` e installa le dipendenze da
`pyproject.toml` (versioni bloccate in `uv.lock`). Poi esegui i comandi con
`uv run`, ad esempio:

```bash
uv run streamlit run streamlit_app.py
uv run python recorder_cli.py --output ecg_001.npz --duration 60
```

(In alternativa, attiva il venv con `source .venv/bin/activate` e usa
`streamlit` / `python` direttamente, senza `uv run`.)

Serve Bluetooth LE funzionante sul PC. Su macOS potrebbe essere necessario
autorizzare l'accesso Bluetooth al terminale/IDE nelle Preferenze di Sistema.
Su Linux assicurati che l'utente abbia i permessi per usare BlueZ (di solito
basta far parte del gruppo `bluetooth` o eseguire con permessi adeguati).

Il Polar H10 trasmette dati affidabilmente solo quando è **indossato** (serve
il contatto con la pelle per l'elettrodo).

## Uso da riga di comando

```bash
uv run python recorder_cli.py --output ecg_001.npz --duration 60
```

```bash
pkill -INT -f recorder_cli.py
```

Senza `--duration` registra finché non premi Ctrl+C. Se l'auto-discovery per
nome non trova il dispositivo, puoi passare l'indirizzo BLE esplicitamente
con `--address`.

Flag aggiuntivi pensati per sessioni lunghe/incustodite:

- `--checkpoint-minutes N` (default 5) — salva un checkpoint sul file di
  output ogni N minuti, così se lo script viene interrotto non perdi tutta
  la registrazione. `0` disabilita i checkpoint (salva solo alla fine).
- `--reconnect-wait N` (default 5) — secondi di attesa prima di ritentare la
  connessione se il BLE si disconnette a metà sessione.
- `--max-reconnect-attempts N` (default 0 = illimitati) — dopo N tentativi
  di riconnessione falliti consecutivi lo script si ferma invece di
  ritentare all'infinito.

Lo script tiene traccia della durata totale e del numero di campioni
attraverso eventuali riconnessioni: `--duration` conta il tempo totale della
sessione, non quello di ogni singola connessione.

### Registrazioni notturne/lunghe su macOS

```bash
nohup caffeinate -i -s uv run python recorder_cli.py \
    --output overnight.npz --duration 28800 --checkpoint-minutes 5 \
    > overnight.log 2>&1 &
disown
```

- `caffeinate -i -s` impedisce al Mac di andare in sleep automatico mentre
  lo script gira (non ha effetto se chiudi il coperchio senza un monitor
  esterno collegato: in quel caso il sistema si sospende comunque a livello
  hardware — lascia il coperchio aperto, oppure usa la modalità clamshell
  con monitor/tastiera esterni).
- `nohup ... &` + `disown` permette di chiudere il terminale senza uccidere
  il processo.
- `--duration 28800` = 8 ore; lo script si ferma da solo invece di dover
  fare Ctrl+C al mattino.
- Al mattino: `cat overnight.log` per vedere quanti campioni sono stati
  ricevuti e quante riconnessioni ci sono state.

Il file `.npz` risultante è uno stream continuo (nessun timestamp per
campione, si assume campionamento uniforme a 130 Hz) e contiene:

- `ecg` — array numpy `int32` con i valori ECG in microvolt
- `datetime_acquisition` — stringa ISO 8601 dell'istante del primo campione
- `frequency` — frequenza di campionamento in Hz (130)

Per ricaricarlo:

```python
import numpy as np
d = np.load("ecg_001.npz")
ecg = d["ecg"]
freq = int(d["frequency"])
dt_acq = str(d["datetime_acquisition"])
```

## UI di debug (Streamlit)

```bash
uv run streamlit run streamlit_app.py
```

Permette di:
- connettersi al sensore e vedere la forma d'onda ECG aggiornarsi ogni ~0.5 s;
- attivare/disattivare la registrazione in memoria;
- scaricare i campioni registrati come `.npz`.

## Note tecniche

- Il Polar H10 trasmette l'ECG grezzo a **130 Hz**, risoluzione 14 bit, valori
  in microvolt. Questi parametri sono fissi (non configurabili) per questo
  sensore.
- Il parsing gestisce solo il frame type "raw" (campioni a 24 bit non
  compressi), che è quello effettivamente usato dal Polar H10 per l'ECG.
- Ogni campione porta sia un timestamp lato host (`time.time()` al momento
  della ricezione via BLE) sia il timestamp interno del sensore in nanosecondi
  (`device_timestamp_ns`), utile per un allineamento più preciso se serve
  sincronizzare con altri segnali. Il Polar H10 raggruppa più campioni per
  ogni notifica BLE (in genere 10-16): i timestamp host vengono ricostruiti
  distribuendoli uniformemente a 130 Hz all'interno del pacchetto, non
  assegnando lo stesso istante a tutti (altrimenti il grafico mostrerebbe
  linee verticali innaturali).
- Il file `.npz` salvato **non** contiene timestamp per-campione: si assume
  uno stream continuo e uniforme a 130 Hz a partire da
  `datetime_acquisition`, il che riduce di molto la dimensione rispetto a un
  CSV con timestamp ripetuto per ogni riga. In caso di disconnessione BLE
  durante una registrazione, `recorder_cli.py` si riconnette
  automaticamente e continua ad accodare campioni allo stesso stream — ma
  l'eventuale piccolo gap temporale della disconnessione **non** viene
  rappresentato nell'array (resta uno stream uniforme a 130 Hz); il numero
  di riconnessioni avvenute viene comunque riportato nel log a fine
  sessione.
- I checkpoint periodici e il salvataggio finale usano una scrittura
  atomica (file temporaneo + rename) per evitare che un'interruzione a metà
  scrittura corrompa il `.npz` esistente.
- La UI Streamlit fa girare la connessione BLE in un thread separato con il
  proprio event loop asyncio. Il thread BLE **non** ha accesso al contesto di
  sessione di Streamlit, quindi i campioni non vengono mai scritti dentro
  `st.session_state` dal callback: vengono accumulati direttamente negli
  attributi `buffer` / `recording` dell'oggetto `PolarH10ECGStreamer` (un
  normale oggetto Python, sicuro da toccare da qualsiasi thread). In
  `session_state` viene tenuto solo il riferimento all'oggetto streamer,
  assegnato esclusivamente dal thread principale di Streamlit al click di
  "Connetti". La UI legge poi `streamer.buffer` / `streamer.recording` a
  ogni refresh del fragment.
- Questo va bene per debug/monitoraggio locale; se in futuro serve una
  pipeline di registrazione più robusta (multi-sessione, salvataggio
  incrementale su disco, gestione riconnessioni), conviene spostare la
  logica di acquisizione fuori da Streamlit e far parlare i due processi
  tramite un file o una coda condivisa.