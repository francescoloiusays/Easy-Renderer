#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Crea Meteo: genera il file del meteo regionale senza Brainstorm.

Legge il progetto Brainstorm Aston (la cartella con deploy.ldr) per sapere
dove stanno mappe, icone e scritte e quando entrano. Legge gli stessi dati
che legge Aston (temperature, icone, configurazione, voce dello speaker,
simboli animati) e scrive il file video con ffmpeg, più veloce del tempo reale.

    python crea_meteo.py --progetto "METEO LOMBARDIA" --edizione 19
    python crea_meteo.py --progetto "METEO LOMBARDIA" --foto 5,20,40,60,80
"""

import argparse
import ast
import datetime
import json
import logging
import math
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

W, H, FPS = 1920, 1080, 25
WINDOWS = os.name == "nt"
QUIET = {"creationflags": 0x08000000} if WINDOWS else {}  # niente finestre nere su Windows
BASE = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
log = logging.getLogger("crea_meteo")
ATTESA_MEDIA = 60     # secondi senza un fotogramma da un video prima di lasciarlo fermo sull'ultimo
ATTESA_ENCODER = 180  # secondi senza che ffmpeg prenda o scriva niente prima di dichiararlo bloccato
VERSIONE = "28/11/2026-25"  # uguale in tutti i file .py: se non lo è, la regia dice di ricopiarli tutti

GIORNI = ["Lunedì", "Martedì", "Mercoledì", "Giovedì", "Venerdì", "Sabato", "Domenica"]
MESI = ["Gennaio", "Febbraio", "Marzo", "Aprile", "Maggio", "Giugno", "Luglio",
        "Agosto", "Settembre", "Ottobre", "Novembre", "Dicembre"]

# --- Formati del file finale ---------------------------------------------------------------------
# Il meteo si disegna sempre a 1920×1080, 25 fotogrammi al secondo; qui si dice come scriverlo.
#   w, h      dimensione del file (diversa da 1920×1080 = si ridimensiona)
#   sar       forma dei pixel (1440×1080 e SD 16:9 hanno pixel «larghi»)
#   fps       fotogrammi al secondo del file (720p50: ogni fotogramma si ripete due volte)
#   campi     "tff" / "bff" interlacciato (campo superiore / inferiore per primo), "prog" progressivo
#   matrice   colori bt709 (HD) o bt601 (SD)
#   pad       righe in più sopra l'immagine (IMX: 576 righe visibili + 32 = 608)
#   audio     "mono" = due tracce mono (sinistra, destra), come vuole l'XDCAM; "stereo" = una traccia
#   codec     cosa deve leggere ffprobe nel file finito (verifica)
_MPEG2 = ["-c:v", "mpeg2video", "-intra_vlc", "1", "-non_linear_quant", "1", "-dc", "10",
          "-qmin", "1", "-qmax", "12", "-lmin", "1*QP2LAMBDA", "-sc_threshold", "1000000000"]
_GOP = ["-g", "12", "-bf", "2"]                    # GOP lungo XDCAM: 12 fotogrammi, 2 B
_INTERL = ["-flags", "+ildct+ilme"]
_HD = ["-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709"]
_SD = ["-color_primaries", "bt470bg", "-color_trc", "bt709", "-colorspace", "bt470bg"]
_PCM24 = ["-c:a", "pcm_s24le", "-ar", "48000"]


def _xdcam_hd422(nome, w, h, campi, fps, vtag):
    return {"nome": nome, "ext": "mxf", "w": w, "h": h, "campi": campi, "fps": fps, "pix": "yuv422p",
            "audio": "mono", "codec": "mpeg2video",
            "args": _MPEG2 + _GOP + (_INTERL if campi != "prog" else []) + [
                "-pix_fmt", "yuv422p", "-b:v", "50M", "-minrate", "50M", "-maxrate", "50M",
                "-bufsize", "17825792", "-rc_init_occupancy", "17825792", "-vtag", vtag] + _HD + _PCM24 + ["-f", "mxf"]}


def _xdcam_hd420(nome, w, livello, mbit, cbr):
    """XDCAM HD (1440×1080, pixel larghi) e XDCAM EX (1920×1080): MPEG-2 4:2:0, 1080i50."""
    buf = "7340032" if w == 1440 else "9781248"  # massimo consentito da MP@H-14 / MP@HL
    rate = ["-b:v", "{}M".format(mbit), "-maxrate", "{}M".format(mbit), "-bufsize", buf]
    if cbr:
        rate += ["-minrate", "{}M".format(mbit), "-rc_init_occupancy", buf]
    return {"nome": nome, "ext": "mxf", "w": w, "h": 1080, "sar": "4/3" if w == 1440 else None,
            "campi": "tff", "pix": "yuv420p", "audio": "mono", "codec": "mpeg2video",
            "args": _MPEG2 + _GOP + _INTERL + ["-pix_fmt", "yuv420p", "-profile:v", "4", "-level:v", livello]
            + rate + _HD + _PCM24 + ["-f", "mxf"]}


def _imx(mbit):
    """IMX (D10): SD 576i50 16:9, MPEG-2 4:2:2 solo fotogrammi interi, bitrate fisso."""
    buf = str(mbit * 40000)  # 50 Mbit/s → 2 000 000 bit: un fotogramma
    return {"nome": "IMX {} (XDCAM SD) · 576i50 16:9 · {} Mbit/s · MXF D10".format(mbit, mbit),
            "ext": "mxf", "w": 720, "h": 576, "sar": "64/45", "campi": "tff", "matrice": "bt601",
            "pad": "720:608:0:32", "pix": "yuv422p", "audio": "stereo", "codec": "mpeg2video", "h_file": 608,
            "args": _MPEG2[:2] + ["-intra_vlc", "1", "-non_linear_quant", "1", "-dc", "10", "-qmin", "1",
                                  "-qmax", "8", "-g", "1", "-bf", "0", "-ps", "1", "-flags", "+ildct+ilme+low_delay",
                                  "-pix_fmt", "yuv422p", "-b:v", "{}M".format(mbit), "-minrate", "{}M".format(mbit),
                                  "-maxrate", "{}M".format(mbit), "-bufsize", buf, "-rc_init_occupancy", buf,
                                  "-rc_buf_aggressivity", "0.25"] + _SD + _PCM24 + ["-f", "mxf_d10"]}


PRESETS = {
    # XDCAM HD422: MPEG-2 4:2:2, 50 Mbit/s fissi — il formato di messa in onda
    "xdcam_hd422_mxf": _xdcam_hd422("XDCAM HD422 · 1080i50 · 50 Mbit/s · MXF (messa in onda)",
                                    1920, 1080, "tff", 25, "xd5c"),
    "xdcam_hd422_1080p25_mxf": _xdcam_hd422("XDCAM HD422 · 1080p25 · 50 Mbit/s · MXF", 1920, 1080, "prog", 25, "xd5e"),
    "xdcam_hd422_720p50_mxf": _xdcam_hd422("XDCAM HD422 · 720p50 · 50 Mbit/s · MXF", 1280, 720, "prog", 50, "xd5a"),
    # XDCAM EX e XDCAM HD: MPEG-2 4:2:0
    "xdcam_ex35_mxf": _xdcam_hd420("XDCAM EX · 1080i50 · 35 Mbit/s · 1920×1080 4:2:0 · MXF", 1920, "4", 35, False),
    "xdcam_hd35_mxf": _xdcam_hd420("XDCAM HD · 1080i50 · 35 Mbit/s (HQ) · 1440×1080 4:2:0 · MXF", 1440, "6", 35, False),
    "xdcam_hd25_mxf": _xdcam_hd420("XDCAM HD · 1080i50 · 25 Mbit/s (SP) · 1440×1080 4:2:0 · MXF", 1440, "6", 25, True),
    "xdcam_hd18_mxf": _xdcam_hd420("XDCAM HD · 1080i50 · 18 Mbit/s (LP) · 1440×1080 4:2:0 · MXF", 1440, "6", 18, False),
    # XDCAM SD
    "imx50_mxf": _imx(50),
    "imx40_mxf": _imx(40),
    "imx30_mxf": _imx(30),
    "dvcam_mxf": {
        "nome": "DVCAM (XDCAM SD) · 576i50 16:9 · 25 Mbit/s · MXF", "ext": "mxf", "w": 720, "h": 576,
        "sar": "64/45", "campi": "bff", "matrice": "bt601", "pix": "yuv420p", "audio": "mono", "codec": "dvvideo",
        "args": ["-c:v", "dvvideo", "-pix_fmt", "yuv420p"] + _SD + ["-c:a", "pcm_s16le", "-ar", "48000", "-f", "mxf"]},
    # H.264
    "avcintra100_mxf": {
        "nome": "AVC-Intra 100 (H.264) · 1080i50 · MXF", "ext": "mxf", "campi": "tff", "pix": "yuv422p10le",
        "audio": "mono", "codec": "h264",
        "args": ["-c:v", "libx264", "-avcintra-class", "100", "-pix_fmt", "yuv422p10le", "-flags", "+ildct"]
        + _HD + _PCM24 + ["-f", "mxf"]},
    "h264_1080i_mov": {
        "nome": "H.264 · 1080i50 · 25 Mbit/s · MOV con audio PCM", "ext": "mov", "campi": "tff", "pix": "yuv420p",
        "audio": "stereo", "codec": "h264",
        "args": ["-c:v", "libx264", "-preset", "veryfast", "-profile:v", "high", "-level:v", "4.1",
                 "-flags", "+ildct+ilme", "-b:v", "25M", "-maxrate", "30M", "-bufsize", "30M", "-g", "25",
                 "-pix_fmt", "yuv420p"] + _HD + _PCM24},
    "h264_mp4": {
        "nome": "H.264 · 1080p25 · MP4 (web, anteprime)", "ext": "mp4", "pix": "yuv420p", "audio": "stereo",
        "codec": "h264",
        "args": ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
                 "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-movflags", "+faststart"]},
    # montaggio
    "prores_mov": {
        "nome": "ProRes 422 HQ · 1080p25 · MOV (montaggio)", "ext": "mov", "pix": "yuv422p", "audio": "stereo",
        "codec": "prores",
        "args": ["-c:v", "prores_ks", "-profile:v", "3", "-pix_fmt", "yuv422p10le", "-c:a", "pcm_s24le", "-ar", "48000"]},
}


# --- Progetto Aston ---------------------------------------------------------------

def fix_text(s):
    """Aston salva le lettere accentate codificate due volte ("VenerdÃ¬")."""
    if isinstance(s, str) and ("Ã" in s or "Â" in s):
        try:
            return s.encode("latin-1").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
    return s


def file_ombra(p):
    """«._nome» e «.DS_Store»: i file che il Mac lascia da solo copiando su chiavette e dischi di rete.
    Hanno lo stesso nome dei file veri (._obj.py accanto a obj.py) ma dentro sono binari: vanno ignorati."""
    return Path(p).name.startswith(".")


def _breve(fn):
    """deploy/Compositions/LOMBARDIA/edtree.py invece del percorso intero."""
    parti = Path(fn).parts
    return "/".join(parti[parti.index("deploy"):]) if "deploy" in parti else str(fn)


def leggi_script(fn):
    """Il testo di uno script di scena di Aston: UTF-8 (con o senza BOM) oppure UTF-16.
    Un file con byte vuoti in mezzo non è testo (copia non finita o rovinata): lo si dice con il suo nome,
    invece dell'errore di Python «source code string cannot contain null bytes» senza file né riga."""
    dati = Path(fn).read_bytes()
    if dati.startswith((b"\xff\xfe", b"\xfe\xff")):
        testo = dati.decode("utf-16", errors="replace")
    elif len(dati) >= 4 and dati[1:2] == b"\x00" and dati.count(b"\x00") >= len(dati) // 3:  # UTF-16 senza BOM
        testo = dati.decode("utf-16-le", errors="replace")
    else:
        testo = dati.decode("utf-8-sig", errors="replace")
    vuoti = testo.count("\x00")
    if vuoti:
        raise RuntimeError("il file {} è rovinato: dentro ci sono {} byte vuoti ({} in tutto), di solito una copia "
                           "non finita. Ricopia la cartella METEO LOMBARDIA".format(_breve(fn), vuoti, len(dati)))
    return testo


