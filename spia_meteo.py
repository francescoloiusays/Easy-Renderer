#!/usr/bin/env python3
"""La spia della Regia Meteo: un'icona colorata accanto all'orologio di Windows (rossa, gialla, verde),
con gli avvisi di Windows e un menu (tasto destro: Apri, Esci). Solo Windows; altrove non fa niente.
Gialla e verde hanno anche la versione con scritto 14 o 19 (spia_gialla_14.ico…): si vede di quale
edizione è il meteo che si sta facendo o che è già nella cartella di destinazione.

Usa soltanto le funzioni di Windows (shell32, user32), senza altri programmi da installare. La spia vive in
un suo filo con una sua finestra invisibile, che riceve i clic; alla regia arrivano come parole
("apri", "esci") attraverso la funzione su_evento, chiamata da quel filo: chi la riceve deve solo
mettere la parola in una coda.

Se qualcosa non va (Windows vecchio, icone illeggibili) avvia() restituisce False e la regia funziona
come prima, senza spia.
"""
import logging
import os
import threading
from pathlib import Path

log = logging.getLogger("regia_meteo")
VERSIONE = "28/11/2026-25"  # uguale in tutti i file .py: se non lo è, la regia dice di ricopiarli tutti

WINDOWS = os.name == "nt"
BASE = Path(__file__).resolve().parent
COLORI = {"rossa": (217, 48, 37), "gialla": (249, 171, 0), "verde": (24, 128, 56), "grigia": (154, 160, 166)}
CLASSE = "RaiTGR.RegiaMeteo.Spia"       # il nome della finestra invisibile: serve a ritrovare la regia già aperta
UNICA = "RaiTGR.RegiaMeteo.Finestra"    # il segno che una Regia Meteo è già aperta
EDIZIONI = (14, 19)
CON_NUMERO = ("gialla", "verde")        # i colori che hanno anche l'icona con l'edizione scritta sopra
CARATTERI = ("arialbd.ttf", "Arial Bold.ttf", "segoeuib.ttf", "DejaVuSans-Bold.ttf",
             "/System/Library/Fonts/Supplemental/Arial Bold.ttf", "/Library/Fonts/Arial Bold.ttf")


MISURE = (16, 20, 24, 32, 40, 48, 64)


def nome_icona(colore, edizione=None):
    """"gialla" oppure, con l'edizione, "gialla_14": la chiave dell'icona e la fine del nome del file."""
    return "{}_{}".format(colore, edizione) if edizione and colore in CON_NUMERO else colore


def file_icona(colore, cartella=None):
    return Path(cartella or BASE) / "spia_{}.ico".format(colore)


def tutte_le_icone():
    """{nome: (rgb, edizione o None)}: i quattro dischi e le gialle e verdi con 14 e 19."""
    icone = {c: (rgb, None) for c, rgb in COLORI.items()}
    for c in CON_NUMERO:
        for ed in EDIZIONI:
            icone[nome_icona(c, ed)] = (COLORI[c], ed)
    return icone


def _carattere(ImageFont, punti):
    for nome in CARATTERI:
        try:
            return ImageFont.truetype(nome, punti)
        except OSError:
            continue
    try:
        return ImageFont.load_default(punti)  # Pillow 10.1 e successivi
    except TypeError:
        return ImageFont.load_default()


