"""Connettore MDP Link della visione: legge lo schermo del treno simulato (display sinistro e destro del DMI) e risponde a
«e' comparsa questa icona?», «c'e' questo testo?», «lo schermo e' nello stato Level?». Specifica: `docs/mdp-link/connettore-visione-v1.md`.

La libreria di visione `dmi_computer_vision` e' del collega e NON si modifica: qui si usa solo da fuori (`FrameProcessor`,
`annotate_frame`, `LatestState`, `supported_icon_names`).

Un solo componente, `vision` (solo `real`, capacita' `frame_capture`):
  * segnali `acceso`, `valido`, `schermo`, `trovato`, `testo_letto` (si leggono); stato `health`;
  * azioni `avvia`, `ferma`, `verifica_testo`, `verifica_icona`, `verifica_scenario`, `interrompi` (nessuna muove il robot).

Come lavora (per sessione):
  * UN thread lettore (`dmivision-reader`) chiama la sorgente e tiene nello slot l'ULTIMO fotogramma; nessun altro la legge
    (nemmeno `capture_frame`);
  * a visione accesa un secondo thread (`dmivision-processor`) passa ogni fotogramma nuovo dalla libreria; il risultato sta in un
    `LatestState` e, per il video verso il sito, in una cache col suo fotogramma;
  * le Verifiche guardano lo stato fresco (non piu' vecchio di `max_age_s`); il testo non trovato NON e' un errore.

Si lancia come ogni connettore:

    py -m mdp_connectors.DmiVision.connector --config connector.json

`connector.json` ha `mdp`, `connector` (`dmivision`), `description` e la sezione `vision` (vedi `sources.py` e il README). La
versione qui sotto deve essere quella di `manifest.json` (lo controlla `test_dmivision.py`).
"""

import argparse
import json
import logging
import os
import signal as os_signal
import threading
import time
import unicodedata

from mdp_link import Component, ConfigError, Connector, action, error, ok, param, run, signal, state

from mdp_connectors.DmiVision import sources
from mdp_connectors.DmiVision import thumbnails as thumbs_module

NAME = "dmivision"
VERSION = "1.0.0"  # = "version" di manifest.json (lo controlla test_dmivision.py)

log = logging.getLogger("dmivision")

HERE = os.path.dirname(os.path.abspath(__file__))
BLOCKS_FILE = os.path.join(HERE, "blocks.json")
PROFILES_DIR = os.path.join(HERE, "profili")  # `profili/<componente>/<nome>.json`

# Gli otto stati dello schermo destro che la libreria sa riconoscere (`title_state`, `evaluation/validation.py`, senza
# `unknown`): la libreria non ha una funzione che li elenchi, il test `test_the_scenarios_are_the_states_of_the_library` li confronta.
SCENARI = ["Main", "Driver ID", "Level", "Train Data", "Validate Train Data", "Train Data (1/2)", "Train Data (2/2)",
           "Train Running Number"]

SETTLE_S = 0.3  # il ritorno di una Verifica e' trattenuto: un intervallo di lettura (200 ms) piu' un margine
MAX_AGE_S = 3.0  # un risultato piu' vecchio non e' fresco (una lettura dei testi puo' durare piu' di 1 s)
FIRST_RESULT_S = 5.0  # `avvia` aspetta il primo risultato al massimo cosi'
LOOK_EVERY_S = 0.1  # durante un'attesa si riguarda ogni 0,1 s
MAX_WAIT_S = 60.0
MAX_GAP_S = 1.0  # come nel flusso della libreria (FrameProcessor)
JPEG_QUALITY = 80

VISION_OFF_TEXT = "VISION_OFF: Visione spenta: usa il blocco Avvio Vision."


def icon_names():
    """I nomi delle icone della libreria, ORDINATI (la libreria li da' in un insieme: senza ordine il describe cambierebbe da
    un avvio all'altro e chiederebbe una nuova approvazione)."""
    try:
        from dmi_computer_vision.src.dmi.detection.icons import supported_icon_names
        return sorted(supported_icon_names())
    except Exception as exc:  # noqa: BLE001 -- cartella delle icone o OpenCV mancanti: il connettore parte lo stesso
        log.warning("the icon names of the vision library are not available: %s", exc)
        return []


