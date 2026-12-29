# Änderungen

## 2.9.3

- Der Radio-Direktstart funktioniert auch nach dem Entfernen des virtuellen Testplayers. Ein belegtes, gruppiertes oder fehlendes physisches Radio bleibt geschützt.
- Die neue Option `forget_echo` entfernt bei einem stillgelegten Eingang auf ausdrücklichen Wunsch dessen lokale Kopplung und gespeicherte Bedienwerte. Sie ist standardmäßig aus.

## 2.9.2

- Mit `echo_enabled` lässt sich der erste AirPlay-Eingang deaktivieren. Die Standardkonfiguration bleibt bei zwei Eingängen.
- Das Radio startet auch ohne Echo-Kopplung direkt über Sendspin und DLNA. Bei passenden Geräteprofilen bleiben Format und Vorlauf erhalten.
- Die Oberfläche zeigt im Einzelbetrieb nur die aktiven Eingänge und die dazu passenden Bedienelemente.

## 2.9.1

- Erste Ausgabe als App-Repository für Home Assistant auf ARM64.
- Getrennte AirPlay-Eingänge mit Blockaudio, direktem Sendspin-Betrieb für gekoppelte Geräte und alternativem Weg über Music Assistant.
- Neutrale Geräteeinstellungen für neue Installationen und konfigurierbare Zuordnung des virtuellen Players.
- Einmaliger, geprüfter Import einer kompatiblen lokalen Installation. Bei unvollständigen Daten bricht der Import vor dem Start der Empfänger ab.
- Die App lädt die Quellarchive beim Build und prüft sie vor der Verwendung. Geräteeinstellungen und Kopplungen bleiben lokal.
