# AirPlay 2 Bridge einrichten

## 1. Voraussetzungen prüfen

- Die App ist für **Home Assistant OS auf ARM64** ausgelegt. Music Assistant läuft als eigene App auf demselben Host. Die Home-Assistant-Integration von Music Assistant muss die gewünschten Player als Medienplayer bereitstellen.
- Die Bridge benötigt das Host-Netzwerk, Zugriff auf die Home-Assistant-API und eine eindeutige lokale Supervisor-Netzbrücke. Die Bedienoberfläche ist über Home Assistant Ingress erreichbar.
- Sender, Empfänger und Bridge brauchen ein gemeinsames erreichbares Netz. Die Gerätesuche verwendet mDNS, die Zeitsynchronisation PTP über UDP 319 und 320. Ein anderer Dienst auf diesen Ports kann den Start verhindern. Beim Radio kommt SSDP für die Gerätesuche hinzu.
- Für den ersten Build werden Quellpakete und Abhängigkeiten aus dem Internet geladen. Plane dafür Zeit und freien Speicher ein.

Installiere die App über das in Home Assistant hinzugefügte Repository. **Lass sie bis nach Schritt 3 gestoppt.** Wenn du eine ältere Installation übernimmst, lies zuerst den Abschnitt zur Sicherung.

## Nur das Radio über die Bridge betreiben

Wenn dein erster Lautsprecher selbst AirPlay empfängt, schalte in der App-Konfiguration `echo_enabled` aus und starte die Bridge neu. Beende vorher die Wiedergabe über die Bridge. Der erste Eingang verschwindet aus der Bridge und dem AirPlay-Menü. Andere Geräte, die der Sender direkt erreicht, bleiben unabhängig.

- Bei bestehenden Installationen ist `echo_enabled` standardmäßig eingeschaltet. Schaltest du den Eingang aus, bleiben seine bisherigen Werte für eine Rückkehr lokal gespeichert. Die Bridge verbindet sich dann ausschließlich mit den aktiven Ausgängen. Der gespeicherte Direktstart für das Radio bleibt bei unveränderter Zuordnung, Serverkennung, Audioformat und Vorlauf erhalten.
- Bei einer neuen Installation mit ausgeschaltetem Eingang brauchst du in den Schritten 2 bis 4 nur den Player und den VBAN-Eingang für `radio`. Lass den Konfigurationsblock `echo` mit seinen Vorgaben stehen. Für direkten Sendspin-Betrieb richte das Radio wie in Schritt 5 ein, überspringe die Kopplung des Sendspin-Lautsprechers und starte den Direkt-Test. Prüfe den Empfang und speichere den Direktstart.
- Prüfe nach einem Wechsel, welcher Weg unter „Sendspin direkt“ aktiv ist. Nach dem Speichern eines neuen Einzelprofils musst du beim Wechsel zurück zu zwei Eingängen den Direktstart für beide erneut bestätigen.

### Ersten Eingang endgültig entfernen

Die Option `forget_echo` bleibt normalerweise aus. Sie löscht beim Start die gespeicherte Zuordnung zum ersten Sendspin-Lautsprecher, dessen Kopplungsdaten und seine Werte aus der Bedienoberfläche. Sichere die App vorher. Für eine spätere Rückkehr musst du den Lautsprecher erneut koppeln.

1. Beende die Wiedergabe. Schalte `echo_enabled` aus und starte die App neu. Prüfe den Radio-Direktbetrieb. Bei einem gespeicherten alten Zweierprofil wechsle im Leerlauf zu Music Assistant, starte den Direkt-Test für das Radio und speichere den Direktstart erneut. Ein noch vorhandenes Zweierprofil verhindert das Löschen.
2. Setze im Block `echo` den Namen auf „Lautsprecher 1“, die Latenz auf 0 und die Felder `entity` und `provider` auf leere Zeichenketten. Lass `migrate_once` ausgeschaltet. Aktiviere `forget_echo` und starte die App neu.
3. Kontrolliere die Meldung „First input cleanup complete“ im Protokoll und den Direktstart des Radios. Schalte `forget_echo` anschließend wieder aus. Die Option wirkt nur beim Start. Andere Kopplungen und der Radio-Vorlauf bleiben erhalten.

Im Radio-Einzelbetrieb darf der virtuelle Music-Assistant-Player beim Direktstart fehlen. Die Bridge prüft weiterhin den physischen Player und dessen DLNA-Status. Vorhandene aktive oder gruppierte Player verhindern eine Übernahme.

## 2. Eingänge in Music Assistant anlegen

