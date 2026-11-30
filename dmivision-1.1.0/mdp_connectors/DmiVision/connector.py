"""Connettore MDP Link per una cattura V2 del DMI.

Avvia salva un risultato completo o parziale. Le Verifiche leggono il risultato
salvato; un nuovo Avvia serve per osservare un altro schermo.
"""
import argparse
import json
import logging
import os
from pathlib import Path
import signal as os_signal
import threading
import unicodedata

from mdp_link import Component, ConfigError, Connector, action, error, ok, param, run, signal, state

from dmi_vision_v2.capture import CaptureCancelled, CaptureRunner
from mdp_connectors.DmiVision import sources
from mdp_connectors.DmiVision import thumbnails as thumbs_module

NAME = "dmivision"
VERSION = "1.1.0"

log = logging.getLogger(NAME)
HERE = Path(__file__).resolve().parent
BLOCKS_FILE = HERE / "blocks.json"
PROFILES_DIR = HERE / "profili"

SCENARI = ["Main", "Driver ID", "Level", "Train Data", "Validate Train Data", "Train Data (1/2)", "Train Data (2/2)",
           "Train Running Number"]
MAX_WAIT_S = 60.0
SETTLE_S = 0.3
NO_RESULT = "NO_RESULT: Nessun risultato salvato. Usa il blocco Avvio Vision."


def icon_names():
    """Le icone della libreria, ordinate per un catalogo stabile."""
    try:
        from dmi_computer_vision.src.dmi.shared.detection.icons import supported_icon_names
        return sorted(supported_icon_names())
    except Exception as exc:
        log.warning("the icon names of the vision library are not available: %s", exc)
        return []


def normalize(text):
    decomposed = unicodedata.normalize("NFKD", text)
    plain = "".join(c for c in decomposed if not unicodedata.combining(c))
    return " ".join(plain.casefold().split())


def screen_texts(screen):
    titles, fields = screen["titles"], screen["fields"]
    values = [titles.get("right"), *fields.values(), titles.get("left")]
    return [text.strip() for text in values if isinstance(text, str) and text.strip()]


