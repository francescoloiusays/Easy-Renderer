#!/usr/bin/env python3
"""I programmi che la Regia Meteo fa partire (ffmpeg, ffprobe, PowerShell) non devono sopravviverle.

Su Windows un processo figlio resta vivo anche quando chi l'ha lanciato si chiude o cade: un ffmpeg rimasto
lì tiene aperto il file del meteo e il meteo dopo non si crea («il file è utilizzato da un altro processo»).
Con «Regia Meteo.bat» (pyw) succede sempre, perché il lanciatore di Python lascia andare i nipoti.

Che cosa fa:
  - installa(): da lì in poi ogni processo lanciato con subprocess finisce in un «gruppo» di Windows (Job
    Object) che Windows chiude da solo, con tutto quello che c'è dentro, quando la regia finisce: con Esci,
    se cade, se la si chiude dalla Gestione attività. Su Mac e Linux i figli si tengono solo in un elenco;
  - chiudi_figli(): chiude subito i figli ancora vivi (con Esci, prima di uscire);
  - chiudi_orfani(): chiude gli ffmpeg/ffprobe di questa cartella rimasti senza padre (lasciati da una regia
    chiusa male prima di questa versione). Quelli di una regia o di un «Meteo automatico» ancora vivi no;
  - avvia_libero(): per i programmi che devono restare aperti anche dopo (CubeNGMeteo Client, Esplora risorse).
Se qualcosa non va la regia funziona come prima: il motivo è nel log.
"""
import logging
import os
import subprocess
import threading
import weakref
from pathlib import Path

log = logging.getLogger("regia_meteo")
VERSIONE = "28/11/2026-25"  # uguale in tutti i file .py: se non lo è, la regia dice di ricopiarli tutti

WINDOWS = os.name == "nt"
BASE = Path(__file__).resolve().parent
NOMI_ORFANI = ("ffmpeg.exe", "ffprobe.exe")

_PopenOriginale = subprocess.Popen
_figli = weakref.WeakSet()
_lucchetto = threading.Lock()
_gruppo = None  # il Job Object di Windows (un handle), se c'è

