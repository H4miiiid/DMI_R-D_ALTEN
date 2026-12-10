"""MDP Link connector for the observation-only DMI Vision V3 blocks."""

import argparse
from inspect import Parameter, signature
import json
import logging
from pathlib import Path
import signal as os_signal
import sqlite3
from threading import Event, Lock, Thread
from time import monotonic

from mdp_link import Component, ConfigError, Connector, action, error, ok, param, run, signal, state
from dmi_vision_v3 import (CaptureBusy, CaptureCancelled, IconReview, VisionRuntime, icon_assets, icon_id,
                           jpeg_at_width, monitor_name, thumbnail)
from .config import parse_vision
from .saved import ICON_NAMES, Saved, normalize

NAME = "dmivision-v3"
VERSION = "3.0.0"
HERE = Path(__file__).resolve().parent
SCENARIOS = ("Main", "Driver ID", "Level", "Train Data", "Validate Train Data",
             "Train Data (1/2)", "Train Data (2/2)", "Train Running Number")
log = logging.getLogger(NAME)


class Vision(Component):
    name = "vision"
    label = "Visione DMI V3"
    icon = "camera"
    modes = ("real",)
    capabilities = ["frame_capture"]
    polling_interval_ms = 200

    def __init__(self, source, output, runtime, *, monitor_override=None, icon_review=None):
        self._source, self._output, self._runtime = source, output, runtime
        self._monitor_override = monitor_override
        self._icon_review = icon_review
        self._lock = Lock()
        self._epoch = 0
        self._opened = False
        self._active = None
        self._maintenance = None
        self._saved = self._view = None
        self._found, self._text, self._warning = False, "", ""
        self.announce_result = None

    def _schedule_locked(self):
        if self._maintenance is None:
            self._maintenance = Thread(target=self._maintain, name="dmi-v3-models", daemon=True)
            self._maintenance.start()

    def _maintain(self):
        while True:
            with self._lock:
                epoch, opened = self._epoch, self._opened
            warning = ""
            try:
                if opened:
                    self._runtime.prepare()
                else:
                    self._runtime.close()
            except Exception as exc:
                warning = str(exc)
                log.warning("V3 model lifecycle: %s", exc)
            with self._lock:
                if epoch == self._epoch:
                    if warning:
                        self._warning = warning
                    self._maintenance = None
                    return

    def begin(self, mode):
        with self._lock:
            self._cancel_locked()
            self._epoch += 1
            self._opened = True
            self._saved = self._view = None
            self._found, self._text, self._warning = False, "", ""
            self._schedule_locked()

    def _cancel_locked(self):
        if self._active is None:
            return False
        self._active.set()
        self._runtime.cancel()
        return True

    def end(self):
        with self._lock:
            self._epoch += 1
            self._opened = False
            self._cancel_locked()
            self._saved = self._view = None
            self._found, self._text = False, ""
            self._schedule_locked()

    def shutdown(self):
        self.end()
        with self._lock:
            maintenance = self._maintenance
        if maintenance is not None:
            maintenance.join(timeout=8)

    @signal(type="BOOL", description="Cattura V3 in corso.")
    def acceso(self):
        with self._lock:
            return self._active is not None

    @signal(type="BOOL", description="Modelli V3 pronti per Avvia.")
    def motore_pronto(self):
        with self._lock:
            return self._opened and self._maintenance is None and self._runtime.ready

    @signal(type="BOOL", description="Il JSON contiene testo, un'icona o un valore riconosciuto.")
    def valido(self):
        with self._lock:
            return self._view is not None and bool(self._view.texts or self._view.icons)

    @signal(type="STRING", description="Titolo SENSE o del display destro TWINS.")
    def schermo(self):
        with self._lock:
            return self._view.screen if self._view is not None else ""

    @signal(type="BOOL", description="Esito dell'ultima Verifica.")
    def trovato(self):
        with self._lock:
            return self._found

    @signal(type="STRING", description="Testo letto dall'ultima Verifica testo.")
    def testo_letto(self):
        with self._lock:
            return self._text

    @signal(type="BOOL", description="Un JSON della sessione e' disponibile.")
    def risultato_pronto(self):
        with self._lock:
            return self._saved is not None

    @signal(type="STRING", description="Esito del JSON salvato: complete o partial.")
    def blocco(self):
        with self._lock:
            return self._saved.snapshot["status"] if self._saved is not None else ""

    @signal(type="STRING", description="Nome del JSON salvato.")
    def file_risultato(self):
        with self._lock:
            return self._saved.path.name if self._saved is not None else ""

    @state
    def health(self):
        return self.diagnostics()["severity"]

    def diagnostics(self):
        with self._lock:
            return {"severity": "Warning" if self._warning else "Info",
                    "code": "DMIVISION_V3_PROBLEM" if self._warning else "OK",
                    "message": self._warning}

    @action(params=[param("monitor", "STRING")], timeout_s=10, moves=False,
            stop_action="ferma", on_link_loss="stop", description="Acquisizione V3 di cinque secondi.")
    def avvia(self, monitor):
        started = monotonic()
        try:
            monitor = monitor_name(self._monitor_override or monitor)
        except ValueError as exc:
            return error(f"MONITOR_INVALIDO: {exc}")
        with self._lock:
            if not self._opened:
                return error("Sessione chiusa.")
            if self._active is not None:
                return error("VISION_BUSY: Cattura gia' in corso.")
            if self._maintenance is not None or not self._runtime.ready:
                self._schedule_locked()
                return error(self._warning or "VISION_WARMING: attendere motore_pronto.")
            epoch = self._epoch
            cancel = self._active = Event()
            self._warning = ""
        try:
            result = self._runtime.run(self._source, self._output, monitor=monitor, cancel_event=cancel,
                                       preview=True, started_at=started)
            with self._lock:
                if cancel.is_set() or epoch != self._epoch:
                    # Only remove a file newly produced by this unpublished generation.
                    if (result.path.parent.resolve() == self._output.resolve()
                            and result.path.name == f"dmi_{result.snapshot['capture_id']}.json"
                            and (self._saved is None or self._saved.path != result.path)):
                        result.path.unlink(missing_ok=True)
                    return ok("Cattura interrotta.")
                if not result.path.is_file():
                    raise RuntimeError("Il JSON non e' stato salvato.")
                diagnostics = getattr(result, "diagnostics", {})
                self._saved, self._view = result, Saved(result.snapshot, diagnostics.get("enrolled_icon_names", ()))
                self._found, self._text = False, ""
                if result.snapshot.get("failure"):
                    self._warning = result.snapshot["failure"]
                elif result.snapshot["calibration"].get("error") and result.snapshot["monitor_type"] == "SENSE":
                    self._warning = result.snapshot["calibration"]["error"]
            # The saved file is available even if the host cannot accept its announcement.
            if self.announce_result is not None:
                try:
                    self.announce_result(result.path)
                except Exception as exc:
                    with self._lock:
                        if epoch == self._epoch and self._saved is result:
                            self._warning = f"JSON salvato solo in locale: {exc}"
                    log.warning("V3 snapshot announcement: %s", exc)
            scope = diagnostics.get("icon_review_scope")
            if self._icon_review is not None and scope and not result.snapshot.get("failure"):
                try:
                    self._icon_review.queue_capture(result, scope)
                except (OSError, sqlite3.Error) as exc:
                    log.warning("V3 icon review queue: %s", exc)
            return ok(f"Risultato {result.snapshot['status']}: {result.path.name}")
        except CaptureCancelled:
            return ok("Cattura interrotta.")
        except CaptureBusy as exc:
            return error(f"VISION_BUSY: {exc}")
        except Exception as exc:
            with self._lock:
                if epoch == self._epoch:
                    self._warning = str(exc)
            return error(f"VISION_FAILED: {exc}")
        finally:
            with self._lock:
                if self._active is cancel:
                    self._active = None
                if self._opened and not self._runtime.ready:
                    self._schedule_locked()

    @action(timeout_s=5, moves=False, description="Interrompe l'acquisizione corrente.")
    def ferma(self):
        with self._lock:
            return ok("Interruzione richiesta." if self._cancel_locked() else "Nessuna cattura in corso.")

    @action(params=[param("testo", "STRING"), param("attesa_s", "REAL", required=False, min=0, max=60)],
            timeout_s=5, moves=False, description="Cerca testo nel JSON salvato.")
    def verifica_testo(self, testo, attesa_s=0):
        wanted = normalize(testo)
        if not wanted:
            with self._lock:
                self._found, self._text = False, ""
            return error("EMPTY_TEXT: specificare il testo da cercare.")

        def check(view):
            hit = next((value for value in view.texts if wanted in normalize(value)), "")
            return bool(hit), hit

        return self._verify(check, "Testo trovato", writes_text=True)

    @action(params=[param("icona", "STRING", allowed=sorted(ICON_NAMES)),
                    param("attesa_s", "REAL", required=False, min=0, max=60)],
            timeout_s=5, moves=False, description="Cerca il nome dell'icona nel JSON salvato.")
    def verifica_icona(self, icona, attesa_s=0):
        return self._verify(lambda view: (icona in view.icons, ""), "Icona trovata")

    @action(params=[param("scenario", "STRING", allowed=SCENARIOS),
                    param("attesa_s", "REAL", required=False, min=0, max=60)],
            timeout_s=5, moves=False, description="Verifica il titolo principale nel JSON salvato.")
    def verifica_scenario(self, scenario, attesa_s=0):
        return self._verify(lambda view: (bool(view.screen) and normalize(view.screen) == normalize(scenario), ""),
                            "Scenario trovato", requires_primary=True)

    @action(timeout_s=5, moves=False, description="Le verifiche del JSON sono immediate.")
    def interrompi(self):
        return ok("La Verifica del risultato salvato non attende.")

    def _verify(self, check, message, *, writes_text=False, requires_primary=False):
        with self._lock:
            self._found = False
            if writes_text:
                self._text = ""
            if self._view is None:
                return error("NO_RESULT: usare Avvio Vision V3.")
            if requires_primary and self._view.unresolved_primary:
                return ok("Schermo principale non identificato.")
            hit, text = check(self._view)
            self._found = hit
            if writes_text:
                self._text = text
            return ok(f"{message}: {text}" if hit and text else message if hit else "Non trovato.")

    def capture_frame(self, max_width=None):
        with self._lock:
            picture = self._saved.preview if self._saved is not None else None
        return jpeg_at_width(picture, max_width)

    def test_connection(self):
        return {"status": "responding", "detail": "dmivision-v3; scegliere il nome o ID del monitor in Avvio Vision V3"}