class Vision(Component):
    name = "vision"
    label = "Visione"
    icon = "camera"
    modes = ("real",)
    capabilities = ["frame_capture"]
    profile = "vision_base"
    polling_interval_ms = 200

    def __init__(self, section=None, *, directory=None, runner=None, settle_s=SETTLE_S):
        self._source, self._output, self._mapping = sources.parse_section(section, directory)
        self._runner = runner if runner is not None else CaptureRunner()
        self._settle_s = settle_s
        self._lock = threading.Lock()
        self._active = None
        self._closing = threading.Event()
        self._saved = None
        self._found, self._text = False, ""
        self._warning = ""
        self.announce_result = None

    def begin(self, mode):
        with self._lock:
            self._closing = threading.Event()
            self._saved = None
            self._found, self._text = False, ""
            self._warning = ""

    def end(self):
        with self._lock:
            self._closing.set()
            if self._active is not None:
                self._active.set()
            self._saved = None
            self._found, self._text = False, ""

    @signal(type="BOOL", description="Cattura V2 in corso.")
    def acceso(self):
        with self._lock:
            return self._active is not None

    @signal(type="BOOL", description="Il risultato salvato contiene una osservazione.")
    def valido(self):
        with self._lock:
            return self._saved is not None and self._saved.snapshot["recognized"] is not None

    @signal(type="STRING", description="Lo stato dello schermo destro nel risultato salvato.")
    def schermo(self):
        with self._lock:
            recognized = self._saved.snapshot["recognized"] if self._saved is not None else None
            return (recognized["screen"] or "") if recognized is not None else ""

    @signal(type="BOOL", description="Esito dell'ultima Verifica.")
    def trovato(self):
        with self._lock:
            return self._found

    @signal(type="STRING", description="Testo letto dall'ultima Verifica testo.")
    def testo_letto(self):
        with self._lock:
            return self._text

    @signal(type="BOOL", description="Il JSON della cattura e' disponibile.")
    def risultato_pronto(self):
        with self._lock:
            return self._saved is not None

    @signal(type="STRING", description="Esito della cattura salvata: complete o partial.")
    def blocco(self):
        with self._lock:
            return self._saved.snapshot["status"] if self._saved is not None else ""

    @signal(type="STRING", description="Nome del file JSON salvato; vuoto prima della cattura.")
    def file_risultato(self):
        with self._lock:
            return self._saved.path.name if self._saved is not None else ""

    @state
    def health(self):
        return self.diagnostics()["severity"]

    def diagnostics(self):
        with self._lock:
            if self._warning:
                return {"severity": "Warning", "code": "DMIVISION_PROBLEM", "message": self._warning}
        return {"severity": "Info", "code": "OK", "message": ""}

    @action(timeout_s=10, moves=False, stop_action="ferma", on_link_loss="stop",
            description="Cattura per un massimo di 5 s e salva il risultato JSON.")
    def avvia(self):
        with self._lock:
            if self._closing.is_set():
                return error("Sessione chiusa.")
            if self._active is not None:
                return error("VISION_BUSY: Cattura gia' in corso.")
            cancel = self._active = threading.Event()
            closing = self._closing
            self._saved = None
            self._found, self._text = False, ""
            self._warning = ""
        try:
            result = self._runner.run(self._source, self._output, mapping=self._mapping,
                                      preview=True, cancel_event=cancel)
            with self._lock:
                if closing is not self._closing or closing.is_set():
                    return error("Sessione chiusa.")
                snapshot = result.snapshot
                self._saved = result
                if snapshot["reason"] not in ("complete_lock", "deadline", "recording_ended"):
                    self._warning = snapshot["reason"]
            if self.announce_result is not None:
                try:
                    self.announce_result(result.path)
                except Exception as exc:
                    with self._lock:
                        if self._saved is result:
                            self._warning = "JSON salvato solo in locale: %s" % exc
                    log.warning("the snapshot could not be announced: %s", exc)
            return ok("Risultato %s: %s" % (snapshot["status"], result.path.name))
        except CaptureCancelled:
            return ok("Cattura interrotta.")
        except Exception as exc:
            with self._lock:
                if closing is self._closing:
                    self._warning = str(exc)
            return error("VISION_FAILED: %s" % exc)
        finally:
            with self._lock:
                self._active = None

    @action(timeout_s=5, moves=False, description="Interrompe una cattura in corso.")
    def ferma(self):
        with self._lock:
            if self._active is not None:
                self._active.set()
                return ok("Interruzione richiesta.")
        return ok("Nessuna cattura in corso.")

    @action(params=[param("testo", "STRING"), param("attesa_s", "REAL", required=False, min=0, max=MAX_WAIT_S)],
            timeout_s=70, moves=False, stop_action="interrompi", on_link_loss="stop",
            description="Cerca testo nel risultato salvato, senza distinzione di maiuscole e accenti.")
    def verifica_testo(self, testo, attesa_s=0):
        wanted = normalize(testo)

        def check(screen):
            texts = screen_texts(screen)
            for text in texts:
                if wanted in normalize(text):
                    return True, text
            return False, texts[-1] if texts else ""

        return self._verify(check, "Testo trovato", writes_text=True, empty=not wanted)

    @action(params=[param("icona", "STRING", allowed=icon_names()), param("attesa_s", "REAL", required=False, min=0, max=MAX_WAIT_S)],
            timeout_s=70, moves=False, stop_action="interrompi", on_link_loss="stop",
            description="Cerca un'icona nel risultato salvato.")
    def verifica_icona(self, icona, attesa_s=0):
        return self._verify(lambda screen: (icona in screen["icons"].values(), ""), "Icona trovata")

    @action(params=[param("scenario", "STRING", allowed=SCENARI), param("attesa_s", "REAL", required=False, min=0, max=MAX_WAIT_S)],
            timeout_s=70, moves=False, stop_action="interrompi", on_link_loss="stop",
            description="Verifica lo stato dello schermo destro nel risultato salvato.")
    def verifica_scenario(self, scenario, attesa_s=0):
        return self._verify(lambda screen: (screen["screen"] == scenario, ""), "Scenario trovato")

    @action(timeout_s=5, moves=False, description="Compatibilita' con il blocco Verifica; la lettura e' immediata.")
    def interrompi(self):
        return ok("La Verifica del risultato salvato non attende.")

    def _verify(self, check, message, *, writes_text=False, empty=False):
        with self._lock:
            self._found = False
            closing = self._closing
            if empty:
                result = error("EMPTY_TEXT: il testo da cercare e' vuoto.")
            elif self._saved is None:
                result = error(NO_RESULT)
            else:
                screen = self._saved.snapshot["recognized"]
                hit, text = check(screen) if screen is not None else (False, "")
                self._found = hit
                if writes_text:
                    self._text = text
                result = ok((f"{message}: {text}" if text else message) if hit else "Non trovato.")
        closing.wait(self._settle_s)
        return result

    def capture_frame(self, max_width=None):
        """JPEG dell'ultima cattura salvata; non apre una seconda sorgente."""
        with self._lock:
            picture = self._saved.preview if self._saved is not None else None
        if picture is None or not max_width or picture[1] <= max_width:
            return picture
        import cv2
        import numpy as np
        data, width, height = picture
        image = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            return None
        size = (max_width, max(1, round(height * max_width / width)))
        image = cv2.resize(image, size, interpolation=cv2.INTER_AREA)
        done, jpeg = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 80])
        return (jpeg.tobytes(), *size) if done else None

    def test_connection(self):
        return {"status": "responding", "detail": "dmivision is up; use Avvia to test the frame source"}