def normalize(text):
    """Per il confronto del testo: senza maiuscole, senza accenti e con gli spazi singoli."""
    decomposed = unicodedata.normalize("NFKD", text)
    plain = "".join(c for c in decomposed if not unicodedata.combining(c))
    return " ".join(plain.casefold().split())


def screen_texts(screen):
    """I testi letti nello stato compatto (`compact_state`): titolo destro, valore del campo, titolo sinistro (solo treno)."""
    right, left = screen["right_display"], screen["left_display"]
    found = [right.get("title")]
    found += [field.get("value") for field in (right.get("fields") or {}).values()]
    found.append(left.get("title"))
    return [text.strip() for text in found if isinstance(text, str) and text.strip()]


def _library_processor():
    from dmi_computer_vision.src.dmi.pipeline.frame_processor import FrameProcessor
    return FrameProcessor(max_gap_seconds=MAX_GAP_S)


def _library_annotate(image, result):
    from dmi_computer_vision.src.dmi.output.annotation import annotate_frame
    return annotate_frame(image, result)


def _error_text(exc):
    return str(exc) or exc.__class__.__name__


def _safe_close(source):
    try:
        source.close()
    except Exception:  # noqa: BLE001
        log.exception("the source of the vision did not close cleanly")


class Vision(Component):
    name = "vision"  # id sul sito: dmivision.vision
    label = "Visione"
    icon = "camera"
    modes = ("real",)  # niente simulazione: non c'e' nulla da simulare
    capabilities = ["frame_capture"]
    profile = "vision_base"  # il profilo predefinito: `profili/vision/vision_base.json`
    polling_interval_ms = 200

    def __init__(self, section=None, *, source_factory=None, processor_factory=None, annotate=None,
                 settle_s=SETTLE_S, max_age_s=MAX_AGE_S, first_result_s=FIRST_RESULT_S):
        """`section`: la sezione `vision` di connector.json. Gli altri argomenti servono ai test (sorgente, elaboratore e
        annotazione finti; tempi corti): i valori predefiniti sono quelli veri."""
        self._cfg = sources.parse_section(section)
        self._source_factory = source_factory or sources.open_source
        self._processor_factory = processor_factory or _library_processor
        self._annotate = annotate or _library_annotate
        self.settle_s = settle_s
        self.max_age_s = max_age_s
        self.first_result_s = first_result_s
        self._cond = threading.Condition()  # protegge lo slot del fotogramma
        self._vlock = threading.Lock()  # protegge l'accensione della visione
        self._sig_lock = threading.Lock()  # protegge `trovato` e `testo_letto`
        self._interrupt = threading.Event()
        self._closing = threading.Event()
        self._reset()

    def _reset(self):
        self._image = self._index = self._received_at = None  # lo slot: ultimo fotogramma, indice, ora di ricezione
        self._source = self._reader = self._rstop = None
        self._source_error = ""
        self._processing_error = ""
        self._began_at = None
        self._on = False
        self._on_since = 0.0
        self._latest = self._pstop = self._pthread = None
        self._cached = None  # (indice, fotogramma, risultato) dell'ultimo fotogramma elaborato
        self._annotated = None  # (indice, immagine annotata)
        self._found = False
        self._text = ""

    # -- la sessione -----------------------------------------------------------------------------------------------

    def begin(self, mode):
        """Ogni sessione parte a visione spenta, con `trovato` falso e `testo_letto` vuoto. Non aspetta la camera."""
        self._reset()
        self._closing.clear()
        self._interrupt.clear()
        self._began_at = time.monotonic()
        self._rstop = threading.Event()
        self._reader = threading.Thread(target=self._read_loop, args=(self._rstop,), name="dmivision-reader", daemon=True)
        self._reader.start()

    def end(self):
        """Ferma elaborazione e lettore e chiude la sorgente, in meno di un secondo."""
        self._closing.set()
        self._interrupt.set()
        if self._rstop is not None:
            self._rstop.set()
        with self._cond:
            source = self._source
            self._cond.notify_all()
        closer = None
        if source is not None:  # la chiusura di una camera puo' durare: in disparte, con un tempo massimo
            closer = threading.Thread(target=_safe_close, args=(source,), name="dmivision-closer", daemon=True)
            closer.start()
        self._stop_vision(join_s=0.25)
        if closer is not None:
            closer.join(0.25)
        reader = self._reader
        if reader is not None and reader is not threading.current_thread():
            reader.join(0.25)
        with self._cond:
            self._image = self._index = self._received_at = None

    def _read_loop(self, stop):
        source = None
        try:
            source = self._source_factory(self._cfg)
            with self._cond:
                if not stop.is_set():
                    self._source = source
            while not stop.is_set():
                packet = source.read()
                with self._cond:
                    if stop.is_set():  # la sessione e' finita mentre si leggeva: il fotogramma non e' piu' di nessuno
                        break
                    self._image, self._index, self._received_at = packet.image, packet.capture_index, packet.received_at
                    self._cond.notify_all()
        except Exception as exc:  # noqa: BLE001 -- un errore della sorgente non fa cadere il connettore
            if not stop.is_set():
                self._source_error = _error_text(exc)
                log.warning("the source of the vision stopped: %s", self._source_error)
                with self._cond:  # il video del sito non resta fermo sull'ultimo fotogramma di una sorgente morta
                    self._image = self._index = self._received_at = None
        finally:
            if source is not None:
                _safe_close(source)

    # -- l'elaborazione (visione accesa) -------------------------------------------------------------------------------

    def _fresh(self):
        latest = self._latest
        if latest is None or not self._on:
            return None
        return latest.get(max_age_seconds=self.max_age_s)

    def _process_loop(self, processor, latest, stop):
        last_index, base, last_ts = None, None, None
        try:
            while not stop.is_set():
                with self._cond:
                    while not stop.is_set() and (self._image is None or self._index == last_index):
                        self._cond.wait(0.05)
                    if stop.is_set():
                        return
                    image, index, received = self._image, self._index, self._received_at
                last_index = index
                base = received if base is None else base
                timestamp = max(received - base, 0.0)
                if last_ts is not None and timestamp <= last_ts:  # i tempi della libreria crescono sempre
                    timestamp = last_ts + 1e-6
                last_ts = timestamp
                result = processor.process(image, timestamp)
                latest.publish(result, capture_index=index, received_at=received, processed_at=time.monotonic(),
                               frame_size=(image.shape[1], image.shape[0]))
                with self._vlock:
                    if not stop.is_set():
                        self._cached = (index, image, result)
        except Exception as exc:  # noqa: BLE001 -- per esempio Tesseract non installato: la visione si spegne
            if not stop.is_set():
                self._fail(exc)

    def _fail(self, exc):
        self._processing_error = _error_text(exc)
        log.warning("the vision stopped: %s", self._processing_error)
        self._stop_vision(join_s=0.0)

    def _stop_vision(self, join_s=1.0):
        """Spegne l'elaborazione (la sorgente resta aperta). Si puo' chiamare anche dal thread dell'elaborazione."""
        with self._vlock:
            stop, thread, latest = self._pstop, self._pthread, self._latest
            self._on = False
            self._pstop = self._pthread = self._latest = None
            self._cached = self._annotated = None
        if stop is not None:
            stop.set()
        with self._cond:
            self._cond.notify_all()
        if thread is not None and thread is not threading.current_thread() and join_s > 0:
            thread.join(join_s)
        if latest is not None:
            latest.__exit__(None, None, None)

    # -- segnali e stato -----------------------------------------------------------------------------------------------

    @signal(type="BOOL", description="La visione sta elaborando i fotogrammi.")
    def acceso(self):
        return self._on

    @signal(type="BOOL", description="C'e' un risultato fresco (non piu' vecchio di 3 s).")
    def valido(self):
        return self._fresh() is not None

    @signal(type="STRING", description="Lo stato dello schermo destro riconosciuto; vuoto se la visione e' spenta o non c'e' un risultato fresco.")
    def schermo(self):
        snapshot = self._fresh()
        return snapshot["state"]["right_display"]["state"] if snapshot is not None else ""

    @signal(type="BOOL", description="Esito dell'ultima Verifica.")
    def trovato(self):
        with self._sig_lock:
            return self._found

    @signal(type="STRING", description="Il testo in cui l'ultima Verifica testo ha trovato il cercato (altrimenti l'ultimo letto).")
    def testo_letto(self):
        with self._sig_lock:
            return self._text

    @state
    def health(self):
        return self.diagnostics()["severity"]

    def _problem(self):
        if self._source_error:
            return "Sorgente dei fotogrammi: %s" % self._source_error
        if self._processing_error:
            return "Elaborazione della visione fallita: %s" % self._processing_error
        if self._began_at is None:
            return ""
        now = time.monotonic()
        with self._cond:
            received = self._received_at
        if now - (received if received is not None else self._began_at) > self.max_age_s:
            return "Non arrivano fotogrammi dalla sorgente da piu' di %g s." % self.max_age_s
        if self._on and now - self._on_since > self.max_age_s and self._fresh() is None:
            return "Nessun risultato dalla visione da piu' di %g s." % self.max_age_s
        return ""

    def diagnostics(self):
        problem = self._problem()
        if problem:
            return {"severity": "Warning", "code": "DMIVISION_PROBLEM", "message": problem}
        return {"severity": "Info", "code": "OK", "message": ""}

    # -- azioni ----------------------------------------------------------------------------------------------------------

    @action(timeout_s=10, moves=False, description="Accende la visione e aspetta il primo risultato (al massimo 5 s).")
    def avvia(self):
        if self._on:
            return ok("Visione gia' accesa.")
        self._processing_error = ""
        if self._source_error:
            return error("NO_FRAME: sorgente dei fotogrammi non disponibile: %s" % self._source_error)
        try:
            processor = self._processor_factory()
        except Exception as exc:  # noqa: BLE001
            self._processing_error = _error_text(exc)
            return error("VISION_FAILED: %s" % self._processing_error)
        from dmi_computer_vision.src.dmi.output.latest_state import LatestState  # qui e non in testa: senza OpenCV il connettore parte lo stesso
        latest = LatestState()
        latest.__enter__()
        stop = threading.Event()
        thread = threading.Thread(target=self._process_loop, args=(processor, latest, stop), name="dmivision-processor", daemon=True)
        with self._vlock:
            self._latest, self._pstop, self._pthread = latest, stop, thread
            self._on_since = time.monotonic()
            self._on = True
        thread.start()
        deadline = time.monotonic() + self.first_result_s
        while True:
            if latest.get(max_age_seconds=self.max_age_s) is not None:
                return ok("Visione accesa.")
            if not self._on or self._pstop is not stop:  # l'elaborazione e' fallita (o la sessione e' finita)
                return error("VISION_FAILED: %s" % (self._processing_error or "la visione si e' fermata"))
            if time.monotonic() >= deadline:
                self._stop_vision()
                return error("NO_FRAME: nessun risultato dalla visione entro %g s: controlla la sorgente." % self.first_result_s)
            self._closing.wait(0.02)

    @action(timeout_s=5, moves=False, description="Spegne la visione (la sorgente resta aperta).")
    def ferma(self):
        was_on = self._on
        self._stop_vision()
        with self._sig_lock:
            self._found = False
        return ok("Visione spenta." if was_on else "Visione gia' spenta.")

    @action(params=[param("testo", "STRING"), param("attesa_s", "REAL", required=False, min=0, max=MAX_WAIT_S)],
            timeout_s=70, moves=False, stop_action="interrompi", on_link_loss="stop",
            description="Cerca un testo sullo schermo (senza maiuscole, spazi doppi e accenti); attesa_s 0 = una sola occhiata.")
    def verifica_testo(self, testo, attesa_s=0):
        wanted = normalize(testo)
        if not wanted:
            return self._answer(error("EMPTY_TEXT: il testo da cercare e' vuoto."), False)

        def check(screen):
            texts = screen_texts(screen)
            for text in texts:
                if wanted in normalize(text):
                    return True, text
            return False, (texts[-1] if texts else "")

        return self._verify(check, attesa_s, "Testo trovato", writes_text=True)

    @action(params=[param("icona", "STRING", allowed=icon_names()), param("attesa_s", "REAL", required=False, min=0, max=MAX_WAIT_S)],
            timeout_s=70, moves=False, stop_action="interrompi", on_link_loss="stop",
            description="Cerca un'icona in un riquadro dello schermo sinistro; attesa_s 0 = una sola occhiata.")
    def verifica_icona(self, icona, attesa_s=0):
        def check(screen):
            return any(box.get("icon") == icona for box in screen["left_display"]["boxes"].values()), ""

        return self._verify(check, attesa_s, "Icona trovata")

    @action(params=[param("scenario", "STRING", allowed=SCENARI), param("attesa_s", "REAL", required=False, min=0, max=MAX_WAIT_S)],
            timeout_s=70, moves=False, stop_action="interrompi", on_link_loss="stop",
            description="Controlla che lo schermo destro sia in uno stato; attesa_s 0 = una sola occhiata.")
    def verifica_scenario(self, scenario, attesa_s=0):
        def check(screen):
            return screen["right_display"]["state"] == scenario, ""

        return self._verify(check, attesa_s, "Scenario trovato")

    @action(timeout_s=5, moves=False, description="Interrompe l'attesa di una Verifica in corso.")
    def interrompi(self):
        self._interrupt.set()
        return ok("Attesa interrotta.")

    # -- le Verifiche ------------------------------------------------------------------------------------------------

    def _write(self, found, text=None):
        with self._sig_lock:
            self._found = found
            if text is not None:
                self._text = text

    def _answer(self, outcome, found, text=None):
        """Scrive `trovato` (e il testo) PRIMA dell'esito, poi trattiene il ritorno: valore ed esito viaggiano su canali diversi."""
        self._write(found, text)
        self._closing.wait(self.settle_s)
        return outcome

    def _verify(self, check, attesa_s, found_text, writes_text=False):
        if not self._on or self._closing.is_set():
            return self._answer(error(VISION_OFF_TEXT), False)
        wait_s = max(0.0, min(float(attesa_s), MAX_WAIT_S))
        self._interrupt.clear()
        self._write(False)  # `trovato` e' l'esito di QUESTA verifica: non resta quello della precedente mentre aspetta
        deadline = time.monotonic() + wait_s
        seen = interrupted = hit = False
        text = ""
        while True:
            latest = self._latest
            if not self._on or latest is None:  # si e' spenta durante l'attesa (per esempio l'elaborazione e' fallita)
                return self._answer(error(VISION_OFF_TEXT), False)
            snapshot = latest.get(max_age_seconds=self.max_age_s)
            if snapshot is not None:
                seen = True
                hit, text = check(snapshot["state"])
                if hit:
                    break
            remaining = deadline - time.monotonic()
            if wait_s <= 0 or remaining <= 0:
                break
            if self._interrupt.wait(min(LOOK_EVERY_S, remaining)) or self._closing.is_set():
                interrupted = True
                break
        if not seen and not interrupted:
            return self._answer(error("NO_FRAME: nessun fotogramma fresco dalla visione."), False)
        written = text if writes_text and seen else None
        if hit:
            return self._answer(ok("%s: %s" % (found_text, text) if text else found_text), True, written)
        return self._answer(ok("Interrotta." if interrupted else "Non trovato."), False, written)

    # -- fotogrammi verso il sito -------------------------------------------------------------------------------------

    def capture_frame(self, max_width=None):
        """UN JPEG dall'ultimo fotogramma nello slot: MAI dalla sorgente. A visione accesa e' il fotogramma elaborato per
        ultimo, annotato col SUO risultato (una volta per fotogramma); a visione spenta e' quello grezzo."""
        with self._cond:
            image = self._image
        if image is None:
            return None
        with self._vlock:
            cached = self._cached if self._on else None
        if cached is not None:
            image = self._annotated_image(cached)
        import cv2
        height, width = image.shape[:2]
        if max_width and width > max_width:
            image = cv2.resize(image, (max_width, max(1, round(height * max_width / width))), interpolation=cv2.INTER_AREA)
        done, jpeg = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY])
        if not done:
            return None
        return jpeg.tobytes(), image.shape[1], image.shape[0]

    def _annotated_image(self, cached):
        index, image, result = cached
        done = self._annotated
        if done is not None and done[0] == index:
            return done[1]
        try:
            picture = self._annotate(image, result)
        except Exception:  # noqa: BLE001 -- se l'annotazione non riesce si manda il fotogramma grezzo
            log.warning("the frame could not be annotated: sending it as it is", exc_info=True)
            picture = image
        self._annotated = (index, picture)
        return picture

    def test_connection(self):
        if self._source_error:
            return {"status": "not_responding", "detail": "the frame source does not work: %s" % self._source_error}
        return {"status": "responding", "detail": "dmivision is up"}


