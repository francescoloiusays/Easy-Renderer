#!/usr/bin/env python3
"""Scarica dal server FTP del meteo i dati del giorno, come fa CubeNGMeteo Client.

Stessi server, stesse cartelle, stessi file negli stessi posti sul disco. Come il client si parte dal
server scelto nel client (CubeNG_Meteo.ini) e, se lì l'edizione non c'è, si guarda anche l'altro:

    AUDIOPREVISIONI/<Regione><ed>.wav            voce dello speaker
    IconeMeteo/<Regione>_icone<ed>.txt           icone della previsione
    temperature/<Regione>_temp<ed>.txt           temperature (riscritte in ASCII, come il client)
    Sponsor/NomeSponsor.txt                      nome dello sponsor in onda
    Sponsor/Audio/Sponsor48k16b.wav, Sponsor/TGA/*   audio e fotogrammi dello sponsor

I dati di un'edizione sono pronti quando sul server c'è AUDIOPREVISIONI/TERMINE_INVIO_<ed>.wav.
Senza quel segnale l'operatore può scaricare lo stesso i file che ci sono (mai in automatico). Dopo il download si scrive Edizione.txt, come il client. I tre file del meteo si sostituiscono
insieme e solo quando sono arrivati tutti e interi: sul disco non resta mai un insieme misto.
"""

import base64
import datetime
import ftplib
import hashlib
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path

log = logging.getLogger("regia_meteo")
VERSIONE = "28/11/2026-25"  # uguale in tutti i file .py: se non lo è, la regia dice di ricopiarli tutti

DEFAULT_FTP = {
    "regione": "Lombardia",                  # come nella tendina del client (nomi dei file sul server)
    "cartella": "/meteodeko/meteoTGR169",
    "principale": {"host": "", "porta": 21, "utente": "", "password": ""},
    "riserva": {"host": "", "porta": 21, "utente": "", "password": ""},
    "ogni_secondi": 60,                      # ogni quanto guardare se sul server ci sono dati nuovi
    "sponsor": True,                         # aggiornare anche lo sponsor quando cambia
}

GIORNI = ["lunedì", "martedì", "mercoledì", "giovedì", "venerdì", "sabato", "domenica"]
MESI = ["gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno", "luglio", "agosto",
        "settembre", "ottobre", "novembre", "dicembre"]


class ErroreFTP(RuntimeError):
    pass


class SenzaSegnale(ErroreFTP):
    """Sul server manca il segnale di fine invio dell'edizione (o è di un altro giorno).
    I file si possono scaricare lo stesso, ma solo se l'operatore lo chiede (mai in automatico)."""

    def __init__(self, testo, file_del=None, mancano=(), sul_server=""):
        super().__init__(testo)
        self.file_del = file_del        # quando è stato scritto sul server il file più recente, o None
        self.mancano = list(mancano)    # file dell'edizione che sul server non ci sono proprio
        self.sul_server = sul_server    # che cosa c'è invece sul server (per capire), se manca qualcosa

    @property
    def si_puo(self):
        return not self.mancano


class Annullato(Exception):
    pass


# --- Impostazioni e password ------------------------------------------------------------

def impostazioni(cfg):
    """Le impostazioni FTP complete (quelle mancanti prese dai valori predefiniti)."""
    salvate = cfg.get("ftp") or {}
    out = dict(DEFAULT_FTP)
    out.update({k: v for k, v in salvate.items() if k not in ("principale", "riserva")})
    for nome in ("principale", "riserva"):
        srv = dict(DEFAULT_FTP[nome])
        srv.update(salvate.get(nome) or {})
        out[nome] = srv
    return out


def configurato(cfg):
    f = impostazioni(cfg)
    return any(f[n].get("host") and f[n].get("utente") for n in ("principale", "riserva"))


