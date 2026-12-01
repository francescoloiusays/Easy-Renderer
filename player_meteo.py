"""Player della Regia Meteo: si guarda e si ascolta il file finito prima di mandarlo al Dalet.

- Legge qualsiasi formato che ffmpeg sa leggere (XDCAM, IMX, DVCAM, AVC-Intra, H.264, ProRes...),
  con tutte le tracce audio, comunque siano divise (due tracce mono, una stereo, più canali).
- Accanto al video ci sono i livelli di ogni canale (dBFS, come un PPM) e la loudness momentanea (EBU R128);
  sotto, la forma d'onda di tutto il meteo, su cui si clicca per spostarsi.
- Lavora solo con il processore: la scheda video non serve.

Si può anche aprire da solo:  py player_meteo.py "Meteo pronti\\meteo_LOMBARDIA_19_20261111.mxf"
"""
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path

import numpy as np

import crea_meteo as cm

VERSIONE = "28/11/2026-25"  # uguale in tutti i file .py: se non lo è, la regia dice di ricopiarli tutti

log = logging.getLogger("player_meteo")

FPS = 25
SR = 48000
SPF = SR // FPS            # campioni audio per fotogramma
VW, VH = 768, 432          # il video nel player (16:9)
MW = 236                   # larghezza dei livelli audio, a destra del video
ONDA_H = 76                # altezza della forma d'onda
DB_MIN = -60.0             # fondo scala dei livelli
CALO = 20 / 1.7 / FPS      # discesa della barra: 20 dB in 1,7 s, come un PPM (IEC 60268-10 tipo I)
TIENI = 2 * FPS            # il segno del picco resta fermo 2 secondi
GIALLO_DA, ROSSO_DA = -18.0, -6.0   # colori della barra (dBFS): solo un aiuto per l'occhio
LIMITE_PICCO = -1.0        # oltre questo il campione supera il limite EBU R128 del picco (-1 dBTP)
LUFS_MIN, LUFS_MAX = -50.0, -10.0
OBIETTIVO = -23.0          # EBU R128: -23 LUFS ±1, picco vero al massimo -1 dBTP
MAX_CANALI = 16
QUIET = cm.QUIET
WINDOWS = cm.WINDOWS
RITARDO_AUDIO = 0.10 if WINDOWS else 0.15  # quanto tarda l'audio a uscire dopo il via (si cambia da fuori)


def tc(f):
    """Fotogramma → timecode hh:mm:ss:ff."""
    f = max(0, int(f))
    s, ff = divmod(f, FPS)
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    return "{:02d}:{:02d}:{:02d}:{:02d}".format(h, m, s, ff)


# --- Che cosa c'è nel file ---------------------------------------------------------------

def leggi_info(ffmpeg, path):
    """Le caratteristiche del file come le legge ffprobe: video, tracce audio, durata."""
    try:
        r = subprocess.run(
            [cm.ffprobe_path(ffmpeg), "-v", "error", "-show_entries",
             "format=duration,format_name,bit_rate:stream=index,codec_type,codec_name,profile,width,height,"
             "field_order,r_frame_rate,pix_fmt,channels,channel_layout,sample_rate,sample_fmt,"
             "bits_per_raw_sample,duration",
             "-of", "json", str(path)], capture_output=True, text=True, timeout=60, **QUIET)
        info = json.loads(r.stdout or "{}")
    except (subprocess.SubprocessError, OSError, ValueError) as e:
        raise RuntimeError("il file non si legge: {}".format(e))
    streams = info.get("streams") or []
    if not streams:
        raise RuntimeError("il file non si legge{}".format(": " + r.stderr.strip()[-300:] if r.stderr.strip() else ""))
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = [s for s in streams if s.get("codec_type") == "audio" and int(s.get("channels") or 0) > 0]
    fmt = info.get("format") or {}
    durata = None
    for v in (fmt.get("duration"), (video or {}).get("duration")):
        try:
            durata = float(v)
            break
        except (TypeError, ValueError):
            pass
    if not durata or durata <= 0:
        raise RuntimeError("non riesco a leggere la durata del file")
    return {"video": video, "audio": audio, "durata": durata, "n": max(1, int(round(durata * FPS))),
            "formato": fmt.get("format_name", ""), "bitrate": fmt.get("bit_rate")}


