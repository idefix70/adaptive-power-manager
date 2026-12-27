# Adaptive Power Manager

Native Home-Assistant-Integration zur schrittweisen Entwicklung einer intelligenten PV-Überschussregelung für drei unabhängig gemessene, modulierbare Heizlasten.

**Version 0.1.1 – Vorschau, ausschließlich lesend.** Diese Version kann keine realen Stellbefehle senden. Die Kalibrierungsschaltflächen steuern ausschließlich eine gekennzeichnete Simulation. Eine automatische PV-Leistungssteuerung ist noch nicht enthalten.

## Installation über den Marketplace

[In Home Assistant Marketplace öffnen](https://my.home-assistant.io/redirect/marketplace_repository/?owner=idefix70&repository=adaptive-power-manager&category=integration)

1. In Home Assistant 2026.11 oder neuer **Einstellungen → Marketplace** öffnen. GitHub-Verbindung herstellen, falls noch nicht vorhanden.
2. **Aus Link hinzufügen** wählen und `https://github.com/idefix70/adaptive-power-manager` eingeben, Typ Integration.
3. Integration installieren; für diese erste Vorschau den Stand des Standardbranches auswählen, falls die Versionsauswahl ihn verlangt.
4. Über **Einstellungen → Geräte & Dienste → Integration hinzufügen** „Adaptive Power Manager“ auswählen, sofern der Einrichtungsdialog nicht bereits beim Installieren startet. Bei einer Aufforderung von HA die Integration neu laden bzw. HA neu starten.
5. In vier Dialogschritten die vorhandenen Entitäten zuordnen. Pro Phase werden SLP (number), ILP, WP, AP, VP (sensor) benötigt. RP und LFP sowie die gemeinsame Frequenz sind optional. Beide Temperatursensoren müssen in °C vorliegen. Werden alle optionalen Werte ausgewählt, überwacht das Modul 22 elektrische und 2 thermische Entitäten.
6. Temperaturobergrenze und Vorsichtsabstand eintragen. 95 °C und 2 °C sind nur voreingestellte Werte für die Vorprüfung, **keine** Aussage über die Eignung einer Anlage. Zusätzlich können das maximale Meldealter der Puffertemperaturen (120 s, einstellbar 15–300 s) und der angestrebte Interpolationsfehler (10 W, einstellbar 1–100 W) konfiguriert werden.

**Update von v0.1.0:** Den aktualisierten Standardbranch im Marketplace installieren bzw. aktualisieren und Home Assistant bei Aufforderung neu starten. Die vorhandene Entitätszuordnung und lokalen Datenbanken bleiben erhalten. Die neuen Einstellungen erhalten automatisch ihre Standardwerte; über *Neu konfigurieren* lassen sie sich bei Bedarf anpassen.

Die native Integration benötigt kein AppDaemon und keine Report-Bridge, um ihre eigenen Quellen zu lesen. Eine bereits vorhandene AppDaemon-Lösung kann nach erfolgreichem Vergleich deaktiviert werden. Sie und die vorhandenen Datenbanken werden durch diese Vorschau weder verändert noch importiert. Keine andere schreibende Kalibrierungsautomation parallel betreiben.

## Funktionsumfang

- Home-Assistant-Konfigurationsdialog mit Entitätsauswahl für alle drei Phasen, Temperatur und Frequenz. Die Zuordnung ist über Neu konfigurieren änderbar.
- Sekündliches Lesen der nativen HA-Quellzustände und Prüfung von `last_reported`. Maximales Meldealter elektrisch 10 s, thermisch separat (Standard 120 s). Ein unveränderter, erneut gemeldeter Temperaturwert gilt als frisch; das Alter bezieht sich auf HA-Meldungen und nicht zwingend auf den Gerätezeitstempel.
- Phasenweise, ereignisbasierte SQLite-Messpunkte: SLP/ILP 0,01 Prozentpunkte, WP 1 W, AP 0,01 A. Änderungen gegenüber dem zuletzt gespeicherten Wert zählen kumulativ.
- Keine normalen Messpunkte bei komplettem Nullzustand; Übergang aktiv → vollständig null wird gespeichert.
- Ein zusätzlicher Stabilitätspunkt nach mindestens 60 Sekunden unverändertem Zustand, nur bei wiederholt aktualisierten Quellmeldungen.
- Fehler, Wiederherstellung und minütliche Heartbeats getrennt protokolliert. Frische Quellzustände werden auch bei Nullbetrieb überwacht.
- Puffertemperaturen und Differenz als Kontext des Messpunkts; ungültige Temperaturen blockieren die elektrische Erfassung nicht. Keine zusätzliche thermische Zeitreihendatenbank. Die allgemeine Temperaturhistorie wird weiterhin von HA Recorder verwaltet, soweit die Quellen dort aufgezeichnet werden.
- Read-only Vorprüfung (Nullzustand, Quellenfrische, beide Puffertemperaturen).
- Manuell start- und abbrechbare **Simulation**, ausschließlich synthetische Daten, mit 15 s virtuellem Einschwingen, 60 s virtuellem Stabilitätsfenster und neuen Quellzeitstempeln.

### Adaptive Kalibrierung

1. **Grobkalibrierung:** alle drei Phasen unabhängig, jeweils 0–100 % in 5-Prozentpunkte-Schritten (63 Messpunkte).
2. **Interpolationskontrolle:** zwischen jedem benachbarten Grobpunktpaar wird ein Mittelpunkt gemessen (60 weitere Kontrollpunkte über alle drei Phasen). Dies prüft auch flache Bereiche ohne feste hardwareabhängige Stellwertschwellen.
3. **Adaptive Verfeinerung:** die bei einem Kontrollpunkt gemessene, auf 230 V normierte Medianleistung wird mit der linearen Interpolation der Intervallgrenzen verglichen. Überschreitet die Abweichung die größere von Zielwert und lokaler Streuungszulage, werden beide Teilintervalle erneut geprüft. Größere beobachtete Überschreitungen werden priorisiert; ein steiler, aber linearer Verlauf allein löst keine weitere Verfeinerung aus.
4. **Stopp:** sobald keine weiteren Prüfintervalle erforderlich sind oder die Auflösung von 0,5 Prozentpunkten bzw. das zusätzliche Budget von 40 Verfeinerungspunkten pro Phase erreicht ist. Bei Streuungs-, Auflösungs- oder Budgetbegrenzung zeigt das Prüfergebnis ausdrücklich „Genauigkeit begrenzt“.

Die Streuungszulage berücksichtigt die normalisierten Leistungsbereiche der drei beteiligten Messfenster (halbe Spannweite des Kontrollpunkts plus gewichtete halbe Spannweiten der Intervallgrenzen). Sie ist eine Heuristik, keine metrologische Unsicherheitsbestimmung. „Kontrollpunkte geprüft“ bedeutet nicht, dass die Toleranz zwischen allen Messpunkten oder in der realen Anlage garantiert ist. Unentdeckte Strukturen sind möglich. Die Änderungsschwelle des Observers (1 W) bleibt von der konfigurierbaren Interpolationstoleranz unabhängig.

Das synthetische Beispiel benötigt bei 10 W 123 Messpunkte statt bisher 243. Bei 1 W werden im Beispiel alle 243 Punkte genutzt und noch offene Prüfintervalle als budgetbegrenzt ausgewiesen. Diese Zahlen sind keine Vorhersage für reale Hardware.

## Datenhaltung

Die Integration speichert Daten lokal in `<HA-Konfiguration>/adaptive_power_manager/<Zuordnungs-Hash>/`:

| Datei | Inhalt |
|---|---|
| `observer.db` | `phase_samples`, `diagnostic_events`, `observer_runs` |
| `calibration.db` | Simulationsläufe, Punkte und Kennlinien; ab v0.1.1 zusätzlich Prüfdetails im Punkt- und Lauf-JSON; live-Kennlinienzeiger bleibt leer |

Der Zuordnungs-Hash verhindert, dass verschiedene Hardware-Zuordnungen versehentlich zusammengeführt werden. Bei Updates oder derselben Zuordnung bleiben die Daten erhalten. v0.1.1 ergänzt bestehende Kalibrierungsläufe um eine optionale JSON-Spalte (`details_json`); alte Läufe bleiben unverändert und werden nicht rückwirkend als geprüft ausgegeben. Bei einer geänderten Zuordnung wird ein neues Verzeichnis verwendet; das alte wird nicht gelöscht. Beim Neustart werden unterbrochene Simulationen als unterbrochen markiert und **nicht** fortgesetzt. Die Zähler auf den Statusentitäten beziehen sich auf die aktuelle Laufzeit.

Es gibt keine Übertragung von Messwerten, Entitäts-IDs, Temperaturen, Zugangsdaten oder Datenbanken an GitHub oder andere Server. Quellmeldungen werden durch Vergleich der Originalzeitstempel im Sekundentakt beobachtet; der gespeicherte Zähler entspricht **nicht** der exakten Anzahl aller HA-Ereignisse. `last_reported` beschreibt eine HA-Schreibmeldung; die tatsächliche Frequenz und Zuverlässigkeit der Geräte muss vor einer späteren Live-Kalibrierung geprüft werden.

## Prüfung nach Installation

1. Heizlasten unverändert lassen. Mindestens 10–15 Minuten laufen lassen.
2. Gerät „Adaptive Power Manager“ öffnen. Diagnosen ggf. unter den deaktivierten/diagnostischen Entitäten anzeigen.
3. Erwartet: Observer-Status „Überwacht“, frische elektrische Entitäten 22/22 (wenn alle zugeordnet), beide Temperatursensoren frisch, keine Phasenmesspunkte bei dauerhaft null; Live-Kalibrierung „Gesperrt“.
4. Die Taste **Kalibrierung simulieren (alle Phasen)** betätigen. Dadurch werden ausschließlich synthetische Werte lokal erzeugt. Simulation jederzeit abbrechbar. Die Quell-Entitäten werden weder gesetzt noch verändert.
5. Prüfe Integrationsprotokoll, Zustand *Kalibrierungssimulation – Prüfergebnis* sowie ggf. die lokalen SQLite-Datenbanken. Der Status-Sensor enthält die Prüfdaten aller Phasen als Attribut `quality`. Im Lauf-JSON stehen Algorithmusversion, angeforderte Toleranz, Punktzahlen, maximale gemessene Abweichung und Limitierungen; Kontrollpunkte dokumentieren Intervallgrenzen, Interpolationswert, Abweichung und verwendete Toleranz. Für ein sicheres Offline-Backup die Integration zuerst entladen oder eine SQLite-Backup-Funktion verwenden.

## Sicherheit und Entwicklungsstand

Diese Version hat **keinen Aktor-Schreibpfad**. Es ist kein zugelassener Temperaturbegrenzer, Leistungsregler oder Ersatz für unabhängig wirksame elektrische und thermische Schutzorgane. Die Vorprüfung ist ein Diagnosesignal, keine Betriebsfreigabe. Insbesondere das konfigurierbare thermische Meldealter dient nur der Diagnose und lesenden Vorprüfung; es darf nicht als ausreichend schnelle Sicherheitsüberwachung für eine spätere reale Regelung interpretiert werden. Die Temperatur darf auch bei Ausfall von Home Assistant nicht über die für die Anlage zulässige Grenze steigen; alleinige Software-Überwachung reicht dafür nicht.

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