def _dpapi(dati, cifra):
    """Cifratura di Windows (DPAPI) legata a questo PC: il file delle impostazioni copiato
    su un altro computer non rivela la password."""
    import ctypes
    from ctypes import wintypes

    class BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    buf = ctypes.create_string_buffer(dati, len(dati))
    ingresso = BLOB(len(dati), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    uscita = BLOB()
    CRYPTPROTECT_UI_FORBIDDEN, CRYPTPROTECT_LOCAL_MACHINE = 0x1, 0x4
    fn = crypt32.CryptProtectData if cifra else crypt32.CryptUnprotectData
    if not fn(ctypes.byref(ingresso), None, None, None, None,
              CRYPTPROTECT_UI_FORBIDDEN | CRYPTPROTECT_LOCAL_MACHINE, ctypes.byref(uscita)):
        raise OSError("DPAPI: errore {}".format(ctypes.GetLastError()))
    try:
        return ctypes.string_at(uscita.pbData, uscita.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(uscita.pbData, ctypes.c_void_p))


def cifra(pw):
    if not pw:
        return ""
    if os.name == "nt":
        try:
            return "dpapi:" + base64.b64encode(_dpapi(pw.encode("utf-8"), True)).decode("ascii")
        except (OSError, AttributeError, ValueError) as e:
            log.warning("Non riesco a cifrare la password FTP (%s): la salvo solo mascherata", e)
    return "b64:" + base64.b64encode(pw.encode("utf-8")).decode("ascii")


def decifra(s):
    """La password in chiaro. Una password scritta a mano nelle impostazioni vale così com'è."""
    s = s or ""
    try:
        if s.startswith("dpapi:"):
            return _dpapi(base64.b64decode(s[6:]), False).decode("utf-8")
        if s.startswith("b64:"):
            return base64.b64decode(s[4:]).decode("utf-8")
    except (OSError, AttributeError, ValueError) as e:
        raise ErroreFTP("la password FTP salvata non si legge su questo PC ({}): reinseriscila "
                        "nelle impostazioni FTP".format(e))
    return s


# --- Connessione ---------------------------------------------------------------------------

def cartella_documenti():
    """La cartella Documenti di Windows: lì il client tiene CubeNG_Meteo.ini."""
    if os.name == "nt":
        try:
            import ctypes
            buf = ctypes.create_unicode_buffer(520)
            if ctypes.windll.shell32.SHGetFolderPathW(None, 5, None, 0, buf) == 0 and buf.value:
                return Path(buf.value)
        except (OSError, AttributeError):
            pass
    return Path.home() / "Documents"


def server_del_client():
    """Il server scelto nel client (seconda riga di CubeNG_Meteo.ini: primary o backup):
    "principale", "riserva", oppure "" se non si sa."""
    try:
        raw = (cartella_documenti() / "CubeNG_Meteo.ini").read_bytes()
    except OSError:
        return ""
    righe = raw.decode("utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "latin-1").splitlines()
    scelta = righe[1].strip().lower() if len(righe) > 1 else ""
    return {"primary": "principale", "backup": "riserva"}.get(scelta, "")


def ordine_server(fcfg, prima=None):
    """I server impostati, nell'ordine in cui provarli: prima quello chiesto, altrimenti quello scelto
    nel client, altrimenti il principale."""
    nomi = [n for n in ("principale", "riserva")
            if (fcfg.get(n) or {}).get("host") and (fcfg.get(n) or {}).get("utente")]
    primo = prima or fcfg.get("preferito") or server_del_client()
    if primo in nomi:
        nomi.remove(primo)
        nomi.insert(0, primo)
    return nomi


def _cartella_base(f, cartella):
    """Come il client (.NET), il percorso vale prima dalla cartella in cui si entra col login,
    poi dalla radice del server."""
    casa = f.pwd()
    rel = cartella.strip("/")
    for cand in dict.fromkeys((rel, "/" + rel)):
        try:
            f.cwd(casa)
            f.cwd(cand)
            return f.pwd().rstrip("/")
        except ftplib.error_perm:
            continue
    raise ftplib.error_perm("550 cartella {} non trovata".format(cartella))


class Server:
    """Il server meteo: prova i server nell'ordine di ordine_server e usa il primo che risponde e accetta
    l'accesso. Con solo="riserva" si collega a quello e basta.
    Su Windows, se il collegamento della regia non passa, riprova col componente FTP di Windows, lo stesso
    che usa il client (ServerWindows): in quel caso il with restituisce quello. motore="python" o "windows"
    obbliga a usare solo l'uno o solo l'altro."""

    motore_usato = "python"

    def __init__(self, fcfg, timeout=20, solo=None, prima=None, motore=None):
        self.fcfg, self.timeout, self.solo, self.prima, self.motore = fcfg, timeout, solo, prima, motore
        self.f = self.nome = self.base = self.casa = None
        self.rel = (fcfg.get("cartella") or DEFAULT_FTP["cartella"]).strip("/")
        self.ultimo_no = ""  # l'ultima risposta negativa del server (per dirla all'operatore)

    def _motori(self, srv):
        """Con che cosa provare questo server, in ordine."""
        if self.motore:
            return [self.motore]
        if not powershell():
            return ["python"]
        ricordo = _ricordo(srv)
        if ricordo == "si":   # poco fa è passato solo il componente di Windows: si parte da quello
            return ["windows", "python"]
        if ricordo == "no":   # poco fa non è passato nemmeno quello: non si perde altro tempo
            return ["python"]
        return ["python", "windows"]

    def _python(self, srv, dove, errori):
        f = ftplib.FTP(timeout=self.timeout)
        try:
            f.connect(srv["host"], int(srv.get("porta") or 21))
            f.login(srv["utente"], decifra(srv.get("password")))
            f.voidcmd("TYPE I")
            self.casa = f.pwd()
            self.base = _cartella_base(f, self.fcfg.get("cartella") or DEFAULT_FTP["cartella"])
        except ftplib.error_perm as e:
            f.close()
            errori.append("{}: {}".format(dove, "accesso rifiutato, controlla utente e password"
                                          if str(e)[:3] in ("530", "331", "332") else str(e)))
            return None
        except (OSError, EOFError, ftplib.Error) as e:
            f.close()
            errori.append("{}: non risponde ({})".format(dove, e))
            return None
        return f

    def __enter__(self):
        errori = []
        for nome in ([self.solo] if self.solo else ordine_server(self.fcfg, self.prima)):
            srv = self.fcfg.get(nome) or {}
            if not srv.get("host") or not srv.get("utente"):
                continue
            dove = "{} ({})".format(nome, srv["host"])
            motori = self._motori(srv)
            for i, motore in enumerate(motori):
                if motore == "python":
                    f = self._python(srv, dove, errori)
                    if f is None:
                        continue
                    self.f, self.nome = f, nome
                    if errori:
                        log.warning("Server FTP: %s; uso il server %s", "; ".join(errori), nome)
                    return self
                w = ServerWindows(self.fcfg, nome, self.timeout)
                try:
                    w.__enter__()
                except ErroreFTP as e:
                    errori.append("col componente di Windows: {}".format(e))
                    if not self.motore:
                        _ricorda(srv, "no")
                    continue
                if i:  # il collegamento della regia non era passato, questo sì: la prossima volta si parte da qui
                    _ricorda(srv, "si")
                    log.warning("Server FTP: %s; col componente di Windows (quello del client) il server %s "
                                "invece risponde: uso quello", "; ".join(errori), nome)
                return w
        raise ErroreFTP("; ".join(errori) if errori else "utente e password del server meteo non impostati")

    def __exit__(self, *a):
        if self.f:
            try:
                self.f.quit()
            except (OSError, EOFError, ftplib.Error):
                self.f.close()

    def percorso(self, *parti):
        return "/".join([self.base] + [p.strip("/") for p in parti])

    def come_client(self, *parti):
        """Lo stesso file chiesto come lo chiede il client (.NET): si entra nella cartella partendo da
        quella del login e poi si chiede il file col solo nome. È una coppia (cartella, nome)."""
        return ("/".join([self.rel] + [p.strip("/") for p in parti[:-1]]), parti[-1])

    def _arg(self, path):
        """Il percorso da scrivere nel comando; per una coppia (cartella, nome) prima si entra nella cartella."""
        if not isinstance(path, tuple):
            return path
        self.f.cwd(self.casa)
        try:
            self.f.cwd(path[0])
        except ftplib.error_perm:
            self.f.cwd("/" + path[0])
        return path[1]

    def size(self, path):
        """Dimensione del file, None se sul server non c'è."""
        try:
            return self.f.size(self._arg(path))
        except ftplib.error_perm as e:
            # 550 = non c'è; 500/502/504 = questo server non sa rispondere a SIZE: non vuol dire che manca
            self.ultimo_no = str(e)
            return None

    def mdtm(self, path):
        """Quando è stato scritto il file sul server (ora locale), None se il server non lo dice."""
        try:
            r = self.f.sendcmd("MDTM " + self._arg(path))
            utc = datetime.datetime.strptime(r[4:18], "%Y%m%d%H%M%S")
            return utc.replace(tzinfo=datetime.timezone.utc).astimezone().replace(tzinfo=None)
        except (ftplib.Error, ValueError):
            return None

    def leggi(self, path):
        parti = []
        self.f.retrbinary("RETR " + self._arg(path), parti.append)
        return b"".join(parti)

    def scarica(self, path, dest, attesa=None, avanzamento=None, annulla=None):
        """Scarica in un file temporaneo accanto a dest e lo restituisce (non sostituisce dest)."""
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".scarico")
        fatto = [0]
        try:
            comando = "RETR " + self._arg(path)
            with open(tmp, "wb") as out:
                def blocco(b):
                    if annulla and annulla():
                        raise Annullato()
                    out.write(b)
                    fatto[0] += len(b)
                    if avanzamento:
                        avanzamento(len(b))
                self.f.retrbinary(comando, blocco, blocksize=256 * 1024)
                out.flush()
                os.fsync(out.fileno())
            if attesa is not None and fatto[0] != attesa:
                raise ErroreFTP("{}: arrivati {} byte su {}".format(path, fatto[0], attesa))
        except BaseException:
            _togli(tmp)
            raise
        return tmp

    def elenco(self, cartella):
        try:
            return [Path(n).name for n in self.f.nlst(cartella)]
        except ftplib.error_perm as e:
            if str(e)[:3] in ("550", "450"):
                return []
            raise
        finally:
            try:  # nlst lascia il collegamento in ASCII: SIZE va chiesto in binario, come fa il client
                self.f.voidcmd("TYPE I")
            except (OSError, EOFError, ftplib.Error):
                pass


# --- Il collegamento di Windows, lo stesso del client -------------------------------------------
#
# Il client parla col server col componente FTP di Windows (.NET, FtpWebRequest). Qui lo si usa tale e
# quale, senza finestre: un PowerShell nascosto fa le stesse richieste del client (SIZE, MDTM, NLST, RETR)
# agli stessi indirizzi (ftp://server/cartella/file, dalla cartella del login). Solo lettura.
# Utente e password passano nell'ambiente di quel processo: non stanno nella riga di comando, non si
# scrivono su disco e non finiscono nel log.

_PS = " ".join(riga.strip() for riga in r"""
$ErrorActionPreference = 'Stop';
$t = [int]$env:RM_T;
function RmDico($x) { [Console]::Out.WriteLine($x); [Console]::Out.Flush() };
function RmChiedo($u, $m) {
  $r = [Net.WebRequest]::Create($u);
  $r.Method = $m;
  $r.Credentials = New-Object Net.NetworkCredential($env:RM_U, $env:RM_P);
  $r.Timeout = $t;
  $r.ReadWriteTimeout = $t;
  return $r
};
function RmDim($u) {
  $p = (RmChiedo $u 'SIZE').GetResponse();
  $n = $p.ContentLength;
  $p.Close();
  return $n
};
function RmOra($u) {
  $p = (RmChiedo $u 'MDTM').GetResponse();
  $d = [string]$p.StatusDescription;
  $p.Close();
  return ($d -replace '[^0-9 ]', '').Trim()
};
function RmNomi($u) {
  $p = (RmChiedo $u 'NLST').GetResponse();
  $s = New-Object IO.StreamReader($p.GetResponseStream());
  $x = $s.ReadToEnd();
  $s.Close();
  $p.Close();
  $v = @();
  foreach ($l in ($x -split '[\r\n]+')) {
    $l = $l.Trim();
    if ($l) { $v += [Uri]::EscapeDataString($l.Substring($l.LastIndexOf('/') + 1)) }
  };
  return ($v -join '/')
};
function RmPrendo($u, $w, $i) {
  $p = (RmChiedo $u 'RETR').GetResponse();
  $s = $p.GetResponseStream();
  $f = New-Object IO.FileStream($w, [IO.FileMode]::Create);
  $b = New-Object byte[] 262144;
  $n = 0;
  $g = 0;
  try {
    while (($k = $s.Read($b, 0, $b.Length)) -gt 0) {
      $f.Write($b, 0, $k);
      $n += $k;
      if (($n - $g) -ge 262144) { $g = $n; RmDico ('P|' + $i + '|' + $n) }
    }
  } finally {
    $f.Close();
    $s.Close();
    $p.Close()
  };
  return $n
};
$i = 0;
while ($true) {
  $op = [Environment]::GetEnvironmentVariable('RM_OP' + $i);
  if (-not $op) { break };
  $a = $op -split '\|';
  $c = $a[0];
  $u = $a[1];
  $w = $a[2];
  try {
    if ($c -eq 'S') { $o = RmDim $u }
    elseif ($c -eq 'T') { $o = RmOra $u }
    elseif ($c -eq 'L') { $o = RmNomi $u }
    elseif ($c -eq 'G') { $o = RmPrendo $u $w $i }
    else { $o = '' };
    RmDico ('OK|' + $i + '|' + $o)
  } catch {
    $e = $_.Exception;
    while ($e.InnerException -and -not ($e -is [Net.WebException])) { $e = $e.InnerException };
    $k = 0;
    $d = [string]$e.Message;
    if ($e -is [Net.WebException]) {
      $d = [string]$e.Status + ' ' + $d;
      if ($e.Response) {
        $k = [int]$e.Response.StatusCode;
        $d = [string]$e.Response.StatusDescription;
        $e.Response.Close()
      }
    };
    RmDico ('NO|' + $i + '|' + $k + '|' + [Uri]::EscapeDataString($d))
  };
  $i++
};
RmDico 'FINE'
""".strip().splitlines())

_NASCOSTO = {"creationflags": 0x08000000} if os.name == "nt" else {}
_MEMO = {}  # (server, utente) → (com'è andata col componente di Windows, quando)


def powershell():
    """Il comando per PowerShell (c'è in ogni Windows), None dove non c'è: fuori da Windows, per esempio."""
    if os.name != "nt":
        return None
    p = (Path(os.environ.get("SystemRoot") or r"C:\Windows") / "System32" / "WindowsPowerShell" / "v1.0"
         / "powershell.exe")
    if p.is_file():
        return [str(p)]
    altro = shutil.which("powershell")
    return [altro] if altro else None


def _ricorda(srv, esito):
    _MEMO[(srv.get("host"), srv.get("utente"))] = (esito, time.monotonic())


def _ricordo(srv):
    """"si" se poco fa (mezz'ora) con questo server è passato solo il componente di Windows, "no" se poco
    fa (dieci minuti) non è passato nemmeno quello, "" se non si sa: così non si aspetta ogni volta."""
    esito, quando = _MEMO.get((srv.get("host"), srv.get("utente")), ("", 0.0))
    return esito if esito and time.monotonic() - quando < (1800 if esito == "si" else 600) else ""


def _windows(srv, richieste, timeout=20, avanzamento=None, annulla=None):
    """Fa le richieste col componente FTP di Windows. richieste: lista di (cosa, indirizzo[, file su disco]),
    con cosa = S dimensione, T data, L elenco, G scarica nel file. Restituisce, una per richiesta,
    ("OK", valore) oppure ("NO", codice del server o 0, testo)."""
    ps = powershell()
    if not ps:
        raise OSError("su questo computer non c'è PowerShell")
    env = dict(os.environ, RM_U=srv["utente"], RM_P=decifra(srv.get("password")),
               RM_T=str(int(timeout * 1000)))
    for i, r in enumerate(richieste):
        env["RM_OP{}".format(i)] = "|".join(str(x) for x in r)
    env.pop("RM_OP{}".format(len(richieste)), None)
    try:
        p = subprocess.Popen(ps + ["-NoProfile", "-NonInteractive", "-NoLogo", "-Command", _PS],
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             env=env, **_NASCOSTO)
    except OSError as e:
        raise OSError("PowerShell non parte ({})".format(e))
    righe = queue.Queue()

    def leggo():
        try:
            for riga in p.stdout:
                righe.put(riga.decode("utf-8", "replace").strip())
        except (OSError, ValueError):
            pass
        righe.put(None)

    threading.Thread(target=leggo, daemon=True).start()
    esiti, altro, finito, fatto = {}, [], False, 0
    ultima, silenzio = time.monotonic(), timeout * 2 + 30
    try:
        while True:
            try:
                riga = righe.get(timeout=0.3)
            except queue.Empty:
                if annulla and annulla():
                    raise Annullato()
                if time.monotonic() - ultima > silenzio:
                    raise OSError("il componente di Windows non risponde da {} secondi".format(int(silenzio)))
                continue
            if riga is None:
                break
            ultima = time.monotonic()
            parti = riga.split("|")
            try:
                if parti[0] == "P":
                    if annulla and annulla():
                        raise Annullato()
                    if avanzamento:
                        avanzamento(int(parti[2]) - fatto)
                    fatto = int(parti[2])
                elif parti[0] == "OK":
                    esiti[int(parti[1])] = ("OK", "|".join(parti[2:]))
                    fatto = 0
                elif parti[0] == "NO":
                    esiti[int(parti[1])] = ("NO", int(parti[2]), urllib.parse.unquote("|".join(parti[3:])).strip())
                    fatto = 0
                elif riga == "FINE":
                    finito = True
                elif riga:
                    altro.append(riga)
            except (ValueError, IndexError):
                altro.append(riga)
    finally:
        if p.poll() is None:
            p.kill()
        try:
            p.wait(5)
        except (OSError, subprocess.TimeoutExpired):
            pass
        p.stdout.close()
    if not finito and len(esiti) < len(richieste):
        if altro:  # quello che ha detto PowerShell (non contiene utente né password)
            log.warning("Componente di Windows: %s", " / ".join(altro)[-600:])
        raise OSError("il componente di Windows non ha finito" + (": " + altro[-1][:160] if altro else ""))
    return [esiti.get(i, ("NO", 0, "nessuna risposta")) for i in range(len(richieste))]


class ServerWindows:
    """Lo stesso server di Server, ma col componente FTP di Windows che usa il client. Stessi metodi."""

    motore_usato = "windows"
    CARTELLE = ("AUDIOPREVISIONI", "IconeMeteo", "temperature")

    def __init__(self, fcfg, nome, timeout=20):
        self.fcfg, self.nome, self.timeout = fcfg, nome, timeout
        self.srv = fcfg.get(nome) or {}
        self.rel = (fcfg.get("cartella") or DEFAULT_FTP["cartella"]).strip("/")
        porta = int(self.srv.get("porta") or 21)
        self.radice = "ftp://{}{}/".format(self.srv.get("host"), "" if porta == 21 else ":{}".format(porta))
        self.base = "/" + self.rel
        self.ultimo_no = ""
        self._dim, self._ora, self._elenchi = {}, {}, {}

    def __enter__(self):
        """Si presenta al server e legge le tre cartelle del meteo; dei file che interessano chiede subito
        dimensione e data (tutto in due volte, per non far partire PowerShell a ogni domanda)."""
        dove = "{} ({})".format(self.nome, self.srv.get("host"))
        cartelle = [self._url(c) + "/" for c in self.CARTELLE]
        try:
            esiti = _windows(self.srv, [("L", u) for u in cartelle], self.timeout)
        except OSError as e:
            raise ErroreFTP("{}: {}".format(dove, e))
        if any(e[0] == "NO" and e[1] in (530, 331, 332) for e in esiti):
            raise ErroreFTP("{}: accesso rifiutato, controlla utente e password".format(dove))
        if all(e[0] == "NO" and not e[1] for e in esiti):
            raise ErroreFTP("{}: non risponde ({})".format(dove, esiti[0][2][:120]))
        inizi = ((self.fcfg.get("regione") or "").lower() or "\0", "termine_invio")
        da_chiedere = []
        for u, e in zip(cartelle, esiti):
            if e[0] != "OK":
                continue
            nomi = [urllib.parse.unquote(n) for n in e[1].split("/") if n]
            self._elenchi[u] = nomi
            da_chiedere += [u + urllib.parse.quote(n) for n in nomi if n.lower().startswith(inizi)]
        if da_chiedere:
            try:
                esiti = _windows(self.srv, [(c, u) for u in da_chiedere for c in "ST"], self.timeout)
            except OSError as e:
                log.warning("Componente di Windows: non riesco a chiedere dimensioni e date (%s)", e)
                esiti = []
            for (u, c), e in zip(((u, c) for u in da_chiedere for c in "ST"), esiti):
                if c == "S":
                    self._dim[u] = self._numero(e)
                else:
                    self._ora[u] = self._data(e)
        return self

    def __exit__(self, *a):
        pass

    def percorso(self, *parti):
        return "/".join(p.strip("/") for p in parti)

    def come_client(self, *parti):
        return ("/".join([self.rel] + [p.strip("/") for p in parti[:-1]]), parti[-1])

    def _url(self, path):
        """L'indirizzo come lo scrive il client: ftp://server/cartella/file (dalla cartella del login)."""
        rel = (path[0].strip("/") + "/" + path[1]) if isinstance(path, tuple) else self.rel + "/" + path.strip("/")
        return self.radice + urllib.parse.quote(rel)

    @staticmethod
    def _numero(e):
        try:
            n = int(e[1]) if e[0] == "OK" else -1
        except ValueError:
            n = -1
        return n if n >= 0 else None

    @staticmethod
    def _data(e):
        m = re.search(r"(\d{14})", e[1][3:] if e[0] == "OK" else "")
        if not m:
            return None
        try:
            utc = datetime.datetime.strptime(m.group(1), "%Y%m%d%H%M%S")
        except ValueError:
            return None
        return utc.replace(tzinfo=datetime.timezone.utc).astimezone().replace(tzinfo=None)

    def _una(self, *richiesta, **kw):
        """Una richiesta sola: il valore, oppure l'errore come lo darebbe il collegamento della regia."""
        e = _windows(self.srv, [richiesta], self.timeout, **kw)[0]
        if e[0] == "OK":
            return e
        testo = e[2] or "nessuna risposta"
        if 500 <= e[1] < 600:
            raise ftplib.error_perm(testo)
        if 400 <= e[1] < 500:
            raise ftplib.error_temp(testo)
        raise OSError(testo)

    def size(self, path):
        u = self._url(path)
        if u not in self._dim:
            try:
                self._dim[u] = self._numero(self._una("S", u))
            except ftplib.error_perm as e:
                self.ultimo_no = str(e)
                self._dim[u] = None
        return self._dim[u]

    def mdtm(self, path):
        u = self._url(path)
        if u not in self._ora:
            try:
                self._ora[u] = self._data(self._una("T", u))
            except ftplib.Error:
                self._ora[u] = None
        return self._ora[u]

    def leggi(self, path):
        fd, tmp = tempfile.mkstemp(prefix="meteo_", suffix=".scarico")
        os.close(fd)
        try:
            self._una("G", self._url(path), tmp)
            return Path(tmp).read_bytes()
        finally:
            _togli(Path(tmp))

    def scarica(self, path, dest, attesa=None, avanzamento=None, annulla=None):
        """Scarica in un file temporaneo accanto a dest e lo restituisce (non sostituisce dest)."""
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".scarico")
        contati = [0]

        def passo(n):
            contati[0] += n
            if avanzamento:
                avanzamento(n)
        try:
            self._una("G", self._url(path), str(tmp), avanzamento=passo, annulla=annulla)
            arrivati = tmp.stat().st_size
            if arrivati > contati[0]:
                passo(arrivati - contati[0])
            if attesa is not None and arrivati != attesa:
                raise ErroreFTP("{}: arrivati {} byte su {}".format(path, arrivati, attesa))
        except BaseException:
            _togli(tmp)
            raise
        return tmp

    def elenco(self, cartella):
        u = self._url(cartella) + "/"
        if u not in self._elenchi:
            try:
                e = self._una("L", u)
            except ftplib.Error as x:
                if str(x)[:3] in ("550", "450"):
                    return []
                raise
            self._elenchi[u] = [urllib.parse.unquote(n) for n in e[1].split("/") if n]
        return list(self._elenchi[u])


