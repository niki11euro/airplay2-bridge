# AirPlay 2 Bridge für Home Assistant

Die App macht vorhandene Audioausgänge als getrennte AirPlay-Ziele sichtbar. Bei einem Lautsprecher mit eigenem AirPlay-Empfang kannst du den ersten Eingang abschalten und das Radio allein über die Bridge nutzen. Die Lautstärke lässt sich pro Ziel steuern. Ein kompatibler Sendspin-Player und ein DLNA-Radio können nach lokaler Kopplung direkt von der Bridge versorgt werden. Die App unterstützt auch einen Weg über Music Assistant und VBAN. Native AirPlay-Geräte lassen sich am Sender separat dazuwählen.

**Voraussetzungen** sind Home Assistant mit Supervisor auf ARM64, ein lokales Netzwerk mit Multicast und die in der [Einrichtung](airplay2_bridge/DOCS.md) beschriebenen Geräte und Quellen. Bitte vor der Installation die Einschränkungen beim Koppeln prüfen. Das Projekt ist eine unabhängige Entwicklung.

## Installation

1. Kopiere die HTTPS-Adresse dieses Repositorys aus der Adressleiste.
2. Öffne in Home Assistant unter Einstellungen → Apps den App-Katalog. Wähle im Menü „Repositorys“ und füge die Adresse hinzu.
3. Installiere **AirPlay 2 Bridge**. Der erste Build lädt die [Abhängigkeiten](airplay2_bridge/THIRD_PARTY.md) und kompiliert den Empfänger lokal.
4. Lege die Geräte in der App-Konfiguration fest. Starte die App erst, wenn kein anderer Empfänger dieselben Ports belegt. Prüfe die Ausgänge zunächst bei geringer Lautstärke.

Bei einem Wechsel von einer lokalen Kopie erhält die App einen eigenen Datenbereich. Sichere die alte App vor dem Umstieg. Einstellungen und Kopplungen werden beim Wechsel der Quelle nicht automatisch übernommen.

## Updates beziehen

Der App-Katalog liest die Version aus [config.yaml](airplay2_bridge/config.yaml) im Standardbranch. Nach einer Veröffentlichung den Katalog aktualisieren, eine Sicherung anlegen und das angebotene Update installieren. Ein Klick auf „Neu installieren“ ist dafür nicht nötig. Die App behält ihre lokalen Daten bei einem normalen Update über dieselbe Quelle.

## Änderungen veröffentlichen

1. Ändere den Quellcode in einem eigenen Branch. Bearbeite ausschließlich neutrale Standardwerte. Gerätezuordnungen, Kopplungsschlüssel, Sicherungen und Protokolle gehören in das lokale System.
2. Erhöhe die Version in `airplay2_bridge/config.yaml`, `airplay2_bridge/panel.py` und allen `?v=`-Verweisen in `airplay2_bridge/ui/index.html`. Ergänze das [Änderungsprotokoll](airplay2_bridge/CHANGELOG.md).
3. Prüfe die zum Commit vorgemerkten Dateien lokal mit `python3 check_release.py` und `git diff --cached`. Prüfe außerdem die Git-Autorenangaben. Für Änderungen im Webeditor vorher die E-Mail-Privatsphäre und die Commit-Vorschau kontrollieren. Auch ein separater Branch in einem öffentlichen Repository ist öffentlich.
4. Führe die Tests in einer isolierten Umgebung aus. Im App-Ordner laufen `python3 -m unittest discover -s tests`, `python3 -m unittest discover -s experimental -t .` und `node --test tests/*.js`. Für die Integrationstests werden die Python-Abhängigkeiten, FFmpeg und ein C-Compiler benötigt. Für die Blockaudio-Tests kann `SHAIRPORT_SOURCE` auf das geprüfte Quellarchiv außerhalb des Projektordners zeigen.
5. Übernimm die geprüften Änderungen in den Standardbranch. Für diese App genügt eine höhere Versionsnummer im Katalog. Ein vorab veröffentlichtes Container-Image ist nicht erforderlich.

Die lokale Prüfung erkennt einige typische Fehler. Sie ersetzt die Sichtprüfung der gesamten Änderung vor dem Hochladen nicht.