def read_vision_section(config_path):
    if not config_path or not os.path.exists(config_path):
        return {}
    try:
        with open(config_path, encoding="utf-8") as handle:
            document = json.load(handle)
    except ValueError as exc:
        raise ConfigError("config file %r is not valid JSON: %s" % (config_path, exc)) from exc
    if not isinstance(document, dict):
        raise ConfigError("connector.json must be a JSON object")
    return document.get("vision", {})


def build(config_path, timing=None, icons_dir=None, thumbnails=True, **component_options):
    directory = Path(config_path).expanduser().resolve().parent if config_path else Path.cwd()
    vision = Vision(read_vision_section(config_path), directory=directory, **component_options)
    connector = Connector([vision], config_path, version=VERSION, vendor="dmi", model="DMI vision",
                          timing=timing, blocks=str(BLOCKS_FILE), profiles=str(PROFILES_DIR))
    vision.announce_result = lambda path: connector.announce_file(
        Vision.name, path.read_bytes(), name=path.name, type="application/json", kind="file")
    if thumbnails:
        try:
            names = icon_names()
            found = thumbs_module.icon_thumbnails(icons_dir, set(names) if names else None)
            thumbs_module.announce_thumbnails(connector, Vision.name, "icona", found)
        except Exception as exc:
            log.warning("the thumbnails of the icons are not announced: %s", exc)
    return connector


def _close_in_order(signum, frame):
    raise KeyboardInterrupt


def main(argv=None):
    parser = argparse.ArgumentParser(description="Connettore MDP Link della visione DMI V2")
    parser.add_argument("--config", default="connector.json")
    args = parser.parse_args(argv)
    for signal_name in ("SIGTERM", "SIGBREAK"):
        if hasattr(os_signal, signal_name):
            os_signal.signal(getattr(os_signal, signal_name), _close_in_order)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        connector = build(args.config)
    except ConfigError as exc:
        raise SystemExit("configuration error: %s" % exc) from exc
    run(connector)


if __name__ == "__main__":
    main()