def _col_server(fcfg, nome, lavoro, timeout=20):
    """Fa lavoro(s) collegato al server nome. Se il collegamento della regia cede a metà (non per un «manca
    ancora» detto dal server), su Windows rifà tutto da capo col componente del client."""
    usato = [None]

    def una(motore):
        with Server(fcfg, timeout=timeout, solo=nome, motore=motore) as s:
            usato[0] = s.motore_usato
            return lavoro(s)
    try:
        return una(None)
    except NonSiScrive:  # il server ha risposto: è il disco che non si lascia scrivere
        raise
    except (OSError, EOFError, ftplib.Error) as e:
        if usato[0] != "python" or not powershell():
            raise
        log.warning("Il collegamento della regia col server %s ha ceduto (%s): riprovo col componente di "
                    "Windows, quello del client", nome, e)
        try:
            return una("windows")
        except SenzaSegnale:
            raise
        except (ErroreFTP, OSError, EOFError, ftplib.Error) as e2:
            log.warning("Nemmeno col componente di Windows: %s", e2)
            raise e


class NonSiScrive(PermissionError):
    """I dati sono arrivati interi, ma il file sul disco non si lascia scrivere."""


_SUL_POSTO = set()  # cartelle dove un file non si è lasciato sostituire: lì si scrive subito dentro