def load_scene(folder):
    """Legge gli script di scena di Aston (itemnew(...)) senza eseguirli:
    solo i valori letterali, così un progetto non può far girare codice."""
    items = {}
    for fn in sorted(Path(folder).glob("*.py")):
        if file_ombra(fn):
            continue
        try:
            tree = ast.parse(leggi_script(fn), str(fn))
        except SyntaxError as e:
            raise RuntimeError("il file {} non si legge (riga {}): {}. Ricopia la cartella METEO LOMBARDIA".format(
                _breve(fn), e.lineno or "?", e.msg)) from e
        for node in tree.body:
            call = getattr(node, "value", None)
            if not (isinstance(node, ast.Expr) and isinstance(call, ast.Call)
                    and getattr(call.func, "id", "") == "itemnew"):
                continue
            try:
                args = [ast.literal_eval(a) for a in call.args]
            except ValueError:
                continue
            props = dict(zip(args[2::2], args[3::2]))
            items.setdefault(args[0], {})[args[1]] = props
    return items


def target(ref):
    """'obj[/Alpha/Text]' -> ('obj', '/Alpha/Text')"""
    m = re.match(r"(\w+)\[(.*)\]$", ref or "")
    return (m.group(1), m.group(2)) if m else ("", ref or "")


def e_progetto(p):
    """In p c'è deploy.ldr?"""
    try:
        return p is not None and (Path(p) / "deploy.ldr").is_file()
    except OSError:
        return False


def _sottocartelle(p):
    try:
        return sorted(c for c in Path(p).iterdir()
                      if not c.name.startswith((".", "$")) and c.name not in ("AppData", "deploy", "_assets")
                      and c.is_dir())
    except OSError:
        return []


def normalizza_progetto(p, giu=2, limite=400):
    """La cartella del progetto Aston (quella con deploy.ldr) a partire da `p`. Va bene anche:
    - deploy.ldr stesso;
    - una cartella dentro il progetto, per esempio «deploy»: nella finestra di scelta di Windows si
      vedono solo le cartelle, deploy.ldr no, e viene naturale scegliere quella;
    - una cartella che contiene il progetto, fino a `giu` livelli sotto.
    Se non la trova: None."""
    if not p:
        return None
    p = Path(p)
    try:
        if p.is_file():
            p = p.parent
    except OSError:
        return None
    for su in [p] + list(p.parents)[:3]:
        if e_progetto(su):
            return su
    livello, visti = [p], 0
    for _ in range(giu):
        trovati, prossimo = [], []
        for d in livello:
            for c in _sottocartelle(d):
                visti += 1
                (trovati if e_progetto(c) else prossimo).append(c)
            if visti > limite:
                break
        if trovati:  # se sono più d'uno: prima quello con LOMBARDIA nel nome, poi quelli che iniziano con METEO
            return min(trovati, key=lambda c: ("LOMBARDIA" not in c.name.upper(),
                                               not c.name.upper().startswith("METEO"), c.name.upper()))
        livello = prossimo
    return None


def posti_soliti(base=None):
    """Dove si cerca il progetto se non è dove dicono le impostazioni."""
    base = Path(base or BASE)
    casa = Path.home()
    return [base.parent, base, base.parent / "PROG METEO", base.parent.parent,
            casa / "Desktop", casa / "OneDrive" / "Desktop", casa / "Documents", casa / "OneDrive" / "Documents",
            casa / "Downloads", casa]


def trova_progetto(indicata=None, base=None):
    """Il progetto Aston: quello indicato se va bene (anche se si è indicata una cartella dentro o sopra),
    altrimenti il primo che si trova nei posti soliti. Serve quando si sposta tutto su un altro PC e
    le impostazioni hanno ancora il percorso del vecchio. Se non lo trova: None."""
    visti = set()
    for luogo in ([Path(indicata)] if indicata else []) + posti_soliti(base):
        k = str(luogo).lower()
        if k in visti:
            continue
        visti.add(k)
        trovato = normalizza_progetto(luogo)
        if trovato:
            return trovato
    return None


def perche_non_progetto(p, base=None):
    """Perché in p non c'è un progetto Aston, detto per l'operatore."""
    base = Path(base or BASE)
    b = str(base).lower()
    if "\\temp\\" in b or "/temp/" in b or ".zip" in b:
        return ("il programma è stato aperto da dentro uno .zip o da una cartella temporanea ({}): "
                "estrai prima tutto (tasto destro sullo .zip → Estrai tutto) e apri il programma da lì".format(base))
    if not p:
        return "non è indicata nessuna cartella del progetto"
    p = Path(p)
    try:
        if not p.exists():
            return "su questo PC la cartella {} non c'è".format(p)
        if p.is_dir():
            list(p.iterdir())
    except PermissionError:
        return "Windows non mi lascia leggere {}".format(p)
    except OSError as e:
        return "non riesco a leggere {}: {}".format(p, e)
    if p.suffix.lower() == ".lnk":
        return "{} è un collegamento di Windows, che il programma non segue: scegli la cartella vera".format(p)
    if p.name.lower() == "deploy.ldr":
        return "{} non è un file normale".format(p)
    if p.is_file():
        p = p.parent
    if (p / "deploy.ldr").exists():
        return "in {} deploy.ldr c'è ma non si legge come file".format(p)
    # Quello che il programma vede nella cartella: da una foto si capisce subito cosa non va
    # (un collegamento al posto della cartella, un nome diverso, la cartella sbagliata...)
    try:
        nomi = sorted(c.name for c in p.iterdir())
    except OSError:
        nomi = []
    testo = "in {} non c'è il file deploy.ldr, né sopra né nelle cartelle dentro".format(p)
    collegamenti = [n for n in nomi if n.lower().endswith(".lnk")]
    if collegamenti:
        testo += ("; ci sono dei collegamenti di Windows ({}), che il programma non segue: serve la cartella vera, "
                  "o un'unità di rete").format(", ".join(collegamenti[:3]))
    testo += ". Dentro vedo: " + (", ".join(nomi[:10]) + (" e altri {}".format(len(nomi) - 10) if len(nomi) > 10 else "")
                                  if nomi else "niente, la cartella è vuota")
    return testo


class Progetto:
    def __init__(self, root):
        self.root = Path(root).resolve()
        if not (self.root / "deploy.ldr").is_file():
            raise RuntimeError("{} non sembra un progetto Aston (manca deploy.ldr)".format(self.root))
        self.comp = self._composizione()
        self.base = self.comp.parent  # i percorsi relativi di Aston partono da qui
        self.it = load_scene(self.comp)
        lib = self.root / "deploy" / "_lib" / "Lib"
        self.lib = load_scene(lib) if lib.is_dir() else {}
        self.nome = self.comp.name
        log.info("Progetto %s, composizione %s", self.root.name, self.nome)

    def _composizione(self):
        base = self.root / "deploy" / "Compositions"
        for d in sorted(p for p in base.iterdir() if p.is_dir() and not file_ombra(p)):
            f = d / "obj.py"
            if not f.is_file():
                continue
            try:
                testo = leggi_script(f)
            except RuntimeError:  # rovinato: se è la composizione giusta, lo dirà load_scene con il nome del file
                testo = f.read_bytes().replace(b"\x00", b"").decode("utf-8", "replace")
            if "/Alpha/Global/Asset/Pr01" in testo:
                return d
        raise RuntimeError("Nel progetto non trovo la composizione del meteo")

    def path(self, p, base=None):
        """Percorso di Aston ('.\\..\\..\\_assets\\x.tga' o 'V:\\...') -> Path."""
        if not p:
            return None
        p = p.replace("\\", "/")
        if re.match(r"^[A-Za-z]:/", p) or p.startswith("//"):
            return Path(p)
        return ((base or self.base) / p).resolve()

    def get(self, kind, name):
        return self.it.get(kind, {}).get(name) or self.lib.get(kind, {}).get(name) or {}


# --- Dati della puntata --------------------------------------------------------------

def leggi_testo(path):
    raw = Path(path).read_bytes()
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            pass
    return raw.decode("latin-1")


def leggi_tabella(path, sep="|"):
    return [[c.strip() for c in line.split(sep)] if line.strip() else []
            for line in leggi_testo(path).splitlines()]


def cella(rows, r, c):
    try:
        return fix_text(str(rows[r][c]))
    except (IndexError, TypeError):
        return ""


def config_del_progetto(prog):
    """Dove il progetto dice che stanno i dati: (radice, file di configurazione), per esempio
    ('V:\\_SORGENTI\\METEO\\', 'V:\\_SORGENTI\\METEO\\LOMBARDIA\\ConfigMETEO.txt')."""
    cfg_map = prog.get("map", "Config/File Configurazione")
    salvata = [[fix_text(str(c)) for c in row] for row in cfg_map.get("MAP_LLSTRING_PAR", [])]
    radice = cella(salvata, 10, 0)
    asset = (prog.get("asset", cfg_map["MAP_LLSTRING_MFILE"]).get("ASSET_FILE")
             if cfg_map.get("MAP_LLSTRING_MFILE") else None)
    return radice, asset


def _config_relativa(prog):
    """La configurazione rispetto alla radice dei dati: 'LOMBARDIA/ConfigMETEO.txt'."""
    radice, asset = config_del_progetto(prog)
    if radice and asset and asset.lower().startswith(radice.lower()):
        return asset[len(radice):].replace("\\", "/").lstrip("/")
    return "{}/ConfigMETEO.txt".format(prog.nome)


def esiste(p):
    """Un percorso della configurazione (V:\\...) esiste su questo PC?"""
    if not p:
        return False
    try:
        return (Path(p) if WINDOWS else Path(str(p).replace("\\", "/"))).exists()
    except OSError:
        return False


def e_cartella_dati(p, rel):
    try:
        return p is not None and (Path(p) / rel).is_file()
    except OSError:
        return False


def normalizza_dati(p, rel, giu=4, limite=600):
    """La cartella che fa le veci di V:\\_SORGENTI\\METEO\\: quella che contiene `rel`
    (LOMBARDIA/ConfigMETEO.txt). Va bene anche aver scelto LOMBARDIA o Simboli (si sale di uno)
    o una cartella sopra, per esempio una copia di tutta la V: con _SORGENTI\\METEO dentro.
    Se non la trova: None."""
    if not p:
        return None
    p = Path(p)
    try:
        if p.is_file():
            p = p.parent
    except OSError:
        return None
    for su in [p] + list(p.parents)[:2]:
        if e_cartella_dati(su, rel):
            return su
    livello, visti = [p], 0
    for _ in range(giu):
        trovati, prossimo = [], []
        for d in livello:
            for c in _sottocartelle(d):
                visti += 1
                (trovati if e_cartella_dati(c, rel) else prossimo).append(c)
            if visti > limite:
                break
        if trovati:
            return min(trovati, key=lambda c: (c.name.upper() != "METEO", str(c).upper()))
        livello = prossimo
    return None