if WINDOWS:
    import ctypes
    from ctypes import wintypes

    _k = ctypes.WinDLL("kernel32", use_last_error=True)

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [(n, ctypes.c_ulonglong) for n in ("Read", "Write", "Other", "ReadT", "WriteT", "OtherT")]

    class _BASIC_LIMIT(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class _EXTENDED_LIMIT(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", _BASIC_LIMIT), ("IoInfo", _IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
                    ("szExeFile", wintypes.WCHAR * 260)]

    def _tipi(fn, ritorno, *argomenti):
        fn.restype, fn.argtypes = ritorno, list(argomenti)

    _tipi(_k.CreateJobObjectW, wintypes.HANDLE, ctypes.c_void_p, wintypes.LPCWSTR)
    _tipi(_k.SetInformationJobObject, wintypes.BOOL, wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    _tipi(_k.AssignProcessToJobObject, wintypes.BOOL, wintypes.HANDLE, wintypes.HANDLE)
    _tipi(_k.TerminateJobObject, wintypes.BOOL, wintypes.HANDLE, wintypes.UINT)
    _tipi(_k.CreateToolhelp32Snapshot, wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD)
    _tipi(_k.Process32FirstW, wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W))
    _tipi(_k.Process32NextW, wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W))
    _tipi(_k.OpenProcess, wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    _tipi(_k.QueryFullProcessImageNameW, wintypes.BOOL, wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
          ctypes.POINTER(wintypes.DWORD))
    _tipi(_k.GetProcessTimes, wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(ctypes.c_uint64),
          ctypes.POINTER(ctypes.c_uint64), ctypes.POINTER(ctypes.c_uint64), ctypes.POINTER(ctypes.c_uint64))
    _tipi(_k.TerminateProcess, wintypes.BOOL, wintypes.HANDLE, wintypes.UINT)
    _tipi(_k.CloseHandle, wintypes.BOOL, wintypes.HANDLE)

    JOB_EXTENDED_LIMIT = 9
    KILL_ON_JOB_CLOSE = 0x2000
    SNAPPROCESS = 0x2
    QUERY_LIMITED = 0x1000
    TERMINATE = 0x0001
    INVALIDO = ctypes.c_void_p(-1).value


def _crea_gruppo():
    """Il Job Object che chiude i processi dentro quando si chiude il suo handle (cioè quando la regia finisce)."""
    h = _k.CreateJobObjectW(None, None)
    if not h:
        raise OSError("CreateJobObject: errore {}".format(ctypes.get_last_error()))
    info = _EXTENDED_LIMIT()
    info.BasicLimitInformation.LimitFlags = KILL_ON_JOB_CLOSE
    if not _k.SetInformationJobObject(h, JOB_EXTENDED_LIMIT, ctypes.byref(info), ctypes.sizeof(info)):
        errore = ctypes.get_last_error()
        _k.CloseHandle(h)
        raise OSError("SetInformationJobObject: errore {}".format(errore))
    return h


def _nel_gruppo(proc):
    """Mette il processo appena partito nel gruppo. Se Windows non vuole resta solo nell'elenco."""
    if _gruppo is None or getattr(proc, "_handle", None) is None:
        return
    if not _k.AssignProcessToJobObject(_gruppo, int(proc._handle)):
        log.warning("Processo %s non legato alla regia (errore %s): con Esci lo chiudo lo stesso",
                    proc.pid, ctypes.get_last_error())


class _PopenSeguito(_PopenOriginale):
    """subprocess.Popen che si ricorda il processo (e su Windows lo lega alla regia)."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        with _lucchetto:
            _figli.add(self)
        if WINDOWS:
            try:
                _nel_gruppo(self)
            except Exception:  # noqa: BLE001 - il processo è partito comunque: non lo si ferma per questo
                log.exception("Processo non legato alla regia")


def installa():
    """Da adesso ogni processo lanciato con subprocess si segue. True se su Windows c'è anche il gruppo."""
    global _gruppo
    subprocess.Popen = _PopenSeguito  # anche subprocess.run passa da qui
    if not WINDOWS or _gruppo is not None:
        return _gruppo is not None
    try:
        _gruppo = _crea_gruppo()
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("I processi lanciati dalla regia non si chiudono da soli se cade: %s", e)
        return False


def avvia_libero(cmd, **kw):
    """Un programma che deve restare aperto anche quando la regia si chiude (non legato, non seguito)."""
    return _PopenOriginale(cmd, **kw)


def chiudi_figli():
    """Chiude subito i processi lanciati dalla regia ancora vivi. Restituisce quanti ne ha chiusi."""
    with _lucchetto:
        vivi = [p for p in list(_figli) if p.poll() is None]
    for p in vivi:
        try:
            p.kill()
        except OSError:
            pass
    for p in vivi:
        try:
            p.wait(3)
        except (OSError, subprocess.SubprocessError):
            log.warning("Il processo %s non si chiude", p.pid)
    if vivi:
        log.info("Chiusi %d processi rimasti al lavoro: %s", len(vivi),
                 ", ".join("{} ({})".format(_nome(p), p.pid) for p in vivi))
    if _gruppo is not None:
        _k.TerminateJobObject(_gruppo, 1)  # anche quelli che non si sono visti
    return len(vivi)


def esci_deciso(codice=0):
    """Esci della regia: chiude i figli e termina il processo anche se un lavoro è rimasto appeso."""
    try:
        chiudi_figli()
    except Exception:  # noqa: BLE001
        log.exception("Processi non chiusi")
    logging.shutdown()
    os._exit(codice)


def _nome(p):
    a = p.args
    primo = a[0] if isinstance(a, (list, tuple)) and a else a
    return Path(str(primo)).name


# --- Gli orfani lasciati da prima -------------------------------------------------------------

def _processi():
    """{pid: (padre, nome)} di tutti i processi del PC."""
    tutti = {}
    snap = _k.CreateToolhelp32Snapshot(SNAPPROCESS, 0)
    if not snap or snap == INVALIDO:
        raise OSError("CreateToolhelp32Snapshot: errore {}".format(ctypes.get_last_error()))
    try:
        e = _PROCESSENTRY32W()
        e.dwSize = ctypes.sizeof(e)
        ok = _k.Process32FirstW(snap, ctypes.byref(e))
        while ok:
            tutti[e.th32ProcessID] = (e.th32ParentProcessID, e.szExeFile)
            ok = _k.Process32NextW(snap, ctypes.byref(e))
    finally:
        _k.CloseHandle(snap)
    return tutti


def _apri(pid, diritti):
    h = _k.OpenProcess(diritti, False, pid)
    return h or None


def _nato(h):
    """Quando è partito il processo (unità di Windows), None se non si sa."""
    c, x, k_, u = ctypes.c_uint64(), ctypes.c_uint64(), ctypes.c_uint64(), ctypes.c_uint64()
    if _k.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(x), ctypes.byref(k_), ctypes.byref(u)):
        return c.value
    return None


def _percorso(h):
    buf = ctypes.create_unicode_buffer(1024)
    n = wintypes.DWORD(len(buf))
    if _k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
        return buf.value
    return ""


def _padre_vivo(padre, nato_figlio, tutti):
    """Il padre c'è ancora? Un pid riusato da un processo partito dopo il figlio non conta."""
    if padre not in tutti:
        return False
    h = _apri(padre, QUERY_LIMITED)
    if not h:
        return True  # c'è ma non si lascia guardare (di un altro utente): meglio non toccare il figlio
    try:
        nato = _nato(h)
    finally:
        _k.CloseHandle(h)
    return nato is None or nato_figlio is None or nato <= nato_figlio


def chiudi_orfani(cartella=None):
    """Chiude ffmpeg/ffprobe partiti da questa cartella il cui padre non c'è più. Restituisce quanti."""
    if not WINDOWS:
        return 0
    cartella = os.path.normcase(str(Path(cartella or BASE).resolve()))
    chiusi = 0
    try:
        tutti = _processi()
    except OSError as e:
        log.warning("Non riesco a guardare i processi rimasti aperti: %s", e)
        return 0
    for pid, (padre, nome) in tutti.items():
        if nome.lower() not in NOMI_ORFANI:
            continue
        h = _apri(pid, QUERY_LIMITED | TERMINATE)
        if not h:
            continue
        try:
            dove = os.path.normcase(os.path.dirname(_percorso(h)))
            if dove != cartella or _padre_vivo(padre, _nato(h), tutti):
                continue
            if _k.TerminateProcess(h, 1):
                chiusi += 1
                log.warning("Chiuso %s (pid %s) rimasto aperto da una regia chiusa male", nome, pid)
        finally:
            _k.CloseHandle(h)
    return chiusi