def _scrivi_dentro(tmp, dest):
    """Copia tmp dentro dest, come fa il client (che apre il file e ci scrive sopra). Riesce anche quando
    Windows non lascia rinominare: dest è aperto da un altro programma che lo sta solo leggendo, oppure
    nella cartella si può scrivere ma non rinominare o cancellare."""
    attesi = tmp.stat().st_size
    with open(tmp, "rb") as da, open(dest, "wb") as a:
        shutil.copyfileobj(da, a, 1024 * 1024)
        a.flush()
        os.fsync(a.fileno())
    scritti = dest.stat().st_size
    if scritti != attesi:
        raise OSError("{}: scritti {} byte su {}".format(dest.name, scritti, attesi))


def _com_e(p):
    try:
        st = p.stat()
        return st.st_size, st.st_mtime
    except OSError:
        return None


def sostituisci(tmp, dest, tentativi=8, attesa=0.4):
    """Mette tmp al posto di dest. Prima con os.replace (il file cambia tutto in una volta), riprovando:
    su Windows dest può essere aperto per un attimo dall'antivirus. Se Windows continua a negare
    l'accesso, scrive dentro dest come fa il client. Se non riesce nemmeno così dà NonSiScrive."""
    tmp, dest = Path(tmp), Path(dest)
    cartella = str(dest.parent).lower()
    perche, toccato = None, False
    for n in range(tentativi):
        try:
            os.replace(tmp, dest)
            return
        except PermissionError as e:
            perche = perche or e
        if n or cartella in _SUL_POSTO:
            prima = _com_e(dest)
            try:
                _scrivi_dentro(tmp, dest)
            except OSError as e:
                toccato = toccato or _com_e(dest) != prima
                log.warning("Non riesco nemmeno a scrivere dentro %s: %s", dest, e)
            else:
                if cartella not in _SUL_POSTO:
                    _SUL_POSTO.add(cartella)
                    log.warning("%s non si lascia sostituire (%s): ci ho scritto dentro, come fa il client. "
                                "D'ora in poi in %s faccio subito così", dest.name, perche, dest.parent)
                _togli(tmp)
                if tmp.exists():
                    log.warning("Non riesco a togliere %s: resta lì e viene riscritto la prossima volta", tmp)
                return
        if n < tentativi - 1:
            time.sleep(attesa)
    raise NonSiScrive("i dati sono arrivati, ma non riesco a scrivere {} in {}: Windows nega l'accesso (il file "
                      "è aperto da un altro programma, oppure in quella cartella non si può scrivere){}".format(
                          dest.name, dest.parent,
                          ". Il file può essere rimasto incompleto" if toccato else "")) from perche