Prüfe zunächst, ob beide Geräte jeweils allein Musik aus Music Assistant wiedergeben. Löse für den Funktionstest vorhandene Lautsprechergruppen auf.

Lege in Music Assistant unter den Anbietern zwei Instanzen von **VBAN Receiver** an. Beide benötigen Stereo, 48 kHz und vorzeichenbehaftetes PCM mit 32 Bit in Little-Endian-Reihenfolge (S32LE). Übernimm die Schreibweise der Streamnamen genau.

| Konfigurationsblock | VBAN-Stream | UDP-Port | AirPlay-Port |
|---|---|---:|---:|
| `echo` | `EchoAirPlay` | 6980 | 7494 |
| `radio` | `DigiAirPlay` | 6981 | 7594 |

Die Bezeichnungen `echo` und `radio` benennen die beiden festen Eingänge. Über Music Assistant kannst du ihnen auch andere geeignete Player zuweisen. Die Bridge sendet vom lokalen Loopback-Interface an die Hostseite der Supervisor-Netzbrücke. Ein Empfänger mit aktivem Senderfilter muss diese lokale Quelle zulassen.

Notiere für jede Instanz die **Instanzkennung des Anbieters**. Falls sie in der Übersicht fehlt, prüfe die Details der Live-Quelle in Music Assistant. Die Kennung beginnt mit `vban_receiver--`. Bei einer Quellen-URI ist es der Teil vor `://`. Streamname, Anzeigename und Port reichen hier nicht aus.

## 3. App konfigurieren und prüfen

Öffne **AirPlay 2 Bridge → Konfiguration**. Fülle beide Blöcke aus.

| Feld | Eintrag |
|---|---|
| `name` | Eindeutiger Name für das AirPlay-Menü, am besten kurz und ohne Sonderzeichen. |
| `entity` | Medienplayer-Entität des gewünschten Ausgabegeräts in der Music-Assistant-Integration. Du findest sie unter **Einstellungen → Geräte & Dienste → Entitäten**. |
| `provider` | Instanzkennung des passenden VBAN-Eingangs aus Schritt 2. |
| `latency_ms` | Bei einer Neuinstallation mit 0 beginnen. Negative Werte spielen früher, positive später. |

Beide Namen, Entitäten und Anbieter müssen sich jeweils unterscheiden. Lass `blockaudio` und `buffer_correction` zunächst eingeschaltet. `sendspin_entity` darf leer bleiben. Lass `migrate_once` bei einer Neuinstallation ausgeschaltet.

1. Speichere die Konfiguration, starte die App und wähle **Web-Oberfläche öffnen**. Warte, bis beide Empfänger bereit sind.
2. Stelle die Lautstärke niedrig ein. Wähle auf dem iPhone zuerst nur den ersten Eingang aus. Prüfe, ob in Music Assistant die richtige Quelle auf dem richtigen Gerät läuft. Wiederhole den Test für den zweiten Eingang.
3. Wähle anschließend beide Eingänge gemeinsam aus. Schalte bei Bedarf einen nativen AirPlay-Empfänger wie ein MacBook als Referenz hinzu. Ein Gerät mit eigenem AirPlay-Empfang braucht keinen zusätzlichen Eingang in der Bridge.
4. Aktiviere den Start beim Hochfahren erst nach erfolgreichem Einzeltest.

Über **Gerät hinzufügen** kannst du weitere in Music Assistant verfügbare Player auswählen. Für diese stellt die Bridge zeitweise einen lokalen WAV-Stream bereit. Der Audioweg unterscheidet sich von den beiden VBAN-Eingängen. Prüfe jeden Player einzeln. Der Basiseingang `radio` bleibt erforderlich.

## 4. Laufzeit vergleichen

Der angezeigte **Takt** beschreibt die Verarbeitung in der Bridge. Geräteinterne Puffer, Funkstrecken und der Abstand zum Hörplatz beeinflussen zusätzlich, wann du den Ton hörst.

- Für den **Live-Abgleich** wählst du einen Lautsprecher und die Referenz aus. Verschiebe den Lautsprecher in Schritten von 10 ms und warte nach jedem Schritt, bis du die Änderung hörst. Über Music Assistant kannst du den Wert nach dem Beenden von AirPlay bei geöffnetem Dialog ausdrücklich übernehmen. Schließen verwirft die Vorschau.
- Für **Einmessen** brauchst du ein zweites Gerät mit Mikrofon, eine sichere Browser-Verbindung und Mikrofonfreigabe. Stelle es am Hörplatz auf. Spiele das angebotene Testsignal vom Sender ab und wähle nur die Referenz und das Messziel aus. Folge den Hinweisen im Dialog. Für mehrere Stationen gibt es den **Rundgang**.
- Übernimm nur nachvollziehbare, wiederholbare Ergebnisse. Bei Aussetzern, fehlender Referenz oder widersprüchlichen Messungen zuerst die Einzelwiedergabe prüfen. Eine Diagnose oder ein einzelner Messwert ändert den gespeicherten Versatz nicht automatisch.

