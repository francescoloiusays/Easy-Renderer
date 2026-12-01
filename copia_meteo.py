#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Copia Meteo: prende il meteo dalla cartella di destinazione della Regia Meteo e lo copia in un'altra
cartella, poi toglie dalla prima il file .txt che ne porta il nome.

Come lavora, ogni volta che lo si avvia:
  1. nella cartella di destinazione cerca i .txt che la regia mette accanto al meteo
     (METEO_TGR_14_16112026.txt, con dentro METEO_TGR_14_16112026.mxf);
  2. copia il meteo nell'altra cartella (prima con un nome .part, poi col nome vero: nessuno lo vede a metà)
     e controlla che sia arrivato intero;
  3. solo allora cancella il .txt dalla cartella di destinazione. Il meteo lì NON viene toccato.
Un .txt senza il suo meteo, o che non è uno di quelli della regia, resta dov'è.

Uso:  doppio clic su «Copia Meteo.bat»   oppure   py copia_meteo.py [--da CARTELLA] [--in CARTELLA] [--scegli]
Esce con 0 = fatto (o niente da fare), 1 = qualcosa non è riuscito, 2 = manca una cartella da impostare.

In ascolto («Copia Meteo in ascolto.bat», cioè --sorveglia): resta aperto, guarda la cartella ogni 10 secondi
e copia da solo appena arriva un meteo nuovo. Ne gira uno solo alla volta.
"""
import argparse
import json
import logging
import os
import shutil
import sys
import time
from pathlib import Path

BASE = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
IMPOSTAZIONI = BASE / "copia_meteo.json"      # {"da": "", "in": "..."}; "da" vuoto = quella della Regia Meteo
REGIA = BASE / "regia_meteo.json"
log = logging.getLogger("copia_meteo")


class Errore(Exception):
    pass


def leggi(path):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def salva(path, dati):
    tmp = Path(str(path) + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(dati, f, indent=2, ensure_ascii=False)
    sostituisci(tmp, path)


def sostituisci(tmp, dest, tentativi=8, attesa=0.4):
    """os.replace che riprova: su Windows il file può essere aperto per un attimo da un altro programma."""
    for n in range(tentativi):
        try:
            os.replace(tmp, dest)
            return
        except PermissionError:
            if n == tentativi - 1:
                raise
            time.sleep(attesa)


def percorso(p):
    p = Path(os.path.expandvars(os.path.expanduser(str(p))))
    return p if p.is_absolute() else BASE / p


def cartelle(da=None, verso=None):
    """(cartella di destinazione della regia, cartella in cui copiare); None per quella non impostata."""
    imp = leggi(IMPOSTAZIONI)
    da = da or imp.get("da") or leggi(REGIA).get("dalet") or ""
    verso = verso or imp.get("in") or ""
    return (percorso(da) if da else None), (percorso(verso) if verso else None)


def chiedi_cartella(titolo, parti_da=None):
    """Fa scegliere una cartella con la finestra di Windows; None se non si può o si annulla."""
    try:
        import tkinter as tk
        from tkinter import filedialog
        r = tk.Tk()
        r.withdraw()
        r.attributes("-topmost", True)
        d = filedialog.askdirectory(title=titolo, initialdir=str(parti_da or Path.home()))
        r.destroy()
        return d or None
    except Exception as e:  # noqa: BLE001
        log.warning("Non riesco ad aprire la finestra per scegliere la cartella: %s", e)
        return None


def da_copiare(da):
    """I meteo pronti nella cartella: [(il .txt, il meteo)], e i .txt lasciati stare col perché."""
    pronti, lasciati = [], []
    for txt in sorted(p for p in da.iterdir() if p.is_file() and p.suffix.lower() == ".txt"):
        try:
            if txt.stat().st_size > 1000:
                continue  # non è uno dei .txt della regia (quelli hanno dentro solo un nome)
            nome = txt.read_text(encoding="utf-8-sig", errors="replace").strip()
        except OSError as e:
            lasciati.append((txt, "non si legge ({})".format(e)))
            continue
        # il .txt della regia: una riga sola, il nome di un file con lo stesso nome del .txt
        if (not nome or "\n" in nome or "/" in nome or "\\" in nome or nome in (".", "..")
                or Path(nome).stem != txt.stem or Path(nome).suffix.lower() in ("", ".txt", ".part")):
            continue
        meteo = da / nome
        if not meteo.is_file():
            lasciati.append((txt, "il meteo {} in questa cartella non c'è".format(nome)))
            continue
        pronti.append((txt, meteo))
    return pronti, lasciati


def copia(meteo, verso):
    """Copia il meteo nella cartella e controlla che sia intero. Restituisce (file copiato, "copiato" |
    "c'era già" | "sostituito")."""
    dim = meteo.stat().st_size
    if not dim:
        raise Errore("{} è vuoto".format(meteo.name))
    dest = verso / meteo.name
    come = "copiato"
    if dest.is_file():
        if dest.stat().st_size == dim:
            return dest, "c'era già"
        come = "sostituito"  # stesso nome ma un altro file (più vecchio): quello nuovo ne prende il posto
    try:
        libero = shutil.disk_usage(verso).free
    except OSError:
        libero = None
    if libero is not None and libero < dim * 1.05:
        raise Errore("in {} non c'è abbastanza spazio per {}".format(verso, meteo.name))
    tmp = dest.with_name(dest.name + ".part")
    try:
        with open(meteo, "rb") as src, open(tmp, "wb") as dst:
            shutil.copyfileobj(src, dst, 8 * 1024 * 1024)
            dst.flush()
            os.fsync(dst.fileno())
        if tmp.stat().st_size != dim or meteo.stat().st_size != dim:
            raise Errore("la copia di {} è incompleta".format(meteo.name))
        try:
            shutil.copystat(meteo, tmp)  # stessa data del meteo
        except OSError:
            pass
        sostituisci(tmp, dest)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return dest, come


def lavora(da, verso):
    """Copia i meteo pronti e toglie i loro .txt. Restituisce (fatti, errori): liste di righe da dire."""
    fatti, errori = [], []
    if not da.is_dir():
        return fatti, ["la cartella di destinazione non è raggiungibile: {}".format(da)]
    if not verso.is_dir():
        return fatti, ["la cartella in cui copiare non è raggiungibile: {}".format(verso)]
    try:
        if da.resolve() == verso.resolve():
            return fatti, ["le due cartelle sono la stessa: {}".format(da)]
    except OSError:
        pass
    pronti, lasciati = da_copiare(da)
    for txt, perche in lasciati:
        errori.append("{} resta dov'è: {}".format(txt.name, perche))
    for txt, meteo in pronti:
        try:
            dest, come = copia(meteo, verso)
        except (OSError, Errore) as e:
            errori.append("{} NON copiato ({}): il .txt resta dov'è".format(meteo.name, e))
            continue
        try:
            txt.unlink()
        except OSError as e:
            errori.append("{} è in {}, ma {} non si cancella ({})".format(meteo.name, verso, txt.name, e))
            continue
        log.info("%s %s in %s (%.1f MB); tolto %s da %s", meteo.name, come, verso,
                 dest.stat().st_size / 1e6, txt.name, da)
        fatti.append("{} {} in {} · tolto {}".format(meteo.name, come, verso, txt.name))
    return fatti, errori


class Occupato(Exception):
    pass


class UnoSolo:
    """Un solo Copia Meteo alla volta (due insieme copierebbero lo stesso file): un file tenuto bloccato
    finché il programma lavora. Se il programma si chiude male il blocco se ne va da solo."""

    def __init__(self, path=None):
        self.path, self.f = Path(path or BASE / "copia_meteo.lock"), None

    def __enter__(self):
        f = open(self.path, "a+")
        try:
            if os.name == "nt":
                import msvcrt
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            f.close()
            raise Occupato()
        self.f = f
        return self

    def __exit__(self, *a):
        try:
            self.f.close()
        except OSError:
            pass


def sorveglia(da, verso, ogni=10, basta=None, dormi=time.sleep, dici=print):
    """Resta in ascolto: ogni tot secondi guarda la cartella e copia i meteo arrivati. Lo stesso avviso
    (cartella che non risponde, .txt senza meteo) lo dice una volta sola, finché non cambia."""
    detti = []
    while not (basta and basta()):
        try:
            fatti, errori = lavora(da, verso)
        except Exception as e:  # noqa: BLE001  (in ascolto non ci si ferma per un errore)
            fatti, errori = [], ["errore imprevisto: {}".format(e)]
        ora = time.strftime("%H:%M")
        for r in fatti:
            dici("{}  FATTO   {}".format(ora, r))
        if errori != detti:
            for r in errori:
                log.warning(r)
                dici("{}  ATTENZIONE   {}".format(ora, r))
            if detti and not errori:
                log.info("Tutto a posto di nuovo")
                dici("{}  di nuovo tutto a posto".format(ora))
            detti = errori
        dormi(ogni)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Copia il meteo dalla cartella di destinazione della Regia Meteo "
                                             "in un'altra cartella e toglie il suo .txt dalla prima.")
    ap.add_argument("--da", help="cartella da cui prendere il meteo (di norma: quella scelta nella Regia Meteo)")
    ap.add_argument("--in", dest="verso", help="cartella in cui copiarlo")
    ap.add_argument("--scegli", action="store_true", help="fa scegliere di nuovo la cartella in cui copiare")
    ap.add_argument("--zitto", action="store_true", help="senza finestre: per l'Utilità di pianificazione")
    ap.add_argument("--sorveglia", action="store_true",
                    help="resta in ascolto e copia da solo appena arriva un meteo nuovo")
    ap.add_argument("--ogni", type=float, default=10, help="in ascolto: ogni quanti secondi guardare (10)")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.FileHandler(BASE / "copia_meteo.log", encoding="utf-8")])
    da, verso = cartelle(args.da, args.verso)
    if da is None and not args.zitto:
        scelta = chiedi_cartella("Da quale cartella prendo il meteo? (la cartella di destinazione della Regia Meteo)")
        if scelta:
            salva(IMPOSTAZIONI, dict(leggi(IMPOSTAZIONI), da=scelta))
            da = percorso(scelta)
    if da is None:
        print("Non so da dove prendere il meteo: scegli la «Cartella di destinazione» nella Regia Meteo,\n"
              "oppure scrivi \"da\" in copia_meteo.json.")
        return 2
    if (verso is None or args.scegli) and not args.zitto and not args.verso:
        scelta = chiedi_cartella("In quale cartella copio il meteo?", verso)
        if scelta:
            salva(IMPOSTAZIONI, dict(leggi(IMPOSTAZIONI), **{"in": scelta}))
            verso = percorso(scelta)
    if verso is None:
        print("Non so dove copiare il meteo: avvia «Copia Meteo.bat» e scegli la cartella,\n"
              "oppure scrivi \"in\" in copia_meteo.json.")
        return 2
    print("Prendo il meteo da:  {}\nLo copio in:         {}\n".format(da, verso))
    try:
        with UnoSolo():
            if args.sorveglia:
                ogni = max(2.0, args.ogni)
                log.info("In ascolto su %s (ogni %g secondi), copio in %s", da, ogni, verso)
                print("Resto in ascolto: appena arriva un meteo nuovo lo copio.\n"
                      "Per fermarmi chiudi questa finestra.\n")
                try:
                    sorveglia(da, verso, ogni)
                except KeyboardInterrupt:
                    pass
                log.info("Ascolto finito")
                return 0
            fatti, errori = lavora(da, verso)
    except Occupato:
        print("C'è già un Copia Meteo al lavoro (forse quello in ascolto): ci pensa lui.")
        return 0
    for r in fatti:
        print("FATTO   " + r)
    for r in errori:
        log.warning(r)
        print("ATTENZIONE   " + r)
    if not fatti and not errori:
        print("Niente da copiare: in {} non c'è nessun .txt di un meteo.".format(da))
    return 1 if errori else 0


if __name__ == "__main__":
    try:
        for uscita in (sys.stdout, sys.stderr):  # una lettera che la finestra nera non sa scrivere non ferma niente
            if hasattr(uscita, "reconfigure"):
                uscita.reconfigure(errors="replace")
        sys.exit(main())
    except Exception as e:  # noqa: BLE001
        log.exception("Errore")
        print("ERRORE: {}".format(e))
        sys.exit(1)