def trova_dati(prog, base=None):
    """Dove sono i dati quando la V: non c'è (per esempio su un altro PC): la prima cartella che fa le veci di
    V:\\_SORGENTI\\METEO\\. Si guarda prima lo stesso percorso su un'altra lettera di unità
    (Z:\\...), poi accanto al programma e al progetto, sul Desktop, nei Documenti, nella cartella
    dell'utente e nelle unità C:, D:... Se non la trova: None."""
    base = Path(base or BASE)
    radice, _ = config_del_progetto(prog)
    rel = _config_relativa(prog)
    luoghi = []
    if WINDOWS:
        unita = [l + ":/" for l in "CDEFGHIJKLMNOPQRSTUVWXYZ" if os.path.isdir(l + ":/")]
        if radice and len(radice) > 3 and radice[1:3] == ":\\":
            luoghi += [Path(u + radice[3:]) for u in unita]
    casa = Path.home()
    luoghi += [base.parent, base.parent.parent, base, prog.root.parent, prog.root.parent.parent,
               casa / "Desktop", casa / "OneDrive" / "Desktop", casa / "Documents", casa / "OneDrive" / "Documents",
               casa / "Downloads", casa]
    if WINDOWS:
        luoghi += [Path(u) for u in unita]
    visti = set()
    for luogo in luoghi:
        k = str(luogo).lower()
        if k in visti:
            continue
        visti.add(k)
        trovata = normalizza_dati(luogo, rel)
        if trovata:
            return trovata
    return None


def perche_non_dati(p, prog):
    """Perché p non va bene come cartella dei dati, detto per l'operatore."""
    rel = _config_relativa(prog)
    p = Path(p)
    if not p.exists():
        return "su questo PC la cartella {} non c'è".format(p)
    try:
        nomi = sorted(c.name for c in p.iterdir() if not file_ombra(c))
    except OSError as e:
        return "non riesco a leggere {}: {}".format(p, e)
    return ("in {} non trovo {} (né sopra né nelle cartelle dentro). Dentro vedo: {}".format(
        p, rel.replace("/", "\\"), ", ".join(nomi[:10]) + (" e altri {}".format(len(nomi) - 10) if len(nomi) > 10 else "")
        if nomi else "niente, la cartella è vuota"))


class Dati:
    """Gli stessi file che carica Aston, negli stessi percorsi (V:\\...).
    Con --sorgenti si può indicare una copia locale della cartella METEO."""

    def __init__(self, prog, edizione, sorgenti=None):
        self.prog = prog
        self.edizione = edizione
        self.sorgenti = Path(sorgenti).resolve() if sorgenti else None
        self.mancanti = []
        cfg_map = prog.get("map", "Config/File Configurazione")
        # La radice V:\...\METEO\ salvata nel progetto serve già per trovare la configurazione
        # nella copia locale (--sorgenti); poi vale quella scritta nella configurazione.
        salvata = [[fix_text(str(c)) for c in row] for row in cfg_map.get("MAP_LLSTRING_PAR", [])]
        self.radice = cella(salvata, 10, 0)
        self.config = self._tabella(cfg_map, "configurazione")
        self.radice = cella(self.config, 10, 0)  # V:\_SORGENTI\METEO\
        sfx = "14" if edizione == 14 else "19"
        nome = cella(self.config, 0, 0) or prog.nome
        csv = cella(self.config, 6, 0)
        self.file_temp = self.trova(csv + nome + "_temp" + sfx + ".txt")
        self.file_icone = self.trova(csv + nome + "_icone" + sfx + ".txt")
        self.temperature = self._tabella(prog.get("map", "Dati/Txt_Temperature"), "temperature",
                                         self.file_temp)
        self.icone = self._tabella(prog.get("map", "Dati/Txt_Simboli"), "icone", self.file_icone)
        self.simboli = self.trova(cella(self.config, 7, 0))
        self.speaker = self.trova(cella(self.config, 9, 0) + cella(self.config, 15, 0) + sfx + ".wav")
        self.sponsor = self.trova(self.radice + cella(self.config, 10, 2))
        self.chiusura = self.trova(self.radice + "Chiusura.mp4")
        self.sottofondo = self.trova(self.radice + "sottofondo48k16b.wav")
        self.barra = self.trova(self.radice + "BandoneBase.mkv")
        self.logo = self.trova(cella(self.config, 13, 0))
        try:
            self.n_mari_venti = int(cella(self.config, 14, 0) or 0)
        except ValueError:
            self.n_mari_venti = 0

    def trova(self, p):
        """Il file com'è scritto nella configurazione (V:\\...), oppure, se è indicata una cartella dei dati,
        lo stesso file in quella cartella: la cartella indicata vale sempre, anche se la V: c'è."""
        if not p:
            return None
        q = Path(p) if WINDOWS else Path(p.replace("\\", "/"))
        if self.sorgenti and self.radice and p.lower().startswith(self.radice.lower()):
            return self.sorgenti / p[len(self.radice):].replace("\\", "/")
        return q

    def _tabella(self, mappa, nome, file=None):
        if file is None and mappa.get("MAP_LLSTRING_MFILE"):
            asset = self.prog.get("asset", mappa["MAP_LLSTRING_MFILE"]).get("ASSET_FILE")
            file = self.trova(asset)
        sep = mappa.get("MAP_LLSTRING_SEPCHAR", "|")
        if file and Path(file).is_file():
            log.info("Dati %s: %s", nome, file)
            return leggi_tabella(file, sep)
        log.warning("Non trovo il file %s (%s): uso i dati salvati nel progetto", nome, file)
        self.mancanti.append("{} ({})".format(nome, file))
        return [[fix_text(str(c)) for c in row] for row in mappa.get("MAP_LLSTRING_PAR", [])]

    def nomi_icone(self):
        """Icone meteo (zone x fasce) e icone dei venti, come in SelezioneSimboliLocali."""
        meteo, venti = [], []
        for r in range(2, 8):
            meteo += [cella(self.icone, r, c) for c in range(1, 5)]
        venti = [cella(self.icone, 9, c) for c in range(0, 4)]
        return [n for n in meteo if n], [n for n in venti if n]

    def data_testo(self):
        """Come lo script Script/Data: data dal nome del file xml, +1 giorno per le 19."""
        dt = cella(self.icone, 0, 0)
        try:
            d = datetime.date(int(dt[7:11]), int(dt[5:7]), int(dt[3:5]))
        except ValueError:
            log.warning("Data non leggibile da %r: uso oggi", dt)
            d = datetime.date.today()
        if self.edizione == 19:
            d += datetime.timedelta(days=1)
        return "{} {:02d} {} {}".format(GIORNI[d.weekday()], d.day, MESI[d.month - 1], d.year), d


# --- Tempi (timeline) ----------------------------------------------------------------

class Track:
    """Valore animato nel tempo (visibilità 0..1 o scala)."""

    def __init__(self, value):
        self.keys = [(-1e9, -1e9, value, value)]

    def add(self, t0, t1, value):
        self.keys.append((t0, t1, self.at(t0), value))

    def at(self, t):
        cur = self.keys[0][3]
        for a, b, v0, v1 in self.keys:
            if t < a:
                break
            cur = v1 if t >= b else v0 + (v1 - v0) * (t - a) / (b - a)
        return cur

    def constant(self):
        return len(self.keys) == 1


class Timeline:
    """Esegue le azioni di Aston (TimelineIn e le produzioni che lancia) e ne
    ricava, per ogni oggetto, quando è visibile, la scala, i testi e i media."""

    FX = 0.5  # durata dissolvenza dei testi (FX "Fade", 0,5 s per carattere, tutti insieme)

    def __init__(self, prog, dati):
        self.prog = prog
        self.dati = dati
        self.actions = prog.it.get("action", {})
        self.prods = prog.it.get("production", {})
        self.events = []
        self.inizio = None
        self.fine = None
        self._expand("TimelineIn", 0.0)
        self.events.sort(key=lambda e: (e["start"], e["seq"]))
        if self.fine is None:
            self.fine = max(e["t"] for e in self.events) + 1
        if self.inizio is None:
            self.inizio = 0.0
        self.opacity, self.scale, self.text_ev, self.media_ev = {}, {}, {}, {}
        for path, o in prog.it.get("obj", {}).items():
            self.opacity[path] = Track(0.0 if o.get("OBJ_CULL") else 1.0)
            self.scale[path] = Track(float((o.get("OBJ_SCALE") or [1])[0]))
        meteo, venti = dati.nomi_icone()
        self.icone_meteo, self.icone_venti = meteo, venti
        for e in self.events:
            self._apply(e)

    def _expand(self, group, t0, solo_inizio=False):
        for name, a in self.actions.items():
            if not name.startswith(group + "/"):
                continue
            d = float(a.get("ACTION_DELAY", 0))
            if solo_inizio and d > 0:
                continue
            t = t0 + d
            kind, tgt = target(a.get("ACTION_ITEM"))
            editor = (a.get("ACTION_EDITOR") or "").replace("<>", "")
            if editor == "PRODUCTION_PLAY" and tgt in self.prods:
                if self.inizio is None and group == "TimelineIn":
                    self.inizio = t
                self._expand(self.prods[tgt].get("PRODUCTION_ACTION", tgt), t)
            elif editor == "PRODUCTION_TOSTART" and tgt in self.prods:
                self._expand(self.prods[tgt].get("PRODUCTION_ACTION", tgt), t, solo_inizio=True)
            elif editor == "OBJ_PRESENTER_OUT":
                out = self.prods.get("TimelineOut", {})
                self._expand(out.get("PRODUCTION_ACTION", "TimelineOut"), t)
                self.fine = t + float(out.get("PRODUCTION_DURATION", 0.5))
            else:
                data = next((v for k, v in a.items() if k.startswith("ACTION_DATA")), None)
                tr = float(a.get("ACTION_TRANSITION", 0))
                start, end = (t + tr, t) if tr < 0 else (t, t + tr)
                self.events.append({"t": t, "start": start, "end": end, "seq": len(self.events),
                                    "kind": kind, "target": tgt, "editor": editor, "data": data})

    def _media(self, name, t, cmd):
        self.media_ev.setdefault(name, []).append((t, cmd))

    def _apply(self, e):
        ed, tgt, t = e["editor"], e["target"], e["t"]
        if ed == "OBJ_CULL" and tgt in self.opacity:
            self.opacity[tgt].add(e["start"], e["end"], 0.0 if e["data"] else 1.0)
        elif ed == "OBJ_SCALE" and tgt in self.scale:
            self.scale[tgt].add(e["start"], e["end"], float(e["data"][0]))
        elif ed.startswith("TEXT_"):
            self.text_ev.setdefault(tgt, []).append((t, ed, fix_text(e["data"])))
        elif ed.startswith("MEDIAIN_PLAYER/"):
            self._media(tgt, t, ed.split("/", 1)[1])
        elif ed == "MAP_EXE":
            self._script(tgt, t)

    def _script(self, name, t):
        """Gli script Python del progetto, rifatti qui."""
        if name == "Script/StopAllMedia":
            for m in self.prog.it.get("mediain", {}):
                self._media(m, t, "TO_START")
        elif name == "Script/Forza Edizione":
            vis19 = self.dati.edizione == 19
            for path, vis in (("/Alpha/Global/Asset/Testi/Fasce/FASCIA19", vis19),
                              ("/Alpha/Global/Asset/Testi/Fasce/FASCIA14", not vis19)):
                if path in self.opacity:
                    self.opacity[path].add(t, t, 1.0 if vis else 0.0)
        elif name == "Script/PlaySimboliMeteo":
            for n in self.icone_meteo:
                self._media(n, t, "PLAY_FORWARD")
        elif name == "Script/StopSimboliMeteoPlayVenti":
            for n in self.icone_meteo:
                self._media(n, t, "TO_END")
            for n in self.icone_venti:
                self._media(n, t, "PLAY_FORWARD")
        elif name == "Script/Data":
            self.text_ev.setdefault("Text", []).append((t, "TEXT_STRING", self.dati.data_testo()[0]))

    def media_state(self, name, t):
        """('start'|'play'|'end', secondi dall'avvio)"""
        state = ("start", 0.0)
        for te, cmd in self.media_ev.get(name, []):
            if te > t:
                break
            if cmd == "PLAY_FORWARD":
                state = ("play", te)
            elif cmd == "TO_END":
                state = ("end", te)
            elif cmd == "TO_START":
                state = ("start", te)
        return state[0], (t - state[1]) if state[0] == "play" else 0.0

    def media_start(self, name):
        for te, cmd in self.media_ev.get(name, []):
            if cmd == "PLAY_FORWARD":
                return te
        return None

    def text_state(self, name, initial, replace0, t):
        """[(stringa, alpha)] del testo al tempo t, con le dissolvenze di Aston."""
        s, prev, change, fx, fx_t, replace = initial, None, None, "shown", 0.0, replace0
        for te, ed, val in self.text_ev.get(name, []):
            if te > t:
                break
            if ed == "TEXT_STRING" and val != s:
                if replace and fx != "hidden":
                    prev, change = s, te
                else:
                    prev = change = None
                s = val
            elif ed == "TEXT_FX_TOSTART":
                fx, fx_t, prev, change = "hidden", te, None, None
            elif ed == "TEXT_FX_RUN":
                fx, fx_t = "in", te
            elif ed == "TEXT_FX_GOOUT":
                fx, fx_t = "out", te
            elif ed == "TEXT_FX_REPLACE_ENABLE":
                replace = bool(val)
        a = {"hidden": 0.0, "shown": 1.0}.get(fx)
        if a is None:
            k = min(1.0, max(0.0, (t - fx_t) / self.FX))
            a = k if fx == "in" else 1 - k
        if change is not None and t < change + 2 * self.FX:
            old = 1 - min(1.0, (t - change) / self.FX)
            new = min(1.0, max(0.0, (t - change - self.FX) / self.FX))
            return [(prev, a * old), (s, a * new)]
        return [(s, a)]