def build(config_path, timing=None, *, runtime=None, thumbnails=True):
    config_path = Path(config_path).expanduser().resolve()
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigError(f"Configurazione non leggibile: {exc}") from exc
    if not isinstance(config, dict) or config.get("connector") != NAME:
        raise ConfigError(f"Il nome del connettore deve essere {NAME}.")
    section = config.get("vision")
    source, output, options = parse_vision(section, config_path.parent)
    override = section.get("monitor_override")
    if override is not None:
        try:
            override = monitor_name(override)
        except ValueError as exc:
            raise ConfigError(f"Vision.monitor_override: {exc}") from exc
    vision = Vision(source, output, runtime if runtime is not None else VisionRuntime(options),
                    monitor_override=override, icon_review=IconReview(options.icon_library_directory))
    parameters = signature(Connector).parameters
    accepts_extra = any(p.kind == Parameter.VAR_KEYWORD for p in parameters.values())
    assets = {}
    if accepts_extra or "blocks" in parameters:
        assets["blocks"] = str(HERE / "blocks.json")
    else:
        log.warning("This MDP Link SDK exposes actions and signals but has no automatic block registration.")
    if accepts_extra or "profiles" in parameters:
        assets["profiles"] = str(HERE / "profili")
        vision.profile = "vision_base"
    connector = Connector([vision], str(config_path), version=VERSION, vendor="dmi",
                          model="DMI vision V3", timing=timing, **assets)
    connector.dmi_vision = vision
    vision.announce_result = lambda path: connector.announce_file(
        Vision.name, path.read_bytes(), name=path.name, type="application/json", kind="file")
    if thumbnails:
        for path in icon_assets():
            try:
                if (png := thumbnail(path)) is not None:
                    connector.announce_file(Vision.name, png, name=f"thumb__icona__{icon_id(path)}.png",
                                            type="image/png", kind="file")
            except (ValueError, OSError) as exc:
                log.warning("V3 thumbnail %s: %s", path.stem, exc)
    return connector


def main(argv=None):
    parser = argparse.ArgumentParser(description="Connettore MDP Link della visione DMI V3")
    parser.add_argument("--config", default="connector.json")
    options = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    def interrupt(*args):
        raise KeyboardInterrupt

    for name in ("SIGTERM", "SIGBREAK"):
        if hasattr(os_signal, name):
            os_signal.signal(getattr(os_signal, name), interrupt)
    try:
        connector = build(options.config)
    except ConfigError as exc:
        parser.exit(2, f"{exc}\n")
    try:
        run(connector)
    finally:
        connector.dmi_vision.shutdown()


if __name__ == "__main__":
    main()