# -- avvio -------------------------------------------------------------------------------------------------------------------

def read_vision_section(config_path):
    """La sezione `vision` del file di configurazione ({} se manca il file o la sezione)."""
    if not config_path or not os.path.exists(config_path):
        return {}
    try:
        with open(config_path, encoding="utf-8") as handle:
            cfg = json.load(handle)
    except ValueError as exc:
        raise ConfigError("config file %r is not valid JSON: %s" % (config_path, exc))
    return cfg.get("vision", {}) if isinstance(cfg, dict) else {}


def build(config_path, timing=None, icons_dir=None, thumbnails=True, **component_options):
    """Il connettore. `component_options` (sorgente, elaboratore, tempi) servono ai test. Le miniature delle icone (FB79, FB82)
    si annunciano sul canale dei file, una per icona che ha un'immagine (`icons_dir`: la cartella delle icone, di norma quella della
    libreria; `thumbnails=False` per non annunciarle)."""
    section = read_vision_section(config_path)
    connector = Connector([Vision(section, **component_options)], config_path, version=VERSION, vendor="dmi", model="DMI vision",
                          timing=timing, blocks=BLOCKS_FILE if os.path.exists(BLOCKS_FILE) else None,
                          profiles=PROFILES_DIR if os.path.isdir(PROFILES_DIR) else None)
    if thumbnails:
        try:
            names = icon_names()
            found = thumbs_module.icon_thumbnails(icons_dir, set(names) if names else None)
            thumbs_module.announce_thumbnails(connector, Vision.name, "icona", found)
        except Exception as exc:  # noqa: BLE001 -- le miniature sono facoltative: il connettore parte lo stesso
            log.warning("the thumbnails of the icons are not announced: %s", exc)
    return connector


def _close_in_order(signum, frame):
    raise KeyboardInterrupt  # `run` lo prende e chiude con ordine, come con Ctrl+C


def main(argv=None):
    parser = argparse.ArgumentParser(description="Connettore MDP Link della visione (lettura dello schermo del DMI)")
    parser.add_argument("--config", default="connector.json")
    args = parser.parse_args(argv)
    for signal_name in ("SIGTERM", "SIGBREAK"):  # la richiesta di chiusura dell'ospite
        if hasattr(os_signal, signal_name):
            os_signal.signal(getattr(os_signal, signal_name), _close_in_order)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        connector = build(args.config)
    except ConfigError as exc:
        raise SystemExit("configuration error: %s" % exc)
    run(connector)


if __name__ == "__main__":
    main()