def _togli(p):
    try:
        Path(p).unlink()
    except OSError:
        pass


def nome_su_disco(cartella, nome):
    """Il file com'è già scritto nella cartella (Windows non distingue maiuscole e minuscole:
    LOMBARDIA14.WAV e Lombardia14.wav sono lo stesso file), altrimenti col nome del server."""
    cartella = Path(cartella)
    try:
        for c in cartella.iterdir():
            if c.name.lower() == nome.lower():
                return c
    except OSError:
        pass
    return cartella / nome


# --- Meteo dell'edizione --------------------------------------------------------------------

def file_edizione(fcfg, edizione):
    """(cartella sul server, nome) dei tre file del meteo, nell'ordine del client."""
    r, ed = fcfg["regione"], str(edizione)
    return {"speaker": ("AUDIOPREVISIONI", r + ed + ".wav"),
            "icone": ("IconeMeteo", r + "_icone" + ed + ".txt"),
            "temperature": ("temperature", r + "_temp" + ed + ".txt")}


def _impronta(b):
    return hashlib.sha1(b).hexdigest()[:16]


def _iso(t):
    return t.isoformat(timespec="seconds") if t else ""


def quando_scritti(t, oggi=None):
    """«di oggi alle 18:42» oppure «del 07/11 alle 18:42»."""
    if not t:
        return ""
    if isinstance(t, str):
        t = datetime.datetime.fromisoformat(t)
    oggi = oggi or datetime.date.today()
    return ("di oggi" if t.date() == oggi else "del {:%d/%m}".format(t)) + " alle {:%H:%M}".format(t)


