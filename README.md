# Adaptive Power Manager

Native Home-Assistant-Integration zur schrittweisen Entwicklung einer intelligenten PV-Überschussregelung für drei unabhängig gemessene, modulierbare Heizlasten.

**Version 0.1.0 – Vorschau, ausschließlich lesend.** Diese Version kann keine realen Stellbefehle senden. Die Kalibrierungsschaltflächen steuern ausschließlich eine gekennzeichnete Simulation. Eine automatische PV-Leistungssteuerung ist noch nicht enthalten.

## Installation über den Marketplace

[In Home Assistant Marketplace öffnen](https://my.home-assistant.io/redirect/marketplace_repository/?owner=idefix70&repository=adaptive-power-manager&category=integration)

1. In Home Assistant 2026.11 oder neuer **Einstellungen → Marketplace** öffnen. GitHub-Verbindung herstellen, falls noch nicht vorhanden.
2. **Aus Link hinzufügen** wählen und `https://github.com/idefix70/adaptive-power-manager` eingeben, Typ Integration.
3. Integration installieren; für diese erste Vorschau den Stand des Standardbranches auswählen, falls die Versionsauswahl ihn verlangt.
4. Über **Einstellungen → Geräte & Dienste → Integration hinzufügen** „Adaptive Power Manager“ auswählen, sofern der Einrichtungsdialog nicht bereits beim Installieren startet. Bei einer Aufforderung von HA die Integration neu laden bzw. HA neu starten.
5. In vier Dialogschritten die vorhandenen Entitäten zuordnen. Pro Phase werden SLP (number), ILP, WP, AP, VP (sensor) benötigt. RP und LFP sowie die gemeinsame Frequenz sind optional. Beide Temperatursensoren müssen in °C vorliegen. Werden alle optionalen Werte ausgewählt, überwacht das Modul 22 elektrische und 2 thermische Entitäten.
6. Temperaturobergrenze und Vorsichtsabstand eintragen. 95 °C und 2 °C sind nur voreingestellte Werte für die Vorprüfung, **keine** Aussage über die Eignung einer Anlage.

Die native Integration benötigt kein AppDaemon und keine Report-Bridge, um ihre eigenen Quellen zu lesen. Eine bereits vorhandene AppDaemon-Lösung zum Vergleich vorerst nicht entfernen. Sie und die vorhandenen Datenbanken werden durch diese Vorschau weder verändert noch importiert. Keine andere schreibende Kalibrierungsautomation parallel betreiben.

## Funktionsumfang

- Home-Assistant-Konfigurationsdialog mit Entitätsauswahl für alle drei Phasen, Temperatur und Frequenz. Die Zuordnung ist über Neu konfigurieren änderbar.
- Sekündliches Lesen der nativen HA-Quellzustände und Prüfung von `last_reported`.
- Phasenweise, ereignisbasierte SQLite-Messpunkte: SLP/ILP 0,01 Prozentpunkte, WP 1 W, AP 0,01 A. Änderungen gegenüber dem zuletzt gespeicherten Wert zählen kumulativ.
- Keine normalen Messpunkte bei komplettem Nullzustand; Übergang aktiv → vollständig null wird gespeichert.
- Ein zusätzlicher Stabilitätspunkt nach mindestens 60 Sekunden unverändertem Zustand, nur bei wiederholt aktualisierten Quellmeldungen.
- Fehler, Wiederherstellung und minütliche Heartbeats getrennt protokolliert. Frische Quellzustände werden auch bei Nullbetrieb überwacht.
- Puffertemperaturen und Differenz als Kontext des Messpunkts; ungültige Temperaturen blockieren die elektrische Erfassung nicht. Keine zusätzliche thermische Zeitreihendatenbank. Die allgemeine Temperaturhistorie wird weiterhin von HA Recorder verwaltet, soweit die Quellen dort aufgezeichnet werden.
- Read-only Vorprüfung (Nullzustand, Quellenfrische, beide Puffertemperaturen).
- Manuell start- und abbrechbare **Simulation**: drei Phasen, jeweils 0–100 % in 5-%-Schritten, danach adaptive 1-%- und 0,5-%-Punkte in auffälligen Bereichen. 15 s virtuelles Einschwingen, 60 s virtuelles Stabilitätsfenster und distinct source timestamps. Die Ergebnisse enthalten ausdrücklich synthetische, nicht reale Leistungen.

## Datenhaltung

Die Integration speichert Daten lokal in `<HA-Konfiguration>/adaptive_power_manager/<Zuordnungs-Hash>/`:

| Datei | Inhalt |
|---|---|
| `observer.db` | `phase_samples`, `diagnostic_events`, `observer_runs` |
| `calibration.db` | Simulationsläufe, Punkte und Kennlinien; live-Kennlinienzeiger bleibt leer |

Der Zuordnungs-Hash verhindert, dass verschiedene Hardware-Zuordnungen versehentlich zusammengeführt werden. Bei Updates oder derselben Zuordnung bleiben die Daten erhalten. Bei einer geänderten Zuordnung wird ein neues Verzeichnis verwendet; das alte wird nicht gelöscht. Beim Neustart werden unterbrochene Simulationen als unterbrochen markiert und **nicht** fortgesetzt. Die Zähler auf den Statusentitäten beziehen sich auf die aktuelle Laufzeit.

Es gibt keine Übertragung von Messwerten, Entitäts-IDs, Temperaturen, Zugangsdaten oder Datenbanken an GitHub oder andere Server. Quellmeldungen werden durch Vergleich der Originalzeitstempel im Sekundentakt beobachtet; der gespeicherte Zähler entspricht **nicht** der exakten Anzahl aller HA-Ereignisse. `last_reported` beschreibt eine HA-Schreibmeldung; die tatsächliche Frequenz und Zuverlässigkeit der Geräte muss vor einer späteren Live-Kalibrierung geprüft werden.

## Prüfung nach Installation

1. Heizlasten unverändert lassen. Mindestens 10–15 Minuten laufen lassen.
2. Gerät „Adaptive Power Manager“ öffnen. Diagnosen ggf. unter den deaktivierten/diagnostischen Entitäten anzeigen.
3. Erwartet: Observer-Status „Überwacht“, frische elektrische Entitäten 22/22 (wenn alle zugeordnet), beide Temperatursensoren frisch, keine Phasenmesspunkte bei dauerhaft null; Live-Kalibrierung „Gesperrt“.
4. Die Taste **Kalibrierung simulieren (alle Phasen)** betätigen. Dadurch werden ausschließlich synthetische Werte lokal erzeugt. Simulation jederzeit abbrechbar. Die Quell-Entitäten werden weder gesetzt noch verändert.
5. Prüfe Integrationsprotokoll und ggf. die lokalen SQLite-Datenbanken. Für ein sicheres Offline-Backup die Integration zuerst entladen oder eine SQLite-Backup-Funktion verwenden.

## Sicherheit und Entwicklungsstand

Diese Version hat **keinen Aktor-Schreibpfad**. Es ist kein zugelassener Temperaturbegrenzer, Leistungsregler oder Ersatz für unabhängig wirksame elektrische und thermische Schutzorgane. Die Vorprüfung ist ein Diagnosesignal, keine Betriebsfreigabe. Die Temperatur darf auch bei Ausfall von Home Assistant nicht über die für die Anlage zulässige Grenze steigen; alleinige Software-Überwachung reicht dafür nicht.

Eine spätere Live-Kalibrierung benötigt geprüfte Strom-, Leistungs- und Spannungsgrenzen für jede Anlage, nachgewiesene Sensorfrische, unabhängige Abschaltung und eine sichere gegenseitige Verriegelung mit anderen Reglern. Nominalleistung und beliebige feste obere Stellwertgrenzen werden nicht in die Lernlogik eingebaut. Die bisherigen Kennlinien dürfen erst nach einer vollständig geprüften Messfahrt mit bestätigtem AUS-Zustand und atomarer Veröffentlichung aktualisiert werden.

Nächste Schritte: Prüfung dieser Vorschau unter realem Home Assistant, anschließend abgesicherte native Live-Kalibrierung, dann kontrolliertes Lernen und PV-Überschussregelung. Diese drei Schritte werden nicht als bereits vorhandene Funktionen dargestellt.

## Entwicklung

```sh
python -m unittest discover -s tests -v
python -m compileall -q custom_components
```

Die Tests prüfen den reinen Beobachter, Datenbanken, Kalibrierungsalgorithmus und die Integrationslogik mit einem simulierten HA-Adapter. Sie ersetzen keinen Test mit der echten Home-Assistant-Laufzeit. Keine Betriebsfreigabe.

Dokumentation: [HA Marketplace repository structure](https://contributors.home-assistant.io/marketplace/reference/repository-structure/), [state object](https://www.home-assistant.io/docs/configuration/state_object/).

MIT-Lizenz, siehe LICENSE.