def descrivi(info):
    """Una riga per l'operatore: che file è."""
    v, parti = info["video"], []
    if v:
        campi = {"tt": "interlacciato, campo superiore primo", "bb": "interlacciato, campo inferiore primo",
                 "tb": "interlacciato", "bt": "interlacciato", "progressive": "progressivo"}.get(
                     v.get("field_order"), "")
        try:
            n, d = (int(x) for x in str(v.get("r_frame_rate", "0/1")).split("/"))
            fps = "{:g} fps".format(n / d) if d else ""
        except ValueError:
            fps = ""
        parti.append("{}{} {}×{}{}{}".format(v.get("codec_name", "?"),
                                              " " + v["profile"] if v.get("profile") not in (None, "", "unknown")
                                              else "", v.get("width"), v.get("height"),
                                              " · " + fps if fps else "", " · " + campi if campi else ""))
    else:
        parti.append("nessun video")
    a = info["audio"]
    if a:
        tipi = sorted({"{} {} kHz".format(s.get("codec_name", "?"), int(s.get("sample_rate") or 0) // 1000)
                       for s in a})
        canali = [int(s.get("channels") or 0) for s in a]
        if all(c == 1 for c in canali):
            quante = "{} {} mono".format(len(a), "traccia" if len(a) == 1 else "tracce")
        elif len(a) == 1:
            quante = "1 traccia da {} canali".format(canali[0]) if canali[0] != 2 else "1 traccia stereo"
        else:
            quante = "{} tracce ({} canali)".format(len(a), sum(canali))
        parti.append("audio: {} · {}".format(quante, ", ".join(tipi)))
    else:
        parti.append("NESSUN AUDIO")
    try:
        parti.append("{:.0f} Mbit/s".format(int(info["bitrate"]) / 1e6))
    except (TypeError, ValueError):
        pass
    parti.append("{} · {}".format(info["formato"].split(",")[0].upper(), tc(info["n"])))
    return " · ".join(parti)


def _grafo_audio(audio):
    """Tutte le tracce in un solo flusso a più canali, a 48 kHz: (filtro, canali, etichette)."""
    scelte, tot = [], 0
    for s in audio:
        c = int(s.get("channels") or 0)
        if tot + c > MAX_CANALI:
            break
        scelte.append((int(s["index"]), c))
        tot += c
    if not scelte:
        return None, 0, []
    def prepara(i, c):  # le tracce dell'MXF spesso non dicono la disposizione dei canali: la si dà qui
        return "[0:{}]aresample={},aformat=sample_fmts=s16:channel_layouts={}".format(
            i, SR, {1: "mono", 2: "stereo"}.get(c, "{}c".format(c)))
    if len(scelte) == 1:
        grafo = prepara(*scelte[0]) + "[out]"
    else:
        grafo = "".join(prepara(i, c) + "[a{}];".format(k) for k, (i, c) in enumerate(scelte))
        grafo += "".join("[a{}]".format(k) for k in range(len(scelte)))
        grafo += "amerge=inputs={}[out]".format(len(scelte))
    canali = [c for _, c in scelte]
    if all(c == 1 for c in canali):
        etichette = ["T{}".format(k + 1) for k in range(len(canali))]
    elif len(canali) == 1:
        etichette = ["S", "D"] if canali[0] == 2 else [str(j + 1) for j in range(canali[0])]
    else:
        etichette = ["{}.{}".format(k + 1, j + 1) for k, c in enumerate(canali) for j in range(c)]
    return grafo, tot, etichette


def carica_audio(ffmpeg, path, info):
    """Tutto l'audio del file in memoria, 16 bit, 48 kHz: (campioni[n, canali], etichette).
    91 secondi in due canali sono 17 MB."""
    grafo, tot, etichette = _grafo_audio(info["audio"])
    if not grafo:
        return None, []
    r = subprocess.run([ffmpeg, "-v", "error", "-nostdin", "-i", str(path), "-filter_complex", grafo,
                        "-map", "[out]", "-c:a", "pcm_s16le", "-f", "s16le", "pipe:1"],
                       capture_output=True, timeout=300, **QUIET)
    if r.returncode or not r.stdout:
        raise RuntimeError("l'audio non si legge: " + r.stderr.decode("utf-8", "replace").strip()[-300:])
    x = np.frombuffer(r.stdout, dtype="<i2")
    x = x[: len(x) // tot * tot].reshape(-1, tot)
    n = info["n"] * SPF  # stessa lunghezza del video: si taglia o si allunga con il silenzio
    if len(x) < n:
        x = np.concatenate([x, np.zeros((n - len(x), tot), dtype=x.dtype)])
    return np.ascontiguousarray(x[:n]), etichette


def programma(campioni):
    """I due canali che si ascoltano: i primi due (una traccia mono sola si sente da tutte e due le parti)."""
    if campioni.shape[1] >= 2:
        return np.ascontiguousarray(campioni[:, :2])
    return np.ascontiguousarray(np.repeat(campioni[:, :1], 2, axis=1))


_RIGA_M = re.compile(r"\bt:\s*([\d.]+)\s.*?\bM:\s*(-?[\d.]+|-?inf|nan)", re.I)


def misura_loudness(ffmpeg, path, info):
    """Loudness del programma (i primi due canali) con il filtro ebur128 di ffmpeg:
    {"M": loudness momentanea ogni 100 ms, "I": integrata, "LRA", "TP": picco vero}."""
    grafo, tot, _ = _grafo_audio(info["audio"])
    if not grafo:
        return None
    grafo = grafo.replace("[out]", "[m]")
    if tot >= 2:
        grafo += ";[m]pan=stereo|c0=c0|c1=c1,ebur128=peak=true:framelog=info[out]"
    else:
        grafo += ";[m]pan=mono|c0=c0,ebur128=peak=true:dualmono=true:framelog=info[out]"
    r = subprocess.run([ffmpeg, "-hide_banner", "-nostats", "-nostdin", "-i", str(path), "-filter_complex", grafo,
                        "-map", "[out]", "-f", "null", "-"],
                       capture_output=True, text=True, errors="replace", timeout=300, **QUIET)
    testo = r.stderr
    if r.returncode:
        raise RuntimeError("misura non riuscita: " + testo.strip()[-300:])
    m = np.full(int(info["durata"] * 10) + 2, -120.0)
    for t, v in _RIGA_M.findall(testo):
        k = int(round(float(t) * 10)) - 1
        if 0 <= k < len(m):
            try:
                m[k] = max(-120.0, float(v))
            except ValueError:
                pass
    fine = testo[testo.rfind("Summary:"):] if "Summary:" in testo else ""

    def num(pat):
        x = re.search(pat, fine)
        try:
            return float(x.group(1)) if x else None
        except ValueError:
            return None  # -inf: silenzio
    return {"M": m, "I": num(r"I:\s*(-?[\d.]+) LUFS"), "LRA": num(r"LRA:\s*(-?[\d.]+) LU\b"),
            "TP": num(r"True peak:\s*Peak:\s*(-?[\d.]+|-inf)")}


def giudizio_loudness(ld):
    """(testo, "ok"/"avviso") rispetto a EBU R128."""
    if not ld or ld.get("I") is None:
        return "Loudness: audio muto o non misurabile", "avviso"
    parti = ["integrata {:.1f} LUFS".format(ld["I"])]
    if ld.get("LRA") is not None:
        parti.append("LRA {:.1f} LU".format(ld["LRA"]))
    if ld.get("TP") is not None:
        parti.append("picco vero {:.1f} dBTP".format(ld["TP"]))
    fuori = []
    if abs(ld["I"] - OBIETTIVO) > 1.0:
        fuori.append("la loudness è {} di -23".format("sopra" if ld["I"] > OBIETTIVO else "sotto"))
    if ld.get("TP") is not None and ld["TP"] > LIMITE_PICCO:
        fuori.append("il picco supera -1 dBTP")
    testo = "Loudness (EBU R128): " + " · ".join(parti)
    if fuori:
        testo += "  —  " + ", ".join(fuori)
    return testo, ("avviso" if fuori else "ok")


class Livelli:
    """Picco di ogni canale in ogni fotogramma, calcolato una volta sola all'apertura."""

    def __init__(self, campioni):
        n = len(campioni) // SPF
        x = np.abs(campioni[: n * SPF].reshape(n, SPF, -1).astype(np.int32)).max(axis=1)
        self.db = (20 * np.log10(np.maximum(x, 1) / 32768.0)).astype(np.float32)
        self.oltre = self.db > LIMITE_PICCO
        self.n = n

    def a(self, f):
        """(barra, picco tenuto, oltre il limite) al fotogramma f: la barra sale subito e scende piano."""
        f = min(max(0, int(f)), self.n - 1)
        lo = max(0, f - TIENI + 1)
        seg = self.db[lo:f + 1]
        eta = np.arange(len(seg) - 1, -1, -1, dtype=np.float32)[:, None]
        return (seg - eta * CALO).max(axis=0), seg.max(axis=0), self.oltre[lo:f + 1].any(axis=0)


# --- Disegno (con Pillow: si può anche salvare come immagine) ---------------------------------

def _font(dim):
    from PIL import ImageFont
    for nome in ("arial.ttf", "Arial.ttf", "/System/Library/Fonts/Supplemental/Arial.ttf",
                 "/Library/Fonts/Arial.ttf", "DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(nome, dim)
        except OSError:
            pass
    try:
        return ImageFont.load_default(dim)
    except TypeError:
        return ImageFont.load_default()


class Pannello:
    """I livelli accanto al video: una barra per canale (dBFS) e la loudness momentanea (LUFS)."""
    Y0, Y1 = 40, VH - 46
    SFONDO = (20, 22, 26)

    def __init__(self, etichette):
        from PIL import Image, ImageDraw
        self.etichette = list(etichette)
        self.f_small, self.f_mid = _font(11), _font(13)
        n = max(1, len(self.etichette))
        self.x_lufs = MW - 66
        spazio = self.x_lufs - 38 - 10
        gap = 4 if n <= 8 else 2
        self.bw = int(max(5, min(28, (spazio - gap * (n - 1)) / n)))
        largo = n * self.bw + (n - 1) * gap
        x = 38 + (spazio - largo) // 2
        self.xs = [x + k * (self.bw + gap) for k in range(n)]
        img = Image.new("RGB", (MW, VH), self.SFONDO)
        d = ImageDraw.Draw(img)
        d.text((38, 6), "dBFS", font=self.f_mid, fill=(200, 200, 200))
        d.text((self.x_lufs - 4, 6), "LUFS M", font=self.f_mid, fill=(200, 200, 200))
        for db in (0, -6, -12, -18, -24, -30, -40, -50, -60):
            y = self.y_db(db)
            d.line([(30, y), (35, y)], fill=(150, 150, 150))
            d.text((28, y), str(db), font=self.f_small, fill=(170, 170, 170), anchor="rm")
        for k, x in enumerate(self.xs):  # le barre spente
            for lo, hi, col in self._zone():
                d.rectangle([x, self.y_db(hi), x + self.bw - 1, self.y_db(lo)], fill=tuple(c // 5 for c in col))
            if self.etichette:
                d.text((x + self.bw / 2, self.Y1 + 8), self.etichette[k], font=self.f_small,
                       fill=(210, 210, 210), anchor="mt")
        xl = self.x_lufs
        d.rectangle([xl, self.Y0, xl + 20, self.Y1], fill=(20, 40, 55))
        for v in (-10, -20, -23, -30, -40, -50):
            y = self.y_lufs(v)
            d.line([(xl + 22, y), (xl + 26, y)], fill=(150, 150, 150))
            d.text((xl + 29, y), str(v), font=self.f_small, anchor="lm",
                   fill=(255, 255, 255) if v == OBIETTIVO else (170, 170, 170))
        self.base = img

    @staticmethod
    def _zone():
        return ((DB_MIN, GIALLO_DA, (60, 200, 90)), (GIALLO_DA, ROSSO_DA, (235, 190, 50)),
                (ROSSO_DA, 0.0, (235, 70, 60)))

    def y_db(self, db):
        db = min(0.0, max(DB_MIN, float(db)))
        return int(round(self.Y1 - (db - DB_MIN) / -DB_MIN * (self.Y1 - self.Y0)))

    def y_lufs(self, v):
        v = min(LUFS_MAX, max(LUFS_MIN, float(v)))
        return int(round(self.Y1 - (v - LUFS_MIN) / (LUFS_MAX - LUFS_MIN) * (self.Y1 - self.Y0)))

    def disegna(self, livelli, m=None, nota=""):
        """livelli = (barra, picco, oltre) per canale, oppure None; m = loudness momentanea."""
        from PIL import ImageDraw
        img = self.base.copy()
        d = ImageDraw.Draw(img)
        if livelli is not None:
            barra, picco, oltre = livelli
            for k, x in enumerate(self.xs[:len(barra)]):
                b = float(barra[k])
                for lo, hi, col in self._zone():
                    if b > lo:
                        d.rectangle([x, self.y_db(min(b, hi)), x + self.bw - 1, self.y_db(lo)], fill=col)
                if picco[k] > DB_MIN:
                    y = self.y_db(picco[k])
                    d.rectangle([x, y - 1, x + self.bw - 1, y], fill=(255, 255, 255))
                d.rectangle([x, 26, x + self.bw - 1, 34], fill=(235, 50, 40) if oltre[k] else (55, 30, 30))
                d.text((x + self.bw / 2, self.Y1 + 24), "{:.0f}".format(max(DB_MIN, float(picco[k])))
                       if picco[k] > DB_MIN else "–", font=self.f_small, fill=(150, 150, 150), anchor="mt")
        if m is not None and m > LUFS_MIN:
            xl = self.x_lufs
            col = (90, 190, 255) if m <= OBIETTIVO + 5 else (255, 170, 60)
            d.rectangle([xl, self.y_lufs(m), xl + 20, self.Y1], fill=col)
        if m is not None:
            d.text((self.x_lufs + 10, self.Y1 + 8), "{:.1f}".format(m) if m > -70 else "–",
                   font=self.f_small, fill=(210, 210, 210), anchor="mt")
        y = self.y_lufs(OBIETTIVO)
        d.line([(self.x_lufs - 2, y), (self.x_lufs + 22, y)], fill=(255, 255, 255), width=1)
        if nota:
            d.text((MW // 2, VH - 8), nota, font=self.f_small, fill=(230, 180, 80), anchor="mb")
        return img


def componi(fotogramma, pannello, livelli, m=None, zone=False, nota=""):
    """L'immagine del player: il video a sinistra, i livelli a destra."""
    from PIL import Image, ImageDraw
    img = Image.new("RGB", (VW + MW, VH), (0, 0, 0))
    if fotogramma is not None:
        img.paste(Image.frombuffer("RGB", (VW, VH), fotogramma, "raw", "RGB", 0, 1), (0, 0))
    if zone:  # EBU R95: azione 93%, grafica 90% (16:9)
        d = ImageDraw.Draw(img)
        for perc, col in ((0.93, (120, 220, 255)), (0.90, (255, 220, 80))):
            mx, my = VW * (1 - perc) / 2, VH * (1 - perc) / 2
            d.rectangle([mx, my, VW - mx - 1, VH - my - 1], outline=col)
    img.paste(pannello.disegna(livelli, m, nota), (VW, 0))
    return img


def forma_onda(campioni, larghezza, altezza=ONDA_H, durata=None):
    """La forma d'onda di tutto il meteo: sopra il primo canale, sotto il secondo (scala in dB)."""
    from PIL import Image, ImageDraw
    p = programma(campioni) if campioni is not None else np.zeros((SPF, 2), np.int16)
    cols = max(1, len(p) // larghezza)
    x = np.abs(p[: cols * larghezza].reshape(larghezza, cols, 2).astype(np.int32)).max(axis=1)
    db = 20 * np.log10(np.maximum(x, 1) / 32768.0)
    mezzo = altezza // 2
    alto = np.clip((db + 48) / 48, 0, 1) * (mezzo - 2)  # -48..0 dBFS
    yy = np.arange(altezza)[:, None]
    su = (yy < mezzo) & (mezzo - yy <= alto[None, :, 0])
    giu = (yy >= mezzo) & (yy - mezzo + 1 <= alto[None, :, 1])
    col = np.zeros((altezza, larghezza, 3), np.uint8)
    col[:] = (17, 19, 23)
    picco = np.where(yy < mezzo, db[None, :, 0], db[None, :, 1])
    colore = np.where((picco > LIMITE_PICCO)[..., None], np.array([235, 70, 60], np.uint8),
                      np.where((picco > ROSSO_DA)[..., None], np.array([235, 190, 50], np.uint8),
                               np.array([60, 190, 100], np.uint8)))
    acceso = (su | giu)[..., None]
    col = np.where(acceso, colore, col).astype(np.uint8)
    col[mezzo, :] = (60, 60, 60)
    img = Image.fromarray(col, "RGB")
    if durata:
        d, f = ImageDraw.Draw(img), _font(10)
        for s in range(10, int(durata), 10):
            xx = int(s / durata * larghezza)
            d.line([(xx, 0), (xx, 5)], fill=(150, 150, 150))
            d.text((xx + 2, 1), "{}:{:02d}".format(s // 60, s % 60), font=f, fill=(140, 140, 140))
    return img


# --- Video e audio in movimento -------------------------------------------------------------

class Decodifica:
    """I fotogrammi del file, rimpiccioliti per il player, da un punto in avanti.
    I fotogrammi interlacciati si uniscono (yadif) e i 720p50 si mostrano a 25 al secondo."""
    FINE = object()  # in coda dopo l'ultimo fotogramma (diverso da None, che vuol dire «niente in attesa»)

    def __init__(self, ffmpeg, path, info, da=0):
        self.da, self.q, self.stop = int(da), queue.Queue(maxsize=6), threading.Event()
        self.errore = ""
        v = info["video"] or {}
        vf = []
        if int(v.get("height") or 0) == 608:  # IMX: le 32 righe in cima non sono immagine
            vf.append("crop={}:576:0:32".format(int(v.get("width") or 720)))
        if v.get("field_order") in ("tt", "bb", "tb", "bt"):
            vf.append("yadif=0:-1:0")
        vf += ["fps={}".format(FPS), "scale={}:{}:flags=bilinear".format(VW, VH), "format=rgb24"]
        cmd = [ffmpeg, "-v", "error", "-nostdin"]
        if self.da > 0:
            cmd += ["-ss", "{:.3f}".format(self.da / FPS)]
        cmd += ["-i", str(path), "-map", "0:v:0", "-an", "-sn", "-vf", ",".join(vf), "-f", "rawvideo", "pipe:1"]
        self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, **QUIET)
        threading.Thread(target=self._errori, daemon=True).start()
        threading.Thread(target=self._leggi, daemon=True).start()

    def _errori(self):
        try:
            for riga in self.proc.stderr:
                self.errore = (self.errore + riga.decode("utf-8", "replace"))[-500:]
        except (OSError, ValueError):
            pass

    def _leggi(self):
        dim, idx = VW * VH * 3, self.da
        try:
            while not self.stop.is_set():
                b = self.proc.stdout.read(dim)
                if not b or len(b) < dim:
                    break
                while not self.stop.is_set():
                    try:
                        self.q.put((idx, b), timeout=0.2)
                        break
                    except queue.Full:
                        pass
                idx += 1
        except (OSError, ValueError):
            pass
        finally:
            while not self.stop.is_set():
                try:
                    self.q.put(self.FINE, timeout=0.2)
                    break
                except queue.Full:
                    pass

    def chiudi(self):
        self.stop.set()
        try:
            self.proc.kill()
            self.proc.wait(5)
        except (OSError, subprocess.SubprocessError):
            pass
        for f in (self.proc.stdout, self.proc.stderr):
            try:
                f.close()
            except (OSError, ValueError):
                pass


class Uscita:
    """Fa sentire l'audio del programma da un punto in poi. Su Windows con winsound (c'è sempre),
    sul Mac con afplay. Se il PC non ha un'uscita audio i livelli funzionano lo stesso."""

    def __init__(self):
        for vecchia in Path(tempfile.gettempdir()).glob("player_meteo_*"):  # lasciate da un player chiuso male
            try:
                if time.time() - vecchia.stat().st_mtime > 6 * 3600:
                    shutil.rmtree(vecchia, ignore_errors=True)
            except OSError:
                pass
        self.dir = Path(tempfile.mkdtemp(prefix="player_meteo_"))
        self.proc, self.k, self.errore = None, 0, ""
        if WINDOWS:
            self.tipo = "winsound"
        elif sys.platform == "darwin" and shutil.which("afplay"):
            self.tipo = "afplay"
        elif shutil.which("paplay"):
            self.tipo = "paplay"
        elif shutil.which("aplay"):
            self.tipo = "aplay"
        else:
            self.tipo = ""
            self.errore = "su questo PC non so come far sentire l'audio"

    def suona(self, stereo, inizio):
        """Parte dal campione inizio; restituisce True se l'audio è partito."""
        self.ferma()
        if not self.tipo or inizio >= len(stereo) - SPF:
            return False
        self.k += 1
        f = self.dir / "audio_{}.wav".format(self.k)
        try:
            with wave.open(str(f), "wb") as w:
                w.setnchannels(2)
                w.setsampwidth(2)
                w.setframerate(SR)
                w.writeframes(np.ascontiguousarray(stereo[int(inizio):]).astype("<i2").tobytes())
            if self.tipo == "winsound":
                import winsound
                winsound.PlaySound(str(f), winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
            else:
                cmd = {"afplay": ["afplay"], "paplay": ["paplay"], "aplay": ["aplay", "-q"]}[self.tipo]
                self.proc = subprocess.Popen(cmd + [str(f)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                             stderr=subprocess.DEVNULL)
        except (OSError, RuntimeError) as e:  # RuntimeError: winsound senza scheda audio
            self.errore = "l'audio non esce da questo PC ({}): guarda i livelli".format(e)
            log.warning("Player: %s", self.errore)
            return False
        self._pulisci(f)
        return True

    def ferma(self):
        if self.tipo == "winsound":
            try:
                import winsound
                winsound.PlaySound(None, 0)
            except (ImportError, RuntimeError):
                pass
        if self.proc:
            try:
                self.proc.kill()
                self.proc.wait(2)
            except (OSError, subprocess.SubprocessError):
                pass
            self.proc = None

    def _pulisci(self, tranne):
        for f in self.dir.glob("audio_*.wav"):
            if f != tranne:
                try:
                    f.unlink()
                except OSError:
                    pass  # Windows lo tiene ancora: si toglie la prossima volta

    def chiudi(self):
        self.ferma()
        shutil.rmtree(self.dir, ignore_errors=True)


# --- La finestra ------------------------------------------------------------------------------

def apri(parent, ffmpeg, path, approva=None, testo_approva="✓  APPROVA E INVIA", colore_approva="#188038",
         avvisi=(), apri_fuori=None, ritardo_audio=None, alla_chiusura=None):
    """Apre il player in una finestra sopra parent. approva() è chiamata dal pulsante verde: se restituisce
    True il player si chiude. Restituisce l'oggetto Player."""
    return Player(parent, ffmpeg, path, approva, testo_approva, colore_approva, avvisi, apri_fuori,
                  RITARDO_AUDIO if ritardo_audio is None else ritardo_audio, alla_chiusura)


class Player:
    def __init__(self, parent, ffmpeg, path, approva, testo_approva, colore_approva, avvisi, apri_fuori,
                 ritardo_audio, alla_chiusura):
        import tkinter as tk
        from tkinter import font as tkfont
        from tkinter import ttk
        from PIL import ImageTk
        self.tk = tk
        self.ffmpeg, self.path, self.ritardo = ffmpeg, Path(path), float(ritardo_audio)
        self.approva_cb, self.alla_chiusura = approva, alla_chiusura
        self.chiuso = False
        self.info = leggi_info(ffmpeg, path)  # se il file non si legge l'errore va a chi apre
        self.n = self.info["n"]
        self.campioni, self.stereo, self.livelli, self.etichette = None, None, None, []
        self.loud, self.errore_audio, self.audio_pronto = None, "", False
        self.fatto_audio = self.fatto_loud = False
        self.testo_audio, self.errore_mostrato = "Audio:", ""
        self.dec, self.attesa, self.ultimo_preso = None, None, -1
        self.mostrato, self.fotogramma = -1, None
        self.suona, self.inizio, self.t0 = False, 0, 0.0
        self.cerca, self.partenza = 0, False
        self.trascina, self.ultima_ricerca, self.riprendi = False, 0.0, False
        self.uscita = Uscita()
        self.pannello = Pannello([])

        w = self.w = tk.Toplevel(parent)
        w.title("Controlla il meteo · " + self.path.name)
        w.configure(bg="#202124")
        w.resizable(False, False)
        fam = tkfont.nametofont("TkDefaultFont").actual("family")
        f_mid, f_bold, f_tc = (fam, 12), (fam, 13, "bold"), ("Courier", 20, "bold")
        chiaro, grigio = "#e8eaed", "#9aa0a6"

        tk.Label(w, text=self.path.name, font=f_bold, fg=chiaro, bg="#202124", anchor="w").pack(fill="x", padx=10,
                                                                                               pady=(8, 0))
        tk.Label(w, text=descrivi(self.info), font=f_mid, fg=grigio, bg="#202124", anchor="w", justify="left",
                 wraplength=VW + MW).pack(fill="x", padx=10)
        for a in avvisi:
            tk.Label(w, text="⚠ " + a, font=f_mid, fg="#f9ab00", bg="#202124", anchor="w", justify="left",
                     wraplength=VW + MW).pack(fill="x", padx=10)

        self.img = ImageTk.PhotoImage("RGB", (VW + MW, VH))
        self.schermo = tk.Label(w, image=self.img, bd=0, bg="black")
        self.schermo.pack(padx=10, pady=(6, 0))
        self.onda = tk.Canvas(w, width=VW + MW, height=ONDA_H, bg="#111317", highlightthickness=0, cursor="hand2")
        self.onda.pack(padx=10, pady=(4, 0))
        self.img_onda = ImageTk.PhotoImage(forma_onda(None, VW + MW))
        self.id_onda = self.onda.create_image(0, 0, anchor="nw", image=self.img_onda)
        self.testina = self.onda.create_line(0, 0, 0, ONDA_H, fill="#ff5252", width=2)
        self.onda.bind("<Button-1>", self._premi_onda)
        self.onda.bind("<B1-Motion>", self._muovi_onda)
        self.onda.bind("<ButtonRelease-1>", self._lascia_onda)

        row = tk.Frame(w, bg="#202124")
        row.pack(fill="x", padx=10, pady=(6, 0))
        for testo, cmd in (("⏮", lambda: self.vai(0)), ("◀ 1 s", lambda: self.vai(self.mostrato - FPS)),
                           ("◀ 1", lambda: self.passo(-1))):
            ttk.Button(row, text=testo, width=6, command=cmd).pack(side="left", padx=(0, 4))
        self.btn_play = ttk.Button(row, text="▶  Play", width=10, command=self.play_pausa)
        self.btn_play.pack(side="left", padx=(0, 4))
        for testo, cmd in (("1 ▶", lambda: self.passo(1)), ("1 s ▶", lambda: self.vai(self.mostrato + FPS)),
                           ("⏭", lambda: self.vai(self.n - 1))):
            ttk.Button(row, text=testo, width=6, command=cmd).pack(side="left", padx=(0, 4))
        self.tc_lbl = tk.Label(row, text=tc(0), font=f_tc, fg=chiaro, bg="#202124")
        self.tc_lbl.pack(side="left", padx=(14, 0))
        tk.Label(row, text="/ " + tc(self.n), font=f_mid, fg=grigio, bg="#202124").pack(side="left", padx=(6, 0))
        self.zone = tk.BooleanVar(value=False)
        self.audio_on = tk.BooleanVar(value=bool(self.uscita.tipo))
        tk.Checkbutton(row, text="Zone di sicurezza", variable=self.zone, command=self.ridisegna, fg=chiaro,
                       bg="#202124", selectcolor="#202124", activebackground="#202124",
                       activeforeground=chiaro).pack(side="right")
        tk.Checkbutton(row, text="Audio", variable=self.audio_on, command=self._audio_cambiato, fg=chiaro,
                       bg="#202124", selectcolor="#202124", activebackground="#202124",
                       activeforeground=chiaro).pack(side="right", padx=(0, 10))

        self.loud_lbl = tk.Label(w, text="Loudness (EBU R128): misuro…", font=f_mid, fg=grigio, bg="#202124",
                                 anchor="w")
        self.loud_lbl.pack(fill="x", padx=10, pady=(6, 0))
        self.audio_lbl = tk.Label(w, text="Audio: lo leggo…", font=f_mid, fg=grigio, bg="#202124", anchor="w",
                                  justify="left", wraplength=VW + MW)
        self.audio_lbl.pack(fill="x", padx=10)

        low = tk.Frame(w, bg="#202124")
        low.pack(fill="x", padx=10, pady=(8, 10))
        self.btn_approva = None
        if approva:
            self.btn_approva = tk.Label(low, text=testo_approva, font=(fam, 16, "bold"), fg="white",
                                        bg=colore_approva, padx=18, pady=10, cursor="hand2")
            self.btn_approva.pack(side="left")
            self.btn_approva.bind("<Button-1>", lambda e: self._approva())
        ttk.Button(low, text="Chiudi", command=self.chiudi).pack(side="right")
        if apri_fuori:
            ttk.Button(low, text="Apri con un altro player", command=lambda: apri_fuori(self.path)).pack(
                side="right", padx=(0, 8))
        tk.Label(low, text="Spazio: play/pausa · ← →: un fotogramma · Maiusc+← →: un secondo",
                 font=(fam, 10), fg=grigio, bg="#202124").pack(side="right", padx=(0, 14))

        w.bind("<space>", lambda e: self.play_pausa())
        w.bind("<Left>", lambda e: self.passo(-1))
        w.bind("<Right>", lambda e: self.passo(1))
        w.bind("<Shift-Left>", lambda e: self.vai(self.mostrato - FPS))
        w.bind("<Shift-Right>", lambda e: self.vai(self.mostrato + FPS))
        w.bind("<Home>", lambda e: self.vai(0))
        w.bind("<End>", lambda e: self.vai(self.n - 1))
        w.bind("<Escape>", lambda e: self.chiudi())
        w.protocol("WM_DELETE_WINDOW", self.chiudi)

        threading.Thread(target=self._carica_audio, daemon=True).start()
        self._avvia_dec(0)
        self.ridisegna()
        w.after(15, self._giro)
        w.focus_set()

    # caricamento (in un altro filo: la finestra intanto si apre)

    def _carica_audio(self):
        try:
            campioni, etichette = carica_audio(self.ffmpeg, self.path, self.info)
            if campioni is not None:
                self.livelli, self.stereo = Livelli(campioni), programma(campioni)
            self.campioni, self.etichette = campioni, etichette
        except Exception as e:  # noqa: BLE001
            log.exception("Player: audio non letto")
            self.errore_audio = str(e)
        self.audio_pronto = True
        if self.campioni is None:
            return
        try:
            self.loud = misura_loudness(self.ffmpeg, self.path, self.info) or {}
        except Exception as e:  # noqa: BLE001
            log.warning("Player: loudness non misurata: %s", e)
            self.loud = {"errore": str(e)}

    # video

    def _avvia_dec(self, da):
        if self.dec:
            self.dec.chiudi()
        self.dec = Decodifica(self.ffmpeg, self.path, self.info, da)
        self.attesa, self.ultimo_preso = None, da - 1

    def _prendi_fino_a(self, target):
        """L'ultimo fotogramma arrivato che non supera target (gli altri si saltano)."""
        meglio = None
        while True:
            if self.attesa is None:
                try:
                    self.attesa = self.dec.q.get_nowait()
                except queue.Empty:
                    break
                if self.attesa is Decodifica.FINE:
                    break
            if self.attesa is Decodifica.FINE or self.attesa[0] > target:
                break
            meglio, self.attesa = self.attesa, None
            self.ultimo_preso = meglio[0]
        return meglio

    def _finito(self):
        return self.attesa is Decodifica.FINE

    def _mostra(self, fr):
        self.mostrato, self.fotogramma = fr
        self.ridisegna()

    def ridisegna(self):
        if self.chiuso:
            return
        f = max(0, self.mostrato)
        if self.livelli is not None and list(self.pannello.etichette) != list(self.etichette):
            self.pannello = Pannello(self.etichette)
        livelli = self.livelli.a(f) if self.livelli is not None else None
        m = None
        if self.loud and self.loud.get("M") is not None:
            k = min(len(self.loud["M"]) - 1, max(0, int(f / FPS * 10) - 1))
            m = float(self.loud["M"][k])
        nota = "" if self.audio_pronto else "leggo l'audio…"
        if self.audio_pronto and self.campioni is None:
            nota = "nessun audio"
        self.img.paste(componi(self.fotogramma, self.pannello, livelli, m, self.zone.get(), nota))
        self.tc_lbl.config(text=tc(f))
        x = int(f / max(1, self.n - 1) * (VW + MW - 2)) + 1
        self.onda.coords(self.testina, x, 0, x, ONDA_H)

    # il giro (ogni 10 ms)

    def _giro(self):
        if self.chiuso:
            return
        try:
            self._aggiorna_testi()
            if self.partenza:
                fr = self._prendi_fino_a(self.inizio)
                if fr:
                    self._mostra(fr)
                    self._parti()
                elif self._finito():
                    self.partenza = False
            elif self.suona:
                target = self.inizio + int((time.monotonic() - self.t0) * FPS)
                fr = self._prendi_fino_a(min(target, self.n - 1)) if target >= self.inizio else None
                if fr:
                    self._mostra(fr)
                # alla fine si ferma sull'ultimo fotogramma (se il video è in ritardo lo aspetta)
                if self.mostrato >= self.n - 1 or (self._finito() and target > self.mostrato):
                    self.pausa()
            elif self.cerca is not None:
                fr = self._prendi_fino_a(self.cerca)
                if fr:
                    self._mostra(fr)
                    if fr[0] >= self.cerca:
                        self.cerca = None
                elif self._finito():
                    self.cerca = None
        except Exception:  # noqa: BLE001 - il player non deve mai bloccare la regia
            log.exception("Player: errore")
        self.w.after(10, self._giro)

    def _aggiorna_testi(self):
        if self.audio_pronto and not self.fatto_audio:
            self.fatto_audio = True
            self.mostra_forma_onda()
            if self.errore_audio:
                self.audio_lbl.config(text="Audio: " + self.errore_audio, fg="#f28b82")
            elif self.campioni is None:
                self.audio_lbl.config(text="Audio: nel file non c'è l'audio", fg="#f28b82")
            else:
                n = len(self.etichette)
                testo = "Audio: {} {} ({}). Si ascoltano {}.".format(
                    n, "canale" if n == 1 else "canali", ", ".join(self.etichette),
                    "il primo da tutte e due le parti" if n == 1 else
                    "{} a sinistra e {} a destra".format(self.etichette[0], self.etichette[1]))
                self.testo_audio = testo
                self.audio_lbl.config(text=testo)
            self.ridisegna()
        if self.fatto_audio and self.uscita.errore != self.errore_mostrato and self.campioni is not None:
            self.errore_mostrato = self.uscita.errore
            e = self.uscita.errore
            self.audio_lbl.config(text=self.testo_audio + ("  " + e[:1].upper() + e[1:] + "." if e else ""),
                                  fg="#f9ab00" if e else "#9aa0a6")
        if self.loud is not None and not self.fatto_loud:
            self.fatto_loud = True
            if self.loud.get("errore"):
                self.loud_lbl.config(text="Loudness: " + self.loud["errore"], fg="#f28b82")
            else:
                testo, stato = giudizio_loudness(self.loud)
                self.loud_lbl.config(text=testo, fg="#81c995" if stato == "ok" else "#f9ab00")
            self.ridisegna()
        elif self.audio_pronto and self.campioni is None and not self.fatto_loud:
            self.fatto_loud = True
            self.loud_lbl.config(text="Loudness: nessun audio da misurare", fg="#f28b82")

    # comandi

    def play_pausa(self):
        if self.suona or self.partenza:
            self.pausa()
            return
        da = 0 if self.mostrato >= self.n - 1 else max(0, self.mostrato)
        if self.mostrato == da and self.ultimo_preso == da and self.cerca is None and not self._finito():
            self._parti()  # il fotogramma è a schermo e il decoder continua da lì
        else:
            self._avvia_dec(da)
            self.inizio, self.partenza = da, True
        self.cerca = None
        self.btn_play.config(text="❚❚  Pausa")

    def _parti(self):
        self.partenza, self.suona = False, True
        self.inizio = max(0, self.mostrato)
        ritardo = 0.0
        if self.audio_on.get() and self.stereo is not None and self.uscita.suona(self.stereo, self.inizio * SPF):
            ritardo = self.ritardo
        # il fotogramma inizio è già a schermo: il prossimo arriva fra 1/25 s (più il ritardo dell'audio)
        self.t0 = time.monotonic() + ritardo
        self.btn_play.config(text="❚❚  Pausa")

    def pausa(self):
        self.suona = self.partenza = False
        self.uscita.ferma()
        self.btn_play.config(text="▶  Play")

    def vai(self, f):
        """Salta al fotogramma f (se stava andando, riparte da lì)."""
        f = min(max(0, int(f)), self.n - 1)
        andava = self.suona or self.partenza
        self.pausa()
        self._avvia_dec(f)
        self.inizio = f
        if andava:
            self.partenza = True
            self.btn_play.config(text="❚❚  Pausa")
        else:
            self.cerca = f
        self.mostrato = f
        self.ridisegna()

    def passo(self, d):
        if self.suona or self.partenza:
            self.pausa()
        f = min(max(0, self.mostrato + d), self.n - 1)
        if d == 1 and self.ultimo_preso == self.mostrato and not self._finito():
            self.cerca = f  # il prossimo è già in arrivo
        else:
            self.vai(f)

    def _audio_cambiato(self):
        if self.suona:
            self.pausa()
            self.play_pausa()

    def _x_a_fotogramma(self, x):
        return int(min(max(0, x), VW + MW - 1) / (VW + MW - 1) * (self.n - 1))

    def _premi_onda(self, e):
        self.riprendi = self.suona or self.partenza
        self.pausa()
        self.trascina, self.ultima_ricerca = True, time.monotonic()
        self.vai(self._x_a_fotogramma(e.x))

    def _muovi_onda(self, e):
        f = self._x_a_fotogramma(e.x)
        x = int(f / max(1, self.n - 1) * (VW + MW - 2)) + 1
        self.onda.coords(self.testina, x, 0, x, ONDA_H)
        self.tc_lbl.config(text=tc(f))
        if time.monotonic() - self.ultima_ricerca > 0.25:  # non si riapre il file a ogni pixel
            self.ultima_ricerca = time.monotonic()
            self.vai(f)

    def _lascia_onda(self, e):
        self.trascina = False
        self.vai(self._x_a_fotogramma(e.x))
        if self.riprendi:
            self.play_pausa()

    def _approva(self):
        if self.chiuso or not self.approva_cb:
            return
        self.pausa()
        if self.approva_cb():
            self.chiudi()

    def chiudi(self):
        if self.chiuso:
            return
        self.chiuso = True
        self.suona = self.partenza = False
        self.uscita.chiudi()
        if self.dec:
            self.dec.chiudi()
        try:
            self.w.destroy()
        except self.tk.TclError:
            pass
        if self.alla_chiusura:
            self.alla_chiusura(self)

    def mostra_forma_onda(self):
        """Disegna la forma d'onda vera quando l'audio è letto."""
        from PIL import ImageTk
        if self.campioni is not None:
            self.img_onda = ImageTk.PhotoImage(forma_onda(self.campioni, VW + MW, durata=self.info["durata"]))
            self.onda.itemconfig(self.id_onda, image=self.img_onda)


def main():
    import tkinter as tk
    from tkinter import messagebox
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if len(sys.argv) < 2:
        from tkinter import filedialog
        cm.icona_barra()
        root = tk.Tk()
        cm.icona_finestra(root)
        root.withdraw()
        f = filedialog.askopenfilename(title="Quale meteo vuoi guardare?")
        if not f:
            return 0
    else:
        f = sys.argv[1]
        cm.icona_barra()
        root = tk.Tk()
        cm.icona_finestra(root)
        root.withdraw()
    try:
        apri(root, cm.trova_ffmpeg(None), f, alla_chiusura=lambda p: root.destroy())
    except Exception as e:  # noqa: BLE001
        messagebox.showerror("Player meteo", "Il file non si apre:\n\n{}".format(e))
        return 1
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