def _cerca(s, cartella, nome):
    """(percorso, dimensione) del file sul server. Se col nome esatto non c'è, lo cerca con maiuscole
    e minuscole diverse (Lombardia19.wav / LOMBARDIA19.wav). (None, None) se non c'è proprio."""
    p = s.percorso(cartella, nome)
    dim = s.size(p)
    if dim is not None:
        return p, dim
    try:
        nomi = s.elenco(s.percorso(cartella))
    except (OSError, EOFError, ftplib.Error) as e:
        log.warning("Non riesco a leggere l'elenco di %s: %s", cartella, e)
        nomi = []
    for n in sorted(nomi, key=lambda n: n != nome):  # prima il nome esatto
        if n.lower() == nome.lower():
            p = s.percorso(cartella, n)
            if n != nome:
                log.info("Sul server %s si chiama %s", nome, n)
            dim = s.size(p)
            # è nell'elenco ma il server non ne dice la dimensione: c'è lo stesso (IGNOTA)
            return p, (dim if dim is not None else IGNOTA)
    # ultimo modo, quello del client: dentro la cartella (partendo da quella del login) e col solo nome
    pc = s.come_client(cartella, nome)
    try:
        dim = s.size(pc)
    except (OSError, EOFError, ftplib.Error):
        dim = None
    if dim is not None:
        log.info("%s si trova solo chiedendolo come il client (dalla cartella del login)", nome)
        return pc, dim
    return None, None


IGNOTA = -1  # dimensione che il server non dice: il file si scarica senza poterla controllare


def cosa_ce(s, fcfg):
    """Per capire perché manca qualcosa: i file della regione e i segnali che ci sono sul server."""
    r = fcfg["regione"].lower()
    righe = []
    try:
        for cartella in ("AUDIOPREVISIONI", "IconeMeteo", "temperature"):
            nomi = sorted(n for n in s.elenco(s.percorso(cartella))
                          if n.lower().startswith(r) or n.upper().startswith("TERMINE_INVIO"))
            righe.append("{}: {}".format(cartella, ", ".join(nomi) or "niente di " + fcfg["regione"]))
    except (OSError, EOFError, ftplib.Error) as e:
        righe.append("non riesco a leggere le cartelle ({})".format(e))
    return "sul server ci sono · " + " · ".join(righe)


def _e_mancano(mancano, edizione, totale=3):
    if not mancano:
        return ""
    if len(mancano) >= totale:
        return " · e non ci sono nemmeno i file delle {}".format(edizione)
    return " · e mancano anche: " + ", ".join(mancano)


def _segnale(s, edizione, oggi):
    """(quando è arrivato il segnale di fine invio, cosa non va o None)."""
    p, dim = _cerca(s, "AUDIOPREVISIONI", "TERMINE_INVIO_{}.wav".format(edizione))  # anche se SIZE non va
    if dim is None:
        return None, "sul server manca ancora il segnale di fine invio delle {} (TERMINE_INVIO_{})".format(
            edizione, edizione)
    quando = s.mdtm(p)
    if quando and quando.date() < oggi:
        # come il client, la data del segnale non si guarda: se c'è, i dati sono pronti. Resta scritto nel log.
        log.warning("Il segnale di fine invio delle %s sul server porta la data del %s", edizione,
                    quando.strftime("%d/%m alle %H:%M"))
    return quando, None


def controlla_server(fcfg, edizione, oggi=None):
    """Guarda sul server se i dati dell'edizione ci sono e com'erano. Non scrive niente su disco.
    Restituisce un dizionario: pronto, testo, server, remoti {chiave: [dimensione, ora, impronta]};
    senza il segnale di fine invio anche forzabile (i file ci sono tutti) e file_del."""
    oggi = oggi or datetime.date.today()
    stati, errori = _guarda_tutti(fcfg, edizione, oggi)
    if not stati:
        raise ErroreFTP("; ".join(errori) or "utente e password del server meteo non impostati")
    st = _migliore(stati)
    st["guardati"] = [x["server"] for x in stati]
    if not st["pronto"]:
        if len(stati) > 1:
            st["testo"] += " (guardato su tutti e due i server)"
        elif errori:
            st["testo"] += " · l'altro server non risponde"
    return st


def _migliore(stati):
    """Lo stato da usare: il server con i dati pronti, altrimenti quello che ha almeno tutti i file,
    altrimenti il primo guardato."""
    return (next((x for x in stati if x["pronto"]), None)
            or next((x for x in stati if x.get("forzabile")), None) or stati[0])


def _guarda_tutti(fcfg, edizione, oggi):
    """Lo stato dell'edizione sui server, nell'ordine di ordine_server: ci si ferma al primo che ha i dati
    pronti. Così se il meteo è arrivato solo su uno dei due server lo si trova lo stesso (il client fa
    uguale: usa il server scelto e passa all'altro quando il primo non va)."""
    stati, errori = [], []
    for i, nome in enumerate(ordine_server(fcfg)):
        try:
            st = _col_server(fcfg, nome, lambda s: _stato(s, fcfg, edizione, oggi), 20 if not i else 10)
        except ErroreFTP as e:
            errori.append(str(e))
            continue
        except (OSError, EOFError, ftplib.Error) as e:
            errori.append("{}: {}".format(nome, e))
            continue
        stati.append(st)
        if st["pronto"]:
            break
    if errori:
        log.warning("Server meteo: %s", "; ".join(errori))
    return stati, errori


def _stato(s, fcfg, edizione, oggi):
    """Lo stato dell'edizione sul server a cui si è collegati."""
    quando, problema = _segnale(s, edizione, oggi)
    remoti, mancano, recente = {}, [], None
    for chiave, (cartella, nome) in file_edizione(fcfg, edizione).items():
        p, dim = _cerca(s, cartella, nome)
        if dim is None:
            mancano.append(nome)
            continue
        t = s.mdtm(p)
        if t and (recente is None or t > recente):
            recente = t
        # i file di testo sono piccoli: li si legge per accorgersi anche di una correzione
        # che non cambia la dimensione (una temperatura da 6 a 7)
        imp = _impronta(s.leggi(p)) if chiave != "speaker" and not problema else ""
        remoti[chiave] = [dim, _iso(t), imp]
    stato = {"pronto": False, "server": s.nome, "remoti": remoti, "file_del": _iso(recente),
             "motore": s.motore_usato}
    if problema:
        stato["forzabile"] = not mancano
        if not mancano and recente:
            problema += " · i file che ci sono sono " + quando_scritti(recente, oggi)
        return dict(stato, testo=problema + _e_mancano(mancano, edizione))
    if mancano:
        return dict(stato, testo="sul server manca ancora: " + ", ".join(mancano))
    return dict(stato, pronto=True, segnale=_iso(quando),
                testo="dati delle {} pronti sul server {}{}".format(
                    edizione, s.nome, " (inviati alle {:%H:%M})".format(quando) if quando else ""))


def _in_ascii(path):
    """Come il client: il file delle temperature letto e riscritto in ASCII (accenti → ?)."""
    raw = Path(path).read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        txt = raw[3:].decode("utf-8", "replace")
    elif raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        txt = raw.decode("utf-16", "replace")
    else:
        txt = raw.decode("ascii", "replace")
    Path(path).write_bytes(txt.encode("ascii", "replace"))


def scrivi_edizione(path, regione, edizione, oggi=None):
    """Edizione.txt come lo scrive il client (UTF-16 con BOM, righe che finiscono con |)."""
    d = oggi or datetime.date.today()
    data = "{} {} {} {}".format(GIORNI[d.weekday()], d.day, MESI[d.month - 1], d.year)
    testo = "Meteo TGR  {}|\r\n{}|\r\nEdizione ore {}|\r\n".format(regione, data, edizione)
    tmp = Path(str(path) + ".scarico")
    tmp.write_bytes(b"\xff\xfe" + testo.encode("utf-16-le"))
    sostituisci(tmp, path)