# --- Immagini e media ----------------------------------------------------------------

def sbs_rgba(raw, w, x0=0, x1=None):
    """Colonne x0:x1 di un fotogramma con colore (a sinistra, premoltiplicato sul nero) e maschera
    (a destra) affiancati, come RGBA uint8 normale. Ogni pixel si calcola da solo."""
    x1 = w if x1 is None else x1
    fill = raw[:, x0:x1].astype(np.float32)
    key = raw[:, w + x0:w + x1].astype(np.float32).mean(axis=2, keepdims=True)
    rgb = np.clip(fill * 255.0 / np.maximum(key, 1.0), 0, 255)  # da premoltiplicato a normale
    return np.concatenate([rgb, key], axis=2).round().astype(np.uint8)


def to_arrays(im):
    """PIL RGBA -> (rgb premoltiplicato, alpha) in float32, pronti per comporre."""
    a = np.asarray(im.convert("RGBA"), dtype=np.float32)
    alpha = a[..., 3:4] / 255.0
    return a[..., :3] * alpha, alpha


class Layer:
    """Un'immagine pronta da comporre (rgb premoltiplicato e alpha in float).

    Le immagini fisse e i testi, che si usano per molti fotogrammi, tengono i valori già calcolati.
    I fotogrammi dei video (grezzo=True) tengono i byte RGBA e calcolano i valori solo del pezzo che
    si sta componendo: stessi conti sugli stessi pixel, quindi stesso risultato."""
    __slots__ = ("rgb", "alpha", "inv", "u8", "sbs", "opaque", "h", "w", "nbytes")

    def __init__(self, im=None, rgba=None, grezzo=False, sbs=None):
        self.sbs = None
        if sbs is not None:
            # colore e maschera affiancati (h, 2w, 3): convertiti pezzo per pezzo come sbs_rgba;
            # "non opaco" per prudenza (con alpha = 1 il risultato è lo stesso, solo un po' più lento)
            self.sbs, self.u8, self.rgb, self.alpha, self.inv = sbs, None, None, None, None
            self.h, self.w = sbs.shape[0], sbs.shape[1] // 2
            self.opaque, self.nbytes = False, sbs.nbytes
            return
        if im is not None:
            rgba = np.asarray(im.convert("RGBA"))  # uint8: come np.asarray(im, dtype=float32)
        self.h, self.w = rgba.shape[:2]
        if grezzo:
            self.u8, self.rgb, self.alpha, self.inv = rgba, None, None, None
            self.opaque = bool(rgba[..., 3].min() == 255)  # 254/255 < 0,999: come sotto
            self.nbytes = rgba.nbytes
        else:
            a = rgba.astype(np.float32)
            self.u8 = None
            self.alpha = a[..., 3:4] / 255.0
            self.rgb = a[..., :3] * self.alpha
            self.inv = 1.0 - self.alpha
            self.opaque = bool(self.alpha.min() > 0.999)
            if self.opaque:
                self.u8 = rgba[..., :3]  # con alpha = 1 rgb sono proprio questi byte
            self.nbytes = self.rgb.nbytes + 2 * self.alpha.nbytes

    def pezzo(self, y0, y1, x0, x1):
        """(rgb, alpha, 1 - alpha) del rettangolo; per i grezzi 1 - alpha è None."""
        if self.sbs is not None:
            a = sbs_rgba(self.sbs[y0:y1], self.w, x0, x1).astype(np.float32)
        elif self.rgb is not None:
            return self.rgb[y0:y1, x0:x1], self.alpha[y0:y1, x0:x1], self.inv[y0:y1, x0:x1]
        else:
            a = self.u8[y0:y1, x0:x1].astype(np.float32)
        alpha = a[..., 3:4] / 255.0
        return a[..., :3] * alpha, alpha, None


def font_cache():
    cache = {}

    def get(path, size):
        key = (str(path), round(size, 2))
        if key not in cache:
            cache[key] = ImageFont.truetype(str(path), max(1, int(round(size))))
        return cache[key]
    return get


def ffprobe_path(ffmpeg):
    p = Path(ffmpeg)
    cand = p.with_name(p.name.replace("ffmpeg", "ffprobe"))
    return str(cand) if cand.exists() else (shutil.which("ffprobe") or "ffprobe")


