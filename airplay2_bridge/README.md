# AirPlay 2 Bridge

Mit dieser Home-Assistant-App kannst du Lautsprecher aus Music Assistant auf dem iPhone als einzelne AirPlay-Ziele auswählen. Ein Mac mit eigenem AirPlay-Empfang lässt sich zum Vergleich direkt dazuschalten. Die Bridge läuft als separate App neben Music Assistant.

**Für den ersten Start brauchst du Home Assistant OS auf ARM64, Music Assistant auf demselben Gerät, zwei verschiedene Player und zwei VBAN-Eingänge.** Die leeren Zuordnungen in der App-Konfiguration musst du vor dem Start ausfüllen.

| Was möchtest du tun? | Wo fängst du an? |
|---|---|
| Zwei Lautsprecher über Music Assistant ansteuern | Beide VBAN-Eingänge nach der Anleitung einrichten und einzeln prüfen. |
| Weitere Lautsprecher hinzufügen | In der Bridge **Gerät hinzufügen** wählen. Der Player muss den lokalen Audiostream über Music Assistant abspielen können. |
| Laufzeiten vergleichen | Mit **Live-Abgleich** probehören. Eine Taktanzeige allein bestätigt keine akustische Synchronität. |
| Sendspin direkt verwenden | Das optionale Geräteprofil für einen HassMic-Sendspin-Player und ein kompatibles DIGITRADIO 580 einrichten. Die erstmalige Gerätebindung erfordert einen manuellen Schritt. |

Die [Anleitung](DOCS.md) beschreibt die Einrichtung, den Wechsel zurück zu Music Assistant und die Grenzen der Einmessung. Hinweise zu den verwendeten Komponenten stehen in [THIRD_PARTY.md](THIRD_PARTY.md).
