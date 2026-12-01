#!/usr/bin/env python3
"""Regia Meteo: aspetta i dati del meteo, crea il file e lo consegna al Dalet.

Scarica dal server meteo (FTP) le temperature, le icone e la voce dello speaker, come CubeNGMeteo
Client e negli stessi posti (V:\\_SORGENTI\\METEO\\<REGIONE>\\), controlla che sia arrivato
tutto e che sia di oggi, crea il file con crea_meteo.py (senza Brainstorm e senza registrare un flusso)
e lo copia nella cartella che il Dalet sorveglia. Lo fa l'operatore (se vuole guarda il video, poi approva)
oppure da solo.

    python regia_meteo.py                      finestra per l'operatore
    python regia_meteo.py controlla            controlla i dati di oggi e dice cosa manca
    python regia_meteo.py icone                quali icone servono e quali mancano nella cartella Simboli
    python regia_meteo.py scarica              scarica adesso dal server i dati dell'edizione
    python regia_meteo.py ftp                  imposta utente e password del server meteo
    python regia_meteo.py automatico --fino 19:25   scarica, crea e invia (per le operazioni pianificate)
"""

import argparse
import datetime
import errno
import ftplib
import getpass
import hashlib
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

try:
    import msvcrt  # Windows
except ImportError:
    msvcrt = None
try:
    import fcntl   # Mac e Linux
except ImportError:
    fcntl = None

import crea_meteo as cm
import scarica_meteo as sm

try:
    import player_meteo as pl
except ImportError:  # copiato senza il player: «Guarda» apre il player di Windows
    pl = None
try:
    import client_meteo as cl
except ImportError:  # copiato senza: si scarica solo direttamente dal server FTP
    cl = None
try:
    import spia_meteo as sp
except ImportError:  # copiato senza: niente spia accanto all'orologio, la X chiude come prima
    sp = None
try:
    import processi_meteo as pm
except ImportError:  # copiato senza: un ffmpeg può sopravvivere alla regia, come prima
    pm = None

log = logging.getLogger("regia_meteo")
VERSIONE = "28/11/2026-25"  # uguale in tutti i file .py: se non lo è, la regia dice di ricopiarli tutti


def versioni_diverse():
    """Testo dell'avviso se i file del programma non sono della stessa versione, altrimenti ""."""
    moduli = (("crea_meteo.py", cm), ("scarica_meteo.py", sm), ("player_meteo.py", pl))
    if cl is not None:  # client_meteo.py è facoltativo: senza, si scarica con utente e password scritti a mano
        moduli += (("client_meteo.py", cl),)
    if sp is not None:
        moduli += (("spia_meteo.py", sp),)
    moduli += (("processi_meteo.py", pm),)
    vecchi = [nome for nome, m in moduli if getattr(m, "VERSIONE", "") != VERSIONE]
    if not vecchi:
        return ""
    if pl is None:
        return ("Manca player_meteo.py (il player per controllare il meteo): ricopia tutti i file della cartella "
                "Crea Meteo")
    if pm is None:
        return ("Manca processi_meteo.py (chiude gli ffmpeg rimasti aperti): ricopia tutti i file della "
                "cartella Crea Meteo")
    return ("{} non {} della stessa versione di regia_meteo.py ({}): ricopia tutti i file della cartella "
            "Crea Meteo".format(" e ".join(vecchi), "è" if len(vecchi) == 1 else "sono", VERSIONE))

BASE = cm.BASE
WINDOWS = cm.WINDOWS
QUIET = cm.QUIET
CONFIG = BASE / "regia_meteo.json"
REGISTRO = BASE / "registro_invii.jsonl"

DEFAULT = {
    "progetto": "../METEO LOMBARDIA",   # cartella del progetto Aston (con deploy.ldr)
    "sorgenti": "",                     # vuoto = i percorsi scritti in ConfigMETEO.txt (V:\...)
    "dalet": "",                        # cartella sorvegliata dal Dalet
    "archivio": "Meteo pronti",         # copia di ogni meteo creato, sul PC
    "formato": "xdcam_hd422_mxf",
    "nome_file": "METEO_TGR_{edizione}_{giorno}",   # {giorno} = data di OGGI ggmmaaaa, anche per il 19 ({data} = aaaammgg)
    "automatico": False,
    "spia": True,                       # Windows: spia accanto all'orologio; con la X la regia resta attiva
    "secondi_stabili": 20,              # un file modificato da meno di così è ancora "in arrivo"
    "ffmpeg": "",
    # CubeNGMeteo Client. modo: "interno" = la regia si collega da sola con server, utente e password letti
    # dentro il client (non apre niente); "finestra" = apre il client e gli preme i pulsanti (solo Windows);
    # "manuale" = utente e password scritti in «Server FTP…»; vuoto = "interno" se il client c'è.
    # exe = dov'è (vuoto = lo cerca da solo); ogni_minuti: in modo "finestra", con «Automatico», ogni quanto riaprirlo;
    # riserva: true = in modo "interno", se l'operatore preme e direttamente non si trova, apre il client (di norma no)
    "client": {"modo": "", "exe": "", "ogni_minuti": 5, "riserva": False},
}

# Lettori di media del progetto che non sono icone meteo
NON_ICONE = {"SottofondoMusicale", "Chiusura", "Sponsor", "Bara", "Speaker"}

OK, AVVISO, ATTESA, MANCA = "ok", "avviso", "attesa", "manca"


# --- Impostazioni e registro -----------------------------------------------------------

AVVISO_IMPOSTAZIONI = ""  # se il file delle impostazioni non si è potuto leggere: lo dice la finestra


def load_config(path=None):
    global AVVISO_IMPOSTAZIONI
    path = path or CONFIG
    cfg = dict(DEFAULT)
    nuovo = False
    AVVISO_IMPOSTAZIONI = ""
    for tentativo in range(4):
        try:
            with open(path, encoding="utf-8") as f:
                letto = json.load(f)
            if not isinstance(letto, dict):
                raise ValueError("non è un elenco di impostazioni")
            cfg.update(letto)
        except FileNotFoundError:
            nuovo = True
        except ValueError as e:
            # file rovinato (PC spento mentre si scriveva, modifica a mano sbagliata): se ne tiene una copia,
            # perché al primo salvataggio le impostazioni di partenza ne prendono il posto
            copia = Path(str(path) + ".rovinato")
            try:
                shutil.copy2(path, copia)
            except OSError:
                copia = None
            log.error("Impostazioni rovinate (%s): uso quelle di partenza%s", e,
                      "; il file com'era è in {}".format(copia) if copia else "")
            AVVISO_IMPOSTAZIONI = ("Il file delle impostazioni ({}) era rovinato: sono tornate quelle di partenza. "
                                   "Ricontrolla le cartelle in «Impostazioni» e «Server FTP…»{}".format(
                                       Path(path).name, " (il file com'era: {})".format(copia.name) if copia else ""))
        except OSError as e:
            if tentativo < 3:  # su Windows un altro programma può tenerlo aperto per un attimo
                time.sleep(0.3)
                continue
            log.error("Non riesco a leggere le impostazioni (%s): uso quelle di partenza", e)
            AVVISO_IMPOSTAZIONI = "Non riesco a leggere il file delle impostazioni ({}): {}".format(Path(path).name, e)
        break
    if cfg.get("formato") not in cm.PRESETS:
        cfg["formato"] = DEFAULT["formato"]
    if cfg.get("nome_file") in ("", None, "meteo_{regione}_{edizione}_{data}"):  # il nome di prima della -17
        cfg["nome_file"] = DEFAULT["nome_file"]
    cfg["ftp"] = sm.impostazioni(cfg)  # server meteo: quello che manca prende i valori predefiniti
    if nuovo:
        save_config(cfg, path)
    return cfg


def save_config(cfg, path=None):
    path = path or CONFIG
    try:
        tmp = Path(str(path) + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)
        cm.sostituisci(tmp, path, tentativi=6, attesa=0.2)
    except OSError as e:
        log.warning("Non riesco a salvare le impostazioni: %s", e)


def percorso(p):
    """Percorso dalle impostazioni: relativo alla cartella del programma."""
    p = Path(str(p).replace("\\", "/") if not WINDOWS else str(p)).expanduser()
    return p if p.is_absolute() else (BASE / p).resolve()


_e_progetto = cm.e_progetto
normalizza_progetto = cm.normalizza_progetto
_cercato = {}  # percorso scritto nelle impostazioni -> quando l'ho cercato senza trovarlo


def cartella_progetto(cfg):
    """Dove sta il progetto Aston. Se non è dove dicono le impostazioni (per esempio dopo aver copiato
    tutto su un altro PC, con il percorso del vecchio) lo cerca nei posti soliti: accanto a questa
    cartella, in PROG METEO, sul Desktop, nei Documenti... e, se lo trova, aggiorna le impostazioni."""
    scritta = percorso(cfg["progetto"])
    if _e_progetto(scritta):
        return scritta
    chiave = str(scritta)
    if time.monotonic() - _cercato.get(chiave, -1e9) < 30:  # la ricerca non si ripete a ogni controllo
        return scritta
    trovato = cm.trova_progetto(scritta, BASE)
    if trovato:
        _cercato.pop(chiave, None)
        log.info("Progetto Aston trovato in %s (le impostazioni dicevano %s)", trovato, scritta)
        cfg["progetto"] = str(trovato)
        save_config(cfg)
        return trovato
    _cercato[chiave] = time.monotonic()
    return scritta


def spiega_errore_progetto(root, e):
    """Perché il progetto Aston (deploy.ldr c'è) non si legge, detto per l'operatore."""
    f = getattr(e, "filename", None) or ""
    try:
        rel = Path(f).relative_to(root) if f else ""
    except ValueError:
        rel = f
    if isinstance(e, PermissionError):
        return "Windows non mi lascia leggere {}".format(f or root)
    if isinstance(e, FileNotFoundError):
        if WINDOWS and len(str(f)) >= 240:
            return ("il percorso è troppo lungo per Windows ({} caratteri): sposta METEO LOMBARDIA più in alto, "
                    "per esempio in C:\\METEO LOMBARDIA".format(len(str(f))))
        return "manca {}: la copia di METEO LOMBARDIA sembra incompleta, ricopiala tutta".format(rel or f or "un file")
    if isinstance(e, OSError):
        return "non riesco a leggere {}: {}".format(rel or f or root, e.strerror or e)
    if isinstance(e, SyntaxError):
        if not f and "null bytes" in str(e):  # Python 3.12 e successivi: senza nome del file né riga
            return ("un file del progetto contiene byte vuoti, non è testo (spesso un file «._» lasciato dal Mac): "
                    "ricopia la cartella METEO LOMBARDIA")
        return "il file {} è rovinato (riga {}): ricopia la cartella METEO LOMBARDIA".format(
            rel or f or "?", e.lineno or "?")
    return str(e) or type(e).__name__


_dati_cercati = {}  # progetto -> quando ho cercato i dati senza trovarli


def cartella_dati(cfg, prog):
    """Quale cartella fa le veci di V:\\_SORGENTI\\METEO\\. Restituisce (cartella o None, come):
    - "scelta": l'ha scelta l'operatore («Cartella dei dati» nella finestra): vale sempre;
    - "configurazione": None, si usano i percorsi di ConfigMETEO.txt (la V: c'è);
    - "trovata": la V: non c'è e il programma ha trovato da solo una copia dei dati;
    - "manca": la V: non c'è e una copia non si trova."""
    scelta = cfg.get("sorgenti")
    if scelta:
        return percorso(scelta), "scelta"
    radice, _ = cm.config_del_progetto(prog)
    if not radice or cm.esiste(radice):
        return None, "configurazione"
    chiave = str(prog.root)
    trovata = None
    if time.monotonic() - _dati_cercati.get(chiave, -1e9) >= 30:  # non a ogni controllo
        trovata = cm.trova_dati(prog, BASE)
        if trovata:
            _dati_cercati.pop(chiave, None)
            _dati_trovati[chiave] = trovata
        else:
            _dati_cercati[chiave] = time.monotonic()
            _dati_trovati.pop(chiave, None)
    trovata = trovata or _dati_trovati.get(chiave)
    if trovata and cm.e_cartella_dati(trovata, cm._config_relativa(prog)):
        return trovata, "trovata"
    return None, "manca"


_dati_trovati = {}


def sorgenti(cfg, prog):
    """La cartella dei dati da dare a cm.Dati / cm.Puntata (None = i percorsi della configurazione)."""
    return cartella_dati(cfg, prog)[0]


def registra(**evento):
    evento.setdefault("quando", datetime.datetime.now().isoformat(timespec="seconds"))
    try:
        with open(REGISTRO, "a", encoding="utf-8") as f:
            f.write(json.dumps(evento, ensure_ascii=False, default=str) + "\n")
    except OSError as e:
        log.warning("Non riesco a scrivere il registro: %s", e)


_registro_letto = (None, [])  # (com'era il file quando l'ho letto, eventi di quel giorno)


def eventi_di_oggi(edizione=None, oggi=None):
    """Gli eventi di oggi nel registro. Il file si rilegge solo quando è cambiato (la finestra lo chiede
    di continuo); lo scrivono anche le altre Regie Meteo aperte e il «Meteo automatico» pianificato."""
    global _registro_letto
    oggi = (oggi or datetime.date.today()).isoformat()
    try:
        st = os.stat(REGISTRO)
    except OSError:
        return []
    chiave = (str(REGISTRO), st.st_size, st.st_mtime_ns, oggi)
    letto = _registro_letto
    if letto[0] != chiave:
        eventi = []
        try:
            with open(REGISTRO, encoding="utf-8", errors="replace") as f:
                for riga in f:
                    try:
                        e = json.loads(riga)
                    except ValueError:
                        continue
                    if isinstance(e, dict) and str(e.get("quando", ""))[:10] == oggi:
                        eventi.append(e)
        except OSError as e:
            log.warning("Non riesco a leggere il registro: %s", e)
            return []
        letto = _registro_letto = (chiave, eventi)
    return [dict(e) for e in letto[1] if edizione is None or e.get("edizione") == edizione]


def invio_di_oggi(edizione, oggi=None):
    inviati = [e for e in eventi_di_oggi(edizione, oggi) if e.get("tipo") == "inviato"]
    return inviati[-1] if inviati else None


ERRORE_CONTROLLO = "Controllo dei dati non riuscito: "
TESTO_OCCUPATO = ("un'altra Regia Meteo (o il «Meteo automatico» pianificato) sta già creando o inviando "
                  "il meteo: aspetta che finisca")


class Occupato(RuntimeError):
    pass


class Blocco:
    """Chi crea o invia il meteo tiene bloccato un file accanto alle impostazioni: così la finestra e il
    «Meteo automatico» pianificato (o due finestre aperte) non creano e non inviano due volte lo stesso
    meteo. Il blocco è del sistema operativo: se il programma si chiude o cade si libera da solo.
    Se il file non si può usare (cartella in sola lettura, disco che non conosce i blocchi) si lavora senza."""

    OCCUPATO = {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, getattr(errno, "EDEADLOCK", errno.EAGAIN)}

    def __init__(self):
        self.f = None

    def prendi(self):
        """True: si può lavorare. False: sta lavorando un altro."""
        if self.f:
            return True
        try:
            f = open(CONFIG.parent / "regia_meteo.lock", "a+b")
        except OSError as e:
            log.warning("Non posso usare il file di blocco (%s): continuo senza", e)
            return True
        try:
            f.seek(0)
            if msvcrt:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            elif fcntl:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            f.close()
            if e.errno in self.OCCUPATO:
                return False
            log.warning("Il file di blocco qui non funziona (%s): continuo senza", e)
            return True
        self.f = f
        return True

    def aspetta(self, secondi, ogni=5):
        """Come prendi(), ma se sta lavorando un altro aspetta che finisca, al massimo `secondi`."""
        fine = time.monotonic() + secondi
        detto = False
        while not self.prendi():
            if time.monotonic() >= fine:
                return False
            if not detto:
                log.info("Aspetto: %s", TESTO_OCCUPATO.split(":")[0])
                detto = True
            time.sleep(ogni)
        return True

    def lascia(self):
        f, self.f = self.f, None
        if f:
            try:
                if msvcrt:
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            try:
                f.close()
            except OSError:
                pass

    def __enter__(self):
        for attesa in (0.15, 0.3, 0):  # un altro può tenerlo un istante solo per guardare se è libero
            if self.prendi():
                return self
            time.sleep(attesa)
        raise Occupato(TESTO_OCCUPATO[:1].upper() + TESTO_OCCUPATO[1:])

    def __exit__(self, *a):
        self.lascia()


def memoria():
    """Cosa si è scaricato oggi dal server (accanto alle impostazioni)."""
    return sm.Memoria(CONFIG.parent / "scaricati.json")


def edizione_del_momento(adesso=None):
    adesso = adesso or datetime.datetime.now()
    return 14 if adesso.hour < 16 else 19


# --- Controllo dei dati ----------------------------------------------------------------

class Voce:
    def __init__(self, nome, stato, testo, dettaglio=""):
        self.nome, self.stato, self.testo, self.dettaglio = nome, stato, testo, dettaglio

    def __repr__(self):
        return "{} [{}] {}".format(self.nome, self.stato, self.testo)


class Esito:
    def __init__(self, edizione):
        self.edizione = edizione
        self.voci = []
        self.impronta = ""
        self.data_meteo = ""
        self.dalet_ok = False
        self.dati = (None, "configurazione", "")  # cartella dei dati, come è stata decisa, radice V:\...

    def add(self, *a, **k):
        v = Voce(*a, **k)
        self.voci.append(v)
        return v

    @property
    def pronto(self):
        """Si può creare: niente che manchi o che stia ancora arrivando (la cartella di destinazione serve dopo)."""
        return all(v.stato in (OK, AVVISO) for v in self.voci if v.nome != "Cartella di destinazione")

    @property
    def in_attesa(self):
        return any(v.stato == ATTESA for v in self.voci)

    def problemi(self):
        return [v for v in self.voci if v.stato in (MANCA, ATTESA) and v.nome != "Cartella di destinazione"]


_progetti = {}
_leggibili = {}


def progetto(path):
    key = str(path)
    if key not in _progetti:
        _progetti[key] = cm.Progetto(path)
    return _progetti[key]