class Video:
    """Legge i fotogrammi di un video (anche con trasparenza) con ffmpeg, in avanti."""

    def __init__(self, ffmpeg, path, size, loop_times):
        self.ffmpeg, self.path, self.size = ffmpeg, Path(path), (int(size[0]), int(size[1]))
        self.loop = int(loop_times or 0)
        self.proc, self.pos, self.cur = None, -1, None
        self.coda, self.stop, self.fine = None, None, False
        self.fermo = False  # True se ffmpeg ha smesso di dare fotogrammi a metà: il meteo va controllato
        self._ultimo = (None, None)  # (dati del fotogramma, Layer): lo stesso fotogramma non si riconverte
        self.n, self.sbs, self.periodo = self._probe()

    def _probe(self):
        """Durata in fotogrammi, e se il file ha colore e trasparenza affiancati (ALPHA_SBS=1).

        Le icone e la barra del meteo sono così: a sinistra il colore (premoltiplicato sul nero),
        a destra la maschera in bianco e nero. Brainstorm lo riconosce dall'etichetta del flusso."""
        try:
            r = subprocess.run([ffprobe_path(self.ffmpeg), "-v", "error", "-select_streams", "v:0",
                                "-show_entries", "format=duration:stream=start_time,r_frame_rate:stream_tags",
                                "-of", "json", str(self.path)],
                               capture_output=True, text=True, timeout=30, **QUIET)
            info = json.loads(r.stdout or "{}")
            st = (info.get("streams") or [{}])[0]
            tags = {k.lower(): str(v).strip() for k, v in (st.get("tags") or {}).items()}
            sbs = tags.get("alpha_sbs", "0") not in ("", "0")
            durata = float(info["format"]["duration"])
            # Periodo esatto del video in fotogrammi: se dura un numero intero di fotogrammi a 25 fps
            # e comincia da zero, ripetuto all'infinito il fotogramma i è uguale al fotogramma i % periodo
            k = durata * FPS
            esatto = (abs(k - round(k)) < 1e-3 and abs(float(st.get("start_time") or 0)) < 1e-6
                      and st.get("r_frame_rate") == "{}/1".format(FPS))
            return max(1, int(durata * FPS)), sbs, (int(round(k)) if esatto and round(k) >= 1 else 0)
        except (ValueError, KeyError, TypeError, IndexError, subprocess.SubprocessError, OSError):
            return 1, False, 0

    def _open(self):
        self.close()
        # un filo per video: ne girano già tanti insieme, i fili in più si rubano solo il processore
        cmd = [self.ffmpeg, "-v", "error", "-nostdin", "-filter_threads", "1", "-threads", "1"]
        if self.loop < 0:
            cmd += ["-stream_loop", "-1"]
        w, h = self.size
        vf = ("fps={},scale={}:{}:flags=bicubic,format=rgb24".format(FPS, 2 * w, h) if self.sbs else
              "fps={},scale={}:{}:flags=bicubic,format=rgba".format(FPS, w, h))
        cmd += ["-i", str(self.path), "-an", "-vf", vf, "-f", "rawvideo", "pipe:1"]
        try:
            self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL, **QUIET)
        except OSError as e:
            raise MediaError(self.path, "ffmpeg non parte: {}".format(e))
        self.pos, self.fine = -1, False
        # un thread legge in anticipo: ffmpeg decodifica i fotogrammi successivi mentre si compone
        nbytes = w * h * (6 if self.sbs else 4)
        self.coda = queue.Queue(maxsize=max(2, min(16, (48 << 20) // nbytes)))
        self.stop = threading.Event()
        threading.Thread(target=self._leggi, args=(self.proc, self.coda, nbytes, self.stop), daemon=True).start()

    @staticmethod
    def _leggi(proc, coda, nbytes, stop):
        def metti(x):
            while not stop.is_set():
                try:
                    coda.put(x, timeout=0.2)
                    return True
                except queue.Full:
                    continue
            return False
        try:
            while not stop.is_set():
                data = proc.stdout.read(nbytes)
                if len(data) < nbytes or not metti(data):
                    break
        except (OSError, ValueError):
            pass
        metti(None)  # fine del video

    def frame(self, idx):
        """I dati grezzi del fotogramma idx (alla fine del video resta l'ultimo)."""
        giro = self.periodo if self.loop < 0 else 0
        if self.proc is None or idx < self.pos or (giro and idx - self.pos > giro + FPS):
            self._open()
            if giro and idx >= giro:
                # video che si ripete (le icone): invece di decodificare tutti i giri già passati
                # mentre l'icona era nascosta si riparte dall'inizio del giro in corso
                self.pos = (idx // giro) * giro - 1
        while self.pos < idx and not self.fine:
            try:
                data = self.coda.get(timeout=ATTESA_MEDIA)
            except queue.Empty:
                # il decoder non dà più fotogrammi (disco di rete fermo?): si va avanti con l'ultimo
                log.warning("%s: nessun fotogramma da %d s, resta l'ultimo letto", self.path.name, ATTESA_MEDIA)
                self.fermo = True
                self.stop.set()
                self.proc.kill()
                data = None
            if data is None:
                self.fine = True  # fine del video: resta l'ultimo fotogramma
                break
            self.pos += 1
            if self.pos == idx or self.cur is None:
                self.cur = data
        return self.cur

    def _rgba(self, data):
        """Fotogramma come RGBA uint8."""
        w, h = self.size
        if not self.sbs:
            return np.frombuffer(data, np.uint8).reshape(h, w, 4)
        return sbs_rgba(np.frombuffer(data, np.uint8).reshape(h, 2 * w, 3), w)

    def _immagine(self, data):
        return Image.fromarray(self._rgba(data))

    def layer(self, state, elapsed):
        total = self.n * (self.loop if self.loop > 0 else 1)
        if state == "start":
            idx = 0
        elif state == "end":
            idx = total - 1 if self.loop >= 0 else self.n - 1
        else:
            idx = int(elapsed * FPS + 1e-6)
            if self.loop >= 0:
                idx = min(idx, total - 1)
        data = self.frame(idx)
        if data is None:
            raise MediaError(self.path, self._errore())
        if self._ultimo[0] is not data:
            w, h = self.size
            lay = (Layer(sbs=np.frombuffer(data, np.uint8).reshape(h, 2 * w, 3)) if self.sbs else
                   Layer(rgba=self._rgba(data), grezzo=True))
            self._ultimo = (data, lay)
        return self._ultimo[1]

    def _errore(self):
        try:
            r = subprocess.run([self.ffmpeg, "-v", "error", "-nostdin", "-i", str(self.path),
                                "-frames:v", "1", "-f", "null", "-"],
                               capture_output=True, text=True, timeout=30, **QUIET)
            righe = r.stderr.strip().splitlines() or ["nessun fotogramma"]
            return next((x for x in righe if "Unsupported" in x or "Invalid" in x), righe[0])
        except (subprocess.SubprocessError, OSError) as e:
            return str(e)

    def close(self):
        if self.proc:
            self.stop.set()
            self.proc.kill()
            self.proc.wait()
            try:
                self.proc.stdout.close()
            except OSError:
                pass
            self.proc = None


class MediaError(Exception):
    def __init__(self, path, msg):
        super().__init__("{}: {}".format(path, msg))
        self.path = path


class Placeholder:
    """Al posto di un media che non c'è: si vede che manca, ma la puntata si fa."""

    def __init__(self, im, wipe=False):
        self.im = im
        self.full = Layer(im)
        self.wipe = wipe

    def layer(self, state, elapsed):
        if not self.wipe:
            return self.full
        if state == "start":
            return None
        k = 1.0 if state == "end" else min(1.0, elapsed / 0.8)
        if k >= 1:
            return self.full
        im = self.im.copy()
        mask = Image.new("L", im.size, 0)
        ImageDraw.Draw(mask).rectangle([0, 0, int(im.width * k), im.height], fill=255)
        im.putalpha(Image.composite(im.getchannel("A"), mask, mask))
        return Layer(im)

    def close(self):
        pass


def placeholder_icona(nome, size, font):
    im = Image.new("RGBA", size, (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    w, h = size
    box = [w * 0.2, h * 0.32, w * 0.8, h * 0.68]
    d.rounded_rectangle(box, radius=24, fill=(255, 255, 255, 200), outline=(30, 60, 130, 255), width=4)
    words, lines, line = nome.split(), [], ""
    f = font(30)
    for wd in words:
        test = (line + " " + wd).strip()
        if f.getlength(test) > box[2] - box[0] - 24 and line:
            lines.append(line)
            line = wd
        else:
            line = test
    lines.append(line)
    y = (h - 36 * len(lines)) / 2
    for ln in lines:
        d.text((w / 2, y), ln, font=f, fill=(20, 40, 90, 255), anchor="ma")
        y += 36
    return im


def placeholder_pieno(testo, colore, font):
    im = Image.new("RGBA", (W, H), colore + (255,))
    ImageDraw.Draw(im).text((40, 30), "SEGNAPOSTO: " + testo, font=font(28), fill=(90, 90, 90, 255))
    return im


BARRA_BLU = (5.35, 6.05)  # secondi dall'avvio della barra: la parte blu entra da destra


def placeholder_barra(size, blu=True):
    """La barra in alto (BandoneBase.mkv), misurata sul meteo andato in onda:
    fascia grigia 40-81, fascia bianca 81-126 a tutta larghezza, parte blu da x=1102."""
    w, h = int(size[0]), int(size[1])
    # la superficie "Bara" è 1920x164 con il centro a 87 px dall'alto: va da y=5 a y=169
    y = lambda v: int(round((v - 5) * h / 164))
    im = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    for r in range(y(40), y(81)):  # fascia grigia semitrasparente
        k = (r - y(40)) / max(1, y(81) - y(40))
        d.line([(0, r), (w, r)], fill=(int(205 - 25 * k), int(208 - 25 * k), int(205 - 25 * k), 170))
    d.rectangle([0, y(81), w, y(126)], fill=(255, 255, 255, 255))
    if blu:
        d.rectangle([int(w * 1102 / 1920), y(81), w, y(126)], fill=(21, 62, 130, 255))
    for i, r in enumerate(range(y(127), y(135))):
        d.line([(0, r), (w, r)], fill=(0, 0, 0, int(90 * (1 - i / 8))))
    return im


class PlaceholderBarra:
    """Barra segnaposto animata come quella vera: la fascia bianca entra da sinistra,
    dopo 5,35 s la parte blu entra da destra (sotto c'è la scritta della fascia oraria)."""

    def __init__(self, size):
        self.bianca = placeholder_barra(size, blu=False)
        self.blu = placeholder_barra(size, blu=True)
        self.full = Layer(self.blu)
        self.cache = {}

    def layer(self, state, elapsed):
        if state == "start":
            return None
        if state == "end":
            return self.full
        k_bianca = min(1.0, elapsed / 0.8)
        a, b = BARRA_BLU
        k_blu = min(1.0, max(0.0, (elapsed - a) / (b - a)))
        if k_bianca >= 1 and k_blu >= 1:
            return self.full
        key = (round(k_bianca, 2), round(k_blu, 2))
        if key not in self.cache:
            w, h = self.blu.size
            im = self.bianca.copy()
            if k_blu > 0:
                x0 = int(w - (w - w * 1102 / 1920) * k_blu)
                im.paste(self.blu.crop((x0, 0, w, h)), (x0, 0))
            if k_bianca < 1:
                mask = Image.new("L", im.size, 0)
                ImageDraw.Draw(mask).rectangle([0, 0, int(w * k_bianca), h], fill=255)
                im.putalpha(Image.composite(im.getchannel("A"), mask, mask))
            self.cache[key] = Layer(im)
        return self.cache[key]

    def close(self):
        pass


# --- Scena -----------------------------------------------------------------------------

class Node:
    __slots__ = ("path", "parent", "children", "o", "disp", "order")

    def __init__(self, path, o, order):
        self.path, self.o, self.order = path, o, order
        self.parent, self.children = None, []
        self.disp = [float(v) for v in (o.get("OBJ_DISPLACEMENT") or [0, 0, 0])]


def _limita(cache, layer=lambda v: v, budget=1 << 30):
    """Durante gli zoom ogni fotogramma ha una misura nuova: si tengono i più recenti entro ~1 GB."""
    tot = sum(layer(v).nbytes for v in cache.values() if layer(v) is not None)
    for k in list(cache):
        if tot <= budget or len(cache) <= 1:
            break
        v = layer(cache.pop(k))
        tot -= v.nbytes if v is not None else 0


class Scena:
    def __init__(self, prog, dati, tl, ffmpeg):
        self.prog, self.dati, self.tl, self.ffmpeg = prog, dati, tl, ffmpeg
        self.font = font_cache()
        self.nodes = {}
        for i, (path, o) in enumerate(prog.it.get("obj", {}).items()):
            self.nodes[path] = Node(path, o, i)
        for path, n in self.nodes.items():
            if path != "/":
                parent = path.rsplit("/", 1)[0] or "/"
                n.parent = self.nodes.get(parent)
                if n.parent:
                    n.parent.children.append(n)
        self.root = self.nodes.get("/")
        self.prim_mat = {}
        self.text_string = {}
        self._binds_dati()
        self.grid_max = {}
        for n in self.nodes.values():
            if n.o.get("OBJ_GROUP_TYPE") == "Grid":
                self._griglia(n)
        self._binds_posizioni()
        self.media = {}
        self.media_path = self._percorsi_media()
        self.static = {}
        self._file_img = {}  # immagini dei file già lette (durante uno zoom cambia solo la misura)
        self.texts = {}
        self._specs = {}

    # Collegamenti dati -> oggetti (bind.py)

    def _mappa(self, name):
        return {"Dati/Txt_Temperature": self.dati.temperature, "Dati/Txt_Simboli": self.dati.icone,
                "Config/File Configurazione": self.dati.config}.get(name)

    def _binds_dati(self):
        for b in self.prog.it.get("bind", {}).values():
            if not b.get("BIND_ACTIVE", True):
                continue
            ed = b.get("BIND_EDITOR_MODIFIED", "").replace("<>", "")
            _, src = target(b.get("BIND_ITEM_MODIFIER"))
            kind, dst = target(b.get("BIND_ITEM_MODIFIED"))
            rows = self._mappa(src)
            if rows is None:
                continue
            val = cella(rows, b.get("BIND_MODIFIER_INDEX_ROW", 0), b.get("BIND_MODIFIER_INDEX_COL", 0))
            if ed == "TEXT_STRING":
                # ° e % li aggiunge il collegamento (BIND_POSTFIX), come in Aston
                self.text_string[dst] = (fix_text(str(b.get("BIND_PREFIX", ""))) + val
                                         + fix_text(str(b.get("BIND_POSTFIX", ""))))
            elif ed == "PRIM_RECGLO_MAT":
                self.prim_mat[dst] = val

    def _bbox_z(self, n):
        """Ingombro verticale (min, max) di un gruppo, nel suo spazio."""
        lo, hi = [], []
        for c in n.children:
            z = c.disp[2]
            t = c.o.get("OBJ_TYPE")
            if t == "Primitive":
                h = float(self.prog.get("prim", c.o.get("OBJ_PRIM")).get("PRIM_RECGLO_LEN", [0, 0])[1])
                lo.append(z - h / 2)
                hi.append(z + h / 2)
            elif t == "Text":
                ti = self.prog.get("text", c.o.get("OBJ_TEXT"))
                h = float((ti.get("TEXT_BLOCK_SIZE") or [0, 0])[1])
                if ti.get("TEXT_VER_BLOCKJUSTIFY") == "BoxTop":
                    lo.append(z - h)
                    hi.append(z)
                else:
                    lo.append(z - h / 2)
                    hi.append(z + h / 2)
            elif c.children:
                a, b = self._bbox_z(c)
                lo.append(z + a)
                hi.append(z + b)
        return (min(lo), max(hi)) if lo else (0.0, 0.0)

    def _griglia(self, n):
        """Gruppo "Grid" di Aston: le righe (province) una sotto l'altra, centrate."""
        factor = abs(float((n.o.get("OBJ_GRID_BBOX_FACTOR") or [1, 1, 1])[2]))
        boxes = [self._bbox_z(c) for c in n.children]
        # Ogni riga occupa factor * altezza, anche l'ultima: così Aston centra il blocco
        # (verificato sul meteo andato in onda: righe a 347, 452, 557, 663, 768 px).
        cursor, tops = 0.0, []
        for lo, hi in boxes:
            tops.append(cursor)
            cursor -= factor * (hi - lo)
        total = -cursor
        for c, (lo, hi), top in zip(n.children, boxes, tops):
            c.disp[2] += top + total / 2 - hi
        self.grid_max[n.path] = total / 2

    def _binds_posizioni(self):
        for b in self.prog.it.get("bind", {}).values():
            if b.get("BIND_EDITOR_MODIFIED") != "<>OBJ_DISPLACEMENT" or not b.get("BIND_ACTIVE", True):
                continue
            src = self.nodes.get(target(b.get("BIND_ITEM_MODIFIER"))[1])
            dst = self.nodes.get(target(b.get("BIND_ITEM_MODIFIED"))[1])
            if not src or not dst:
                continue
            mask = b.get("BIND_XYZHPR", ".XYZ")
            off = float((b.get("BIND_VOFFSET") or [0])[0])
            if b.get("BIND_FUNCTION_ITEM") == "editor[<>OBJ_BBOX_MAX]":
                value = [src.disp[0], src.disp[1], src.disp[2] + self.grid_max.get(src.path, 0.0)]
            else:
                value = src.disp
            for i, axis in enumerate("XYZ"):
                if axis in mask:
                    dst.disp[i] = value[i] + (off if mask != ".XYZ" else 0.0)

    # Media

    def _percorsi_media(self):
        d = self.dati
        paths = {"Speaker": d.speaker, "SottofondoMusicale": d.sottofondo, "Chiusura": d.chiusura,
                 "Sponsor": d.sponsor, "Bara": d.barra}
        meteo, venti = d.nomi_icone()
        for n in meteo + venti:
            paths[n] = (d.simboli / (n + ".mkv")) if d.simboli else None
        return paths

    def _sorgente(self, name, size, guasto=False):
        key = (name, int(size[0]), int(size[1]))
        if key in self.media and not guasto:
            return self.media[key]
        path = self.media_path.get(name)
        mi = self.prog.get("mediain", name)
        if path and Path(path).is_file() and not guasto:
            src = Video(self.ffmpeg, path, size, mi.get("MEDIAIN_PLAYER/LOOP_TIMES", 0))
        else:
            if path and not guasto and str(path) not in self.dati.mancanti:
                self.dati.mancanti.append(str(path))
                log.warning("Manca %s: uso un segnaposto", path)
            fb = lambda s: self.font(self.prog.root / "_assets" / "GOTHICB.TTF", s)
            if name == "Bara":
                src = PlaceholderBarra(size)
            elif name == "Chiusura":
                src = Placeholder(placeholder_pieno("sigla Chiusura.mp4", (217, 217, 217), fb))
            elif name == "Sponsor":
                src = Placeholder(placeholder_pieno("Sponsor.mov", (40, 40, 40), fb))
            else:
                src = Placeholder(placeholder_icona(name, size, fb))
        self.media[key] = src
        return src

    def _media_layer(self, name, size, t):
        state, el = self.tl.media_state(name, t)
        try:
            return self._sorgente(name, size).layer(state, el)
        except MediaError as e:
            log.warning("Non riesco a leggere %s: uso un segnaposto", e)
            self.dati.mancanti.append("{} (illeggibile)".format(e.path))
            self.media[(name, int(size[0]), int(size[1]))].close()
            return self._sorgente(name, size, guasto=True).layer(state, el)

    def _immagine(self, prim_name, size, t):
        """Layer di una primitiva al tempo t (texture fissa, media o colore)."""
        prim = self.prog.get("prim", prim_name)
        mat_name = self.prim_mat.get(prim_name) or prim.get("PRIM_RECGLO_MAT")
        mat = self.prog.get("mat", mat_name)
        tex_name = mat.get("MAT_SELSURF")
        tex = self.prog.get("tex", tex_name) if tex_name else {}
        if self.prim_mat.get(prim_name):  # icona scelta dai dati: media con quel nome
            media = self.prim_mat[prim_name]
        elif tex.get("TEX_TYPE") == "TexMedia":
            media = tex.get("TEX_MEDIA")
        else:
            media = None
        if media:
            return self._media_layer(media, size, t)
        key = (prim_name, size)
        if key not in self.static:
            if tex.get("TEX_FILE"):
                f = self.prog.path(tex["TEX_FILE"])
                if tex_name == "logo am test" and self.dati.logo and self.dati.logo.is_file():
                    f = self.dati.logo
                if f and not f.is_file():
                    f = self.prog.root / "_assets" / Path(str(tex["TEX_FILE"]).replace("\\", "/")).name
                if f.is_file() and str(f) not in self._file_img:
                    self._file_img[str(f)] = Image.open(f).convert("RGBA")
                im = self._file_img[str(f)].resize(size, Image.LANCZOS) if f.is_file() else None
            elif mat.get("MAT_COLOR"):
                c = mat["MAT_COLOR"]
                im = Image.new("RGBA", size, tuple(int(round(v * 255)) for v in c))
            else:
                im = None
            self.static[key] = Layer(im) if im is not None else None
            _limita(self.static)
        return self.static[key]

    # Testi

    def _testo_spec(self, name):
        ti = self.prog.get("text", name)
        fname = ti.get("TEXT_FONT", "Default")
        if ">" in fname:
            fname = fname.split(">", 1)[1]
        font = self.prog.get("font", fname)
        base = self.prog.base if fname in self.prog.it.get("font", {}) else \
            self.prog.root / "deploy" / "_lib"
        bold = bool(ti.get("TEXT_CURRBLOCK_BOLD"))
        f = font.get("FONT_FILE_BOLD") if bold else font.get("FONT_FILE")
        f = self.prog.path(f or font.get("FONT_FILE_BOLD") or font.get("FONT_FILE") or "", base)
        if not f or not f.is_file():
            f = self.prog.root / "_assets" / ("GOTHICB.TTF" if bold else "GOTHIC.TTF")
        shader = self.prog.get("shader", font.get("FONT_FRONT_MAT", ""))
        color = ti.get("TEXT_COLOR") or [1, 1, 1, 1]
        return {
            "font": f, "size": float(ti.get("TEXT_CURRBLOCK_SIZE", 40)),
            "color": tuple(int(round(v * 255)) for v in color),
            "caps": bool(ti.get("TEXT_ALL_CAPS")),
            "shadow": bool(shader.get("SHADER_FONTFX_SHADOW_ENABLED")),
            "hj": ti.get("TEXT_HOR_BLOCKJUSTIFY", "Left"), "vj": ti.get("TEXT_VER_BLOCKJUSTIFY", "BoxCenter"),
            "maxw": float(ti["TEXT_BLOCK_MAXSIZE"][0]) if ti.get("TEXT_BLOCK_MAXSIZE_ENABLED") else None,
            "replace": bool(ti.get("TEXT_FX_REPLACE_ENABLE")),
            "initial": fix_text(ti.get("TEXT_STRING", "")),
        }

    def _testo(self, name, s, scale=1.0):
        key = (name, s, round(scale, 3))
        if key in self.texts:
            return self.texts[key]
        sp = self.spec(name)
        if sp["caps"]:
            s = s.upper()
        font = self.font(sp["font"], sp["size"])
        asc, desc = font.getmetrics()
        w, h = max(1.0, font.getlength(s)), asc + desc
        pad = 10
        im = Image.new("RGBA", (int(math.ceil(w)) + 2 * pad, h + 2 * pad), (0, 0, 0, 0))
        if sp["shadow"]:
            sh = Image.new("RGBA", im.size, (0, 0, 0, 0))
            ImageDraw.Draw(sh).text((pad + 3, pad + 3), s, font=font, fill=(0, 0, 0, 210))
            im = Image.alpha_composite(im, sh.filter(ImageFilter.GaussianBlur(2)))
        ImageDraw.Draw(im).text((pad, pad), s, font=font, fill=sp["color"])
        sx = 1.0
        if sp["maxw"] and w > sp["maxw"]:
            sx = sp["maxw"] / w
        if sx != 1.0 or scale != 1.0:
            nw = max(1, int(round(im.width * sx * scale)))
            nh = max(1, int(round(im.height * scale)))
            im = im.resize((nw, nh), Image.LANCZOS)
        ww = w * sx
        ax = {"Right": ww, "Center": ww / 2}.get(sp["hj"], 0.0)
        ay = 0.0 if sp["vj"] == "BoxTop" else h / 2
        res = (Layer(im), (pad * sx + ax) * scale, (pad + ay) * scale)
        self.texts[key] = res
        _limita(self.texts, lambda v: v[0])
        return res

    def spec(self, name):
        if name not in self._specs:
            self._specs[name] = self._testo_spec(name)
        return self._specs[name]

    def stringa_iniziale(self, name):
        sp = self.spec(name)
        if name in self.text_string:
            return self.text_string[name]
        return sp["initial"]

    # Fotogramma

    def disegnabili(self, t):
        out = []

        def walk(n, op, sc, x, y, z):
            o = op * self.tl.opacity[n.path].at(t)
            if o <= 0.001:
                return
            s = sc * self.tl.scale[n.path].at(t)
            if s <= 0.0001:
                return
            nx, ny, nz = x + sc * n.disp[0], y + n.disp[1], z + sc * n.disp[2]
            typ = n.o.get("OBJ_TYPE")
            if typ in ("Primitive", "Text"):
                out.append((ny, n.order, n, o, s, nx, nz))
            for c in n.children:
                walk(c, o, s, nx, ny, nz)

        if self.root:
            walk(self.root, 1.0, 1.0, 0.0, 0.0, 0.0)
        out.sort(key=lambda d: (-d[0], d[1]))
        return out

    def elementi(self, t):
        """Gli strati che si vedono al tempo t, dal basso verso l'alto: (layer, x, y, opacità)."""
        items = []
        for _, _, n, o, s, x, z in self.disegnabili(t):
            if n.o.get("OBJ_TYPE") == "Primitive":
                prim = self.prog.get("prim", n.o.get("OBJ_PRIM"))
                lw, lh = prim.get("PRIM_RECGLO_LEN", [0, 0])
                size = (max(1, int(round(lw * s))), max(1, int(round(lh * s))))
                lay = self._immagine(n.o.get("OBJ_PRIM"), size, t)
                if lay is None:
                    continue
                full = size == (W, H) and abs(x) < 0.5 and abs(z) < 0.5
                items.append((lay, W / 2 + x - size[0] / 2, H / 2 - z - size[1] / 2, o,
                              full and o > 0.999 and lay.opaque))
            else:
                name = n.o.get("OBJ_TEXT")
                sp = self.spec(name)
                for s_txt, a in self.tl.text_state(name, self.stringa_iniziale(name), sp["replace"], t):
                    if a <= 0.001 or not s_txt:
                        continue
                    lay, ax, ay = self._testo(name, s_txt, s)
                    items.append((lay, W / 2 + x - ax, H / 2 - z - ay, o * a, False))
        start = 0
        for i in range(len(items) - 1, -1, -1):
            if items[i][4]:
                start = i  # sotto uno strato pieno e opaco non si vede niente
                break
        return [(lay, int(round(px)), int(round(py)), o) for lay, px, py, o, _ in items[start:]]

    def frame(self, t):
        """Il fotogramma al tempo t ricomposto tutto da capo (float, 0-255)."""
        canvas = np.zeros((H, W, 3), dtype=np.float32)
        for lay, x, y, o in self.elementi(t):
            compose(canvas, lay, x, y, o)
        return canvas

    def close(self):
        for m in self.media.values():
            m.close()


def compose(canvas, lay, x0, y0, o, ox=0, oy=0):
    """Mette lay (angolo in alto a sinistra in x0, y0 del fotogramma) sopra canvas, che è il pezzo
    di fotogramma che comincia in ox, oy. Ogni pixel dipende solo da sé: rifare un pezzo dà gli
    stessi valori che rifare tutto."""
    h, w = lay.h, lay.w
    ch, cw = canvas.shape[:2]
    x0, y0 = x0 - ox, y0 - oy
    x1, y1 = x0 + w, y0 + h
    cx0, cy0, cx1, cy1 = max(0, x0), max(0, y0), min(cw, x1), min(ch, y1)
    if cx0 >= cx1 or cy0 >= cy1:
        return
    sx0, sy0 = cx0 - x0, cy0 - y0
    sx1, sy1 = sx0 + (cx1 - cx0), sy0 + (cy1 - cy0)
    region = canvas[cy0:cy1, cx0:cx1]
    if o >= 0.999 and lay.opaque:
        # alpha = 1: rgb premoltiplicato = i byte del colore
        region[...] = lay.u8[sy0:sy1, sx0:sx1, :3]
        return
    rgb, a, inv = lay.pezzo(sy0, sy1, sx0, sx1)
    if o >= 0.999:
        region *= inv if inv is not None else (1.0 - a)
        region += rgb
    else:
        region *= (1.0 - a * o)
        region += rgb * o


def to_bytes(canvas):
    return to_uint8(canvas).tobytes()


def to_uint8(canvas):
    return np.clip(canvas + 0.5, 0, 255).astype(np.uint8)


def _riquadro(item):
    lay, x, y, _ = item
    h, w = lay.h, lay.w
    return (max(0, x), max(0, y), min(W, x + w), min(H, y + h))


def _unisci(boxes, margine=16):
    """Unisce i riquadri che si toccano (o quasi): meno pezzi da rifare, nessun pixel rifatto due volte."""
    boxes = [b for b in boxes if b[0] < b[2] and b[1] < b[3]]
    cambiato = True
    while cambiato:
        cambiato = False
        out = []
        for b in boxes:
            for i, c in enumerate(out):
                if (b[0] <= c[2] + margine and c[0] <= b[2] + margine and
                        b[1] <= c[3] + margine and c[1] <= b[3] + margine):
                    out[i] = (min(b[0], c[0]), min(b[1], c[1]), max(b[2], c[2]), max(b[3], c[3]))
                    cambiato = True
                    break
            else:
                out.append(b)
        boxes = out
    return boxes


def riquadri_cambiati(prima, dopo):
    """Dove il fotogramma `dopo` può essere diverso da `prima`: [] se è uguale, [tutto] se conviene
    rifarlo intero. Uno strato è "uguale" se è lo stesso oggetto, nello stesso posto, con la stessa
    opacità (i fotogrammi dei video, i testi e le immagini fisse non si ricreano se non cambiano)."""
    tutto = [(0, 0, W, H)]
    if prima is None:
        return tutto
    kp = [(id(l), x, y, o) for l, x, y, o in prima]
    kd = [(id(l), x, y, o) for l, x, y, o in dopo]
    if kp == kd:
        return []
    sp, sd = set(kp), set(kd)
    if [k for k in kp if k in sd] != [k for k in kd if k in sp]:
        return tutto  # gli strati rimasti uguali hanno cambiato ordine
    boxes = _unisci([_riquadro(it) for it, k in zip(prima, kp) if k not in sd] +
                    [_riquadro(it) for it, k in zip(dopo, kd) if k not in sp])
    if sum((b[2] - b[0]) * (b[3] - b[1]) for b in boxes) > 0.6 * W * H:
        return tutto
    return boxes


class Disegnatore:
    """Fa i fotogrammi uno dopo l'altro senza rifare il lavoro sulle parti ferme: un fotogramma uguale
    al precedente non si ricalcola, degli altri si ricompongono solo i riquadri dove qualcosa cambia.
    Il risultato è identico, bit per bit, a ricomporre ogni volta tutto il fotogramma."""

    def __init__(self, scena, fili=None):
        self.scena = scena
        self.out = np.zeros((H, W, 3), np.uint8)
        self.prima = None
        self.conti = {"uguali": 0, "in parte": 0, "interi": 0}
        self.area = 0.0
        # i pezzi sono indipendenti (pixel diversi) e numpy lavora fuori dal GIL: un filo per processore
        self.fili = max(1, min(16, fili or os.cpu_count() or 1))
        self.pool = ThreadPoolExecutor(self.fili) if self.fili > 1 else None

    def _pezzi(self, boxes):
        """I riquadri grandi divisi in strisce orizzontali, una per filo."""
        out = []
        for x0, y0, x1, y1 in boxes:
            n = max(1, min(self.fili, (x1 - x0) * (y1 - y0) // 120000))
            passo = -(-(y1 - y0) // n)
            out += [(x0, ya, x1, min(y1, ya + passo)) for ya in range(y0, y1, passo)]
        return out

    def _fai(self, box, dopo):
        x0, y0, x1, y1 = box
        qui = [it for it in dopo if it[1] < x1 and it[2] < y1 and it[1] + it[0].w > x0 and it[2] + it[0].h > y0]
        if qui:
            lay, x, y, o = qui[0]
            if (len(qui) == 1 and o >= 0.999 and lay.opaque and x <= x0 and y <= y0
                    and x + lay.w >= x1 and y + lay.h >= y1):
                # un solo strato pieno e opaco: il risultato sono i suoi byte (x + 0,5 troncato = x)
                self.out[y0:y1, x0:x1] = lay.u8[y0 - y:y1 - y, x0 - x:x1 - x, :3]
                return
        pezzo = np.zeros((y1 - y0, x1 - x0, 3), dtype=np.float32)
        for lay, x, y, o in qui:
            compose(pezzo, lay, x, y, o, x0, y0)
        np.add(pezzo, 0.5, out=pezzo)  # = to_uint8, senza copie in più
        np.clip(pezzo, 0, 255, out=pezzo)
        self.out[y0:y1, x0:x1] = pezzo

    def __call__(self, t):
        dopo = self.scena.elementi(t)
        boxes = riquadri_cambiati(self.prima, dopo)
        pezzi = self._pezzi(boxes)
        if self.pool and len(pezzi) > 1:
            for f in [self.pool.submit(self._fai, b, dopo) for b in pezzi]:
                f.result()
        else:
            for b in pezzi:
                self._fai(b, dopo)
        self.prima = dopo  # tiene vivi gli strati: i loro id non possono essere riusati
        self.uguale = not boxes
        self.conti["uguali" if not boxes else "interi" if boxes == [(0, 0, W, H)] else "in parte"] += 1
        self.area += sum((b[2] - b[0]) * (b[3] - b[1]) for b in boxes) / (W * H)
        return self.out

    def close(self):
        if self.pool:
            self.pool.shutdown()


# --- Uscita ----------------------------------------------------------------------------

def trova_ffmpeg(cfg_path=None):
    cands = [cfg_path] if cfg_path else []
    exe = "ffmpeg.exe" if WINDOWS else "ffmpeg"
    cands += [BASE / exe, BASE.parent / "Brainstorm sostitute" / exe]
    cands += sorted(BASE.glob("ffmpeg*/bin/" + exe))
    cands += [shutil.which("ffmpeg"), "/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"]
    for c in cands:
        if c and Path(c).is_file():
            return str(c)
    return None


def ha_audio(ffmpeg, path):
    try:
        r = subprocess.run([ffprobe_path(ffmpeg), "-v", "error", "-select_streams", "a",
                            "-show_entries", "stream=index", "-of", "csv=p=0", str(path)],
                           capture_output=True, text=True, timeout=30, **QUIET)
        return bool(r.stdout.strip())
    except (subprocess.SubprocessError, OSError):
        return False


def sorgenti_audio(scena, ffmpeg):
    """Le voci di Aston (sound.py): speaker, sottofondo al 50%, sigla e sponsor."""
    tl, out = scena.tl, []
    for s in scena.prog.it.get("sound", {}).values():
        media = s.get("SOUND_MEDIA")
        path = scena.media_path.get(media)
        start = tl.media_start(media)
        if not path or start is None or not Path(path).is_file() or not ha_audio(ffmpeg, path):
            continue
        out.append({"path": Path(path), "start": start - tl.inizio,
                    "vol": float(s.get("SOUND_VOLUME", 1.0)), "nome": media})
    return out


def comando_ffmpeg(ffmpeg, out, preset, durata, audio):
    p = PRESETS[preset]
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
           "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", "{}x{}".format(W, H), "-r", str(FPS),
           "-i", "pipe:0"]
    w, h = p.get("w", W), p.get("h", H)
    dim = "" if (w, h) == (W, H) else "w={}:h={}:flags=lanczos:".format(w, h)
    vf = ["scale={}out_color_matrix={}:out_range=tv,format={}".format(dim, p.get("matrice", "bt709"), p["pix"])]
    if p.get("sar"):
        vf.append("setsar=" + p["sar"])
    if p.get("fps", FPS) != FPS:
        vf.append("fps={}".format(p["fps"]))
    if p.get("pad"):
        vf.append("pad=" + p["pad"])
    if p.get("campi"):
        vf.append("setfield=" + p["campi"])
    graph = ["[0:v]{}[v]".format(",".join(vf))]
    labels = []
    for i, a in enumerate(audio, start=1):
        cmd += ["-i", str(a["path"])]
        ms = max(0, int(round(a["start"] * 1000)))
        graph.append("[{}:a]aresample=48000,aformat=channel_layouts=stereo,volume={},adelay={}|{}[a{}]"
                     .format(i, a["vol"], ms, ms, i))
        labels.append("[a{}]".format(i))
    if labels:
        graph.append("{}amix=inputs={}:normalize=0:duration=longest,apad,atrim=0:{:.3f}[a]"
                     .format("".join(labels), len(labels), durata))
    else:
        graph.append("anullsrc=r=48000:cl=stereo,atrim=0:{:.3f}[a]".format(durata))
    maps = ["-map", "[v]"]
    if p["audio"] == "mono":
        graph.append("[a]channelsplit=channel_layout=stereo[aL][aR]")
        maps += ["-map", "[aL]", "-map", "[aR]"]
    else:
        maps += ["-map", "[a]"]
    fmt = [] if "-f" in p["args"] else ["-f", p["ext"]]  # il file temporaneo finisce con .part
    cmd += ["-filter_complex", ";".join(graph), *maps, *p["args"], *fmt, "-t", "{:.3f}".format(durata),
            str(out)]
    return cmd


def sostituisci(tmp, dest, tentativi=20, attesa=0.5):
    """os.replace che riprova: su Windows un file appena scritto può essere aperto per un attimo
    dall'antivirus e la prima volta non si lascia rinominare. Un meteo già fatto non si butta per questo."""
    for n in range(tentativi):
        try:
            os.replace(tmp, dest)
            return
        except PermissionError:
            if n == tentativi - 1:
                raise
            time.sleep(attesa)


def unique_path(p):
    p = Path(p)
    if not p.exists():
        return p
    for i in range(2, 1000):
        q = p.with_name("{}_{}{}".format(p.stem, i, p.suffix))
        if not q.exists():
            return q
    raise RuntimeError("Troppi file con lo stesso nome in " + str(p.parent))


def icona_barra():
    """Su Windows: nella barra delle applicazioni compare l'icona della finestra e non quella di Python.
    Va chiamata prima di creare la finestra."""
    if WINDOWS:
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("RaiTGR.RegiaMeteo")
        except Exception as e:  # noqa: BLE001
            log.warning("Icona nella barra di Windows non impostata: %s", e)


def icona_finestra(root):
    """Dà alla finestra, e a quelle che apre (player, impostazioni, avvisi), l'icona del programma al posto
    della piuma di Python: regia_meteo.ico su Windows, regia_meteo.png altrove. Stanno accanto al programma;
    se mancano o non si leggono resta l'icona di prima."""
    try:
        ico, png = BASE / "regia_meteo.ico", BASE / "regia_meteo.png"
        if WINDOWS and ico.is_file():
            root.iconbitmap(default=str(ico))
            return True
        if png.is_file():
            import tkinter as tk
            root._icona = tk.PhotoImage(master=root, file=str(png))  # tenuta viva: senza, l'icona sparisce
            root.iconphoto(True, root._icona)
            return True
    except Exception as e:  # noqa: BLE001
        log.warning("Icona della finestra non impostata: %s", e)
    return False


def scrivi_nome(file):
    """Accanto al meteo appena creato, un file di testo con lo stesso nome (.txt) e dentro il nome del
    file del meteo (METEO_TGR_14_16112026.mxf). Se non si riesce a scriverlo il meteo resta buono."""
    file = Path(file)
    txt = file.with_suffix(".txt")
    try:
        tmp = txt.with_name(txt.name + ".part")
        tmp.write_text(file.name, encoding="utf-8")
        sostituisci(tmp, txt)
        return txt
    except OSError as e:
        log.warning("Non riesco a scrivere %s: %s", txt.name, e)
        return None


class Annullato(Exception):
    pass


class Puntata:
    """Un meteo da creare: progetto + dati del giorno. Si usa da riga di comando e dalla regia."""

    def __init__(self, progetto, edizione, sorgenti=None, ffmpeg=None):
        self.prog = Progetto(progetto)
        self.edizione = edizione
        self.dati = Dati(self.prog, edizione, sorgenti)
        self.tl = Timeline(self.prog, self.dati)
        self.ffmpeg = ffmpeg if ffmpeg and Path(ffmpeg).is_file() else trova_ffmpeg(ffmpeg)
        if not self.ffmpeg:
            raise RuntimeError("Non trovo ffmpeg")
        self.scena = Scena(self.prog, self.dati, self.tl, self.ffmpeg)
        self.durata = self.tl.fine - self.tl.inizio
        self.n_frames = int(round(self.durata * FPS))
        self.testo_data, self.giorno = self.dati.data_testo()
        log.info("Edizione %s, %s: da %.2f s a %.2f s del progetto (%d fotogrammi)",
                 edizione, self.testo_data, self.tl.inizio, self.tl.fine, self.n_frames)

    def nome_file(self, formato, modello="METEO_TGR_{edizione}_{giorno}", adesso=None):
        """Il nome del file: METEO_TGR_19_16112026.mxf (edizione 14 o 19, data di OGGI ggmmaaaa).
        La data è sempre quella del giorno in cui si crea il file, MAI quella del meteo: il meteo delle 19
        è la previsione di domani, ma il file si chiama con la data di oggi."""
        adesso = adesso or datetime.datetime.now()
        nome = modello.format(regione=self.prog.nome, edizione=self.edizione,
                              giorno=adesso.strftime("%d%m%Y"),
                              data=adesso.strftime("%Y%m%d"), ora=adesso.strftime("%H%M"))
        nome = re.sub(r'[\\/:*?"<>|]+', "_", nome).strip() or "meteo"
        return nome + "." + PRESETS[formato]["ext"]

    def foto(self, t):
        """Fotogramma al secondo t del file (0 = primo fotogramma), come immagine."""
        return Image.fromarray(np.clip(self.scena.frame(self.tl.inizio + t) + 0.5, 0, 255).astype(np.uint8))

    def video(self, out, formato, durata=None, avanzamento=None, annulla=None):
        """Scrive il video in `out` (il nome definitivo lo dà chi chiama).
        avanzamento(frazione, secondi_fatti, velocità); annulla() -> True per fermarsi."""
        n_frames = self.n_frames
        if durata:
            n_frames = min(n_frames, int(durata * FPS))
        durata = n_frames / FPS
        audio = sorgenti_audio(self.scena, self.ffmpeg)
        for a in audio:
            log.info("Audio: %s da %.2f s (volume %s)", a["path"].name, a["start"], a["vol"])
        cmd = comando_ffmpeg(self.ffmpeg, out, formato, durata, audio)
        log.debug("ffmpeg: %s", subprocess.list2cmdline(cmd))
        try:
            enc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE, **QUIET)
        except OSError as e:
            raise RuntimeError("ffmpeg non parte ({}): {}".format(self.ffmpeg, e))
        disegna = Disegnatore(self.scena)
        # un filo passa i fotogrammi a ffmpeg mentre si disegnano i successivi
        coda, rotto = queue.Queue(maxsize=6), threading.Event()
        stato = {"scritti": 0, "da": None}  # "da": da quando ffmpeg ha in mano un fotogramma senza prenderlo
        errori = []  # le ultime righe che ffmpeg scrive: lette man mano, altrimenti quando sono tante si blocca

        def ascolta():
            try:
                for riga in enc.stderr:
                    errori.append(riga.decode("utf-8", "replace"))
                    del errori[:-40]
            except (OSError, ValueError):
                pass
        ascolto = threading.Thread(target=ascolta, daemon=True)
        ascolto.start()

        def scrivi():
            try:
                while True:
                    b = coda.get()
                    if b is None:
                        break
                    stato["da"] = time.monotonic()
                    enc.stdin.write(b)
                    stato["da"] = None
                    stato["scritti"] += 1
                stato["da"] = time.monotonic()
                enc.stdin.close()
                stato["da"] = None
            except (BrokenPipeError, OSError, ValueError):
                rotto.set()
        scrittore = threading.Thread(target=scrivi, daemon=True)
        scrittore.start()

        def fermo():
            da = stato["da"]
            return da is not None and time.monotonic() - da > ATTESA_ENCODER

        def bloccato():
            return RuntimeError("ffmpeg non va più avanti da {} secondi: la cartella dove scrive ({}) non risponde?"
                                .format(ATTESA_ENCODER, Path(out).parent))

        def metti(b):
            while not rotto.is_set():
                try:
                    coda.put(b, timeout=0.5)
                    return
                except queue.Full:
                    if fermo():
                        raise bloccato()
        t0 = time.monotonic()
        try:
            ultimo = None
            for i in range(n_frames):
                if annulla and annulla():
                    raise Annullato()
                if rotto.is_set():
                    break  # ffmpeg si è fermato: l'errore lo dice lui, qui sotto
                buf = disegna(self.tl.inizio + i / FPS)
                ultimo = ultimo if disegna.uguale and ultimo is not None else buf.tobytes()
                metti(ultimo)
                if avanzamento and (i % 25 == 0 or i == n_frames - 1):
                    el = time.monotonic() - t0
                    avanzamento((i + 1) / n_frames, (i + 1) / FPS, (i + 1) / FPS / max(el, 0.01))
            metti(None)
            # ffmpeg finisce di scrivere: anche qui non si aspetta per sempre
            while scrittore.is_alive():
                scrittore.join(1)
                if annulla and annulla():
                    raise Annullato()
                if fermo():
                    raise bloccato()
            try:
                rc = enc.wait(timeout=ATTESA_ENCODER)
            except subprocess.TimeoutExpired:
                raise bloccato()
        except BaseException:
            rotto.set()
            try:
                coda.put_nowait(None)  # se il filo che scrive aspetta un fotogramma, così finisce
            except queue.Full:
                pass
            enc.kill()
            enc.wait()
            raise
        finally:
            disegna.close()
        ascolto.join(5)  # le ultime righe di ffmpeg
        if rc != 0:
            raise RuntimeError("ffmpeg si è fermato:\n" + "".join(errori)[-1500:])
        if stato["scritti"] < n_frames - FPS:
            raise RuntimeError("Il file è incompleto: ffmpeg ha preso {} fotogrammi su {}.\n{}".format(
                stato["scritti"], n_frames, "".join(errori)[-1500:]))
        c = disegna.conti
        log.info("Video scritto: %s (%.0f s per %d fotogrammi: %d uguali al precedente, %d rifatti in parte, "
                 "%d interi; in media rifatto il %.0f%% dell'immagine)", out, time.monotonic() - t0, n_frames,
                 c["uguali"], c["in parte"], c["interi"], 100 * disegna.area / max(1, n_frames))
        for m in list(self.scena.media.values()):
            if getattr(m, "fermo", False):  # il file c'è ma non si è letto fino in fondo: non va inviato da solo
                voce = "{} (si è fermato a metà, disco lento o non raggiungibile)".format(m.path)
                if voce not in self.dati.mancanti:
                    self.dati.mancanti.append(voce)
        if self.dati.mancanti:
            log.warning("Fatto con segnaposto o con video incompleti: %s", "; ".join(self.dati.mancanti))
        return durata

    def close(self):
        self.scena.close()


def registro_su_file(path, massimo=2 << 20):
    """Il file di registro; quando supera `massimo` quello vecchio diventa .1 e si ricomincia.
    Si guarda solo all'avvio: due programmi aperti insieme scrivono nello stesso file senza darsi fastidio."""
    path = Path(path)
    try:
        if path.stat().st_size > massimo:
            os.replace(path, path.with_name(path.name + ".1"))
    except OSError:
        pass  # non c'è ancora, oppure un altro programma lo tiene aperto: si continua su questo
    return logging.FileHandler(path, encoding="utf-8")


def _dalla_regia(chiave):
    """Una cartella salvata dalla Regia Meteo (progetto, sorgenti) se l'operatore l'ha scelta lì, o None."""
    try:
        with open(BASE / "regia_meteo.json", encoding="utf-8") as f:
            p = json.load(f).get(chiave)
    except (OSError, ValueError, AttributeError):
        return None
    if not p:
        return None
    p = Path(p if WINDOWS else str(p).replace("\\", "/")).expanduser()
    return p if p.is_absolute() else BASE / p


def crea(args):
    progetto = (normalizza_progetto(args.progetto) or normalizza_progetto(_dalla_regia("progetto"))
                or trova_progetto())
    if not progetto:
        raise RuntimeError("Non trovo il progetto Aston METEO LOMBARDIA: {}".format(perche_non_progetto(args.progetto)))
    if str(Path(progetto).resolve()).lower() != str(Path(args.progetto).resolve()).lower():
        log.info("Il progetto non è in %s: uso quello trovato in %s", args.progetto, progetto)
    sorgenti = args.sorgenti or _dalla_regia("sorgenti")
    if not sorgenti:  # come la regia: se la V: non c'è, i dati si cercano da soli
        radice, _ = config_del_progetto(Progetto(progetto))
        if radice and not esiste(radice):
            sorgenti = trova_dati(Progetto(progetto))
            if sorgenti:
                log.info("%s non c'è su questo PC: uso i dati in %s", radice, sorgenti)
            else:
                log.warning("%s non c'è su questo PC e non trovo una copia dei dati: al posto dei dati "
                            "ci saranno i segnaposto. Indica la cartella con --sorgenti", radice)
    p = Puntata(progetto, args.edizione, sorgenti, args.ffmpeg)
    try:
        cartella = Path(args.uscita)
        cartella.mkdir(parents=True, exist_ok=True)
        if args.foto:
            for s in args.foto.split(","):
                f = cartella / "foto_{:06.2f}.png".format(float(s))
                p.foto(float(s)).save(f)
                print("Salvato", f)
            return None
        final = unique_path(cartella / p.nome_file(args.formato))
        # Durante la scrittura il nome non finisce con .mxf: chi sorveglia la cartella non lo prende.
        tmp = final.with_name(final.name + ".part")

        def avanzamento(k, fatti, vel):
            print("\r{:5.1f}%  {:4.0f} s / {:4.0f} s del meteo, {:.1f}x tempo reale".format(
                100 * k, fatti, p.durata, vel), end="", flush=True)
        try:
            p.video(tmp, args.formato, args.durata, avanzamento)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        print()
        sostituisci(tmp, final)
        scrivi_nome(final)
        log.info("File pronto: %s", final)
        return final
    finally:
        p.close()


def main(argv=None):
    ap = argparse.ArgumentParser(description="Crea il file del meteo dal progetto Aston, senza Brainstorm.")
    ap.add_argument("--progetto", required=True, help="cartella del progetto Aston (quella con deploy.ldr)")
    ap.add_argument("--edizione", type=int, choices=(14, 19), default=19)
    ap.add_argument("--uscita", default=str(BASE / "Meteo pronti"), help="cartella dove salvare")
    ap.add_argument("--formato", choices=sorted(PRESETS), default="xdcam_hd422_mxf")
    ap.add_argument("--sorgenti", help="copia locale di V:\\_SORGENTI\\METEO (per le prove)")
    ap.add_argument("--ffmpeg", help="percorso di ffmpeg")
    ap.add_argument("--durata", type=float, help="solo i primi N secondi (prova)")
    ap.add_argument("--foto", help="invece del video, salva fotogrammi PNG ai secondi indicati (es. 5,20,40)")
    ap.add_argument("-v", "--verboso", action="store_true")
    args = ap.parse_args(argv)
    try:
        import processi_meteo
        processi_meteo.installa()  # ffmpeg si chiude con questo programma, anche se lo si interrompe
    except ImportError:
        pass
    logging.basicConfig(level=logging.DEBUG if args.verboso else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(), registro_su_file(BASE / "crea_meteo.log")])
    try:
        crea(args)
    except RuntimeError as e:
        log.error("%s", e)
        return 1
    except KeyboardInterrupt:
        log.warning("Interrotto")
        return 1
    except Exception:
        log.exception("Errore imprevisto")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