def scarica_edizione(fcfg, destinazioni, edizione, avanzamento=None, annulla=None, senza_segnale=False,
                     oggi=None):
    """Scarica i tre file del meteo. destinazioni: {chiave: Path sul disco} (dove li legge il meteo).
    Senza il segnale di fine invio di oggi dà SenzaSegnale, a meno di senza_segnale=True
    (l'operatore ha deciso di scaricare lo stesso i file che ci sono).
    Restituisce il rapporto con i dati remoti per riconoscere poi se sul server c'è qualcosa di nuovo."""
    oggi = oggi or datetime.date.today()
    stati, errori = _guarda_tutti(fcfg, edizione, oggi)
    if not stati:
        raise ErroreFTP("; ".join(errori) or "utente e password del server meteo non impostati")
    scelto = _migliore(stati)["server"]  # il server che ha i dati (o, se nessuno li ha, il primo)
    dove = (" (guardato su tutti e due i server)" if len(stati) > 1
            else " · l'altro server non risponde" if errori else "")
    def lavoro(s):
        quando, problema = _segnale(s, edizione, oggi)
        da_fare, mancano, recente = [], [], None
        for chiave, (cartella, nome) in file_edizione(fcfg, edizione).items():
            p, dim = _cerca(s, cartella, nome)
            if dim is None:
                mancano.append(nome)
                continue
            t = s.mdtm(p)
            if t and (recente is None or t > recente):
                recente = t
            da_fare.append((chiave, p, dim, nome))
        sul_server = ""
        if mancano:
            sul_server = cosa_ce(s, fcfg)
            log.warning("Sul server mancano %s; %s", ", ".join(mancano), sul_server)
        if problema and not senza_segnale:
            raise SenzaSegnale(problema + _e_mancano(mancano, edizione) + dove, recente, mancano, sul_server)
        # Come il client: anche se il server dice che un file non c'è (o non lo fa vedere nell'elenco),
        # si prova lo stesso a scaricarlo. Solo se nemmeno il download riesce il file manca davvero.
        for chiave, (cartella, nome) in file_edizione(fcfg, edizione).items():
            if nome in mancano:
                da_fare.append((chiave, s.percorso(cartella, nome), IGNOTA, nome))
        da_fare.sort(key=lambda x: list(file_edizione(fcfg, edizione)).index(x[0]))
        if problema:
            log.warning("Scarico i dati delle %s senza il segnale di fine invio (%s); i file sono %s",
                        edizione, problema, quando_scritti(recente, oggi) or "di data sconosciuta")
            quando = None  # il segnale non c'è (o non è di oggi): quando arriverà, si vedrà se i file sono nuovi
        totale = sum(max(0, d) for _, _, d, _ in da_fare) or 1
        fatto = [0]

        def passo(n):
            fatto[0] += n
            if avanzamento:
                avanzamento(min(1.0, fatto[0] / totale))

        temporanei, remoti, no = {}, {}, []
        try:
            for chiave, p, dim, nome in da_fare:
                dest = nome_su_disco(Path(destinazioni[chiave]).parent, Path(destinazioni[chiave]).name)
                try:
                    tmp = s.scarica(p, dest, dim if dim >= 0 else None, passo, annulla)
                except ftplib.error_perm as e:
                    try:  # un'ultima prova, chiesto proprio come lo chiede il client
                        if isinstance(p, tuple):
                            raise
                        p = s.come_client(file_edizione(fcfg, edizione)[chiave][0], nome)
                        tmp = s.scarica(p, dest, None, passo, annulla)
                        log.info("%s si è scaricato solo chiedendolo come il client", nome)
                    except ftplib.error_perm:
                        if nome not in mancano:
                            raise e
                        no.append("{} (il server risponde: {})".format(nome, str(e).strip()[:80]))
                        continue
                if nome in mancano:
                    log.warning("Il server diceva che %s non c'era, ma si è scaricato (%d byte)", nome,
                                tmp.stat().st_size)
                    t = s.mdtm(p)
                    if t and (recente is None or t > recente):
                        recente = t
                if dim < 0:
                    dim = tmp.stat().st_size
                    if not dim:
                        _togli(tmp)
                        no.append("{} (sul server è vuoto)".format(nome))
                        continue
                temporanei[chiave] = (tmp, dest)
                t = s.mdtm(p)
                imp = _impronta(tmp.read_bytes()) if chiave != "speaker" else ""
                remoti[chiave] = [dim, t.isoformat(timespec="seconds") if t else "", imp]
            if no:
                raise SenzaSegnale("sul server manca ancora: " + ", ".join(no) + dove, recente,
                                   [n.split(" (")[0] for n in no], sul_server)
            _in_ascii(temporanei["temperature"][0])
            # tutto è arrivato intero: ora si sostituiscono i file
            completi = []
            for tmp, dest in temporanei.values():
                sostituisci(tmp, dest)
                st = dest.stat()
                completi.append([str(dest), st.st_size, st.st_mtime])
        finally:
            for tmp, _ in temporanei.values():
                _togli(tmp)
        cartella_dati = Path(destinazioni["icone"]).parent
        try:
            scrivi_edizione(nome_su_disco(cartella_dati, "Edizione.txt"), fcfg["regione"], edizione)
        except OSError as e:
            log.warning("Non riesco a scrivere Edizione.txt: %s", e)
        log.info("Scaricati dal server %s%s i dati delle %s: %s", s.nome,
                 " (col componente di Windows, quello del client)" if s.motore_usato == "windows" else "",
                 edizione, ", ".join(str(d) for _, d in temporanei.values()))
        return {"server": s.nome, "remoti": remoti, "segnale": _iso(quando),
                "senza_segnale": bool(problema), "file_del": _iso(recente), "motore": s.motore_usato,
                "file": {k: str(d) for k, (_, d) in temporanei.items()},
                "completi": completi}  # scritti interi da qui: non serve aspettare che "si fermino"

    return _col_server(fcfg, scelto, lavoro)


# --- Sponsor ----------------------------------------------------------------------------------

def _prima_riga(b):
    for enc in ("utf-8-sig", "latin-1"):
        try:
            return b.decode(enc).splitlines()[0].strip() if b.strip() else ""
        except (UnicodeDecodeError, IndexError):
            continue
    return ""


def sponsor_sul_server(fcfg):
    """Il nome dello sponsor in onda secondo il server."""
    with Server(fcfg) as s:
        return _prima_riga(s.leggi(s.percorso("Sponsor", "NomeSponsor.txt")))


def sponsor_locale(file_nome):
    try:
        return _prima_riga(Path(file_nome).read_bytes())
    except OSError:
        return ""