class _Zitto:
    """Durante il controllo i file mancanti non sono errori da scrivere nel log."""

    def __enter__(self):
        self.lv = cm.log.level
        cm.log.setLevel(logging.ERROR)

    def __exit__(self, *a):
        cm.log.setLevel(self.lv)


def durata_media(ffmpeg, path):
    try:
        r = subprocess.run([cm.ffprobe_path(ffmpeg), "-v", "error", "-show_entries", "format=duration",
                            "-of", "csv=p=0", str(path)], capture_output=True, text=True, timeout=30, **QUIET)
        return float(r.stdout.strip())
    except (ValueError, subprocess.SubprocessError, OSError):
        return None


def leggibile(ffmpeg, path):
    """Il video si apre e dà almeno un fotogramma? (risultato ricordato finché il file non cambia)"""
    try:
        st = path.stat()
    except OSError:
        return False
    key = (str(path), st.st_size, st.st_mtime)
    if key not in _leggibili:
        try:
            r = subprocess.run([ffmpeg, "-v", "error", "-nostdin", "-i", str(path), "-frames:v", "1",
                                "-f", "null", "-"], capture_output=True, text=True, timeout=30, **QUIET)
            _leggibili[key] = r.returncode == 0 and "Error" not in r.stderr
        except (subprocess.SubprocessError, OSError):
            _leggibili[key] = False
    return _leggibili[key]


def _quando(ts):
    d = datetime.datetime.fromtimestamp(ts)
    return d.strftime("%H:%M") if d.date() == datetime.date.today() else d.strftime("%d/%m %H:%M")


def _chiave(path, st):
    return (str(path).lower(), st.st_size, st.st_mtime)


def _fresco(es, nome, path, oggi, stabili, adesso, completi=()):
    """Il file c'è, è di oggi e non lo si sta ancora scrivendo? Restituisce lo stat o None.
    I file scaricati da qui (completi) sono già interi: per loro non si aspetta."""
    if not path or not Path(path).is_file():
        es.add(nome, MANCA, "non c'è ancora", str(path or ""))
        return None
    st = Path(path).stat()
    if datetime.date.fromtimestamp(st.st_mtime) != oggi:
        es.add(nome, MANCA, "c'è solo quello del {}: aspetto quello di oggi".format(_quando(st.st_mtime)),
               str(path))
        return None
    if adesso - st.st_mtime < stabili and _chiave(path, st) not in completi:
        es.add(nome, ATTESA, "in arrivo (scritto {:.0f} s fa)".format(adesso - st.st_mtime), str(path))
        return None
    return st


def controlla(cfg, edizione, oggi=None):
    """Controlla tutto quello che serve per il meteo di oggi. Non modifica niente."""
    oggi = oggi or datetime.date.today()
    adesso = time.time()
    stabili = float(cfg.get("secondi_stabili", 20))
    es = Esito(edizione)
    impronta = []
    completi = {(str(p).lower(), s, t) for p, s, t in (memoria().di_oggi(edizione, oggi) or {}).get("completi", [])}

    ffmpeg = cm.trova_ffmpeg(cfg.get("ffmpeg") or None)
    if not ffmpeg:
        es.add("Programma ffmpeg", MANCA, "non trovato: copia ffmpeg.exe e ffprobe.exe nella cartella")
    root = cartella_progetto(cfg)
    if not _e_progetto(root):
        es.add("Progetto Aston", MANCA, "non trovo la cartella METEO LOMBARDIA: " + cm.perche_non_progetto(root, BASE),
               "Cercato in {}, accanto alla cartella del programma, sul Desktop e nei Documenti".format(root))
        return es
    try:
        prog = progetto(root)
    except Exception as e:  # noqa: BLE001 - qualsiasi errore di lettura va spiegato all'operatore
        log.exception("Progetto Aston non leggibile: %s", root)
        es.add("Progetto Aston", MANCA, "deploy.ldr c'è, ma il progetto non si legge: " + spiega_errore_progetto(root, e),
               "{}\n{}: {}".format(root, type(e).__name__, e))
        return es
    cartella, come = cartella_dati(cfg, prog)
    es.dati = (cartella, come, cm.config_del_progetto(prog)[0] or "")
    with _Zitto():
        dati = cm.Dati(prog, edizione, cartella)
        tl = cm.Timeline(prog, dati)

    # Configurazione (ConfigMETEO.txt): se manca si usa quella salvata nel progetto
    cfg_map = prog.get("map", "Config/File Configurazione")
    asset = prog.get("asset", cfg_map.get("MAP_LLSTRING_MFILE", "")).get("ASSET_FILE")
    cfg_file = dati.trova(asset) if asset else None
    radice = cm.config_del_progetto(prog)[0] or "V:\\_SORGENTI\\METEO\\"
    dove = {"scelta": " · dati in {} (scelta nella «Cartella dei dati»)".format(cartella),
            "trovata": " · {} non c'è: uso i dati in {}".format(radice.rstrip("\\"), cartella),
            "configurazione": ""}.get(come, "")
    if come == "manca":
        es.add("Configurazione", MANCA, "{} non c'è su questo PC e non trovo una copia dei dati: "
               "scegli la «Cartella dei dati»".format(radice.rstrip("\\")), str(cfg_file or ""))
    elif cfg_file and Path(cfg_file).is_file():
        es.add("Configurazione", OK, "ConfigMETEO.txt letto" + dove, str(cfg_file))
    else:
        es.add("Configurazione", AVVISO, "ConfigMETEO.txt non trovato: uso quella salvata nel progetto" + dove,
               str(cfg_file or ""))

    # Temperature
    st = _fresco(es, "Temperature", dati.file_temp, oggi, stabili, adesso, completi)
    if st:
        impronta.append((str(dati.file_temp), st.st_size, st.st_mtime))
        righe = cm.leggi_tabella(dati.file_temp, "|")
        salvate = prog.get("map", "Dati/Txt_Temperature").get("MAP_LLSTRING_PAR", [])
        attese = sum(1 for r in salvate[1:] if r and str(r[0]).strip())  # città previste dal progetto
        citta, errori = [], []
        for r in righe[1:]:
            if not r or not str(r[0]).strip():
                continue
            nome = cm.fix_text(str(r[0])).strip()
            citta.append(nome)
            valori = [str(x).strip() for x in r[1:5]]
            if len(valori) < 4 or not all(re.fullmatch(r"-?\d+(?:[.,]\d+)?", v) for v in valori):
                errori.append("{}: {}".format(nome, "|".join(valori)))
        if errori:
            es.add("Temperature", MANCA, "valori non validi per " + ", ".join(e.split(":")[0] for e in errori),
                   "\n".join(errori))
        elif attese > 0 and len(citta) < attese:
            es.add("Temperature", MANCA, "ci sono {} città su {}".format(len(citta), attese), ", ".join(citta))
        else:
            es.add("Temperature", OK, "{} città · arrivate alle {}".format(len(citta), _quando(st.st_mtime)),
                   ", ".join(citta))

    # Icone (quali simboli in ogni zona e fascia) e data della previsione
    st = _fresco(es, "Previsione (icone)", dati.file_icone, oggi, stabili, adesso, completi)
    meteo, venti = [], []
    if st:
        impronta.append((str(dati.file_icone), st.st_size, st.st_mtime))
        xml = cm.cella(dati.icone, 0, 0)
        m = re.fullmatch(r"[A-Za-z]{3}(\d{2})(\d{2})(\d{4})(\d{2})(\d{2})\.xml", xml.strip())
        meteo, venti = dati.nomi_icone()
        testo, giorno = dati.data_testo()
        es.data_meteo = testo
        if not m:
            es.add("Previsione (icone)", MANCA, "nome della previsione non riconosciuto: " + (xml or "(vuoto)"))
        elif datetime.date(int(m.group(3)), int(m.group(2)), int(m.group(1))) != oggi:
            es.add("Previsione (icone)", MANCA, "la previsione è del {}/{}/{}, non di oggi".format(
                m.group(1), m.group(2), m.group(3)), xml)
        elif len(meteo) < 24:
            es.add("Previsione (icone)", MANCA, "ci sono {} icone su 24".format(len(meteo)), xml)
        else:
            es.add("Previsione (icone)", OK, "in onda: {} · {} icone + {} venti · arrivata alle {}".format(
                testo, len(meteo), len(venti), _quando(st.st_mtime)), xml)

    # Simboli: ogni icona chiesta deve esserci nella cartella e aprirsi
    if meteo or venti:
        nomi = list(dict.fromkeys(meteo + venti))
        cartella = dati.simboli
        mancanti, rotti, sconosciute = [], [], []
        for n in nomi:
            f = (cartella / (n + ".mkv")) if cartella else None
            if not f or not f.is_file():
                mancanti.append(n)
            elif ffmpeg and not leggibile(ffmpeg, f):
                rotti.append(n)
            else:
                s2 = f.stat()
                impronta.append((str(f), s2.st_size, s2.st_mtime))
            if n not in prog.it.get("mediain", {}):
                sconosciute.append(n)
        if mancanti or rotti:
            parti = []
            if mancanti:
                parti.append("mancano: " + ", ".join(mancanti))
            if rotti:
                parti.append("non si aprono: " + ", ".join(rotti))
            es.add("Icone animate", MANCA, "; ".join(parti), "Cartella: {}".format(cartella))
        elif sconosciute:
            es.add("Icone animate", AVVISO, "icone che il progetto non conosce: " + ", ".join(sconosciute),
                   "Cartella: {}".format(cartella))
        else:
            es.add("Icone animate", OK, "tutte le {} icone ci sono".format(len(nomi)), str(cartella))

    # Voce dello speaker
    st = _fresco(es, "Voce speaker", dati.speaker, oggi, stabili, adesso, completi)
    if st:
        impronta.append((str(dati.speaker), st.st_size, st.st_mtime))
        d = durata_media(ffmpeg, dati.speaker) if ffmpeg else None
        inizio = tl.media_start("Speaker")
        spazio = (tl.fine - inizio) if inizio is not None else None
        if d is None:
            es.add("Voce speaker", MANCA, "il file audio non si apre", str(dati.speaker))
        elif d < 10:
            es.add("Voce speaker", AVVISO, "dura solo {:.0f} s".format(d), str(dati.speaker))
        elif spazio and d > spazio + 0.5:
            es.add("Voce speaker", AVVISO, "dura {:.0f} s: gli ultimi {:.0f} s saranno tagliati".format(
                d, d - spazio), str(dati.speaker))
        else:
            es.add("Voce speaker", OK, "{:.0f} s · arrivata alle {}".format(d, _quando(st.st_mtime)),
                   str(dati.speaker))

    # File fissi: sigla, sponsor, musica, barra
    fissi = [("sigla", dati.chiusura), ("sponsor", dati.sponsor), ("musica", dati.sottofondo),
             ("barra", dati.barra)]
    assenti = ["{} ({})".format(n, Path(p).name if p else "?") for n, p in fissi if not p or not Path(p).is_file()]
    if assenti:
        es.add("Sigla, sponsor, musica, barra", MANCA, "mancano: " + ", ".join(assenti),
               "\n".join(str(p) for _, p in fissi))
    else:
        es.add("Sigla, sponsor, musica, barra", OK, "ci sono tutti")
        for _, p in fissi:
            s3 = Path(p).stat()
            impronta.append((str(p), s3.st_size, s3.st_mtime))

    # Cartella di destinazione (serve per l'invio, non per creare)
    dalet = cfg.get("dalet") or ""
    if not dalet:
        es.add("Cartella di destinazione", AVVISO, "non impostata: sceglila in «Impostazioni» prima di inviare")
    elif not percorso(dalet).is_dir():
        es.add("Cartella di destinazione", MANCA, "non raggiungibile", str(percorso(dalet)))
    elif not os.access(percorso(dalet), os.W_OK):
        es.add("Cartella di destinazione", MANCA, "non posso scriverci", str(percorso(dalet)))
    else:
        es.dalet_ok = True
        try:
            libero = shutil.disk_usage(percorso(dalet)).free / 1024 ** 3
            es.add("Cartella di destinazione", OK, "raggiungibile · {:.0f} GB liberi".format(libero), str(percorso(dalet)))
        except OSError:
            es.add("Cartella di destinazione", OK, "raggiungibile", str(percorso(dalet)))

    es.impronta = hashlib.sha1(json.dumps(sorted(impronta)).encode()).hexdigest()[:16] if impronta else ""
    return es


def inventario_icone(cfg, edizione=19):
    """Icone che il progetto sa mostrare, confrontate con la cartella Simboli."""
    prog = progetto(cartella_progetto(cfg))
    with _Zitto():
        dati = cm.Dati(prog, edizione, sorgenti(cfg, prog))
    nomi = sorted(n for n in prog.it.get("mediain", {}) if n not in NON_ICONE)
    cartella = dati.simboli
    # Windows (e Brainstorm) non distinguono maiuscole e minuscole: «Agitato.mkv» va bene per «agitato»
    presenti = ({f.stem.lower(): f.stem for f in cartella.glob("*.mkv") if not cm.file_ombra(f)}
                if cartella and cartella.is_dir() else {})
    usati = {n.lower() for n in nomi}
    return {"cartella": cartella, "raggiungibile": bool(cartella and cartella.is_dir()),
            "progetto": nomi, "mancanti": [n for n in nomi if n.lower() not in presenti],
            "in_piu": sorted(v for k, v in presenti.items() if k not in usati)}


# --- Creazione, verifica, consegna -----------------------------------------------------

def verifica_file(ffmpeg, path, durata, formato):
    """Il file creato si rilegge ed è come deve essere?"""
    problemi = []
    try:
        r = subprocess.run([cm.ffprobe_path(ffmpeg), "-v", "error", "-show_entries",
                            "stream=codec_type,codec_name,width,height,field_order:format=duration", "-of", "json",
                            str(path)], capture_output=True, text=True, timeout=60, **QUIET)
        info = json.loads(r.stdout or "{}")
    except (subprocess.SubprocessError, OSError, ValueError) as e:
        return ["il file non si rilegge: {}".format(e)]
    video = [s for s in info.get("streams", []) if s.get("codec_type") == "video"]
    audio = [s for s in info.get("streams", []) if s.get("codec_type") == "audio"]
    p = cm.PRESETS[formato]
    atteso = p["codec"]
    if not video:
        problemi.append("nel file non c'è il video")
    else:
        v = video[0]
        if v.get("codec_name") != atteso:
            problemi.append("video {} invece di {}".format(v.get("codec_name"), atteso))
        dim = (p.get("w", cm.W), p.get("h_file", p.get("h", cm.H)))
        if (v.get("width"), v.get("height")) != dim:
            problemi.append("formato {}×{} invece di {}×{}".format(v.get("width"), v.get("height"), *dim))
        campi = {"tt": "tff", "bb": "bff", "progressive": "prog"}.get(v.get("field_order"))
        if campi and p.get("campi") and campi != p["campi"]:
            problemi.append("campi {} invece di {}".format(v.get("field_order"), p["campi"]))
    if not audio:
        problemi.append("nel file non c'è l'audio")
    try:
        d = float(info.get("format", {}).get("duration"))
        if abs(d - durata) > 0.25:
            problemi.append("dura {:.2f} s invece di {:.2f} s".format(d, durata))
    except (TypeError, ValueError):
        problemi.append("durata non leggibile")
    return problemi


def miniature(ffmpeg, path, durata, cartella, n=8, w=208):
    """n fotogrammi presi dal file finito (non dalla grafica): si vede proprio quello che va in onda.
    Si estraggono tutti insieme, uno per processo."""
    from concurrent.futures import ThreadPoolExecutor
    h = w * 9 // 16

    def una(i):
        t = (i + 0.5) * durata / n
        f = Path(cartella) / "anteprima_{:02d}.png".format(i)
        try:
            subprocess.run([ffmpeg, "-v", "error", "-nostdin", "-y", "-ss", "{:.2f}".format(t), "-i", str(path),
                            "-frames:v", "1", "-vf", "scale={}:{}".format(w, h), str(f)],
                           capture_output=True, timeout=60, **QUIET)
        except (subprocess.SubprocessError, OSError):
            return None
        return (t, f) if f.is_file() else None
    with ThreadPoolExecutor(min(n, os.cpu_count() or 2)) as ex:
        return [x for x in ex.map(una, range(n)) if x]


MEGA_AL_SECONDO = {"prores": 30, "h264": 15}  # quanto pesa un secondo di meteo; gli altri formati al più 8 MB


def togli_avanzi(archivio, modello):
    """Toglie i file .part rimasti in «Meteo pronti» da una creazione interrotta a metà (PC spento,
    programma chiuso a forza): solo quelli col nome dei nostri meteo e fermi da più di un'ora."""
    inizio = modello.split("{")[0]
    if not inizio:
        return
    for f in Path(archivio).glob(inizio + "*.part"):
        try:
            if time.time() - f.stat().st_mtime > 3600 and f.name[:-5].rsplit(".", 1)[-1] in ESTENSIONI:
                f.unlink()
                log.info("Tolto il file rimasto a metà %s", f.name)
        except OSError:
            pass


ESTENSIONI = {v["ext"] for v in cm.PRESETS.values()}


def nome_meteo(modello, edizione, formato, regione="", adesso=None):
    """Il nome del meteo da creare, dal modello scelto in «Impostazioni» → «Nome del file».
    La data è SEMPRE quella di oggi, il giorno in cui si crea e va in onda: anche per le 19:30, che mostra la
    previsione di domani. {ora} è l'ora in cui si crea (hhmm)."""
    adesso = adesso or datetime.datetime.now()
    campi = dict(regione=regione, edizione=edizione, giorno=adesso.strftime("%d%m%Y"),
                 data=adesso.strftime("%Y%m%d"), ora=adesso.strftime("%H%M"))
    try:
        nome = modello.format(**campi)
    except (KeyError, IndexError, ValueError) as e:
        log.warning("Il nome del file %r non va (%s): uso %s", modello, e, DEFAULT["nome_file"])
        nome = DEFAULT["nome_file"].format(**campi)
    nome = re.sub(r'[\\/:*?"<>|{}]+', "_", nome).strip(" ._") or "meteo"
    return nome + "." + cm.PRESETS[formato]["ext"]


def modello_da_parti(nome, edizione, orario, data):
    """Il modello del nome dalle scelte in «Impostazioni»: NOME_EDIZIONE_ORARIO_DATA, nell'ordine."""
    nome = re.sub(r"[{}]+", "", nome or "").strip()
    parti = [nome] if nome else []
    parti += [c for c, si in (("{edizione}", edizione), ("{ora}", orario), ("{giorno}", data)) if si]
    return "_".join(parti) or DEFAULT["nome_file"]


