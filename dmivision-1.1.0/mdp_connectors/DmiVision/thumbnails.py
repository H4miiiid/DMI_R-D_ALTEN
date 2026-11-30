"""Le miniature delle voci dell'elenco «Icona» (FB79, FB82, FB83): una immagine FACOLTATIVA per voce.

Il connettore le annuncia sul canale dei file che c'e' gia' (`announce_file`), una per voce, col nome
`thumb__<campo>__<voce>.png` (regola in `docs/mdp-link/miniature-ponte-v1.md`). Una voce senza immagine non ne
ha: non si inventa nulla. Una voce con caratteri non ammessi nel nome, o un file troppo grande, si salta.

Le icone della libreria sono `.bmp` a 24 bit: si convertono in PNG qui, senza librerie (le miniature non devono
chiedere ne' OpenCV ne' Pillow al pacchetto che gira sull'ospite).
"""
import logging
import re
import struct
import zlib
from pathlib import Path

log = logging.getLogger("dmivision.thumbnails")

PREFIX = "thumb__"
MAX_BYTES = 64 * 1024  # il massimo di una miniatura che il sito accetta
MAX_NAME_CHARS = 64  # il sito taglia i nomi a 64 caratteri
_SAFE = re.compile(r"[A-Za-z0-9._-]+")
_SUFFIXES = {".bmp": None, ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def thumb_name(field, value, extension="png"):
    """`thumb__<campo>__<voce>.<estensione>`, o None se il campo o la voce non sono ammessi (caratteri o lunghezza)."""
    if not _SAFE.fullmatch(field) or not _SAFE.fullmatch(value) or value.startswith(".") or value.endswith("."):
        return None
    # `__` separa il campo dalla voce: con un campo che contiene `__` o finisce per `_`, o una voce che comincia per `_`, il nome si
    # leggerebbe in due modi (campo `a_` + voce `_b` = campo `a` + voce `_b`): quella voce non ha miniatura.
    if "__" in field or field.endswith("_") or value.startswith("_"):
        return None
    name = "%s%s__%s.%s" % (PREFIX, field, value, extension)
    return name if len(name) <= MAX_NAME_CHARS else None


def bmp_to_png(data):
    """Un `.bmp` non compresso a 24 o 32 bit diventa un PNG RGB; qualunque altra cosa: None."""
    try:
        if data[:2] != b"BM":
            return None
        offset = struct.unpack_from("<I", data, 10)[0]
        header, width, height, planes, bpp, compression = struct.unpack_from("<IiiHHI", data, 14)
        if header < 40 or planes != 1 or compression != 0 or bpp not in (24, 32) or width <= 0 or height == 0:
            return None
        top_down = height < 0
        height = abs(height)
        step = bpp // 8
        stride = (width * step + 3) // 4 * 4
        if offset + stride * height > len(data):
            return None
        rows = []
        for y in range(height):
            start = offset + stride * (y if top_down else height - 1 - y)
            row = bytearray(b"\x00")  # filtro 0
            for x in range(width):
                blue, green, red = data[start + x * step: start + x * step + 3]
                row += bytes((red, green, blue))
            rows.append(bytes(row))
        raw = b"".join(rows)

        def chunk(kind, body):
            return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)

        return (_PNG_SIGNATURE + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))
    except (struct.error, ValueError, IndexError):
        return None


def default_icons_dir():
    """La cartella delle icone della libreria di visione (quella da cui legge i modelli), o None."""
    try:
        from dmi_computer_vision.src.dmi.shared.detection.icons import ASSET_DIRECTORY
        return Path(ASSET_DIRECTORY)
    except Exception:  # noqa: BLE001 -- OpenCV o libreria assenti: si prova la cartella accanto al repository
        guess = Path(__file__).resolve().parents[2] / "dmi_computer_vision" / "data" / "icons"
        return guess if guess.is_dir() else None


def icon_thumbnails(icons_dir=None, names=None):
    """{voce: (byte, tipo, estensione)} per le icone che hanno un file; `names` (se dato) limita alle voci dell'elenco."""
    folder = Path(icons_dir) if icons_dir is not None else default_icons_dir()
    found = {}
    if folder is None or not folder.is_dir():
        return found
    for path in sorted(folder.rglob("*")):
        suffix = path.suffix.lower()
        if suffix not in _SUFFIXES or not path.is_file() or (names is not None and path.stem not in names):
            continue
        try:
            data = path.read_bytes()
        except OSError as exc:
            log.warning("thumbnail %s not readable: %s", path.name, exc)
            continue
        if suffix == ".bmp":
            data = bmp_to_png(data)
            kind, extension = "image/png", "png"
        else:
            kind, extension = _SUFFIXES[suffix], "jpg" if suffix == ".jpeg" else suffix[1:]
            if kind == "image/png" and data[:8] != _PNG_SIGNATURE:
                data = None
            if kind == "image/jpeg" and data[:3] != b"\xff\xd8\xff":
                data = None
        if data is None or not data or len(data) > MAX_BYTES:
            log.warning("thumbnail of %s skipped (not a usable image, or over %d bytes)", path.stem, MAX_BYTES)
            continue
        found[path.stem] = (data, kind, extension)
    return found


def announce_thumbnails(connector, component, field, thumbs):
    """Annuncia una miniatura per voce sul componente; restituisce i nomi annunciati. Una voce che non si annuncia si salta."""
    announced = []
    for value, (data, kind, extension) in sorted(thumbs.items()):
        name = thumb_name(field, value, extension)
        if name is None:
            log.info("thumbnail of %r skipped: the name is not allowed in a file name", value)
            continue
        try:
            connector.announce_file(component, data, name=name, type=kind, kind="file")
        except (ValueError, OSError) as exc:
            log.warning("thumbnail %s not announced: %s", name, exc)
            continue
        announced.append(name)
    return announced