def crea_video_sponsor(ffmpeg, fotogrammi, audio, dest):
    """Sponsor.mov come lo crea convert.bat (HEVC 1080 25 fps, ogni fotogramma intero, audio copiato):
    con la scheda NVIDIA se c'è, altrimenti col processore."""
    dest = Path(dest)
    with tempfile.TemporaryDirectory(prefix="sponsor_") as td:
        lista = Path(td) / "list.txt"
        lista.write_text("".join("file '{}'\n".format(str(f).replace("'", r"'\''")) for f in fotogrammi),
                         encoding="utf-8")
        tmp = dest.with_name(dest.stem + ".scarico" + dest.suffix)
        base = [ffmpeg, "-v", "error", "-nostdin", "-y", "-r", "25", "-f", "concat", "-safe", "0",
                "-i", str(lista), "-i", str(audio), "-vf", "scale=1920:1080", "-pix_fmt", "yuv420p",
                "-c:a", "copy", "-g", "1"]
        prove = [["-c:v", "hevc_nvenc", "-preset", "p4", "-rc", "constqp", "-qp", "10"],
                 ["-c:v", "libx265", "-preset", "fast", "-x265-params", "keyint=1:qp=10:log-level=error"]]
        errore = ""
        for cod, attesa in zip(prove, (180, 1800)):  # la scheda video che non risponde non ferma tutto
            try:
                r = subprocess.run(base + cod + [str(tmp)], capture_output=True, text=True, timeout=attesa,
                                   **({"creationflags": 0x08000000} if os.name == "nt" else {}))
            except subprocess.TimeoutExpired:
                errore = "{} non ha finito in {} secondi".format(cod[1], attesa)
                log.warning("Sponsor: %s", errore)
                _togli(tmp)
                continue
            except OSError as e:
                raise ErroreFTP("non riesco a creare {}: ffmpeg non parte ({})".format(dest.name, e))
            if r.returncode == 0 and tmp.is_file() and tmp.stat().st_size > 0:
                sostituisci(tmp, dest)
                return cod[1]
            errore = (r.stderr or "").strip()[-300:]
            _togli(tmp)
        raise ErroreFTP("non riesco a creare {}: {}".format(dest.name, errore))


def aggiorna_sponsor(fcfg, cartella_meteo, nome_video, ffmpeg, avanzamento=None, annulla=None, server=None):
    """Se lo sponsor sul server è diverso da quello in NomeSponsor.txt lo scarica (audio e fotogrammi
    in _sponsor) e ricrea il video dello sponsor. NomeSponsor.txt si aggiorna solo alla fine:
    se qualcosa va storto la volta dopo si riprova. Restituisce (vecchio, nuovo, aggiornato)."""
    cartella_meteo = Path(cartella_meteo)
    file_nome = nome_su_disco(cartella_meteo, "NomeSponsor.txt")
    vecchio = sponsor_locale(file_nome)
    with Server(fcfg, prima=server) as s:  # lo stesso server da cui è arrivato il meteo
        nuovo_b = s.leggi(s.percorso("Sponsor", "NomeSponsor.txt"))
        nuovo = _prima_riga(nuovo_b)
        if not nuovo or nuovo == vecchio:
            return vecchio, nuovo, False
        log.info("Sponsor cambiato sul server: %r → %r", vecchio, nuovo)
        cartella_sp = nome_su_disco(cartella_meteo, "_sponsor")
        cartella_sp.mkdir(exist_ok=True)
        tga_dir = s.percorso("Sponsor", "TGA")
        nomi = sorted(n for n in s.elenco(tga_dir) if n not in (".", ".."))
        if not nomi:
            raise ErroreFTP("sul server non ci sono i fotogrammi del nuovo sponsor (Sponsor/TGA)")
        lavori = [(s.percorso("Sponsor", "Audio", "Sponsor48k16b.wav"),
                   nome_su_disco(cartella_sp, "Sponsor48k16b.wav"))]
        lavori += [(tga_dir + "/" + n, nome_su_disco(cartella_sp, n)) for n in nomi]
        for i, (p, dest) in enumerate(lavori):
            tmp = s.scarica(p, dest, s.size(p), annulla=annulla)
            sostituisci(tmp, dest)
            if avanzamento:
                avanzamento((i + 1) / (len(lavori) + 3))
    fotogrammi = [d for _, d in lavori[1:]]
    cod = crea_video_sponsor(ffmpeg, fotogrammi, lavori[0][1], nome_su_disco(cartella_meteo, nome_video))
    tmp = Path(str(file_nome) + ".scarico")
    tmp.write_bytes(nuovo_b)
    sostituisci(tmp, file_nome)
    log.info("Sponsor aggiornato: %s (%d fotogrammi, %s)", nuovo, len(fotogrammi), cod)
    return vecchio, nuovo, True


# --- Memoria di cosa si è scaricato --------------------------------------------------------

class Memoria:
    """Cosa si è scaricato oggi per ogni edizione (accanto alle impostazioni)."""

    def __init__(self, path):
        self.path = Path(path)

    def _tutto(self):
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def di_oggi(self, edizione, oggi=None):
        e = self._tutto().get(str(edizione)) or {}
        return e if e.get("giorno") == (oggi or datetime.date.today()).isoformat() else None

    def salva(self, edizione, rapporto):
        tutto = self._tutto()
        tutto[str(edizione)] = dict(rapporto, giorno=datetime.date.today().isoformat(),
                                    quando=datetime.datetime.now().isoformat(timespec="seconds"))
        try:
            tmp = Path(str(self.path) + ".tmp")
            tmp.write_text(json.dumps(tutto, indent=2, ensure_ascii=False), encoding="utf-8")
            sostituisci(tmp, self.path)
        except OSError as e:
            log.warning("Non riesco a salvare %s: %s", self.path.name, e)


    def completa(self, edizione, remoti, segnale=""):
        """Aggiunge a quello che si è scaricato oggi com'erano i file sul server (dopo un download fatto
        col client, che non lo dice), senza cambiare l'ora del download."""
        tutto = self._tutto()
        e = tutto.get(str(edizione))
        if not e:
            return
        e.update(remoti=remoti, segnale=segnale)
        try:
            tmp = Path(str(self.path) + ".tmp")
            tmp.write_text(json.dumps(tutto, indent=2, ensure_ascii=False), encoding="utf-8")
            sostituisci(tmp, self.path)
        except OSError as err:
            log.warning("Non riesco a salvare %s: %s", self.path.name, err)


def ci_sono_novita(stato, memoria, destinazioni):
    """Sul server c'è qualcosa che non si è ancora scaricato (o i file sul disco non ci sono più)?"""
    if not stato.get("pronto"):
        return False
    if not memoria:
        return True
    for k, d in destinazioni.items():
        if not nome_su_disco(Path(d).parent, Path(d).name).is_file():
            return True
    vecchi = memoria.get("remoti") or {}
    for k, (dim, ora, imp) in (stato.get("remoti") or {}).items():
        v = vecchi.get(k)
        if not v or (dim >= 0 and v[0] >= 0 and v[0] != dim) or (ora and v[1] and ora != v[1]) or (imp and v[2] and imp != v[2]):
            return True
    return bool(stato.get("segnale") and memoria.get("segnale") and stato["segnale"] != memoria["segnale"])