def parti_da_modello(modello):
    """(nome, edizione, orario, data) da un modello fatto con modello_da_parti."""
    m = re.match(r"^(.*?)(_?\{edizione\})?(_?\{ora\})?(_?\{giorno\})?$", modello or "")
    return m.group(1), bool(m.group(2)), bool(m.group(3)), bool(m.group(4))


def crea_file(cfg, edizione, avanzamento=None, annulla=None, cartella_foto=None):
    if pm is not None:
        pm.chiudi_orfani()  # un ffmpeg rimasto da una regia chiusa male tiene i file e non lascia creare
    ffmpeg = cm.trova_ffmpeg(cfg.get("ffmpeg") or None)
    root = cartella_progetto(cfg)
    p = cm.Puntata(root, edizione, sorgenti(cfg, progetto(root)), ffmpeg)
    try:
        archivio = percorso(cfg.get("archivio") or "Meteo pronti")
        archivio.mkdir(parents=True, exist_ok=True)
        modello = cfg.get("nome_file") or DEFAULT["nome_file"]
        togli_avanzi(archivio, modello)
        serve = p.durata * MEGA_AL_SECONDO.get(cm.PRESETS[cfg["formato"]].get("codec"), 8) * 1.2 + 50
        try:
            libero = shutil.disk_usage(archivio).free / 1e6
        except OSError:
            libero = None  # non si riesce a sapere: si prova lo stesso
        if libero is not None and libero < serve:
            raise RuntimeError("Sul disco non c'è abbastanza spazio per il meteo: ne servono circa {:.0f} MB, "
                               "liberi ce ne sono {:.0f}. Fai spazio (i meteo già creati sono in {})".format(
                                   serve, libero, archivio))
        final = cm.unique_path(archivio / nome_meteo(modello, edizione, cfg["formato"], p.prog.nome))
        tmp = final.with_name(final.name + ".part")
        try:
            durata = p.video(tmp, cfg["formato"], avanzamento=avanzamento, annulla=annulla)
        except BaseException:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise
        cm.sostituisci(tmp, final)
        cm.scrivi_nome(final)  # accanto, un .txt con dentro il nome del file
        mancanti, data = list(p.dati.mancanti), p.testo_data
    finally:
        p.close()
    problemi = verifica_file(p.ffmpeg, final, durata, cfg["formato"])
    foto = miniature(p.ffmpeg, final, durata, cartella_foto) if cartella_foto else []
    log.info("Creato %s (%.1f s)%s", final, durata, "; problemi: " + "; ".join(problemi) if problemi else "")
    return {"file": final, "durata": durata, "mancanti": mancanti, "problemi": problemi,
            "foto": foto, "data": data}


def destinazioni(cfg, edizione):
    """Dove vanno i file scaricati: proprio dove li legge il meteo (e dove li mette il client).
    Restituisce ({speaker, icone, temperature: Path}, cartella METEO, nome del video dello sponsor)."""
    prog = progetto(cartella_progetto(cfg))
    with _Zitto():
        dati = cm.Dati(prog, edizione, sorgenti(cfg, prog))
    dest = {"speaker": dati.speaker, "icone": dati.file_icone, "temperature": dati.file_temp}
    if not all(dest.values()):
        raise RuntimeError("Nella configurazione del meteo (ConfigMETEO.txt) mancano le cartelle dei dati")
    meteo = dati.trova(dati.radice) if dati.radice else Path(dati.file_icone).parent.parent
    return dest, Path(meteo), (Path(dati.sponsor).name if dati.sponsor else "Sponsor.mov")


ERRORI_RETE = (sm.ErroreFTP, OSError, EOFError, ftplib.Error)


_CLIENT = {"quando": -1e9, "exe": None, "accessi": None}


def _client(cfg):
    """(dov'è CubeNGMeteo Client, gli accessi scritti dentro), None se non c'è o non si leggono."""
    if cl is None:
        return None, None
    if time.monotonic() - _CLIENT["quando"] > 15:  # non lo si cerca sul disco a ogni occhiata
        exe = cl.trova((cfg.get("client") or {}).get("exe") or "", BASE)
        _CLIENT.update(quando=time.monotonic(), exe=exe, accessi=cl.accessi_del_client(exe) if exe else None)
    return _CLIENT["exe"], _CLIENT["accessi"]


def modo_voluto(cfg):
    """Il modo scelto in «Server FTP…» ("" = non scelto)."""
    c = cfg.get("client") or {}
    return c.get("modo") or {True: "finestra", False: "manuale"}.get(c.get("usa"), "")


def modo_scarico(cfg):
    """Come si scarica il meteo su questo PC, adesso:
      "interno"   la regia si collega da sola, con server, utente e password letti dentro CubeNGMeteo Client
      "finestra"  apre il client e gli preme i pulsanti (solo Windows)
      "manuale"   la regia si collega con utente e password scritti in «Server FTP…»"""
    voluto = modo_voluto(cfg)
    exe, accessi = _client(cfg)
    if voluto == "manuale" or not exe:
        return "manuale"
    if voluto == "finestra" and cl.usabile():
        return "finestra"
    return "interno" if accessi else "manuale"


def client_da_usare(cfg):
    """Il CubeNGMeteo Client da aprire per scaricare (dov'è), oppure None se si scarica senza aprirlo."""
    return _client(cfg)[0] if modo_scarico(cfg) == "finestra" else None


def client_di_riserva(cfg):
    """In modo "interno" la regia fa tutto da sola e il client non lo apre mai: None. Solo se nelle
    impostazioni c'è "riserva": true (va scritto a mano), quando l'operatore chiede di scaricare e direttamente
    il meteo non si trova, restituisce il client da aprire (dov'è)."""
    if not (cfg.get("client") or {}).get("riserva"):
        return None
    return _client(cfg)[0] if cl is not None and cl.usabile() and modo_scarico(cfg) == "interno" else None


def server_meteo(cfg):
    """Le impostazioni con cui collegarsi al server meteo. In modo "interno" indirizzi, utente e password
    sono quelli del client: si leggono dal client ogni volta e non vengono mai salvati."""
    f = sm.impostazioni(cfg)
    if modo_scarico(cfg) == "interno":
        accessi = _client(cfg)[1] or {}
        for nome in ("principale", "riserva"):
            f[nome] = dict(f[nome], **(accessi.get(nome) or {}))
    return f


def ftp_pronto(cfg):
    """Si sa con quale utente collegarsi ad almeno uno dei due server?"""
    f = server_meteo(cfg)
    return any(f[n].get("host") and f[n].get("utente") for n in ("principale", "riserva"))


def guarda_server(cfg, edizione):
    """Com'è il server per questa edizione e se ha qualcosa che non si è ancora scaricato."""
    st = sm.controlla_server(server_meteo(cfg), edizione)
    gia = memoria().di_oggi(edizione)
    if gia and gia.get("client") and not gia.get("remoti") and st.get("pronto"):
        # scaricati col client, che non dice com'erano i file sul server: se ne prende nota adesso, per
        # accorgersi poi se sul server arriva qualcosa di nuovo (e non crederli nuovi a ogni controllo)
        memoria().completa(edizione, st["remoti"], st.get("segnale", ""))
        gia = memoria().di_oggi(edizione)
    st["col_client"] = bool(gia and gia.get("client"))
    try:
        dest = destinazioni(cfg, edizione)[0]
    except (RuntimeError, OSError, SyntaxError, ValueError):
        dest = {}  # progetto non trovato: lo dice già la riga del progetto
    st["nuovi"] = sm.ci_sono_novita(st, gia, dest)
    st["scaricati_alle"] = gia["quando"][11:16] if gia else ""
    return st


def scarica(cfg, edizione, avanzamento=None, annulla=None, senza_segnale=False, client=None,
            solo_controllo=False, fase=None):
    """Scarica dal server i dati dell'edizione (e lo sponsor, se è cambiato).
    senza_segnale: scarica anche se sul server manca il segnale di fine invio (solo se lo chiede l'operatore).
    client: dov'è CubeNGMeteo Client; se c'è, a scaricare è lui (solo_controllo: guarda soltanto se il meteo
    è arrivato, senza scaricarlo).
    Mai insieme a un'altra Regia Meteo che scarica, crea o invia: scriverebbero gli stessi file (Occupato)."""
    with Blocco():
        if client:
            return _scarica_col_client(cfg, edizione, client, annulla, fase, solo_controllo)
        return _scarica(cfg, edizione, avanzamento, annulla, senza_segnale)


def _scarica_col_client(cfg, edizione, exe, annulla, fase, solo_controllo):
    """Fa scaricare il meteo a CubeNGMeteo Client: lo apre, gli preme «Aggiorna Meteo ore …» e lo richiude.
    Lo sponsor lo aggiorna il client stesso, come quando lo si usa a mano."""
    dest = destinazioni(cfg, edizione)[0]
    file = {k: sm.nome_su_disco(Path(p).parent, Path(p).name) for k, p in dest.items()}
    r = cl.aggiorna(exe, edizione, file, scarica=not solo_controllo, annulla=annulla, fase=fase,
                    ripristina=[sm.nome_su_disco(Path(dest["icone"]).parent, "Edizione.txt")])
    rap = {"client": True, "server": "client", "esito": r["esito"], "testo": r["testo"],
           "messaggi": r["messaggi"], "avvisi": r["avvisi"], "remoti": {}, "segnale": "", "senza_segnale": False,
           "file_del": "", "file": r["file"], "completi": r["completi"], "sponsor": None, "sponsor_errore": ""}
    if r["esito"] == "scaricato":
        memoria().salva(edizione, rap)
        registra(tipo="scaricato", edizione=edizione, server="CubeNGMeteo Client")
    return rap


def _scarica(cfg, edizione, avanzamento, annulla, senza_segnale):
    fcfg = server_meteo(cfg)
    dest, meteo, video_sponsor = destinazioni(cfg, edizione)
    passo = (lambda k: avanzamento(0.8 * k)) if avanzamento else None
    rap = sm.scarica_edizione(fcfg, dest, edizione, passo, annulla, senza_segnale=senza_segnale)
    memoria().salva(edizione, rap)
    if rap.get("senza_segnale"):
        registra(tipo="scaricato", edizione=edizione, server=rap["server"], senza_segnale=True,
                 file_del=rap.get("file_del", ""))
    else:
        registra(tipo="scaricato", edizione=edizione, server=rap["server"])
    rap["sponsor"], rap["sponsor_errore"] = None, ""
    if fcfg.get("sponsor", True):
        try:
            ffmpeg = cm.trova_ffmpeg(cfg.get("ffmpeg") or None)
            vecchio, nuovo, fatto = sm.aggiorna_sponsor(
                fcfg, meteo, video_sponsor, ffmpeg,
                (lambda k: avanzamento(0.8 + 0.2 * k)) if avanzamento else None, annulla,
                server=rap["server"])
            rap["sponsor"] = {"vecchio": vecchio, "nuovo": nuovo, "aggiornato": fatto}
            if fatto:
                registra(tipo="sponsor aggiornato", edizione=edizione, vecchio=vecchio, nuovo=nuovo)
        except sm.Annullato:
            raise
        except ERRORI_RETE + (RuntimeError,) as e:
            log.error("Sponsor non aggiornato: %s", e)
            rap["sponsor_errore"] = str(e)
    if avanzamento:
        avanzamento(1.0)
    return rap


def consegna(file, cartella, avanzamento=None, annulla=None):
    """Copia nella cartella di destinazione. Finché la copia non è finita il file si chiama .part:
    il Dalet non vede mai un file a metà. Un file con lo stesso nome non viene mai sovrascritto."""
    file, cartella = Path(file), percorso(cartella)
    if not cartella.is_dir():
        raise RuntimeError("La cartella di destinazione non è raggiungibile:\n{}".format(cartella))
    size = file.stat().st_size
    if not size:
        raise RuntimeError("Il file da inviare è vuoto: {}".format(file))
    if shutil.disk_usage(cartella).free < size * 1.05:
        raise RuntimeError("Nella cartella di destinazione non c'è abbastanza spazio")
    dest = cm.unique_path(cartella / file.name)
    tmp = dest.with_name(dest.name + ".part")
    fatto = 0
    try:
        with open(file, "rb") as src, open(tmp, "wb") as dst:
            while True:
                if annulla and annulla():
                    raise cm.Annullato()
                blocco = src.read(8 * 1024 * 1024)
                if not blocco:
                    break
                dst.write(blocco)
                fatto += len(blocco)
                if avanzamento:
                    avanzamento(fatto / size)
            dst.flush()
            os.fsync(dst.fileno())
        if tmp.stat().st_size != size:
            raise RuntimeError("La copia nella cartella di destinazione è incompleta")
        cm.sostituisci(tmp, dest, tentativi=6)
        # dopo il meteo (già intero), il .txt col suo nome: quello con cui è arrivato qui
        if cm.scrivi_nome(dest) is None:
            log.warning("Il meteo è stato consegnato, ma il .txt col nome no: %s", dest.with_suffix(".txt"))
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    log.info("Consegnato nella cartella di destinazione: %s", dest)
    return dest


RIPROVA_CREA_SECONDI = 60       # con «Automatico», dopo una creazione non riuscita si riprova (tre volte in tutto)
FIRMA = "Regia Meteo TGR · v1.0 - Francesco Loiudice"   # in fondo alla finestra
NON_ARRIVATO = "Non è ancora arrivato"   # in alto, quando sul server il meteo non c'è: niente altro
NON_SI_SCRIVE = "Arrivato, ma non riesco a scriverlo sul disco"
RIPROVA_INVIO_SECONDI = 30      # se la cartella di destinazione non risponde, in automatico si riprova ogni 30 s...
RIPROVA_INVIO_MINIMO = 10 * 60  # ...per almeno 10 minuti, o fino all'ora limite se è più tardi


def consegna_con_riprova(file, cartella, fino=None, avanzamento=None):
    """Come consegna(), ma se la cartella di destinazione non risponde (rete, macchina riavviata, copia
    interrotta) riprova ogni RIPROVA_INVIO_SECONDI fino all'ora `fino` (datetime) e comunque per
    almeno RIPROVA_INVIO_MINIMO secondi. Restituisce (destinazione, None) oppure (None, ultimo errore)."""
    scadenza = time.monotonic() + RIPROVA_INVIO_MINIMO
    if fino:
        scadenza = max(scadenza, time.monotonic() + (fino - datetime.datetime.now()).total_seconds())
    n = 0
    while True:
        n += 1
        try:
            return consegna(file, cartella, avanzamento), None
        except (OSError, RuntimeError) as e:
            errore = e
        if not Path(file).is_file():
            return None, errore  # il file da mandare non c'è più: riprovare non serve
        if time.monotonic() + RIPROVA_INVIO_SECONDI > scadenza:
            log.error("Invio non riuscito dopo %d tentativi: %s", n, errore)
            return None, errore
        log.warning("Invio non riuscito (tentativo %d): %s · riprovo tra %d secondi",
                    n, errore, RIPROVA_INVIO_SECONDI)
        time.sleep(RIPROVA_INVIO_SECONDI)


# --- Senza finestra --------------------------------------------------------------------

SIMBOLI = {OK: "✓", AVVISO: "!", ATTESA: "…", MANCA: "✗"}


def stampa_esito(es):
    print("Meteo edizione {}{}".format(es.edizione, " · " + es.data_meteo if es.data_meteo else ""))
    for v in es.voci:
        print("  {} {:<30} {}".format(SIMBOLI[v.stato], v.nome, v.testo))
    print("PRONTO PER CREARE" if es.pronto else "NON ANCORA PRONTO")


