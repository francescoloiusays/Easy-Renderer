# Easy Renderer

Crea il file video del meteo regionale direttamente dal progetto grafico, **senza Brainstorm e senza CubeNG**,
e lo consegna nella cartella di destinazione da cui la messa in onda lo prende.

È una piccola regia per Windows, scritta in Python: l'operatore apre una finestra, controlla che i dati del
giorno siano arrivati, crea il meteo, lo guarda nel player e lo invia. Può fare tutto anche da sola, in automatico.

![icona](regia_meteo.png)

## Cosa fa

- **Regia Meteo** (`Regia Meteo.bat`): la finestra per l'operatore.
  - Controlla i dati del giorno: temperature, icone e voce dello speaker.
  - Se mancano, li scarica dal server meteo (FTP).
  - Crea il file nel formato scelto, per esempio XDCAM HD422 MXF, e lo controlla con ffprobe.
  - Lo fa vedere nel player, con la loudness EBU R128.
  - Lo copia nella cartella di destinazione, con accanto un `.txt` col suo nome.
- **Meteo automatico** (`Meteo automatico.bat`): per l'Utilità di pianificazione di Windows. Aspetta i dati,
  crea il meteo e lo invia una volta al giorno per edizione (14:00 e 19:30).
- **Crea Meteo** (`Crea Meteo.bat`): crea solo il file, senza inviarlo.
- **Copia Meteo** (`Copia Meteo.bat`, `Copia Meteo in ascolto.bat`): copia il meteo dalla cartella di
  destinazione in un'altra cartella e poi toglie il suo `.txt`.
- **Spia** accanto all'orologio di Windows:
  - grigia: niente da fare;
  - gialla: il meteo è da fare;
  - verde: il meteo è inviato;
  - rossa: qualcosa non va.

### Il nome del file

Il nome si sceglie nella finestra: «⚙ Impostazioni» → «Nome del file». Si scrive un nome e si spunta cosa
aggiungere: edizione, orario e data. Il nome predefinito è `METEO_TGR_19_28112026.mxf`.

**La data è sempre quella del giorno in cui si crea il file**, anche per l'edizione delle 19:30. Quell'edizione
mostra la previsione di domani, ma il file porta la data di oggi.

## Cosa serve

- Windows 10 o 11 (la creazione del file funziona anche su macOS e Linux).
- Python 3.14 o 3.15 a 64 bit, con `numpy` e `pillow`:

  ```bat
  py -m pip install numpy pillow
  ```

- `ffmpeg.exe` e `ffprobe.exe` nella stessa cartella del programma. Non sono nella repo perché sono troppo
  grandi: si scaricano da <https://ffmpeg.org/download.html>.
- Il **progetto grafico del meteo** (Aston) e i dati del giorno. Non sono nella repo.

## Impostazioni

Stanno in `regia_meteo.json`, accanto al programma. La finestra lo crea da sola la prima volta.

**Server meteo (FTP).** Nella repo non ci sono indirizzi, utenti o password. Si scrivono nella finestra:
«Dati del giorno» → «Server FTP…». La password resta nel file delle impostazioni, cifrata con Windows e
legata a quel PC.

**Cartelle.** Il progetto grafico, la cartella dei dati e la cartella di destinazione si scelgono nella finestra.

## I file

| File | Che cosa è |
|---|---|
| `regia_meteo.py` | la finestra della regia e il Meteo automatico |
| `crea_meteo.py` | crea il video del meteo dal progetto (il motore) |
| `player_meteo.py` | il player con la loudness |
| `scarica_meteo.py` | scarica i dati dal server FTP |
| `copia_meteo.py` | Copia Meteo |
| `spia_meteo.py` | la spia accanto all'orologio di Windows |
| `processi_meteo.py` | chiude gli ffmpeg rimasti aperti |
| `*.bat` | per avviare tutto con un doppio clic |

I file `.py` hanno tutti la stessa versione, scritta in cima a ciascuno (per esempio `VERSIONE = "28/11/2026-25"`).
Se non è la stessa in tutti, la regia lo dice in rosso appena si apre. Quando si aggiorna, si ricopia tutta la cartella.

## Autore

Francesco Loiudice

## Licenza

MIT: si può usare, modificare e ridistribuire liberamente, tenendo il nome dell'autore. Il testo è in [LICENSE](LICENSE).