## 5. Optionales Geräteprofil für Sendspin direkt

Das Direktprofil unterstützt das Radio allein oder zusammen mit einem gekoppelten Sendspin-Lautsprecher. Die Hinweise zum Echo gelten nur bei aktiviertem Eingang `echo`.

- Am Eingang `echo` einen HassMic-Player mit Sendspin, erreichbarem Sendspin-Dienst und unterstützter Kopplung. Ein normaler Echo Dot mit unveränderter Hersteller-Firmware reicht dafür nicht aus.
- Am Eingang `radio` ein kompatibles TechniSat DIGITRADIO 580 mit UPnP-AVTransport und L16-Wiedergabe bei 48 kHz in Stereo. Die Bridge prüft das Modell und die Gerätekennung. Sie erwartet den von Music Assistant erzeugten Entitätsnamen mit dem Modellpräfix und zwölf hexadezimalen Zeichen am Ende. Eine umbenannte Entität kann diese Prüfung verhindern.

### Radio vorbereiten

1. Beende AirPlay und die Wiedergabe in Music Assistant. Stelle sicher, dass beide Player frei und nicht gruppiert sind. Der lokale Sendspin-Server von Music Assistant muss über Port 8927 erreichbar sein und den lokalen Gastplayer akzeptieren.
2. Öffne **Sendspin** unter den Lautsprechern, wähle **L16** und starte den Test. Prüfe, ob der virtuelle Player in Music Assistant und anschließend in Home Assistant erscheint.
3. Falls die automatisch abgeleitete Entität des virtuellen Players abweicht, trage dessen tatsächliche Medienplayer-Entität in `sendspin_entity` ein und starte die App neu. Behalte in `radio.entity` das physische Radio. Wiederhole den Test nach einem Neustart.
4. Prüfe den DLNA-Vorlauf mit leiser Wiedergabe. Mehr Vorlauf lässt das Radio früher spielen. Beende die Wiedergabe, aktiviere die Ausgabe des Radioeingangs über Sendspin und wähle **Dauerbetrieb aktivieren**. Für den Direktbetrieb ist ein gespeichertes L16-Profil ohne offene Vorlaufänderungen erforderlich.

Dieser erste Dauerbetrieb betrifft den **Radioplayer in Music Assistant**. Erst der nächste Schritt richtet den eigenen Sendspin-Server der Bridge ein.

### Sendspin-Player einmalig zuordnen (nur bei aktiviertem Echo-Eingang)

Für die Erstzuordnung gibt es noch keinen Schalter im Panel. Du benötigst den **Instanznamen des mDNS-Dienstes** vom Typ `_sendspin._tcp` ohne Dienstsuffix und die **öffentliche Sendspin-Clientkennung** desselben Players. Prüfe die Instanz mit einem mDNS-Browser und die Kennung anhand der Geräte- oder Sendspin-Diagnose. Die Kennung besteht aus 43 Zeichen. Wenn du sie nicht eindeutig verifizieren kannst, bleibe beim Betrieb über Music Assistant.

**Die Bindung ist dauerhaft.** Die Bridge lehnt eine nachträgliche Zuordnung zu einem anderen Gerät ab. Verwende hier weder Kopplungstoken noch Zugangsdaten. Stoppe beide Ausgänge, sichere die App und prüfe die Zuordnung vor dem Bestätigen.

Für erfahrene Nutzer ist die Zuordnung über die Browserkonsole möglich. Öffne die Bridge über Home Assistant und wähle in den Entwicklerwerkzeugen den Ausführungskontext des **Bridge-Ingress-Frames**. Das Beispiel liest die aktuelle Revision und sendet ausschließlich die beiden eingegebenen öffentlichen Angaben an die geöffnete Bridge.