def cmd_automatico(cfg, edizione, fino=None, forza_invio=False):
    """Aspetta i dati, crea, controlla e invia. Codici di uscita:
    0 inviato (o già inviato oggi), 2 dati non arrivati in tempo, 3 creato ma da controllare,
    4 creato ma la cartella di destinazione non ha risposto nemmeno riprovando, 1 errore."""
    gia = invio_di_oggi(edizione)
    if gia and not forza_invio:
        es = controlla(cfg, edizione)
        log.info("Edizione %s già inviata oggi alle %s: niente da fare%s", edizione, gia["quando"][11:16],
                 "" if gia.get("impronta") == es.impronta else
                 " (i dati sono cambiati dopo l'invio: per mandare la nuova versione usa la regia o --di-nuovo)")
        return 0
    limite = None
    if fino:
        try:
            hh, mm = (int(x) for x in fino.strip().replace(".", ":").split(":"))
            limite = datetime.datetime.combine(datetime.date.today(), datetime.time(hh, mm))
        except ValueError:
            log.error("--fino %s: non è un'ora. Si scrive così: --fino 19:20", fino)
            return 1
    usa_ftp, ultimo_ftp, sponsor_errore = ftp_pronto(cfg), -1e9, ""
    ogni = max(15, float(sm.impostazioni(cfg).get("ogni_secondi") or 60))
    while True:
        if usa_ftp and time.monotonic() - ultimo_ftp >= ogni:
            ultimo_ftp = time.monotonic()
            try:
                st = guarda_server(cfg, edizione)
                if st["nuovi"]:
                    sponsor_errore = scarica(cfg, edizione)["sponsor_errore"] or sponsor_errore
                elif not st["pronto"]:
                    log.info("Server meteo: %s", st["testo"])
            except Occupato:
                log.info("Server meteo: aspetto, un'altra Regia Meteo sta già lavorando")
            except ERRORI_RETE as e:
                log.warning("Server meteo: %s", e)
            except Exception:  # noqa: BLE001 - un guasto qui non deve far perdere l'edizione: si riprova
                if not limite:
                    raise
                log.exception("Server meteo: errore imprevisto, riprovo")
        try:
            es = controlla(cfg, edizione)
        except Exception:  # noqa: BLE001 - es. il disco dei dati che sparisce per un attimo
            if not limite:
                raise
            log.exception("Controllo dei dati non riuscito, riprovo")
            es = None
        if es and es.pronto:
            break
        if limite and datetime.datetime.now() >= limite:
            problemi = ["{}: {}".format(v.nome, v.testo) for v in es.problemi()] if es else \
                ["il controllo dei dati non riesce: guarda regia_meteo.log"]
            log.error("Alle %s i dati non sono completi: %s", fino, "; ".join(problemi))
            registra(tipo="dati non arrivati", edizione=edizione, problemi=problemi)
            return 2
        if not limite:
            stampa_esito(es)
            return 2
        time.sleep(15)
    if not cfg.get("dalet"):
        log.error("Cartella di destinazione non impostata: sceglila nella regia («Impostazioni») o imposta 'dalet' in %s",
                  CONFIG.name)
        return 1
    blocco = Blocco()
    if not blocco.aspetta(ATTESA_BLOCCO):
        log.error("Dopo %d minuti %s", ATTESA_BLOCCO // 60, TESTO_OCCUPATO.split(":")[0] + ": rinuncio")
        registra(tipo="errore", edizione=edizione, errore="un'altra Regia Meteo è rimasta al lavoro troppo a lungo")
        return 1
    try:
        return _crea_e_invia(cfg, edizione, es, limite, sponsor_errore, forza_invio)
    finally:
        blocco.lascia()


ATTESA_BLOCCO = 20 * 60  # quanto il «Meteo automatico» aspetta un'altra Regia Meteo che sta creando o inviando


def _crea_e_invia(cfg, edizione, es, limite, sponsor_errore, forza_invio):
    gia = invio_di_oggi(edizione)
    if gia and not forza_invio:  # mentre si aspettava l'ha inviato la finestra (o un altro «Meteo automatico»)
        log.info("Edizione %s inviata nel frattempo alle %s: niente da fare", edizione, gia["quando"][11:16])
        return 0
    if not es.dalet_ok:  # si crea lo stesso: l'invio poi riprova finché la cartella non risponde
        log.warning("Cartella di destinazione non raggiungibile adesso: creo il meteo e riprovo l'invio")
    try:
        res = crea_file(cfg, edizione)
    except (RuntimeError, OSError) as e:  # un secondo tentativo: spesso è un disco di rete che torna subito
        log.warning("Creazione non riuscita (%s): riprovo tra 20 secondi", e)
        time.sleep(20)
        res = crea_file(cfg, edizione)
    if sponsor_errore:
        res["problemi"].append("sponsor non aggiornato: " + sponsor_errore)
    if res["mancanti"] or res["problemi"]:
        log.error("Meteo creato ma NON inviato, va controllato: %s",
                  "; ".join(res["problemi"] + ["segnaposto: " + m for m in res["mancanti"]]))
        registra(tipo="da controllare", edizione=edizione, file=str(res["file"]), impronta=es.impronta,
                 problemi=res["problemi"], mancanti=res["mancanti"])
        return 3
    dest, errore = consegna_con_riprova(res["file"], cfg["dalet"], limite)
    if not dest:
        registra(tipo="destinazione non risponde", modo="automatico", edizione=edizione, file=str(res["file"]),
                 impronta=es.impronta, problemi=[str(errore)])
        log.error("Meteo creato ma NON inviato: la cartella di destinazione non risponde. Il file è in %s",
                  res["file"])
        return 4
    registra(tipo="inviato", modo="automatico", edizione=edizione, file=str(res["file"]), dalet=str(dest),
             impronta=es.impronta, data=res["data"])
    return 0


# --- Finestra per l'operatore ----------------------------------------------------------

def open_path(path, select=False):
    path = str(path)
    if WINDOWS:
        if select:
            # Esplora risorse resta aperto anche quando si chiude la regia
            (pm.avvia_libero if pm is not None else subprocess.Popen)(["explorer", "/select,", path])
        else:
            os.startfile(path)
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", path] if select else ["open", path])
    else:
        subprocess.Popen(["xdg-open", os.path.dirname(path) if select else path])


def run_gui(cfg):
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
    from tkinter import font as tkfont

    GREEN, RED, ORANGE, BLUE, GREY = "#188038", "#d93025", "#e37400", "#1a73e8", "#5f6368"
    COLORI = {OK: GREEN, AVVISO: ORANGE, ATTESA: BLUE, MANCA: RED}

    class BigButton(tk.Label):
        """Pulsante grande colorato (tk.Button su macOS ignora i colori); ignora i doppi clic."""

        def __init__(self, master, command, **kw):
            super().__init__(master, pady=16, **kw)
            self.command, self.enabled, self.last = command, True, 0
            self.bind("<Button-1>", self._click)

        def look(self, text, bg, enabled=True):
            self.enabled = enabled
            self.config(text=text, bg=bg if enabled else "#bdc1c6", fg="white",
                        cursor="hand2" if enabled else "arrow")

        def _click(self, _e):
            now = time.monotonic()
            if self.enabled and now - self.last > 1.5:
                self.last = now
                self.command()

    class App:
        def __init__(self, root):
            self.root = root
            self.q = queue.Queue()
            self.edizione = tk.IntVar(value=edizione_del_momento())
            self.auto = tk.BooleanVar(value=bool(cfg.get("automatico")))
            self.esito = None
            self.controllo_in_corso = False
            self.ultimo_controllo = 0
            self.lavoro = None          # None, "creazione", "invio"
            self.annulla = threading.Event()
            self.avanz = 0.0
            self.resto = None           # secondi che mancano alla fine della creazione (stima)
            self.risultato = None       # meteo creato e non ancora inviato
            self.impronta_risultato = ""
            self.inviato = invio_di_oggi(self.edizione.get())
            self.visto_invio = (self.inviato or {}).get("quando")  # l'ultimo invio del registro già considerato
            self.errore = versioni_diverse() or AVVISO_IMPOSTAZIONI
            self.riprova = None         # in automatico: invio al Dalet non riuscito, da ritentare {"alle", "n"}
            self.crea_falliti = 0       # in automatico: creazioni non riuscite di fila
            self.riprova_crea = None    # in automatico: creazione da ritentare {"alle", "msg"}
            self.auto_dopo = 0.0        # in automatico: non fare niente prima di questo momento
            self.filo = None            # il lavoro in corso (creazione, invio, download)
            self.player = None          # il player aperto (player_meteo.Player)
            self.approvato = None       # il file che l'operatore ha approvato dal player
            self.ultimo_guasto = -1e9
            self.ed_lavoro = self.edizione.get()
            self.ftp = None             # ultimo stato del server meteo
            self.ftp_in_corso = False
            self.scarico_ko = None      # l'ultimo download non è riuscito {"edizione", "disco"}: non è «non arrivato»
            self.ftp_ultimo = -1e9
            self.fase = ""              # che cosa sta facendo il client mentre lo si comanda
            self.solo_controllo = False  # il client è aperto solo per guardare se il meteo è arrivato
            self.cl_stato = None        # l'ultima risposta del client {"edizione", "testo", "alle", pronto/uguali/errore}
            self.cl_ultimo = None       # quando lo si è aperto da soli l'ultima volta (None = mai)
            self.cl_falliti = 0         # volte di fila che non si è lasciato comandare
            self.spia = None            # la spia accanto all'orologio (spia_meteo.Spia), se c'è
            self.spia_stato = None      # (colore, chiave, edizione) messo l'ultima volta sulla spia
            self.nascosta = False       # chiusa con la X: lavora in background, c'è solo la spia
            self.spia_detto = False     # già spiegato che con la X resta attiva
            self.build()
            self.avvia_spia()
            root.protocol("WM_DELETE_WINDOW", self.on_close)
            root.after(100, self.tick)

        # Costruzione

        def build(self):
            r = self.root
            r.title("Regia Meteo · versione " + VERSIONE)
            r.minsize(900, 0)
            fam = tkfont.nametofont("TkDefaultFont").actual("family")
            self.f_big, self.f_mid = (fam, 22, "bold"), (fam, 13)
            self.f_bold, self.f_small = (fam, 13, "bold"), (fam, 11)

            self.banner = tk.Label(r, font=self.f_big, fg="white", bg=GREY, pady=12)
            self.banner.pack(fill="x")
            self.sub = tk.Label(r, font=self.f_mid, pady=6, wraplength=860)
            self.sub.pack(fill="x")
            self.fg = self.sub.cget("fg")  # colore del testo del sistema

            body = ttk.Frame(r, padding=(16, 2, 16, 12))
            body.pack(fill="both", expand=True)

            top = ttk.Frame(body)
            top.pack(fill="x", pady=(0, 8))
            tk.Label(top, text="Edizione:", font=self.f_mid).pack(side="left")
            for ed, txt in ((14, "ore 14:00"), (19, "ore 19:30")):
                ttk.Radiobutton(top, text=txt, value=ed, variable=self.edizione,
                                command=self.on_edizione).pack(side="left", padx=(10, 0))
            ttk.Checkbutton(top, text="Automatico: quando i dati sono completi crea e invia da solo",
                            variable=self.auto, command=self.on_auto).pack(side="right")

            box = ttk.LabelFrame(body, text=" Dati del giorno ", padding=10)
            box.pack(fill="x")
            box.columnconfigure(2, weight=1)
            self.righe = {}
            for i, nome in enumerate(["Server meteo", "Previsione (icone)", "Temperature", "Voce speaker",
                                      "Icone animate",
                                      "Sigla, sponsor, musica, barra", "Configurazione", "Cartella di destinazione"]):
                dot = tk.Label(box, text="●", font=self.f_bold, fg=GREY)
                dot.grid(row=i, column=0, sticky="w")
                tk.Label(box, text=nome, font=self.f_bold, anchor="w").grid(row=i, column=1, sticky="w",
                                                                            padx=(6, 14))
                txt = tk.Label(box, text="…", font=self.f_mid, anchor="w", justify="left", wraplength=560)
                txt.grid(row=i, column=2, sticky="w")
                self.righe[nome] = (dot, txt)
            row = ttk.Frame(box)
            row.grid(row=99, column=0, columnspan=3, sticky="w", pady=(8, 0))
            ttk.Button(row, text="Ricontrolla", command=self.ricontrolla).pack(side="left")
            # come «Aggiorna Meteo ore 14/19» di CubeNGMeteo Client: scarica subito, senza domande
            self.btn_scarica = ttk.Button(row, text="⬇ Scarica dal server", command=self.aggiorna_meteo)
            self.btn_scarica.pack(side="left", padx=(8, 0))
            ttk.Button(row, text="Server FTP…", command=self.impostazioni_ftp).pack(side="left", padx=(8, 0))
            ttk.Button(row, text="Elenco icone…", command=self.mostra_icone).pack(side="left", padx=(8, 0))
            ttk.Button(row, text="Dettagli…", command=self.mostra_dettagli).pack(side="left", padx=(8, 0))

            # File creato, cartelle e formato stanno dentro «Impostazioni», che si apre solo se serve
            self.barra_imp = ttk.Frame(body)
            self.barra_imp.pack(fill="x", pady=(8, 0))
            self.btn_imp = ttk.Button(self.barra_imp, text="⚙ Impostazioni ▸", command=self.mostra_impostazioni)
            self.btn_imp.pack(side="left")
            self.imp = ttk.Frame(body)
            self.imp_aperta = False

            prev = ttk.LabelFrame(self.imp, text=" File creato ", padding=10)
            prev.pack(fill="x", pady=(8, 0))
            row = ttk.Frame(prev)
            row.pack(fill="x")
            self.file_lbl = tk.Label(row, text="Nessun meteo creato", font=self.f_small, fg=GREY, anchor="w")
            self.file_lbl.pack(side="left", fill="x", expand=True)
            self.btn_play = ttk.Button(row, text="▶ Guarda e ascolta", command=self.guarda)
            self.btn_play.pack(side="right")
            self.btn_show = ttk.Button(row, text="Mostra il file", command=self.mostra_file)
            self.btn_show.pack(side="right", padx=(0, 8))

            sorg = ttk.LabelFrame(self.imp, text=" Cartella dei dati (quella che sulla rete è V:\\_SORGENTI\\METEO) ",
                                  padding=10)
            sorg.pack(fill="x", pady=(8, 0))
            self.dati_lbl = tk.Label(sorg, font=self.f_bold, anchor="w", justify="left", wraplength=640)
            self.dati_lbl.pack(side="left", fill="x", expand=True)
            self.btn_dati_v = ttk.Button(sorg, text="Usa la V:", command=self.dati_da_configurazione)
            self.btn_dati_v.pack(side="right")
            ttk.Button(sorg, text="Cambia…", command=self.scegli_dati).pack(side="right", padx=(0, 8))

            dal = ttk.LabelFrame(self.imp, text=" Cartella di destinazione ", padding=10)
            dal.pack(fill="x", pady=(8, 0))
            self.dalet_lbl = tk.Label(dal, font=self.f_bold, anchor="w", justify="left", wraplength=640)
            self.dalet_lbl.pack(side="left", fill="x", expand=True)
            ttk.Button(dal, text="Apri", command=self.apri_dalet).pack(side="right")
            ttk.Button(dal, text="Cambia…", command=self.scegli_dalet).pack(side="right", padx=(0, 8))

            fmt = ttk.LabelFrame(self.imp, text=" Formato del file ", padding=10)
            fmt.pack(fill="x", pady=(8, 0))
            self.formato_var = tk.StringVar(value=cm.PRESETS[cfg["formato"]]["nome"])
            self.cb_formato = ttk.Combobox(fmt, textvariable=self.formato_var, state="readonly", width=64,
                                           values=[p["nome"] for p in cm.PRESETS.values()], font=self.f_mid)
            self.cb_formato.pack(side="left", fill="x", expand=True)
            self.cb_formato.bind("<<ComboboxSelected>>", lambda e: self.scegli_formato())

            nom = ttk.LabelFrame(self.imp, text=" Nome del file ", padding=10)
            nom.pack(fill="x", pady=(8, 0))
            nome0, ed0, ora0, data0 = parti_da_modello(cfg.get("nome_file") or DEFAULT["nome_file"])
            self.nome_var = tk.StringVar(value=nome0)
            self.nome_ed = tk.BooleanVar(value=ed0)
            self.nome_ora = tk.BooleanVar(value=ora0)
            self.nome_data = tk.BooleanVar(value=data0)
            row = ttk.Frame(nom)
            row.pack(fill="x")
            ttk.Label(row, text="Nome").pack(side="left")
            ttk.Entry(row, textvariable=self.nome_var, width=18, font=self.f_mid).pack(side="left", padx=(6, 12))
            for testo, var in (("Edizione (14 / 19)", self.nome_ed), ("Orario (hhmm)", self.nome_ora),
                               ("Data (ggmmaaaa)", self.nome_data)):
                ttk.Checkbutton(row, text=testo, variable=var, command=self.scegli_nome).pack(side="left", padx=(0, 10))
            self.nome_esempio = tk.Label(nom, font=self.f_small, fg=GREY, anchor="w")
            self.nome_esempio.pack(fill="x", pady=(6, 0))
            self.nome_var.trace_add("write", lambda *a: self.scegli_nome())
            self.scegli_nome(salva=False)
            self.spia_var = tk.BooleanVar(value=bool(cfg.get("spia", True)))
            if sp is not None and sp.disponibile():
                ttk.Checkbutton(self.imp, text="Con la X resta attiva in background (spia accanto all'orologio "
                                "di Windows: rossa, gialla, verde; gialla e verde col numero dell'edizione)", variable=self.spia_var,
                                command=self.on_spia).pack(anchor="w", pady=(8, 0))

            self.btn = BigButton(body, self.azione, font=self.f_big)
            self.btn.pack(fill="x", pady=(12, 4))
            low = ttk.Frame(body)
            low.pack(fill="x")
            self.btn_ricrea = ttk.Button(low, text="Ricrea il meteo", command=self.ricrea)
            self.btn_ricrea.pack(side="right")
            self.storia = tk.Label(low, font=self.f_small, fg=GREY, anchor="w", justify="left")
            self.storia.pack(side="left", fill="x", expand=True)
            ttk.Separator(body, orient="horizontal").pack(fill="x", pady=(10, 4))
            self.firma = tk.Label(body, text=FIRMA, font=self.f_small, fg=GREY, anchor="center")
            self.firma.pack(fill="x")
            self.aggiorna()

        # Azioni

        def mostra_impostazioni(self, apri=None):
            """Apre o richiude la sezione «Impostazioni» (file creato, cartelle, formato)."""
            apri = (not self.imp_aperta) if apri is None else bool(apri)
            if apri == self.imp_aperta:
                return
            self.imp_aperta = apri
            if apri:
                self.imp.pack(fill="x", after=self.barra_imp)
            else:
                self.imp.pack_forget()
            self.btn_imp.config(text="⚙ Impostazioni " + ("▾" if apri else "▸"))

        def avvia_spia(self):
            """Fa comparire la spia accanto all'orologio (solo Windows, se non è stata tolta nelle impostazioni)."""
            if self.spia or sp is None or not cfg.get("spia", True) or not sp.disponibile():
                return
            try:
                spia = sp.Spia(lambda parola: self.q.put(("spia", parola)))
                if spia.avvia():
                    self.spia, self.spia_stato = spia, None
                    spia.metti("grigia", "Regia Meteo · controllo i dati…")
            except Exception:  # noqa: BLE001 - senza spia la regia funziona come prima
                log.exception("Spia non partita")

        def ferma_spia(self):
            spia, self.spia = self.spia, None
            if spia:
                try:
                    spia.chiudi()
                except Exception:  # noqa: BLE001
                    log.exception("Spia non chiusa")

        def on_spia(self):
            cfg["spia"] = bool(self.spia_var.get())
            save_config(cfg)
            if cfg["spia"]:
                self.avvia_spia()
                self.aggiorna()
            else:
                self.ferma_spia()

        def nascondi(self):
            """La X: la finestra sparisce, la regia continua a lavorare e resta la spia."""
            self.root.withdraw()
            self.nascosta = True
            if not self.spia_detto:
                self.spia_detto = True
                self.spia.avvisa("Regia Meteo resta attiva", "Continua a lavorare da qui. Un clic sulla spia la "
                                 "riapre. Per chiuderla davvero: tasto destro sulla spia, poi Esci.")

        def mostra(self):
            """Riporta la finestra davanti a tutto (clic sulla spia, sull'avviso, o «Regia Meteo.bat» riaperto)."""
            self.nascosta = False
            r = self.root
            r.deiconify()
            r.lift()
            try:
                r.attributes("-topmost", True)   # Windows non porta davanti una finestra di un programma in background
                r.after(300, lambda: r.attributes("-topmost", False))
                r.focus_force()
            except Exception:  # noqa: BLE001
                pass

        def stato_spia(self):
            """(colore, chiave, testo, avvisare) per la spia, oppure None se per ora resta com'è.
            Rossa: non è ancora arrivato, o c'è un problema. Gialla: è arrivato e si sta lavorando, o tocca
            all'operatore. Verde: è nella cartella di destinazione."""
            es, auto = self.esito, self.auto.get()
            if self.lavoro == "scarico":
                # premuto «Scarica» quando il meteo non c'è: non è un arrivo, la spia resta com'è
                if self.scarico_ko:  # sta riprovando un download già fallito: la spia resta rossa
                    return None
                return ("gialla", "scarico", "È arrivato: lo sto scaricando", False) if self.da_scaricare() else None
            if self.lavoro == "creazione":
                return "gialla", "creazione", "Lo sto creando", False
            if self.lavoro == "invio":
                return "gialla", "invio", "Lo sto inviando", False
            if auto and not self.errore and not self.inviato and time.monotonic() < self.auto_dopo:
                return None
            if self.errore:
                if self.errore == NON_ARRIVATO:
                    return "rossa", "non_arrivato", NON_ARRIVATO, False
                return "rossa", "errore:" + self.errore[:60], "Attenzione: " + self.errore.replace("\n", " "), True
            if self.risultato:
                res = self.risultato
                if self.risultato_vecchio():
                    return "gialla", "dati_cambiati", "Sono arrivati dati nuovi: il meteo va ricreato", True
                if res["problemi"] or res["mancanti"]:
                    return "gialla", "da_controllare", "Creato, ma da controllare: apri la Regia Meteo", True
                if auto and (self.riprova or (es and not es.dalet_ok)):
                    return "gialla", "aspetto_destinazione", "Pronto, ma la cartella di destinazione non risponde", True
                if auto:
                    return "gialla", "invio", "Pronto: lo invio", False
                return "gialla", "da_approvare", "Pronto: apri la Regia Meteo per controllarlo e inviarlo", True
            if self.inviato:
                return "verde", "inviato", "È nella cartella di destinazione (dalle {})".format(
                    self.inviato["quando"][11:16]), True
            if self.manca_progetto():
                return "rossa", "progetto", "Manca il progetto Aston: apri la Regia Meteo", True
            if not es:
                return None
            g = self.guasto()
            if g and (self.scarico_ko or not es.pronto):
                return "rossa", "guasto:" + g[0], g[1], g[2]
            if self.da_scaricare():
                return ("gialla", "arrivato", "È arrivato: lo scarico", False) if auto else (
                    "gialla", "arrivato", "È arrivato: apri la Regia Meteo per scaricarlo e crearlo", True)
            if es.pronto:
                return ("gialla", "arrivato", "È arrivato: lo creo", False) if auto else (
                    "gialla", "arrivato", "È arrivato: apri la Regia Meteo per crearlo", True)
            return "rossa", "non_arrivato", NON_ARRIVATO, False

        def aggiorna_spia(self):
            """Colore e scritta della spia; un avviso di Windows quando cambia colore o quando tocca
            all'operatore (non mentre sta usando la finestra, e mai per «non è ancora arrivato»)."""
            spia = self.spia
            if not spia or not spia.attiva:
                return
            st = self.stato_spia()
            if st is None:
                return
            colore, chiave, testo, avvisare = st
            ed = "ore 14:00" if self.edizione.get() == 14 else "ore 19:30"
            nuovo, prima = (colore, chiave, ed), self.spia_stato
            if nuovo == prima:
                return
            self.spia_stato = nuovo
            # gialla e verde con scritto 14 o 19: si vede di quale edizione è il meteo
            icona = sp.nome_icona(colore, self.edizione.get()) if hasattr(sp, "nome_icona") else colore
            spia.metti(icona, "Regia Meteo · {} · {}".format(ed, testo))
            if prima is None or chiave == "non_arrivato":
                return
            try:
                davanti = not self.nascosta and self.root.focus_displayof() is not None
            except Exception:  # noqa: BLE001
                davanti = False
            if (colore != prima[0] or avvisare) and not davanti:
                spia.avvisa("Meteo " + ed, testo, "attenzione" if colore == "rossa" else "")

        def on_edizione(self):
            if self.lavoro:
                self.edizione.set(self.ed_lavoro)  # durante un lavoro l'edizione non cambia
                return
            self.risultato, self.esito, self.errore = None, None, versioni_diverse()
            self.riprova, self.riprova_crea, self.crea_falliti, self.auto_dopo = None, None, 0, 0.0
            self.ftp, self.ftp_ultimo = None, -1e9
            self.cl_stato, self.scarico_ko = None, None
            self.inviato = invio_di_oggi(self.edizione.get())
            self.visto_invio = (self.inviato or {}).get("quando")
            self.ricontrolla()

        def on_auto(self):
            cfg["automatico"] = bool(self.auto.get())
            save_config(cfg)
            self.aggiorna()

        def ricontrolla(self):
            self.ultimo_controllo = 0
            self.ftp_ultimo = -1e9

        def ftp_attivo(self):
            return ftp_pronto(cfg)

        def client(self):
            """Dov'è il CubeNGMeteo Client con cui scaricare, o None (si scarica direttamente dal server FTP)."""
            return client_da_usare(cfg)

        def guasto(self):
            """Quando non è vero che «non è ancora arrivato»: il server non risponde (non si sa se è arrivato)
            o il download non riesce. (scritta grande, scritta corta, avvisare l'operatore) oppure None."""
            ed = self.edizione.get()
            if not self.ftp_attivo() or self.client():
                return None
            k, f = self.scarico_ko, self.ftp
            if k and k["edizione"] == ed:
                return ("ARRIVATO, MA NON SI SCRIVE SUL DISCO", NON_SI_SCRIVE, True) if k["disco"] else (
                    "DOWNLOAD NON RIUSCITO", "Il download non riesce", True)
            if f and f.get("edizione") == ed and f.get("errore"):
                return "IL SERVER METEO NON RISPONDE", "Il server meteo non risponde: non so se è arrivato", False
            return None

        def da_scaricare(self):
            """Sul server ci sono dati che non sono ancora sul disco?"""
            f, c = self.ftp, self.cl_stato
            if c and c.get("pronto") and c.get("edizione") == self.edizione.get() and self.client():
                return True  # lo ha visto il client
            return bool(self.ftp_attivo() and f and f.get("edizione") == self.edizione.get()
                        and f.get("pronto") and f.get("nuovi"))

        def serve_il_client(self):
            """È il momento di aprire il client da soli per vedere se è arrivato il meteo? Una volta quando si
            apre la regia e poi, con «Automatico», ogni tot minuti, finché i dati di oggi non sono sul disco."""
            exe = self.client()
            es, ed = self.esito, self.edizione.get()
            if (not exe or self.errore or self.cl_falliti >= 2 or not es or es.edizione != ed
                    or ed != edizione_del_momento() or es.pronto or self.inviato or self.risultato
                    or self.manca_progetto()):
                return False
            f = self.ftp
            if self.ftp_attivo() and (not f or f.get("edizione") != ed):
                return False  # prima la risposta del controllo diretto del server
            if f and f.get("edizione") == ed and f.get("pronto"):
                return False  # il meteo lo ha già visto il controllo diretto
            try:
                ogni = 60 * float((cfg.get("client") or {}).get("ogni_minuti", 5) or 0)
            except (TypeError, ValueError):
                ogni = 300.0
            if self.cl_ultimo is not None and (not self.auto.get() or ogni <= 0
                                               or time.monotonic() - self.cl_ultimo < ogni):
                return False
            if not self.libero():
                return False
            self.cl_ultimo = time.monotonic()
            return True

        def scegli_dati(self):
            """La cartella dei dati al posto di V:\\_SORGENTI\\METEO (per esempio su un altro PC)."""
            if self.lavoro:
                return
            d = filedialog.askdirectory(
                title="Cartella dei dati del meteo: quella con dentro LOMBARDIA e Simboli",
                initialdir=cfg.get("sorgenti") or str(BASE.parent))
            if not d:
                return
            try:
                prog = progetto(cartella_progetto(cfg))
            except Exception as e:  # noqa: BLE001
                messagebox.showerror("Regia Meteo", "Prima serve il progetto Aston, che dice come si chiamano "
                                     "i file dei dati:\n\n{}".format(e))
                return
            trovata = cm.normalizza_dati(d, cm._config_relativa(prog))
            if not trovata:
                messagebox.showerror(
                    "Regia Meteo", "Qui non trovo i dati del meteo:\n\n{}\n\nScegli la cartella che sulla rete è "
                    "V:\\_SORGENTI\\METEO: quella con dentro LOMBARDIA (con ConfigMETEO.txt) e Simboli. "
                    "Va bene anche scegliere LOMBARDIA.".format(cm.perche_non_dati(d, prog)))
                return
            cfg["sorgenti"] = str(trovata)
            save_config(cfg)
            _dati_cercati.clear()
            self.esito = None
            self.ricontrolla()
            self.aggiorna()

        def dati_da_configurazione(self):
            """Torna ai percorsi scritti in ConfigMETEO.txt (V:\\...)."""
            if self.lavoro or not cfg.get("sorgenti"):
                return
            if not messagebox.askyesno(
                    "Regia Meteo", "Tornare ai percorsi scritti in ConfigMETEO.txt (V:\\...)?\n\n"
                    "Se su questo PC la V: non c'è, il programma cercherà da solo una copia dei dati."):
                return
            cfg["sorgenti"] = ""
            save_config(cfg)
            _dati_cercati.clear()
            self.esito = None
            self.ricontrolla()
            self.aggiorna()

        def scegli_dalet(self):
            d = filedialog.askdirectory(title="Cartella di destinazione",
                                        initialdir=cfg.get("dalet") or str(Path.home()))
            if d:
                cfg["dalet"] = d
                save_config(cfg)
                self.ricontrolla()
                self.aggiorna()

        def scegli_formato(self):
            nome = self.formato_var.get()
            k = next((k for k, p in cm.PRESETS.items() if p["nome"] == nome), None)
            if self.lavoro or not k or k == cfg["formato"]:
                self.formato_var.set(cm.PRESETS[cfg["formato"]]["nome"])
                return
            if not messagebox.askyesno(
                    "Regia Meteo", "Da adesso il meteo si crea in:\n\n{}\n\nVale anche per l'automatico. "
                    "Chi riceve il file deve accettare questo formato. Va bene?".format(nome), icon="question"):
                self.formato_var.set(cm.PRESETS[cfg["formato"]]["nome"])
                return
            cfg["formato"] = k
            save_config(cfg)
            log.info("Formato del file: %s (%s)", nome, k)
            if self.risultato:  # il meteo già creato è nel formato di prima: va ricreato
                self.risultato = None
            self.aggiorna()

        def scegli_nome(self, salva=True):
            """«Nome del file»: nome, edizione, orario e data, in quest'ordine, separati da _."""
            modello = modello_da_parti(self.nome_var.get(), self.nome_ed.get(), self.nome_ora.get(),
                                       self.nome_data.get())
            esempio = nome_meteo(modello, self.edizione.get(), cfg["formato"])
            self.nome_esempio.config(text="Il prossimo meteo si chiamerà così: {}  (orario e data: quando si "
                                          "crea)".format(esempio))
            if salva and modello != cfg.get("nome_file"):
                cfg["nome_file"] = modello
                save_config(cfg)
                log.info("Nome del file: %s", modello)

        def apri_dalet(self):
            if cfg.get("dalet") and percorso(cfg["dalet"]).is_dir():
                open_path(percorso(cfg["dalet"]))

        def guarda(self):
            self.apri_player()

        def apri_player(self):
            """Il player interno, con i livelli audio. Se il file è il meteo da approvare,
            nel player c'è anche il pulsante per approvarlo e inviarlo."""
            f = self.file_corrente()
            if not f:
                return
            if self.player and not self.player.chiuso:
                if Path(self.player.path) == Path(f):
                    self.player.w.deiconify()
                    self.player.w.lift()
                    self.player.w.focus_set()
                    return
                self.player.chiudi()
            if pl is None:
                open_path(f)
                return
            res = self.risultato
            da_approvare = bool(res and Path(res["file"]) == Path(f) and not self.risultato_vecchio()
                                and not self.lavoro)
            avvisi = (res["problemi"] + ["al posto di {} c'è un riquadro grigio".format(Path(m).name)
                                         for m in res["mancanti"]]) if da_approvare else []
            try:
                ritardo = float(cfg["ritardo_audio_ms"]) / 1000 if cfg.get("ritardo_audio_ms") not in (None, "") \
                    else None
            except (TypeError, ValueError):
                ritardo = None
            try:
                self.player = pl.apri(
                    self.root, cm.trova_ffmpeg(cfg.get("ffmpeg") or None), f,
                    approva=(lambda: self.approva_da_player(f)) if da_approvare else None,
                    testo_approva="✓  INVIA COMUNQUE" if avvisi else "✓  APPROVA E INVIA",
                    colore_approva=ORANGE if avvisi else GREEN, avvisi=avvisi, apri_fuori=open_path,
                    ritardo_audio=ritardo, alla_chiusura=self.player_chiuso)
            except Exception as e:  # noqa: BLE001
                log.exception("Player non aperto")
                if messagebox.askyesno("Regia Meteo", "Il player non riesce ad aprire il file:\n\n{}\n\n"
                                       "Aprirlo con il player del sistema?".format(e), icon="warning"):
                    open_path(f)

        def player_chiuso(self, p):
            if self.player is p:
                self.player = None

        def approva_da_player(self, f):
            """Il pulsante verde del player. True = inviato (il player si chiude)."""
            res = self.risultato
            dove = {"parent": self.player.w} if self.player and not self.player.chiuso else {}
            if self.lavoro or not res or Path(res["file"]) != Path(f) or self.risultato_vecchio():
                messagebox.showwarning("Regia Meteo", "Mentre guardavi, il meteo è cambiato (ricreato, già inviato "
                                       "o arrivati dati nuovi): questo file non lo invio. Guarda la Regia Meteo.",
                                       **dove)
                return False
            if (res["problemi"] or res["mancanti"]) and not messagebox.askyesno(
                    "Regia Meteo", "Nel meteo creato c'è qualcosa che non va:\n\n{}\n\n"
                    "Inviarlo comunque?".format("\n".join(
                        ["• " + x for x in res["problemi"]] +
                        ["• riquadro grigio al posto di " + Path(m).name for m in res["mancanti"]])),
                    icon="warning", **dove):
                return False
            self.approvato = res["file"]
            self.invia("operatore")
            return True

        def si_invia_subito(self):
            """Il pulsante grande invia senza aprire il player: il meteo è già stato approvato
            (si riprova un invio non riuscito) oppure l'ha creato l'automatico e aspetta il Dalet."""
            res, es = self.risultato, self.esito
            if not res:
                return False
            if self.approvato == res["file"]:
                return True
            return bool(self.auto.get() and not res["problemi"] and not res["mancanti"]
                        and (self.riprova or (es and not es.dalet_ok)))

        def mostra_file(self):
            if self.file_corrente():
                open_path(self.file_corrente(), select=True)

        def file_corrente(self):
            if self.risultato:
                return self.risultato["file"]
            if self.inviato and Path(self.inviato.get("file", "")).is_file():
                return Path(self.inviato["file"])
            return None

        def manca_progetto(self):
            return bool(self.esito and any(v.nome == "Progetto Aston" and v.stato == MANCA
                                           for v in self.esito.voci))

        def scegli_progetto(self):
            d = filedialog.askdirectory(title="Cartella del progetto Aston METEO LOMBARDIA (quella con deploy.ldr)",
                                        initialdir=str(BASE.parent))
            if not d:
                return
            trovato = normalizza_progetto(d)
            if not trovato:
                messagebox.showerror("Regia Meteo", "Qui non trovo il progetto Aston:\n\n{}\n\n"
                                     "Scegli la cartella METEO LOMBARDIA (va bene anche la cartella deploy che "
                                     "c'è dentro, o la cartella che la contiene).".format(
                                         cm.perche_non_progetto(d, BASE)))
                return
            _cercato.clear()
            cfg["progetto"] = str(trovato)
            save_config(cfg)
            try:  # la cartella è giusta: se il progetto non si legge, lo si dice subito e si dice perché
                progetto(trovato)
            except Exception as e:  # noqa: BLE001
                log.exception("Progetto Aston non leggibile: %s", trovato)
                messagebox.showerror("Regia Meteo", "La cartella è giusta, deploy.ldr c'è:\n\n{}\n\n"
                                     "ma il progetto non si legge:\n\n{}".format(
                                         trovato, spiega_errore_progetto(trovato, e)))
            self.esito = None
            self.ricontrolla()
            self.aggiorna()

        def azione(self):
            if self.manca_progetto() and not self.lavoro:
                self.scegli_progetto()
                return
            if self.lavoro in ("creazione", "scarico"):
                if messagebox.askyesno("Regia Meteo", "Annullare {}?".format(
                        "la creazione del meteo" if self.lavoro == "creazione" else "il download")):
                    self.annulla.set()
            elif self.lavoro:
                return
            elif self.risultato and not self.risultato_vecchio():
                if self.si_invia_subito():
                    self.invia("operatore")
                else:
                    self.apri_player()  # si approva dal player, dopo averlo guardato e ascoltato
            elif (self.ftp_attivo() or self.client()) and (
                    self.da_scaricare() or not (self.esito and self.esito.pronto)):
                self.scarica("operatore", poi_crea=True)  # un clic: scarica, controlla e crea
            else:
                self.crea("operatore")

        def ricrea(self):
            if self.lavoro:
                return
            if self.inviato and not messagebox.askyesno(
                    "Regia Meteo", "Il meteo di questa edizione è già stato inviato alle {}.\n\n"
                    "Crearlo di nuovo? Dopo potrai inviare la nuova versione.".format(self.inviato["quando"][11:16])):
                return
            if self.da_scaricare():
                self.scarica("operatore", poi_crea=True, forza=True)
            else:
                self.crea("operatore", forza=True)

        def aggiorna_meteo(self):
            """Il pulsante «Scarica dal server»: fa quello che fa «Aggiorna Meteo ore 14/19» del client.
            Scarica subito voce, icone e temperature dell'edizione scelta (e lo sponsor, se è cambiato),
            anche se sul server manca il segnale di fine invio: lo decide l'operatore premendo."""
            self.scarica("operatore", senza_segnale=True)

        def scarica(self, modo, poi_crea=False, forza=False, senza_segnale=False, solo_controllo=False):
            if self.lavoro:
                return
            exe = self.client()  # modo "finestra": a scaricare è CubeNGMeteo Client
            # modo "interno": tutto da dentro, il client non si apre (salvo "riserva": true nelle impostazioni)
            riserva = client_di_riserva(cfg) if modo == "operatore" else None
            if not exe and not self.ftp_attivo():
                self.impostazioni_ftp()
                return
            self.lavoro, self.avanz, self.errore = "scarico", 0.0, ""
            self.fase, self.solo_controllo = ("apro CubeNGMeteo Client…" if exe else ""), bool(exe and solo_controllo)
            ed = self.ed_lavoro = self.edizione.get()
            self.annulla.clear()

            def col_client(perche):
                log.warning("Direttamente non scarico (%s): lo chiedo a CubeNGMeteo Client", perche)
                self.q.put(("fase", "direttamente non lo trovo: lo chiedo a CubeNGMeteo Client…"))
                try:
                    rap = scarica(cfg, ed, None, self.annulla.is_set, client=riserva,
                                  fase=lambda t: self.q.put(("fase", t)))
                    if rap["esito"] != "scaricato":
                        self.q.put(("client_no", (rap, modo, poi_crea, forza)))
                    else:
                        self.q.put(("scaricato", (rap, controlla(cfg, ed), modo, poi_crea, forza)))
                except sm.Annullato:
                    self.q.put(("annullato", "Download annullato"))
                except Exception as e:  # noqa: BLE001
                    log.warning("Nemmeno col client: %s", e)
                    self.q.put(("client_fallito", (str(e), modo)))

            def lavoro():
                try:
                    rap = scarica(cfg, ed, lambda k: self.q.put(("avanz", k)), self.annulla.is_set,
                                  senza_segnale=senza_segnale, client=exe, solo_controllo=solo_controllo,
                                  fase=lambda t: self.q.put(("fase", t)))
                    if rap.get("client") and rap["esito"] != "scaricato":
                        self.q.put(("client_no", (rap, modo, poi_crea, forza)))
                    else:
                        self.q.put(("scaricato", (rap, controlla(cfg, ed), modo, poi_crea, forza)))
                except sm.Annullato:
                    self.q.put(("annullato", "Download annullato"))
                except sm.SenzaSegnale as e:
                    if modo == "operatore" and e.si_puo:
                        self.q.put(("senza_segnale", (e, modo, poi_crea, forza)))
                    elif riserva:
                        col_client(str(e))
                    else:  # il server risponde, ma i file non ci sono tutti
                        log.warning("Non scaricato: %s", e)
                        self.q.put(("scarico_fallito", (str(e), modo, poi_crea, forza, True, e.sul_server)))
                except Exception as e:  # noqa: BLE001
                    log.warning("Download non riuscito: %s", e)
                    if exe:
                        self.q.put(("client_fallito", (str(e), modo)))
                    elif riserva:
                        col_client(str(e))
                    else:
                        self.q.put(("scarico_fallito", (str(e), modo, poi_crea, forza, False, "")))
            self.filo = threading.Thread(target=lavoro, daemon=True)
            self.filo.start()
            self.aggiorna()

        def impostazioni_ftp(self):
            fc = sm.impostazioni(cfg)
            w = tk.Toplevel(self.root)
            w.title("Server meteo")
            w.transient(self.root)
            w.resizable(False, False)
            frm = ttk.Frame(w, padding=16)
            frm.pack(fill="both", expand=True)
            campi, r = {}, 0
            # --- come scaricare: facendolo fare a CubeNGMeteo Client, oppure direttamente dal server
            c0 = cfg.get("client") or {}
            si_puo = cl is not None and cl.usabile()
            trovato = cl.trova(c0.get("exe") or "", BASE) if cl else None
            modo_v = tk.StringVar(value=modo_voluto(cfg) or modo_scarico(cfg))
            tk.Label(frm, text="Come scaricare il meteo", font=self.f_bold).grid(
                row=r, column=0, columnspan=2, sticky="w")
            ttk.Radiobutton(frm, value="interno", variable=modo_v, state="normal" if cl else "disabled",
                            text="Tutto dentro la regia: non apre il client (server e accessi li legge dal client)"
                            ).grid(row=r + 1, column=0, columnspan=2, sticky="w")
            ttk.Radiobutton(frm, value="finestra", variable=modo_v, state="normal" if si_puo else "disabled",
                            text="Di emergenza: apre il client, gli preme «Aggiorna Meteo» e lo richiude"
                                 + ("" if si_puo else " (solo su Windows)")).grid(
                row=r + 2, column=0, columnspan=2, sticky="w")
            ttk.Radiobutton(frm, value="manuale", variable=modo_v,
                            text="Con utente e password scritti qui sotto").grid(
                row=r + 3, column=0, columnspan=2, sticky="w")
            r += 4
            tk.Label(frm, text="Dov'è il client", font=self.f_mid).grid(row=r, column=0, sticky="w", padx=(0, 12),
                                                                       pady=2)
            riga_exe = ttk.Frame(frm)
            riga_exe.grid(row=r, column=1, sticky="we", pady=2)
            campi["client.exe"] = tk.StringVar(value=str(trovato or c0.get("exe") or ""))
            ttk.Entry(riga_exe, textvariable=campi["client.exe"], width=22).pack(side="left", fill="x", expand=True)

            def sfoglia():
                scelto = filedialog.askopenfilename(
                    parent=w, title="Dov'è CubeNGMeteo Client.exe", filetypes=[("Programmi", "*.exe")],
                    initialdir=str(Path(campi["client.exe"].get()).parent) if campi["client.exe"].get() else None)
                if scelto:
                    campi["client.exe"].set(scelto)
            ttk.Button(riga_exe, text="Sfoglia…", command=sfoglia).pack(side="left", padx=(6, 0))
            r += 1
            tk.Label(frm, text="Solo «aprendo il client»: con «Automatico» riaprilo ogni (minuti; 0 = mai)",
                     font=self.f_small, wraplength=300, justify="left").grid(row=r, column=0, sticky="w",
                                                                              padx=(0, 12), pady=2)
            campi["client.ogni"] = tk.StringVar(value="{:g}".format(float(c0.get("ogni_minuti", 5) or 0)))
            ttk.Entry(frm, textvariable=campi["client.ogni"], width=6).grid(row=r, column=1, sticky="w", pady=2)
            r += 1
            tk.Label(frm, text="Utente e password scritti a mano (servono solo con la terza scelta). La password "
                               "resta cifrata su questo PC.", font=self.f_small, fg=GREY, wraplength=440,
                     justify="left").grid(
                row=r, column=0, columnspan=2, sticky="w", pady=(12, 4))
            r += 1

            def riga(etichetta, valore, show=""):
                nonlocal r
                tk.Label(frm, text=etichetta, font=self.f_mid).grid(row=r, column=0, sticky="w", padx=(0, 12), pady=2)
                v = tk.StringVar(value=valore)
                ttk.Entry(frm, textvariable=v, width=30, show=show).grid(row=r, column=1, sticky="we", pady=2)
                r += 1
                return v
            campi["regione"] = riga("Regione (nome dei file)", fc["regione"])
            for nome, titolo in (("principale", "Server principale"), ("riserva", "Server di riserva")):
                tk.Label(frm, text=titolo, font=self.f_bold).grid(row=r, column=0, columnspan=2, sticky="w",
                                                                   pady=(10, 2))
                r += 1
                srv = fc[nome]
                try:
                    pw = sm.decifra(srv.get("password"))
                except sm.ErroreFTP:
                    pw = ""
                campi[nome + ".host"] = riga("Indirizzo", srv.get("host", ""))
                campi[nome + ".utente"] = riga("Utente", srv.get("utente", ""))
                campi[nome + ".password"] = riga("Password", pw, show="•")
            sponsor = tk.BooleanVar(value=bool(fc.get("sponsor", True)))
            ttk.Checkbutton(frm, text="Aggiorna anche lo sponsor quando cambia", variable=sponsor).grid(
                row=r, column=0, columnspan=2, sticky="w", pady=(10, 0))
            r += 1
            esito = tk.Label(frm, text="", font=self.f_small, wraplength=440, justify="left", anchor="w")
            esito.grid(row=r, column=0, columnspan=2, sticky="we", pady=(8, 0))
            r += 1

            def raccogli():
                nuovo = sm.impostazioni(cfg)
                nuovo["regione"] = campi["regione"].get().strip() or sm.DEFAULT_FTP["regione"]
                for nome in ("principale", "riserva"):
                    nuovo[nome] = dict(nuovo[nome], host=campi[nome + ".host"].get().strip(),
                                       utente=campi[nome + ".utente"].get().strip(),
                                       password=sm.cifra(campi[nome + ".password"].get()))
                nuovo["sponsor"] = bool(sponsor.get())
                return nuovo

            def prova():
                fc2, ed = raccogli(), self.edizione.get()
                if modo_v.get() == "interno":  # con gli accessi del client indicato qui
                    exe2 = cl.trova(campi["client.exe"].get().strip(), BASE) if cl else None
                    accessi = cl.accessi_del_client(exe2) if exe2 else None
                    if not accessi:
                        esito.config(text="Non trovo CubeNGMeteo Client.exe, o dentro non riesco a leggere gli "
                                          "accessi: indica dov'è il client.", fg=RED)
                        return
                    for nome in ("principale", "riserva"):
                        fc2[nome] = dict(fc2[nome], **accessi[nome])
                esito.config(text="Provo il collegamento…", fg=BLUE)

                def lavoro():
                    try:
                        st = sm.controlla_server(fc2, ed)
                        msg, col = "Collegato al server {}: {}.".format(st["server"], st["testo"]), GREEN
                        if st.get("motore") == "windows":
                            msg += (" Collegato col componente di Windows, quello del client: col collegamento "
                                    "della regia questo server non rispondeva.")
                        elif sm.powershell():  # la seconda strada: si prova anche quella, per sapere se c'è
                            try:
                                with sm.Server(fc2, solo=st["server"], motore="windows"):
                                    pass
                                msg += " Risponde anche col componente di Windows, quello del client."
                            except Exception as e:  # noqa: BLE001
                                log.warning("Prova del componente di Windows: %s", e)
                                msg += (" La seconda strada (il componente di Windows del client) qui non va: "
                                        "{}.".format(str(e)[:140]))
                    except Exception as e:  # noqa: BLE001
                        msg, col = "Non riesco a collegarmi: {}".format(e), RED
                    self.q.put(("chiama", lambda: esito.winfo_exists() and esito.config(text=msg, fg=col)))
                threading.Thread(target=lavoro, daemon=True).start()

            def salva():
                cfg["ftp"] = raccogli()
                try:
                    ogni = max(0.0, float(campi["client.ogni"].get().replace(",", ".")))
                except ValueError:
                    ogni = 5.0
                cfg["client"] = {"modo": modo_v.get(), "exe": campi["client.exe"].get().strip(),
                                 "ogni_minuti": ogni, "riserva": bool(c0.get("riserva"))}
                _CLIENT["quando"] = -1e9
                self.cl_stato, self.cl_falliti = None, 0
                save_config(cfg)
                self.ftp, self.scarico_ko = None, None
                self.ricontrolla()
                w.destroy()
                self.aggiorna()
            row = ttk.Frame(frm)
            row.grid(row=r, column=0, columnspan=2, sticky="we", pady=(12, 0))
            ttk.Button(row, text="Prova il collegamento", command=prova).pack(side="left")
            ttk.Button(row, text="Salva", command=salva).pack(side="right")
            ttk.Button(row, text="Annulla", command=w.destroy).pack(side="right", padx=(0, 8))

        def crea(self, modo, forza=False):
            es = self.esito
            if modo == "operatore" and es and not es.pronto and not forza:
                elenco = "\n".join("• {}: {}".format(v.nome, v.testo) for v in es.problemi())
                if not messagebox.askyesno("Regia Meteo", "Non è ancora arrivato tutto:\n\n{}\n\n"
                                           "Creare comunque il meteo? Al posto di quello che manca "
                                           "comparirà un riquadro grigio.".format(elenco), icon="warning"):
                    return
            self.lavoro, self.avanz, self.errore = "creazione", 0.0, ""
            self.ed_lavoro = self.edizione.get()
            self.annulla.clear()
            ed, impronta = self.edizione.get(), es.impronta if es else ""
            self.resto = None

            def passo(k, fatti=0.0, vel=0.0):
                # vel = secondi di meteo fatti per secondo: da qui quanto manca
                resto = (fatti / k - fatti) / vel if k > 0.05 and vel > 0 else None
                self.q.put(("avanz", (k, resto)))

            def lavoro():
                try:
                    with Blocco():  # non insieme a un'altra Regia Meteo o al «Meteo automatico» pianificato
                        gia = invio_di_oggi(ed) if modo == "automatico" else None
                        if gia:  # l'ha appena inviato un altro: l'automatico non lo rifà
                            self.q.put(("gia_inviato", gia))
                            return
                        registra(tipo="creazione", modo=modo, edizione=ed, impronta=impronta)
                        res = crea_file(cfg, ed, passo, self.annulla.is_set)
                    self.q.put(("creato", (res, impronta, modo)))
                except Occupato as e:
                    self.q.put(("occupato", (modo, str(e))))
                except cm.Annullato:
                    self.q.put(("annullato", None))
                except Exception as e:  # noqa: BLE001 - qualsiasi errore va mostrato all'operatore
                    log.exception("Creazione fallita")
                    self.q.put(("crea_fallita", (modo, "Creazione non riuscita: {}".format(e))))
            self.filo = threading.Thread(target=lavoro, daemon=True)
            self.filo.start()
            self.aggiorna()

        def invia(self, modo):
            if not cfg.get("dalet"):
                self.scegli_dalet()
                if not cfg.get("dalet"):
                    return
            res = self.risultato
            self.lavoro, self.avanz, self.errore = "invio", 0.0, ""
            ed = self.ed_lavoro = self.edizione.get()
            impronta = self.impronta_risultato
            self.annulla.clear()

            def lavoro():
                try:
                    with Blocco():
                        gia = invio_di_oggi(ed) if modo == "automatico" else None
                        if gia:
                            self.q.put(("gia_inviato", gia))
                            return
                        dest = consegna(res["file"], cfg["dalet"], lambda k: self.q.put(("avanz", k)),
                                        self.annulla.is_set)
                        ev = dict(tipo="inviato", modo=modo, edizione=ed, file=str(res["file"]), dalet=str(dest),
                                  impronta=impronta, data=res["data"],
                                  quando=datetime.datetime.now().isoformat(timespec="seconds"))
                        registra(**ev)
                    self.q.put(("inviato", ev))
                except Occupato as e:
                    self.q.put(("occupato", (modo, str(e))))
                except cm.Annullato:
                    self.q.put(("annullato", "Invio annullato"))
                except Exception as e:  # noqa: BLE001
                    log.exception("Invio fallito")
                    self.q.put(("invio_fallito", (modo, "Invio non riuscito: {}".format(e))))
            self.filo = threading.Thread(target=lavoro, daemon=True)
            self.filo.start()
            self.aggiorna()

        def mostra_icone(self):
            try:
                inv = inventario_icone(cfg, self.edizione.get())
            except Exception as e:  # noqa: BLE001
                messagebox.showerror("Regia Meteo", str(e))
                return
            testo = ["Cartella Simboli: {}".format(inv["cartella"])]
            if not inv["raggiungibile"]:
                testo.append("LA CARTELLA NON È RAGGIUNGIBILE")
            testo.append("\nIl progetto può mostrare {} icone; nella cartella ne mancano {}:".format(
                len(inv["progetto"]), len(inv["mancanti"])))
            testo += ["   {}.mkv".format(n) for n in inv["mancanti"]] or ["   (nessuna)"]
            if inv["in_piu"]:
                testo.append("\nFile nella cartella che il progetto non usa:")
                testo += ["   {}.mkv".format(n) for n in inv["in_piu"]]
            self.finestra_testo("Icone", "\n".join(testo))

        def mostra_dettagli(self):
            if not self.esito:
                return
            righe = []
            for v in self.esito.voci:
                righe.append("{} {}: {}".format(SIMBOLI[v.stato], v.nome, v.testo))
                if v.dettaglio:
                    righe += ["     " + x for x in v.dettaglio.splitlines()]
            if self.risultato:
                righe.append("\nFile creato: {}".format(self.risultato["file"]))
                righe += ["   problema: " + p for p in self.risultato["problemi"]]
                righe += ["   segnaposto al posto di: " + m for m in self.risultato["mancanti"]]
            self.finestra_testo("Dettagli", "\n".join(righe))

        def finestra_testo(self, titolo, testo):
            w = tk.Toplevel(self.root)
            w.title(titolo)
            t = tk.Text(w, width=90, height=24, font=self.f_small, wrap="word")
            t.insert("1.0", testo)
            t.config(state="disabled")
            t.pack(fill="both", expand=True, padx=8, pady=8)
            row = ttk.Frame(w)
            row.pack(fill="x", padx=8, pady=(0, 8))

            def copia():
                w.clipboard_clear()
                w.clipboard_append(testo)
            ttk.Button(row, text="Copia", command=copia).pack(side="left")
            ttk.Button(row, text="Chiudi", command=w.destroy).pack(side="right")

        # Ciclo

        def risultato_vecchio(self):
            return bool(self.risultato and self.esito and self.esito.impronta
                        and self.esito.impronta != self.impronta_risultato)

        def tick(self):
            """Ogni 200 ms. Qualsiasi errore qui dentro resta nel log e non ferma il giro: se si fermasse,
            la finestra resterebbe aperta ma senza più controllare, creare o inviare niente."""
            try:
                self.giro()
            except Exception:  # noqa: BLE001
                if time.monotonic() - self.ultimo_guasto > 60:
                    self.ultimo_guasto = time.monotonic()
                    log.exception("Errore nella finestra (vado avanti)")
                    try:
                        self.banner.config(text="ERRORE NEL PROGRAMMA", bg=RED)
                        self.sub.config(text="Qualcosa non ha funzionato (i dettagli sono in regia_meteo.log). "
                                        "Se resta così chiudi e riapri la Regia Meteo.", fg=RED)
                    except Exception:  # noqa: BLE001
                        pass
            finally:
                try:
                    self.root.after(200, self.tick)
                except Exception:  # noqa: BLE001 - la finestra è stata chiusa
                    pass

        def giro(self):
            while True:
                try:
                    msg = self.q.get_nowait()
                except queue.Empty:
                    break
                try:
                    self.gestisci(*msg)
                except Exception:  # noqa: BLE001 - l'errore va a tick(); qui si evita che i controlli restino fermi
                    if msg[0] in ("esito", "esito_errore"):
                        self.controllo_in_corso = False
                    elif msg[0] == "ftp":
                        self.ftp_in_corso = False
                    raise
            if (not self.controllo_in_corso and self.lavoro not in ("creazione", "scarico")
                    and time.monotonic() - self.ultimo_controllo > 5):
                self.controllo_in_corso = True
                self.ultimo_controllo = time.monotonic()
                ed = self.edizione.get()

                def controllo():
                    try:
                        # anche il registro: un invio fatto da un'altra Regia Meteo o dal «Meteo automatico»
                        self.q.put(("registro", (ed, invio_di_oggi(ed))))
                        self.q.put(("esito", controlla(cfg, ed)))
                    except Exception as e:  # noqa: BLE001
                        log.exception("Controllo fallito")
                        self.q.put(("esito_errore", str(e)))
                threading.Thread(target=controllo, daemon=True).start()
            ogni = max(15.0, float(sm.impostazioni(cfg).get("ogni_secondi") or 60))
            if (self.ftp_attivo() and not self.ftp_in_corso and self.lavoro != "scarico"
                    and time.monotonic() - self.ftp_ultimo > ogni):
                self.ftp_in_corso = True
                self.ftp_ultimo = time.monotonic()
                ed = self.edizione.get()

                def server():
                    try:
                        st = guarda_server(cfg, ed)
                    except Exception as e:  # noqa: BLE001
                        st = {"errore": str(e)}
                    st["edizione"] = ed
                    self.q.put(("ftp", st))
                threading.Thread(target=server, daemon=True).start()
            if (self.nascosta and not self.auto.get() and not self.lavoro and not self.risultato
                    and self.edizione.get() != edizione_del_momento()):
                # in background nessuno sceglie l'edizione: alle 16 si passa da sola a quella delle 19:30
                self.edizione.set(edizione_del_momento())
                self.on_edizione()
            if not self.lavoro and self.serve_il_client():
                # con «Automatico» il client scarica; altrimenti guarda soltanto se il meteo è arrivato
                self.scarica("automatico", solo_controllo=not self.auto.get())
            if self.auto.get() and not self.lavoro:
                self.automatico()

        def automatico(self):
            ed = edizione_del_momento()
            if ed != self.edizione.get():
                self.edizione.set(ed)
                self.on_edizione()
                return
            if time.monotonic() < self.auto_dopo:
                return  # un'altra Regia Meteo sta lavorando: si riguarda tra poco
            rc = self.riprova_crea
            if rc and self.errore == rc["msg"] and time.monotonic() >= rc["alle"]:
                self.errore, self.riprova_crea = "", None  # creazione non riuscita poco fa: un altro tentativo
            es = self.esito
            if not es or es.edizione != ed or self.errore:
                return
            if self.inviato:
                return  # una volta inviato, un nuovo invio lo decide l'operatore
            if self.da_scaricare():
                if self.libero():
                    self.scarica("automatico")  # poi il controllo vede i dati nuovi e crea
                return
            if self.risultato and not self.risultato_vecchio():
                if self.riprova and time.monotonic() < self.riprova["alle"]:
                    return  # l'ultimo invio non è riuscito: si riprova tra poco
                if (not self.risultato["problemi"] and not self.risultato["mancanti"] and es.dalet_ok
                        and self.libero()):
                    self.invia("automatico")
                return  # se c'è qualcosa da controllare l'automatico si ferma
            if es.pronto and self.libero():
                self.crea("automatico")

        def libero(self):
            """In automatico, prima di cominciare: False se un'altra Regia Meteo (o il «Meteo automatico»
            pianificato) sta già scaricando, creando o inviando. Si riguarda tra 10 secondi."""
            prova = Blocco()
            if prova.prendi():
                prova.lascia()
                return True
            self.auto_dopo = time.monotonic() + 10
            self.aggiorna()
            return False

        def gestisci(self, tipo, val):
            if tipo == "spia":  # un clic sulla spia, sull'avviso, sul suo menu (o «Regia Meteo.bat» riaperto)
                self.mostra()
                if val == "esci":
                    self.root.after(50, self.esci)
                return
            if tipo == "esito":
                self.controllo_in_corso = False
                if val.edizione == self.edizione.get():
                    self.esito = val
                if self.errore.startswith(ERRORE_CONTROLLO):
                    self.errore = ""  # il controllo è tornato a funzionare
            elif tipo == "esito_errore":
                self.controllo_in_corso = False
                if not self.errore or self.errore.startswith(ERRORE_CONTROLLO):
                    self.errore = ERRORE_CONTROLLO + val
            elif tipo == "registro":
                ed, inv = val
                if ed == self.edizione.get() and not self.lavoro:
                    if inv and inv.get("quando") != self.visto_invio:
                        # l'ha inviato qualcun altro (un'altra Regia Meteo, il «Meteo automatico»)
                        self.visto_invio = inv.get("quando")
                        self.inviato = inv
                    elif not inv and self.inviato and str(self.inviato.get("quando", ""))[:10] != \
                            datetime.date.today().isoformat():
                        self.inviato, self.visto_invio = None, None  # era l'invio di ieri
            elif tipo == "gia_inviato":
                self.lavoro, self.inviato, self.visto_invio = None, val, val.get("quando")
            elif tipo == "occupato":
                modo, msg = val
                self.lavoro = None
                if modo == "automatico":
                    self.auto_dopo = time.monotonic() + 15
                else:
                    self.errore = msg
            elif tipo == "crea_fallita":
                modo, msg = val
                self.lavoro = None
                self.crea_falliti += 1
                if modo == "automatico" and self.auto.get() and self.crea_falliti < 3:
                    msg += "\nCon «Automatico» riprovo da solo tra un minuto (tentativo {} di 3).".format(
                        self.crea_falliti)
                    self.riprova_crea = {"alle": time.monotonic() + RIPROVA_CREA_SECONDI, "msg": msg}
                self.errore = msg
            elif tipo == "avanz":
                self.avanz, self.resto = val if isinstance(val, tuple) else (val, None)
            elif tipo == "fase":
                self.fase = val
            elif tipo == "client_no":  # il client ha risposto, ma non ha scaricato dati nuovi
                rap, modo, poi_crea, forza = val
                self.lavoro, self.cl_falliti = None, 0
                self.cl_stato = {"edizione": self.ed_lavoro, "testo": rap["testo"],
                                 "pronto": rap["esito"] == "pronto", "uguali": rap["esito"] == "uguali",
                                 "alle": datetime.datetime.now().strftime("%H:%M")}
                if modo == "operatore":
                    if poi_crea and rap["esito"] == "uguali":
                        self.crea(modo, forza=forza)  # i dati sul disco sono già quelli del server
                        return
                    if poi_crea:
                        self.gestisci("scarico_fallito", (rap["testo"], modo, poi_crea, forza, True, ""))
                        return
                    self.errore = "Niente di nuovo: " + rap["testo"] if rap["esito"] == "uguali" else NON_ARRIVATO
            elif tipo == "client_fallito":  # il client non si è lasciato comandare
                msg, modo = val
                self.lavoro = None
                self.cl_falliti += 1
                self.cl_stato = {"edizione": self.ed_lavoro, "errore": msg,
                                 "alle": datetime.datetime.now().strftime("%H:%M")}
                if modo == "operatore":
                    self.errore = "CubeNGMeteo Client: " + msg
                elif self.cl_falliti >= 2:
                    self.errore = ("CubeNGMeteo Client non si lascia comandare ({}). Scarica il meteo col client "
                                   "a mano, oppure in «Server FTP…» scegli il download diretto.".format(msg))
            elif tipo == "creato":
                res, impronta, modo = val
                self.lavoro, self.risultato, self.impronta_risultato = None, res, impronta
                self.inviato, self.riprova = None, None
                self.crea_falliti, self.riprova_crea = 0, None
                registra(tipo="creato", modo=modo, edizione=self.edizione.get(), file=str(res["file"]),
                         problemi=res["problemi"], mancanti=res["mancanti"])
                self.ricontrolla()
            elif tipo == "annullato":
                self.lavoro = None
                self.errore = val or "Creazione annullata"
            elif tipo == "chiama":
                val()
            elif tipo == "ftp":
                self.ftp_in_corso = False
                if val.get("edizione") == self.edizione.get():
                    self.ftp = val
            elif tipo == "scaricato":
                rap, es, modo, poi_crea, forza = val
                self.lavoro, self.scarico_ko = None, None
                if es.edizione == self.edizione.get():
                    self.esito = es
                self.ftp = dict(pronto=True, nuovi=False, edizione=self.ed_lavoro, server=rap["server"],
                                scaricati_alle=datetime.datetime.now().strftime("%H:%M"),
                                testo="dati delle {} pronti sul server {}".format(self.ed_lavoro, rap["server"]))
                quando = sm.quando_scritti(rap.get("file_del")) or "di data sconosciuta"
                if rap.get("client"):
                    self.cl_stato, self.cl_falliti = None, 0
                    self.ftp.update(manuale=True, col_client=True,
                                    testo="meteo delle {} scaricato con CubeNGMeteo Client alle {}".format(
                                        self.ed_lavoro, self.ftp["scaricati_alle"]))
                    if rap.get("avvisi"):
                        self.errore = "Il client ha scaricato il meteo, ma ha anche detto: " + "; ".join(rap["avvisi"])
                elif modo == "operatore" and not poi_crea:  # «Scarica dal server»: risponde come il client
                    self.ftp.update(manuale=True, testo="download meteo ore {} completato alle {} dal server {}".format(
                        self.ed_lavoro, self.ftp["scaricati_alle"], rap["server"]))
                    if rap.get("senza_segnale"):
                        self.ftp.update(senza_segnale=True, testo=self.ftp["testo"] + " · sul server manca ancora "
                                        "il segnale di fine invio: i file sono " + quando)
                elif rap.get("senza_segnale"):
                    self.ftp.update(senza_segnale=True, testo="dati delle {} scaricati senza il segnale di fine "
                                    "invio (i file sono {})".format(self.ed_lavoro, quando))
                self.ftp_ultimo = time.monotonic()
                sp = rap.get("sponsor") or {}
                if rap.get("sponsor_errore"):
                    self.errore = "Sponsor NON aggiornato: " + rap["sponsor_errore"]
                elif sp.get("aggiornato"):
                    self.ftp["testo"] += " · sponsor nuovo: " + sp["nuovo"]
                if poi_crea and not self.errore:
                    self.crea(modo, forza=forza)
                    return
            elif tipo == "senza_segnale":
                e, modo, poi_crea, forza = val
                self.lavoro = None
                self.ftp_ultimo = time.monotonic()
                self.aggiorna()  # dietro la domanda la finestra non deve più dire «scarico…»
                testo = str(e)
                if messagebox.askyesno(
                        "Regia Meteo", "{}.\n\nI file che ci sono adesso sul server sono {}: potrebbero essere "
                        "di un altro giorno o di un invio non ancora finito.\n\nScaricarli lo stesso? Prendono "
                        "il posto di quelli che ci sono sul disco.".format(
                            testo[:1].upper() + testo[1:], sm.quando_scritti(e.file_del) or "di data sconosciuta"),
                        icon="warning"):
                    self.scarica(modo, poi_crea, forza, senza_segnale=True)
                    return
            elif tipo == "scarico_fallito":
                msg, modo, poi_crea, forza, raggiunto, sul_server = val
                disco = msg.startswith("i dati sono arrivati")  # sm.NonSiScrive: il server ha risposto
                self.lavoro = None
                self.ftp = ({"pronto": False, "nuovi": False, "testo": msg, "edizione": self.ed_lavoro}
                            if raggiunto else {"errore": msg, "edizione": self.ed_lavoro, "scarico": True})
                # non è «non è ancora arrivato»: resta scritto finché un download non riesce
                self.scarico_ko = None if raggiunto else {"edizione": self.ed_lavoro, "disco": disco}
                self.ftp_ultimo = time.monotonic()  # in automatico si riprova al prossimo giro
                if modo == "operatore":
                    es = self.esito
                    probl = "\n".join("• {}: {}".format(v.nome, v.testo) for v in es.problemi()) if es else ""
                    if poi_crea and es and messagebox.askyesno(
                            "Regia Meteo", "{}\n\nCreare il meteo con i dati che ci sono "
                            "già sul disco?{}".format(
                                "Il meteo non è ancora arrivato." if raggiunto else
                                msg[:1].upper() + msg[1:] + "." if disco else "Non scarico dal server:\n\n" + msg,
                                "\n\nAttenzione, sul disco:\n" + probl if probl else ""),
                            icon="warning" if probl else "question"):
                        self.crea(modo, forza=True)
                        return
                    # il perché per esteso resta nella riga «Server meteo» e in regia_meteo.log
                    self.errore = (NON_ARRIVATO if raggiunto else NON_SI_SCRIVE if disco
                                   else "Download non riuscito: " + msg)
            elif tipo == "inviato":
                self.lavoro, self.inviato, self.visto_invio = None, val, val.get("quando")
                self.risultato, self.riprova = None, None
            elif tipo == "invio_fallito":
                modo, msg = val
                self.lavoro = None
                res = self.risultato
                if self.auto.get() and res and not res["problemi"] and not res["mancanti"]:
                    # con «Automatico» non ci si ferma: il meteo resta pronto e l'invio si ritenta
                    n = (self.riprova or {}).get("n", 0) + 1
                    if n == 1:
                        registra(tipo="destinazione non risponde", modo=modo, edizione=self.edizione.get(),
                                 file=str(self.risultato["file"]) if self.risultato else "", problemi=[msg])
                    self.riprova = {"alle": time.monotonic() + RIPROVA_INVIO_SECONDI, "n": n, "msg": msg}
                    self.ultimo_controllo = 0  # ricontrolla subito la cartella di destinazione
                else:
                    self.errore = msg
            elif tipo == "errore":
                self.lavoro, self.errore = None, val
            self.aggiorna()

        def riga_server(self):
            """(colore, testo) della riga Server meteo."""
            ed, exe, f = self.edizione.get(), self.client(), self.ftp
            if self.lavoro == "scarico":
                return BLUE, self.fase or "scarico i dati… {:.0f}%".format(100 * self.avanz)
            if modo_voluto(cfg) in ("interno", "finestra") and cl is not None and not _client(cfg)[0]:
                return ORANGE, "CubeNGMeteo Client.exe non trovato: indica dov'è in «Server FTP…»"
            c = self.cl_stato if ((exe or client_di_riserva(cfg)) and self.cl_stato
                                  and self.cl_stato.get("edizione") == ed) else None
            if not self.ftp_attivo():
                if not exe:
                    return ORANGE, "utente e password non impostati: premi «Server FTP…» (oppure scarica col client)"
                if f and f.get("edizione") == ed and f.get("col_client"):
                    return GREEN, f["testo"]
                return self.riga_client(c) if c else (
                    GREY, "si scarica con CubeNGMeteo Client: premi «Scarica dal server»")
            if not f or f.get("edizione") != ed:
                return GREY, "controllo il server…"
            if f.get("errore"):
                return self.riga_client(c) if c else (
                    RED, ("download non riuscito: " if f.get("scarico") else "non raggiungibile: ") + f["errore"])
            if not f.get("pronto") and f.get("col_client") and f.get("scaricati_alle"):
                return GREEN, "scaricati con CubeNGMeteo Client alle {} · il controllo diretto del server dice: {}".format(
                    f["scaricati_alle"], f["testo"])
            if not f.get("pronto") and c:
                col, testo = self.riga_client(c)
                return col, "{} · il controllo diretto del server dice: {}".format(testo, f["testo"])
            alle = "" if f.get("manuale") else " · scaricati alle " + (f.get("scaricati_alle") or "?")
            if f.get("senza_segnale"):
                return ORANGE, f["testo"] + alle
            if not f.get("pronto"):
                gia = " · già scaricati alle " + f["scaricati_alle"] if f.get("scaricati_alle") else ""
                return BLUE, "{}{} · ricontrollo ogni minuto".format(f["testo"], gia)
            if f.get("nuovi"):
                if self.inviato:
                    return ORANGE, "sul server ci sono dati nuovi dopo l'invio: «Ricrea il meteo» li scarica"
                return BLUE, "{} · {}".format(f["testo"], "li scarico" if self.auto.get() else "da scaricare")
            return GREEN, f["testo"] + alle

        def riga_client(self, c):
            """(colore, testo) della riga Server meteo con l'ultima risposta del client."""
            if c.get("errore"):
                return RED, "CubeNGMeteo Client alle {}: {}".format(c["alle"], c["errore"])
            if c.get("pronto"):
                return BLUE, "alle {} {} · {}".format(c["alle"], c["testo"], "lo scarico" if self.auto.get()
                                                     else "premi «Scarica dal server»")
            if c.get("uguali"):
                return ORANGE, "alle {} {}".format(c["alle"], c["testo"])
            try:
                ogni = float((cfg.get("client") or {}).get("ogni_minuti", 5) or 0)
            except (TypeError, ValueError):
                ogni = 5.0
            poi = " · riprovo ogni {:g} minuti".format(ogni) if self.auto.get() and ogni > 0 else ""
            return BLUE, "alle {} {}{}".format(c["alle"], c["testo"], poi)

        def aggiorna(self):
            es = self.esito
            col, testo = self.riga_server()
            self.righe["Server meteo"][0].config(fg=col)
            self.righe["Server meteo"][1].config(text=testo)
            for nome, (dot, txt) in self.righe.items():
                if nome == "Server meteo":
                    continue
                v = next((x for x in es.voci if x.nome == nome), None) if es else None
                if v:
                    dot.config(fg=COLORI[v.stato])
                    txt.config(text=v.testo)
                else:
                    dot.config(fg=GREY)
                    txt.config(text="…" if not es else "—")
            cartella, come, radice = es.dati if es else (None, "", "")
            radice = (radice or "V:\\_SORGENTI\\METEO\\").rstrip("\\")
            if self.manca_progetto() or not es:
                testo, col = cfg.get("sorgenti") or "…", self.fg
            elif come == "scelta":
                testo, col = "{}   (scelta qui)".format(cartella), self.fg
            elif come == "trovata":
                testo, col = "{}   (trovata da sola: {} su questo PC non c'è)".format(cartella, radice), self.fg
            elif come == "manca":
                testo, col = "{} su questo PC non c'è e non trovo una copia dei dati: sceglila con «Cambia…»".format(
                    radice), RED
                if not getattr(self, "imp_avvisata", False):
                    self.imp_avvisata = True
                    self.mostra_impostazioni(True)
            else:
                testo, col = "{}   (quella scritta in ConfigMETEO.txt)".format(radice), self.fg
            self.dati_lbl.config(text=testo, fg=col)
            self.btn_dati_v.config(state="normal" if cfg.get("sorgenti") and not self.lavoro else "disabled")
            self.dalet_lbl.config(text=cfg.get("dalet") or "Non ancora scelta",
                                  fg=self.fg if cfg.get("dalet") else RED)
            ed = self.edizione.get()
            titolo = "METEO · EDIZIONE {}".format("14:00" if ed == 14 else "19:30")
            data = es.data_meteo if es and es.data_meteo else ""
            auto = self.auto.get()
            scarica_prima = bool(self.ftp_attivo() or self.client()) and (
                self.da_scaricare() or not (es and es.pronto))
            crea_txt = "⬇ ▶  SCARICA E CREA IL METEO" if scarica_prima else "▶  CREA IL METEO"

            if self.lavoro == "scarico" and self.fase:
                self.banner.config(text="GUARDO SE È ARRIVATO IL METEO…" if self.solo_controllo
                                   else "SCARICO CON CUBENGMETEO CLIENT…", bg=BLUE)
                self.sub.config(text="{} — {} (non toccare la finestra del client: si chiude da sola)".format(
                    titolo, self.fase), fg=BLUE)
                self.btn.look("■  ANNULLA", RED)
            elif self.lavoro == "scarico":
                self.banner.config(text="SCARICO I DATI DAL SERVER · {:.0f}%".format(100 * self.avanz), bg=BLUE)
                self.sub.config(text="{} — poi il meteo si crea da solo.".format(titolo), fg=BLUE)
                self.btn.look("■  ANNULLA", RED)
            elif self.lavoro == "creazione":
                self.banner.config(text="CREAZIONE IN CORSO · {:.0f}%".format(100 * self.avanz), bg=BLUE)
                self.sub.config(text="Il meteo si sta creando" + (
                    " · mancano circa {:.0f} s".format(self.resto) if self.resto is not None else "…"), fg=BLUE)
                self.btn.look("■  ANNULLA", RED)
            elif self.lavoro == "invio":
                self.banner.config(text="INVIO IN CORSO · {:.0f}%".format(100 * self.avanz), bg=BLUE)
                self.sub.config(text="Copia nella cartella di destinazione…", fg=BLUE)
                self.btn.look("Invio in corso…", GREY, enabled=False)
            elif auto and not self.errore and not self.inviato and time.monotonic() < self.auto_dopo:
                self.banner.config(text="ASPETTO · UN'ALTRA REGIA METEO STA LAVORANDO", bg=GREY)
                self.sub.config(text="{} — un'altra Regia Meteo (o il «Meteo automatico» pianificato) sta "
                                "creando o inviando il meteo: quando finisce guardo se è già stato inviato.".format(
                                    titolo), fg=GREY)
                self.btn.look(crea_txt, GREY)
            elif self.errore:
                self.banner.config(text="ATTENZIONE", bg=RED)
                self.sub.config(text=self.errore, fg=RED)
                if self.risultato and not self.risultato_vecchio():  # il pulsante rimanda il meteo già creato
                    if self.si_invia_subito():
                        self.btn.look("✓  RIPROVA L'INVIO", GREEN)
                    else:
                        self.btn.look("▶  CONTROLLA E INVIA…", GREEN)
                else:
                    self.btn.look(crea_txt, BLUE)
            elif self.risultato:
                res = self.risultato
                if self.risultato_vecchio():
                    self.banner.config(text="DATI CAMBIATI", bg=ORANGE)
                    self.sub.config(text="Dopo la creazione sono arrivati dati nuovi: ricrea il meteo.", fg=ORANGE)
                    self.btn.look("▶  RICREA IL METEO", BLUE)
                elif res["problemi"] or res["mancanti"]:
                    cosa = res["problemi"] + ["al posto di {} c'è un riquadro grigio".format(Path(m).name)
                                              for m in res["mancanti"]]
                    self.banner.config(text="DA CONTROLLARE", bg=ORANGE)
                    self.sub.config(text="Attenzione: " + "; ".join(cosa), fg=ORANGE)
                    self.btn.look("▶  CONTROLLA IL METEO…", ORANGE)
                elif auto and (self.riprova or (es and not es.dalet_ok)):
                    if not cfg.get("dalet"):
                        perche = "manca la cartella di destinazione: sceglila in «Impostazioni»"
                    else:
                        perche = "la cartella di destinazione non risponde: riprovo da solo ogni {} secondi".format(
                            RIPROVA_INVIO_SECONDI)
                        if self.riprova:
                            perche += " (tentativi non riusciti: {})".format(self.riprova["n"])
                    self.banner.config(text="METEO PRONTO · ASPETTO LA CARTELLA DI DESTINAZIONE", bg=ORANGE)
                    self.sub.config(text="{} — {}. Il file è in Meteo pronti.".format(res["data"], perche),
                                    fg=ORANGE)
                    self.btn.look("✓  INVIA ADESSO", GREEN)
                else:
                    self.banner.config(text="PRONTO DA APPROVARE", bg=ORANGE if not auto else BLUE)
                    self.sub.config(text="{} — premi il pulsante: guardi e ascolti il meteo e lo approvi "
                                    "dal player.".format(res["data"]), fg=ORANGE)
                    self.btn.look("▶  CONTROLLA E INVIA…", GREEN)
            elif self.inviato:
                quando = self.inviato["quando"][11:16]
                self.banner.config(text="✓ INVIATO ALLE {}".format(quando), bg=GREEN)
                self.sub.config(text="{} → {}".format(self.inviato.get("data", ""), self.inviato.get("dalet", "")),
                                fg=GREEN)
                self.btn.look("✓  Inviato", GREY, enabled=False)
            elif self.manca_progetto():
                v = next((x for x in es.voci if x.nome == "Progetto Aston"), None)
                motivo = (v.testo if v.testo.startswith("deploy") else v.testo[:1].upper() + v.testo[1:]) if v \
                    else "Non la trovo"
                if v and v.testo.startswith("deploy.ldr c'è"):  # la cartella è giusta, il problema è un altro
                    self.banner.config(text="PROGETTO ASTON ILLEGGIBILE", bg=RED)
                    self.sub.config(text=motivo + ". Sistemato questo, premi «Ricontrolla».", fg=RED)
                else:
                    self.banner.config(text="MANCA IL PROGETTO ASTON", bg=RED)
                    self.sub.config(text=motivo + ". Premi il pulsante e scegli la cartella METEO LOMBARDIA "
                                    "(va bene anche la cartella deploy che c'è dentro).", fg=RED)
                self.btn.look("📂  SCEGLI LA CARTELLA DEL PROGETTO…", BLUE)
            elif not es:
                self.banner.config(text="CONTROLLO I DATI…", bg=GREY)
                self.sub.config(text=titolo, fg=GREY)
                self.btn.look(crea_txt, GREY, enabled=False)
            elif self.da_scaricare():
                self.banner.config(text="DATI NUOVI SUL SERVER" + (" · SCARICO E CREO" if auto else ""), bg=BLUE)
                self.sub.config(text="{} — un clic: scarica, controlla e crea il meteo.".format(titolo), fg=BLUE)
                self.btn.look(crea_txt, BLUE)
            elif es.pronto:
                self.banner.config(text="DATI PRONTI" + (" · CREO IN AUTOMATICO" if auto else ""), bg=BLUE)
                self.sub.config(text="{} — {}".format(titolo, data), fg=BLUE)
                self.btn.look(crea_txt, BLUE)
            else:
                cosa = ", ".join(v.nome.lower() for v in es.problemi())
                f = self.ftp or {}
                if self.ftp_attivo() and f.get("edizione") == ed and f.get("testo") and not f.get("pronto"):
                    cosa = NON_ARRIVATO[:1].lower() + NON_ARRIVATO[1:]
                else:
                    cosa = "manca: " + cosa
                g = self.guasto()
                if g:
                    self.banner.config(text=g[0], bg=RED)
                    self.sub.config(text="{} — {}".format(titolo, g[1][:1].lower() + g[1][1:]), fg=RED)
                else:
                    self.banner.config(text="IN ATTESA DEI DATI", bg=GREY)
                    self.sub.config(text="{} — {}".format(titolo, cosa), fg=GREY)
                self.btn.look("⬇ ▶  SCARICA E CREA…" if scarica_prima else "▶  CREA COMUNQUE…", GREY)

            f = self.file_corrente()
            self.file_lbl.config(text=str(f) if f else "Nessun meteo creato")
            stato = "normal" if f else "disabled"
            self.btn_play.config(state=stato)
            self.btn_show.config(state=stato)
            self.btn_ricrea.config(state="disabled" if self.lavoro else "normal")
            self.btn_scarica.config(state="disabled" if self.lavoro else "normal",
                                    text="⬇ Scarica dal server · ore {}".format(ed))
            self.cb_formato.config(state="disabled" if self.lavoro else "readonly")
            oggi = [e for e in eventi_di_oggi(ed) if e.get("tipo") in ("inviato", "da controllare",
                                                                     "dati non arrivati", "Dalet non risponde",
                                                                     "destinazione non risponde")]
            self.aggiorna_spia()
            self.scegli_nome(salva=False)  # l'esempio del nome segue edizione, formato e ora
            self.storia.config(text="  ".join("{} {}{}".format(
                e["quando"][11:16], e["tipo"].replace("Dalet", "destinazione"),
                " (" + e.get("modo", "") + ")" if e.get("modo") else "")
                for e in oggi[-4:]) or "Oggi nessun invio per questa edizione")

        def on_close(self):
            """La X della finestra: con la spia la regia resta attiva in background, senza si chiude."""
            if self.spia and self.spia.attiva:
                self.nascondi()
            else:
                self.esci()

        def esci(self):
            if self.lavoro and not messagebox.askyesno(
                    "Regia Meteo", "C'è un lavoro in corso. Chiudere comunque? Il file non verrà completato."):
                return
            self.annulla.set()
            if self.player:
                try:
                    self.player.chiudi()
                except Exception:  # noqa: BLE001
                    log.exception("Player non chiuso")
            filo = self.filo
            if filo and filo.is_alive():
                filo.join(5)  # il tempo di fermare ffmpeg e togliere il file lasciato a metà
            self.ferma_spia()
            self.root.destroy()
            # dopo la finestra si chiude tutto il resto, ffmpeg compresi (vedi main: pm.esci_deciso)

    if sp is not None and cfg.get("spia", True) and sp.gia_aperta():
        log.info("La Regia Meteo è già aperta: mostro quella")
        return
    cm.icona_barra()
    root = tk.Tk()
    cm.icona_finestra(root)
    # un errore in un pulsante: nel log (con pythonw non c'è una finestra nera dove leggerlo)
    root.report_callback_exception = lambda *a: log.error("Errore nella finestra", exc_info=a)
    App(root)
    root.mainloop()


# --- Avvio -----------------------------------------------------------------------------

def imposta_ftp(cfg):
    """Chiede utente e password del server meteo (Invio = lascia com'è) e li salva."""
    fc = sm.impostazioni(cfg)
    print("Server meteo (gli stessi dati di CubeNGMeteo Client). Invio = lascia com'è.")
    fc["regione"] = input("Regione, come sul server [{}]: ".format(fc["regione"])).strip() or fc["regione"]
    for nome in ("principale", "riserva"):
        srv = fc[nome]
        print("Server {}:".format(nome))
        srv["host"] = input("  indirizzo [{}]: ".format(srv.get("host", ""))).strip() or srv.get("host", "")
        srv["utente"] = input("  utente [{}]: ".format(srv.get("utente", ""))).strip() or srv.get("utente", "")
        pw = getpass.getpass("  password [{}]: ".format("già salvata" if srv.get("password") else "nessuna"))
        if pw:
            srv["password"] = sm.cifra(pw)
    cfg["ftp"] = fc
    save_config(cfg)
    try:
        st = sm.controlla_server(fc, edizione_del_momento())
        print("Collegato al server {}: {}".format(st["server"], st["testo"]))
        return 0
    except ERRORI_RETE as e:
        print("Salvato, ma non riesco a collegarmi: {}".format(e))
        return 1


def main(argv=None):
    global REGISTRO, CONFIG
    ap = argparse.ArgumentParser(description="Regia Meteo: aspetta i dati, crea il meteo e lo consegna nella cartella di destinazione.")
    sub = ap.add_subparsers(dest="cmd")
    c = sub.add_parser("controlla", help="controlla i dati di oggi")
    c.add_argument("--edizione", type=int, choices=(14, 19))
    i = sub.add_parser("icone", help="icone che servono e icone che mancano")
    i.add_argument("--edizione", type=int, choices=(14, 19), default=19)
    a = sub.add_parser("automatico", help="aspetta i dati, crea e invia")
    a.add_argument("--edizione", type=int, choices=(14, 19))
    a.add_argument("--fino", help="aspetta i dati al massimo fino a quest'ora, es. 19:20")
    a.add_argument("--di-nuovo", action="store_true", help="invia anche se oggi è già stato inviato")
    d = sub.add_parser("scarica", help="scarica adesso dal server meteo i dati dell'edizione")
    d.add_argument("--edizione", type=int, choices=(14, 19))
    d.add_argument("--senza-segnale", action="store_true",
                   help="scarica anche se sul server manca il segnale di fine invio (TERMINE_INVIO)")
    f = sub.add_parser("ftp", help="imposta utente e password del server meteo")
    for p in (ap, c, i, a, d, f):
        p.add_argument("--impostazioni", default=str(CONFIG), help="file delle impostazioni")
    args = ap.parse_args(argv)
    if pm is not None:
        pm.installa()  # da qui ogni ffmpeg lanciato si chiude con la regia, anche se cade
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # ✓ e ✗ anche su una console Windows in cp1252
        except (AttributeError, ValueError):
            pass

    # registro e log stanno accanto al file delle impostazioni
    CONFIG = Path(args.impostazioni).resolve()
    cartella = CONFIG.parent
    REGISTRO = cartella / "registro_invii.jsonl"
    handlers = []
    try:
        handlers.append(cm.registro_su_file(cartella / "regia_meteo.log"))
    except OSError:
        pass  # cartella in sola lettura: si lavora lo stesso, senza log su file
    if args.cmd or not handlers:
        handlers.append(logging.StreamHandler())
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=handlers)
    if pm is not None:
        pm.chiudi_orfani()
    cfg = load_config(Path(args.impostazioni))
    if versioni_diverse():
        log.error(versioni_diverse())

    if args.cmd == "controlla":
        es = controlla(cfg, args.edizione or edizione_del_momento())
        stampa_esito(es)
        return 0 if es.pronto else 2
    if args.cmd == "icone":
        inv = inventario_icone(cfg, args.edizione)
        print("Cartella Simboli:", inv["cartella"], "" if inv["raggiungibile"] else "(NON RAGGIUNGIBILE)")
        print("Il progetto può mostrare {} icone; nella cartella ne mancano {}:".format(
            len(inv["progetto"]), len(inv["mancanti"])))
        for n in inv["mancanti"]:
            print("   {}.mkv".format(n))
        if inv["in_piu"]:
            print("File nella cartella che il progetto non usa:")
            for n in inv["in_piu"]:
                print("   {}.mkv".format(n))
        return 0 if not inv["mancanti"] else 2
    if args.cmd == "scarica":
        ed = args.edizione or edizione_del_momento()
        try:
            rap = scarica(cfg, ed, senza_segnale=args.senza_segnale)
        except sm.SenzaSegnale as e:
            log.error("Download non fatto: %s", e)
            if e.si_puo:
                print("Sul server i file ci sono e sono {}. Per scaricarli lo stesso:\n"
                      "   regia_meteo.py scarica --edizione {} --senza-segnale".format(
                          sm.quando_scritti(e.file_del) or "di data sconosciuta", ed))
            return 2
        except ERRORI_RETE + (RuntimeError,) as e:
            log.error("Download non riuscito: %s", e)
            return 1
        sp = rap.get("sponsor") or {}
        print("Scaricati dal server {} i dati delle {}:".format(rap["server"], ed))
        for x in rap["file"].values():
            print("   " + x)
        if rap["sponsor_errore"]:
            print("SPONSOR NON AGGIORNATO: " + rap["sponsor_errore"])
        elif sp.get("aggiornato"):
            print("Sponsor aggiornato: {} → {}".format(sp["vecchio"], sp["nuovo"]))
        es = controlla(cfg, ed)
        stampa_esito(es)
        return 0 if es.pronto and not rap["sponsor_errore"] else 2
    if args.cmd == "ftp":
        return imposta_ftp(cfg)
    if args.cmd == "automatico":
        try:
            return cmd_automatico(cfg, args.edizione or edizione_del_momento(), args.fino, args.di_nuovo)
        except (RuntimeError, OSError) as e:
            log.error("%s", e)
            registra(tipo="errore", edizione=args.edizione, errore=str(e))
            return 1
        except KeyboardInterrupt:
            log.warning("Interrotto")
            return 1
        except Exception as e:  # noqa: BLE001 - resta scritto nel log, non solo nella finestra nera che si chiude
            log.exception("Errore imprevisto")
            registra(tipo="errore", edizione=args.edizione, errore="{}: {}".format(type(e).__name__, e))
            return 1
    try:
        run_gui(cfg)
        if pm is not None:
            # Esci (o la X senza spia): niente deve restare aperto, nemmeno un lavoro appeso a metà
            pm.esci_deciso(0)
    except Exception as e:  # noqa: BLE001
        log.exception("Errore")
        try:
            import tkinter as tk
            from tkinter import messagebox
            r = tk.Tk()
            r.withdraw()
            messagebox.showerror("Regia Meteo", str(e))
        except Exception:  # noqa: BLE001
            print(e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
