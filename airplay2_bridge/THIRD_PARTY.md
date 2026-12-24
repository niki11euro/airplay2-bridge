# Drittanbieter und Build-Quellen

Die Home-Assistant-App wird auf dem Zielsystem für Linux ARM64 (aarch64) gebaut.
Dieses Repository enthält die Build-Anweisungen und Prüfsummen. Der Build lädt
die folgenden Fremdkomponenten aus ihren öffentlichen Quellen.

## Audio-Empfang

| Projekt | Im Build verwendet | Lizenz und Hinweise |
| --- | --- | --- |
| [Shairport Sync 5.9](https://github.com/mikebrady/shairport-sync/tree/43e54632377e80e9486aa09a9cadcc057bf50c3e) von Mike Brady und Mitwirkenden | AirPlay-Empfänger mit Blockaudio, Pipe-Ausgabe, Metadaten und dem unten genannten Patch für Fernsteuerung über eine benannte Pipe | Überwiegend MIT, zusätzliche Hinweise und Lizenzen für einzelne Teile in [LICENSES](https://github.com/mikebrady/shairport-sync/blob/43e54632377e80e9486aa09a9cadcc057bf50c3e/LICENSES) und den Quelldateien |
| [NQPTP 1.2.9](https://github.com/mikebrady/nqptp/tree/ab8fb67483411640fd7f1e193889482f2421c37c) von Mike Brady und Mitwirkenden | Separater Prozess für die Zeitsynchronisation, unverändert | [GPL Version 2](https://github.com/mikebrady/nqptp/blob/ab8fb67483411640fd7f1e193889482f2421c37c/LICENSE) |
| [Better AirPlay Receiver 0.11.0](https://github.com/JaKobe924/better-airplay-receiver/tree/2bf6e049ff039223f74e764292c131a03c71c11c) | Unveränderte Dateien `shairport.py`, `shairport-sync.conf`, `bundle.sh` und [Remote-Pipe-Patch](https://github.com/JaKobe924/better-airplay-receiver/blob/2bf6e049ff039223f74e764292c131a03c71c11c/airplay2/patches/shairport-sync-remote-pipe.patch) | [Apache 2.0](https://github.com/JaKobe924/better-airplay-receiver/blob/2bf6e049ff039223f74e764292c131a03c71c11c/LICENSE), [NOTICE](https://github.com/JaKobe924/better-airplay-receiver/blob/2bf6e049ff039223f74e764292c131a03c71c11c/NOTICE) und zusätzlicher Lizenzhinweis im Patch |

[fetch.py](inputs/fetch.py) lädt die Archive zu den oben verlinkten Git-Commits.
Die [SHA-256-Prüfsummen](inputs/SHA256SUMS) werden vor dem Entpacken geprüft.
[build.sh](inputs/build.sh) enthält die Konfiguration und die Funktionstests.
Das Image enthält die Lizenz- und Urheberhinweise, die NQPTP-Quellen,
das Build-Skript und den Patch. Beim Receiver-Hilfsmodul liegen die unveränderten
Dateien `LICENSE` und `NOTICE`.

Wer die Quellen separat prüfen möchte, kann im App-Ordner
`python3 inputs/fetch.py ZIELORDNER` mit einem leeren Ordner außerhalb des
Repositorys ausführen. Abweichende Prüfsummen brechen den Download ab.
Eine Änderung am Archivformat kann auch bei unverändertem Commit zu einer
[anderen Prüfsumme](https://docs.github.com/en/repositories/working-with-files/using-files/downloading-source-code-archives)
führen. Vor jeder Aktualisierung sind Herkunft, Inhalt und Lizenz erneut zu prüfen.

## Python und Systembibliotheken

Das [Dockerfile](Dockerfile) fixiert den Digest des offiziellen
[Python-Images](https://hub.docker.com/_/python) mit Python 3.13 auf Debian
Trixie. Die Debian-Pakete kommen über signierte Paketlisten. Aktualisierte
Systempakete können sich zwischen Builds unterscheiden.

[requirements.txt](requirements.txt) fixiert die Python-Pakete einschließlich
ihrer Abhängigkeiten aus [PyPI](https://pypi.org/) mit Versionsnummern und
SHA-256-Prüfsummen. Die folgenden Angaben beziehen sich auf die Paketmetadaten.

| Pakete | Lizenzangabe |
| --- | --- |
| [aiosendspin](https://pypi.org/project/aiosendspin/14.0.0/), aiosignal, cpace, frozenlist, mashumaro, multidict, propcache, yarl | Apache 2.0 |
| aiohttp | Apache 2.0 und MIT |
| attrs, ifaddr, noiseprotocol | MIT |
| av (PyAV), idna, pycparser, websockets | BSD 3-Clause |
| aiohappyeyeballs, typing-extensions | PSF 2.0 |
| cryptography | Apache 2.0 oder BSD 3-Clause |
| cffi | MIT-0 |
| numpy | BSD 3-Clause, 0BSD, MIT, Zlib und CC0 1.0 |
| pillow | MIT-CMU |
| zeroconf | LGPL 2.1 oder später |

Einzelne Pakete enthalten weitere Bibliotheken, darunter FFmpeg bei
[PyAV](https://pypi.org/project/av/19.1.0/). Für diese gelten eigene
Lizenzbedingungen. Die Hinweise der installierten Python-Pakete bleiben
im Image erhalten. Die Lizenztexte für die von den Audio-Prozessen
eingebundenen Debian-Bibliotheken werden beim Build mitkopiert.

Vor einer Weitergabe fertiger Images oder Binärdateien sind die Lizenzen
aller dann enthaltenen Komponenten und die Pflichten zur Bereitstellung
der zugehörigen Quelltexte gesondert zu prüfen.