```js
async function bindPlayer() {
  if (!document.getElementById('native')) throw new Error('Bridge-Frame auswählen.');
  const service = prompt('mDNS-Instanz ohne Dienstsuffix')?.trim();
  const client_id = prompt('Öffentliche Sendspin-Clientkennung')?.trim();
  if (!service || !client_id) return;
  if (!/^[a-zA-Z0-9][a-zA-Z0-9-]{0,62}$/.test(service) ||
      !/^[a-zA-Z0-9_-]{43}$/.test(client_id)) throw new Error('Eingaben prüfen.');
  const options = {mode: 'same-origin', redirect: 'error', cache: 'no-store'};
  const status = await fetch('api/status', options);
  if (!status.ok) throw new Error('Status nicht abrufbar.');
  const {revision, native} = await status.json();
  if (!native || native.active || native.busy) throw new Error('Direktbetrieb prüfen.');
  if (!confirm('Geprüften Sendspin-Player dauerhaft zuordnen?')) return;
  const reply = await fetch('api/native', {
    ...options, method: 'POST',
    headers: {'Content-Type': 'application/json', 'X-Bridge': '1'},
    body: JSON.stringify({action: 'bind', revision, service, client_id})
  });
  const result = await reply.json();
  if (!reply.ok || !result.ok) throw new Error(result.error || 'Zuordnung fehlgeschlagen.');
  return 'Zuordnung gespeichert.';
}
await bindPlayer();
```

### Direktbetrieb einschalten und beenden

1. Wähle **Direkt-Test starten**. Beim ersten manuellen Verbindungsaufbau versucht die Bridge, das Kopplungstoken über Home Assistant abzurufen. Falls eine Eingabe nötig ist, erscheint **Echo koppeln** nur über HTTPS. Gib das Token ausschließlich dort ein.
2. Warte auf die Bereitschaft beider Ausgänge. Wähle die beiden AirPlay-Ziele einzeln und anschließend gemeinsam aus. Die Lautstärken sind getrennt regelbar. Während des Tests kann der Sendspin-Player in Music Assistant als getrennt erscheinen.
3. Der Direktweg beginnt für beide Eingänge bei 0 ms und berücksichtigt den gespeicherten DLNA-Vorlauf des Radios separat. Der Live-Abgleich bleibt vorübergehend. Gerätebearbeitung und Mikrofoneinmessung sind in diesem Modus gesperrt.
4. **Als Standard festlegen** speichert den Weg für das gekoppelte Gerätepaar. Die Wiedergabe kann dabei weiterlaufen. Ohne diese Auswahl endet der Test nach 60 Minuten im nächsten Leerlauf oder beim Neustart.
5. Für den Rückweg AirPlay auf beiden Eingängen beenden und **Zu Music Assistant wechseln** wählen. Die gespeicherten Zeitwerte des bisherigen Profils gelten wieder. Falls der Rückweg bereits aktiv ist, lässt sich der automatische Direktstart separat abschalten.

Beim Neustart wartet die Bridge auf freie Geräte und verwendet nur eine vorhandene Kopplung. Bei Gruppen, fremder Wiedergabe oder unklarer Verfügbarkeit kann der Rückweg aktiv bleiben. Der Direktbetrieb ersetzt keinen eigenständig installierten Music-Assistant-Server.

## Sicherung, Updates und Fehlersuche

- Sichere die App vor einem Update oder Gerätewechsel in Home Assistant. Notiere auch die Konfiguration der beiden VBAN-Eingänge. Starte keine zwei Instanzen auf denselben Ports.
- Bei einem regulären Update bleiben die privaten App-Daten erhalten. Änderungen an Namen oder Zeitwerten in den App-Optionen können die entsprechenden Panelwerte ersetzen. Kontrolliere nach einem Gerätewechsel die bisherigen Zeitwerte.
- `migrate_once` ist für einen vorbereiteten einmaligen Import einer kompatiblen Installation mit vollständigem Direktprofil vorgesehen. Dafür müssen die Basisoptionen übereinstimmen und der private Zielspeicher noch frei sein. Die App prüft Dateirechte, Prüfsummen und Zuordnungen. Nach erfolgreicher Übernahme entfernt sie die geprüften Importdateien. Bewahre eine separate Sicherung auf und deaktiviere die Option anschließend.
- **Keine AirPlay-Ziele** – App-Protokoll, beide Anbieterkennungen, freie Ports und mDNS prüfen. **Ziel sichtbar, aber stumm** – in Music Assistant die aktive Quelle, den Streamnamen und die Wiedergabe auf dem gewählten Player prüfen.
- **Direkt-Test nicht verfügbar** – BlockAudio, gespeichertes L16-Profil, Zuordnung und Gruppenstatus prüfen. Bei Verbindungsproblemen zuerst wieder über Music Assistant testen.
- Private App-Daten enthalten Schlüssel und Kopplungsinformationen. Veröffentliche weder Sicherungen noch Token, vollständige Diagnoseausgaben oder Ingress-Links.