def _disco(rgb, n, numero=None):
    """Il disco colorato col bordo scuro, disegnato a 4 volte la misura e poi rimpicciolito (bordi lisci).
    Col numero il disco riempie l'icona e il riflesso non c'è: a 16 pixel le cifre devono leggersi."""
    from PIL import Image, ImageDraw, ImageFont
    k = n * 4
    im = Image.new("RGBA", (k, k), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    scuro = tuple(int(c * 0.55) for c in rgb)
    if numero is None:
        chiaro = tuple(min(255, int(c + (255 - c) * 0.45)) for c in rgb)
        f = k / 256
        d.ellipse((10 * f, 10 * f, k - 11 * f, k - 11 * f), fill=scuro + (255,))
        d.ellipse((30 * f, 30 * f, k - 31 * f, k - 31 * f), fill=rgb + (255,))
        d.ellipse((66 * f, 52 * f, 150 * f, 120 * f), fill=chiaro + (255,))   # il riflesso, in alto a sinistra
    else:
        bordo = max(4, round(k * 0.05))
        d.ellipse((0, 0, k - 1, k - 1), fill=scuro + (255,))
        d.ellipse((bordo, bordo, k - 1 - bordo, k - 1 - bordo), fill=rgb + (255,))
        testo = str(numero)
        # sul giallo cifre scure, sul verde bianche: il contrasto più forte a 16 pixel
        chiaro_sfondo = sum(rgb) / 3 > 110
        colore_testo = tuple(int(c * 0.22) for c in rgb) + (255,) if chiaro_sfondo else (255, 255, 255, 255)
        punti = round(k * 0.66)
        car = _carattere(ImageFont, punti)
        x0, y0, x1, y1 = d.textbbox((0, 0), testo, font=car)
        largo = k * 0.84  # le due cifre stanno dentro il disco
        if x1 - x0 > largo:
            car = _carattere(ImageFont, max(8, round(punti * largo / (x1 - x0))))
            x0, y0, x1, y1 = d.textbbox((0, 0), testo, font=car)
        d.text(((k - (x1 - x0)) / 2 - x0, (k - (y1 - y0)) / 2 - y0), testo, font=car, fill=colore_testo)
    return im.resize((n, n), Image.LANCZOS)


def crea_icone(cartella=None, di_nuovo=False):
    """Scrive le icone della spia dove mancano. Restituisce quelle che ci sono: {nome: file}."""
    fatte = {}
    for nome, (rgb, numero) in tutte_le_icone().items():
        f = file_icona(nome, cartella)
        if di_nuovo or not f.is_file():
            try:
                immagini = [_disco(rgb, m, numero) for m in MISURE]
                immagini[-1].save(f, sizes=[(m, m) for m in MISURE], append_images=immagini[:-1])
            except Exception as e:  # noqa: BLE001
                log.warning("Non riesco a scrivere %s: %s", f.name, e)
        if f.is_file():
            fatte[nome] = f
    return fatte


if WINDOWS:
    import ctypes
    from ctypes import wintypes

    LRESULT = ctypes.c_ssize_t
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

    class WNDCLASSW(ctypes.Structure):
        _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                    ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                    ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HANDLE),
                    ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]

    class GUID(ctypes.Structure):
        _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD),
                    ("Data4", ctypes.c_ubyte * 8)]

    class NOTIFYICONDATAW(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("hWnd", wintypes.HWND), ("uID", wintypes.UINT),
                    ("uFlags", wintypes.UINT), ("uCallbackMessage", wintypes.UINT), ("hIcon", wintypes.HICON),
                    ("szTip", wintypes.WCHAR * 128), ("dwState", wintypes.DWORD), ("dwStateMask", wintypes.DWORD),
                    ("szInfo", wintypes.WCHAR * 256), ("uTimeout", wintypes.UINT),
                    ("szInfoTitle", wintypes.WCHAR * 64), ("dwInfoFlags", wintypes.DWORD),
                    ("guidItem", GUID), ("hBalloonIcon", wintypes.HICON)]

    # librerie proprie: i tipi dichiarati qui non toccano quelli usati dagli altri file del programma
    _u = ctypes.WinDLL("user32", use_last_error=True)
    _s = ctypes.WinDLL("shell32", use_last_error=True)
    _k = ctypes.WinDLL("kernel32", use_last_error=True)

    def _tipi(fn, ritorno, *argomenti):
        fn.restype, fn.argtypes = ritorno, list(argomenti)

    _tipi(_k.GetModuleHandleW, wintypes.HMODULE, wintypes.LPCWSTR)
    _tipi(_k.CreateMutexW, wintypes.HANDLE, ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
    _tipi(_u.RegisterClassW, wintypes.ATOM, ctypes.POINTER(WNDCLASSW))
    _tipi(_u.UnregisterClassW, wintypes.BOOL, wintypes.LPCWSTR, wintypes.HINSTANCE)
    _tipi(_u.CreateWindowExW, wintypes.HWND, wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
          ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND, wintypes.HMENU,
          wintypes.HINSTANCE, ctypes.c_void_p)
    _tipi(_u.DefWindowProcW, LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    _tipi(_u.DestroyWindow, wintypes.BOOL, wintypes.HWND)
    _tipi(_u.GetMessageW, ctypes.c_int, ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT)
    _tipi(_u.TranslateMessage, wintypes.BOOL, ctypes.POINTER(wintypes.MSG))
    _tipi(_u.DispatchMessageW, LRESULT, ctypes.POINTER(wintypes.MSG))
    _tipi(_u.PostMessageW, wintypes.BOOL, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    _tipi(_u.PostQuitMessage, None, ctypes.c_int)
    _tipi(_u.RegisterWindowMessageW, wintypes.UINT, wintypes.LPCWSTR)
    _tipi(_u.LoadImageW, wintypes.HANDLE, wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int,
          ctypes.c_int, wintypes.UINT)
    _tipi(_u.DestroyIcon, wintypes.BOOL, wintypes.HICON)
    _tipi(_u.GetSystemMetrics, ctypes.c_int, ctypes.c_int)
    _tipi(_u.CreatePopupMenu, wintypes.HMENU)
    _tipi(_u.AppendMenuW, wintypes.BOOL, wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR)
    _tipi(_u.TrackPopupMenu, ctypes.c_int, wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int,
          wintypes.HWND, ctypes.c_void_p)
    _tipi(_u.DestroyMenu, wintypes.BOOL, wintypes.HMENU)
    _tipi(_u.GetCursorPos, wintypes.BOOL, ctypes.POINTER(wintypes.POINT))
    _tipi(_u.SetForegroundWindow, wintypes.BOOL, wintypes.HWND)
    _tipi(_u.FindWindowW, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR)
    _tipi(_s.Shell_NotifyIconW, wintypes.BOOL, wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW))

    WM_NULL, WM_DESTROY, WM_CLOSE = 0x0000, 0x0002, 0x0010
    WM_LBUTTONUP, WM_LBUTTONDBLCLK, WM_RBUTTONUP, WM_CONTEXTMENU = 0x0202, 0x0203, 0x0205, 0x007B
    NIN_BALLOONUSERCLICK = 0x0405
    WM_APP = 0x8000
    WM_SPIA, WM_MOSTRA, WM_APPLICA = WM_APP + 1, WM_APP + 2, WM_APP + 3
    NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
    NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_INFO = 0x01, 0x02, 0x04, 0x10
    NIIF = {"": 1, "info": 1, "attenzione": 2, "errore": 3}
    _mutex = []  # tenuto vivo finché il programma è aperto


def disponibile():
    return WINDOWS


def gia_aperta():
    """Su Windows: True se una Regia Meteo è già aperta (magari nascosta, con la sola spia). In quel caso le
    chiede di mostrare la finestra: chi chiama deve solo uscire. Va chiamata una volta, all'avvio."""
    if not WINDOWS:
        return False
    try:
        ctypes.set_last_error(0)
        h = _k.CreateMutexW(None, False, UNICA)
        gia = ctypes.get_last_error() == 183  # ERROR_ALREADY_EXISTS
        if h:
            _mutex.append(h)
        if not gia:
            return False
        w = _u.FindWindowW(CLASSE, None)
        if not w:
            return False  # aperta, ma senza spia: non la si può chiamare, se ne apre un'altra come prima
        _u.PostMessageW(w, WM_MOSTRA, 0, 0)
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("Non riesco a sapere se la Regia Meteo è già aperta: %s", e)
        return False


class Spia:
    """L'icona accanto all'orologio. su_evento("apri" | "esci") è chiamata dal filo della spia."""

    def __init__(self, su_evento, cartella=None):
        self.su_evento = su_evento
        self.cartella = Path(cartella or BASE)
        self.attiva = False
        self.hwnd = None
        self._filo = None
        self._pronta = threading.Event()
        self._lucchetto = threading.Lock()
        self._voluto = {"colore": "grigia", "testo": "Regia Meteo", "avviso": None}
        self._icone = {}
        self._messa = False

    # --- dalla regia (qualsiasi filo) ---

    def avvia(self):
        """Fa comparire la spia. False se non si può (non è Windows, o Windows non la accetta)."""
        if not WINDOWS or self._filo:
            return self.attiva
        self._filo = threading.Thread(target=self._gira, daemon=True, name="spia")
        self._filo.start()
        self._pronta.wait(8)
        return self.attiva

    def metti(self, colore, testo):
        """Il colore della spia ("verde", o "verde_14" con l'edizione: vedi nome_icona) e la scritta che
        compare tenendoci sopra il mouse."""
        with self._lucchetto:
            self._voluto["colore"], self._voluto["testo"] = colore, testo
        self._chiedi()

    def avvisa(self, titolo, testo, tipo=""):
        """Un avviso di Windows (tipo: "", "attenzione", "errore"). Un clic sull'avviso apre la regia."""
        with self._lucchetto:
            self._voluto["avviso"] = (titolo, testo, tipo)
        self._chiedi()

    def chiudi(self):
        """Toglie la spia."""
        if self.attiva and self.hwnd:
            try:
                _u.PostMessageW(self.hwnd, WM_CLOSE, 0, 0)
                self._filo.join(3)
            except Exception:  # noqa: BLE001
                log.exception("Spia non chiusa")
        self.attiva = False

    def _chiedi(self):
        if self.attiva and self.hwnd:
            try:
                _u.PostMessageW(self.hwnd, WM_APPLICA, 0, 0)
            except Exception:  # noqa: BLE001
                log.exception("Spia non aggiornata")

    # --- nel filo della spia ---

    def _gira(self):
        classe = istanza = None
        try:
            istanza = _k.GetModuleHandleW(None)
            self._proc = WNDPROC(self._messaggio)  # tenuta viva: Windows la chiama per tutta la vita della finestra
            wc = WNDCLASSW()
            wc.lpfnWndProc, wc.hInstance, wc.lpszClassName = self._proc, istanza, CLASSE
            if not _u.RegisterClassW(ctypes.byref(wc)):
                raise OSError("RegisterClassW: errore {}".format(ctypes.get_last_error()))
            classe = CLASSE
            self._barra = _u.RegisterWindowMessageW("TaskbarCreated")  # Esplora risorse riavviato
            self.hwnd = _u.CreateWindowExW(0, CLASSE, "Regia Meteo", 0, 0, 0, 0, 0, None, None, istanza, None)
            if not self.hwnd:
                raise OSError("CreateWindowExW: errore {}".format(ctypes.get_last_error()))
            lato = (_u.GetSystemMetrics(49) or 16, _u.GetSystemMetrics(50) or 16)  # la misura delle icone piccole
            for colore, f in crea_icone(self.cartella).items():
                h = _u.LoadImageW(None, str(f), 1, lato[0], lato[1], 0x10)  # IMAGE_ICON, LR_LOADFROMFILE
                if h:
                    self._icone[colore] = h
            if not self._icone:
                raise OSError("le icone della spia (spia_*.ico) non si leggono")
            if not self._aggiungi():
                raise OSError("Windows non accetta la spia (errore {})".format(ctypes.get_last_error()))
            self.attiva = True
        except Exception as e:  # noqa: BLE001
            log.warning("La spia accanto all'orologio non parte: %s", e)
            self.attiva = False
        finally:
            self._pronta.set()
        if self.attiva:
            try:
                msg = wintypes.MSG()
                while _u.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                    _u.TranslateMessage(ctypes.byref(msg))
                    _u.DispatchMessageW(ctypes.byref(msg))
            except Exception:  # noqa: BLE001
                log.exception("La spia si è fermata")
            self.attiva = False
        try:
            for h in self._icone.values():
                _u.DestroyIcon(h)
            if classe:
                _u.UnregisterClassW(classe, istanza)
        except Exception:  # noqa: BLE001
            pass

    def _dati(self, bandiere):
        d = NOTIFYICONDATAW()
        d.cbSize, d.hWnd, d.uID, d.uFlags = ctypes.sizeof(NOTIFYICONDATAW), self.hwnd, 1, bandiere
        d.uCallbackMessage = WM_SPIA
        with self._lucchetto:
            v = dict(self._voluto)
        # "gialla_14" che non si è letta: va bene anche la gialla senza numero
        d.hIcon = (self._icone.get(v["colore"]) or self._icone.get(v["colore"].split("_")[0])
                   or next(iter(self._icone.values())))
        d.szTip = v["testo"][:127]
        return d, v

    def _aggiungi(self):
        d, _ = self._dati(NIF_MESSAGE | NIF_ICON | NIF_TIP)
        self._messa = bool(_s.Shell_NotifyIconW(NIM_ADD, ctypes.byref(d)))
        return self._messa

    def _applica(self):
        d, v = self._dati(NIF_MESSAGE | NIF_ICON | NIF_TIP)
        if v["avviso"]:
            titolo, testo, tipo = v["avviso"]
            with self._lucchetto:
                self._voluto["avviso"] = None
            d.uFlags |= NIF_INFO
            d.szInfoTitle, d.szInfo, d.dwInfoFlags = titolo[:63], testo[:255], NIIF.get(tipo, 1)
        if not _s.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(d)):
            self._aggiungi()  # la barra è stata rifatta e la spia non c'è più: la si rimette

    def _menu(self):
        m = _u.CreatePopupMenu()
        try:
            _u.AppendMenuW(m, 0x0, 1, "Apri Regia Meteo")
            _u.AppendMenuW(m, 0x800, 0, None)  # una riga di separazione
            _u.AppendMenuW(m, 0x0, 2, "Esci")
            p = wintypes.POINT()
            _u.GetCursorPos(ctypes.byref(p))
            _u.SetForegroundWindow(self.hwnd)  # senza, il menu non si chiude cliccando altrove
            scelta = _u.TrackPopupMenu(m, 0x0100 | 0x0080 | 0x0002 | 0x0020, p.x, p.y, 0, self.hwnd, None)
            _u.PostMessageW(self.hwnd, WM_NULL, 0, 0)
        finally:
            _u.DestroyMenu(m)
        if scelta == 1:
            self.su_evento("apri")
        elif scelta == 2:
            self.su_evento("esci")

    def _messaggio(self, hwnd, msg, wparam, lparam):
        try:
            if msg == WM_SPIA:
                cosa = lparam & 0xFFFF
                if cosa in (WM_LBUTTONUP, WM_LBUTTONDBLCLK, NIN_BALLOONUSERCLICK):
                    self.su_evento("apri")
                elif cosa in (WM_RBUTTONUP, WM_CONTEXTMENU):
                    self._menu()
                return 0
            if msg == WM_MOSTRA:  # qualcuno ha riaperto «Regia Meteo.bat»: si mostra questa
                self.su_evento("apri")
                return 0
            if msg == WM_APPLICA:
                self._applica()
                return 0
            if msg == getattr(self, "_barra", None) and msg:
                self._aggiungi()
                return 0
            if msg == WM_CLOSE:
                _u.DestroyWindow(hwnd)
                return 0
            if msg == WM_DESTROY:
                d, _ = self._dati(0)
                _s.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(d))
                _u.PostQuitMessage(0)
                return 0
        except Exception:  # noqa: BLE001
            log.exception("Errore nella spia")
        return _u.DefWindowProcW(hwnd, msg, wparam, lparam)


if __name__ == "__main__":
    # py spia_meteo.py  → prova a mano su Windows: la spia cambia colore ogni 4 secondi; «Esci» dal menu la toglie
    import queue
    import time
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    print("Icone:", ", ".join(f.name for f in crea_icone().values()))
    if not WINDOWS:
        print("La spia c'è solo su Windows.")
        raise SystemExit(0)
    coda = queue.Queue()
    spia = Spia(coda.put)
    print("Spia partita:", spia.avvia())
    giro = 0
    prove = ("rossa", "gialla", "verde", "gialla_14", "verde_14", "gialla_19", "verde_19")
    while spia.attiva:
        colore = prove[giro % len(prove)]
        spia.metti(colore, "Regia Meteo · prova · " + colore)
        spia.avvisa("Regia Meteo · prova", "La spia adesso è " + colore)
        giro += 1
        fine = time.monotonic() + 4
        while time.monotonic() < fine:
            try:
                parola = coda.get(timeout=0.2)
            except queue.Empty:
                continue
            print("dal clic:", parola)
            if parola == "esci":
                spia.chiudi()
                break
