# Adaptive Power Manager

Native Home-Assistant-Integration zur schrittweisen Entwicklung einer intelligenten PV-Überschussregelung für drei unabhängig gemessene, modulierbare Heizlasten.

**Version 0.3.20 – kombinierte Messmodelle aus bestätigten Testfahrten, direkter Dreifachvergleich und optionales Schwankungsprofil. Die virtuellen PV-Schattenregler bleiben erhalten.** Die Integration bleibt nach Installation oder Update ohne freigegebenes Live-Profil ausschließlich lesend. Virtuelle Tests bleiben verfügbar. Reale Messfahrten und der Hardwaretest sind nur nach Eingabe fachlich geprüfter Grenzen, ausdrücklicher Bestätigung unabhängiger Schutzmaßnahmen und zwei manuellen Tastenaktionen möglich. Eine automatische PV-Leistungssteuerung ist noch nicht enthalten.

## Kombiniertes Messmodell und Schwankungsprofil (v0.3.20)

- **PV-Hardwaretest mit Messmodell 60 s freigeben (Netzbezug, noch kein Start)** verwendet weiterhin bevorzugt die vollständig geprüfte, ausgewählte reale Kalibrierkennlinie. Andernfalls sucht die Integration in der lokalen, der Entitätszuordnung zugeordneten Datenbank nach einer vollständig abgeschlossenen nominalen Referenz und einer dazu passenden vollständig abgeschlossenen ersten Messmodell-Fahrt. Ausschließlich separat bestätigte, stabile und fortgeschrittene echte WP/SLP/ILP/VP-Meldungen innerhalb des beobachteten Stellwertbereichs werden verwendet. Das kombinierte Modell (`combined_completed_tests_only`) nimmt bei identischem Sollwert den höheren beobachteten näherungsweise auf 230 V normierten Wert, behält den höheren beobachteten Rückmelde-Wartewert und weist widersprüchliche Daten zurück. Vorhandene Stützpunkte und die ursprüngliche Stellwertgrenze bleiben erhalten; kein Extrapolieren oder rekursives Trainieren auf neuen kombinierten Modellen. Ohne kompatible zweite Fahrt wird die explizit gekennzeichnete ältere Referenzlösung genutzt; ohne auswertbares Modell kein Start. Der Versuch liefert keine freigegebene reale Kalibrierkurve, keine physikalisch garantierte Modellgrenze und keine automatische PV-Dauerregelung.
- Für diesen normalen Messmodell-Test bleibt das gleiche 160-s-Profil je Phase erhalten. Die `comparison` im Ergebnis der `observer.db` enthält bei vollständiger, passender Messabdeckung sowohl den Vergleich zur nominalen Referenz als auch zur vorherigen Messmodell-Fahrt, inklusive Nutzungsänderung in Prozentpunkten, zugeordneter Test-Run-IDs und hypothetischem Bezug in Wh. Ein Ziel von 90 % Überschussnutzung ist eine Entwicklungshypothese, keine garantierte Leistung; insbesondere der noch nicht gemessene obere Stellwertbereich und unterschiedliche Temperaturen/Spannungen begrenzen die Vergleichbarkeit.
- **PV-Hardwaretest Schwankungen 60 s freigeben (Netzbezug, noch kein Start)** ist eine weitere, unabhängige Freigabe. Dieses Profil hat ebenfalls 160 s je Phase (10–20 s Stufen, 13 Abschnitte mit steigendem/fallendem teils fiktivem Nullüberschuss) und eine geringere maximale fiktive Leistung von 65 % des eingestellten Modellcaps statt 80 %. Danach wie bisher die Starttaste drücken. Keine gleichzeitigen Phasen, keine automatische Ausführung nach dem Standardtest, unveränderte Abschaltung bei Null/Import, unveränderte Schutzbedingungen und Vor-Ort-Beaufsichtigung. Der Regler erfährt den jeweils aktuellen fiktiven Überschuss, keine zukünftigen Stufen.
- Die Schwankungsfahrt wird nicht als identischer A/B-Vergleich mit den bisherigen Profilen gewertet. Beide Profile speichern pro Stufe die Messabdeckung, verfügbare und genutzte Energie, hypothetischen Bezug, Dauer und Spitze sowie Summen nach steigenden/fallenden Stufen. Detaillierte Stufendaten bleiben in `observer.db`; der Statussensor enthält die komprimierte Vergleichsauswertung. Diese Werte betreffen real gemessene Heizleistung bei hypothetischem Überschuss und können echte PV-Bedingungen nicht ersetzen. Keine neue Datenbank oder Änderungen an der ausgewählten Kalibrierkurve.

## Grundlagen des Messmodell-Hardwaretests (seit v0.3.19)

Der bestehende Hardwaretest bleibt als **nominale Referenz** vollständig separat startbar. Die Taste **PV-Hardwaretest mit Messmodell 60 s freigeben (Netzbezug, noch kein Start)** wählt dagegen das gemessene Testmodell aus. Erst danach innerhalb von 60 s die bisherige Taste **PV-Hardwaretest starten (3 Phasen nacheinander)** drücken. Alle bisherigen Freigaben, Abschaltprüfungen, unabhängigen hardwareseitigen Schutzvoraussetzungen, Grenzwerte, Energieobergrenzen und die fortlaufende persönliche Beaufsichtigung gelten unverändert. Kein automatischer Start, keine automatische PV-Dauerregelung.

- Bevorzugt wird die bereits ausgewählte, vollständig geprüfte reale Kennlinie aus `current_live_curve` in der zugehörigen lokalen `calibration.db`. Wenn diese nicht existiert oder nicht auswertbar ist, werden ausschließlich stabile, unabhängig neu gemeldete WP/SLP/ILP/VP-Daten aus einer **vollständig abgeschlossenen, bestätigten nominalen Referenzmessfahrt** derselben Entitätszuordnung und gleicher Profileinstellungen benutzt. Abgebrochene, fehlerhafte, unvollständige und rein simulierte Messungen sind keine Modellquelle. Keine Übernahme der Versuchsknoten in `calibration_curves`, kein automatisches Lernen im Regelbetrieb. Ohne ausreichende Messpunkte auf allen drei Phasen wird diese Freigabe mit `test_no_valid_measured_model` verweigert; die Referenz bleibt separat verfügbar.
- Das vorläufige Modell interpoliert ausschließlich zwischen vorhandenen Messpunkten mit näherungsweiser 230-V-Normierung, konservativem Modellzuschlag und abwärts quantisierten Stellwerten in 0,5-Prozentpunkten. Keine Extrapolation oberhalb des höchsten beobachteten Stellwerts oder Ansteuerung unterhalb des ersten positiven Messknotens. Die Modellschätzung ist **keine physische Leistungsgrenze**. Die phasenspezifischen Grenzen können die Ausnutzung insbesondere im oberen Bereich begrenzen. Die bestehende Überschussreserve wird unverändert aus dem Helper übernommen und nicht durch Modellkorrekturen reduziert.
- Eine Erhöhung erfordert neue vollständige reale Rückmeldungen nach der vorherigen Befehlsbestätigung und berücksichtigt die aus Referenzmessungen beobachtete Rückmeldedauer (begrenzt 2–5 s, ohne Referenz 3 s). Der Stellwertanstieg wird zusätzlich durch das gemessene WP, die verfügbare hypothetische Leistung und höchstens 500 modellierte W pro Anstieg begrenzt. Abwärtsentscheidungen/Nullprüfung warten nicht auf diese Anstiegsfreigabe. Die bestehenden Timeout-, Frische-, Schutz- und Nullprüfungen werden nicht verändert.
- Das gleiche 160-s-Testprofil pro Phase (480 s insgesamt) und der unveränderte Kostenrahmen erlauben den Vergleich. In `observer.db` werden `variant`, Quelle/Run-ID und Messmodell, exakte Phasenstartzeiten, pro Phase auf gültige Messintervalle bezogene Nutzwärme, hypothetische Zusatzbezüge, Reserveüberschreitungen und Rückmeldedauer gespeichert. Bei passender abgeschlossener Referenz enthält das Ergebnis `comparison` die Unterschiede der Überschussnutzung in Prozentpunkten und des hypothetischen Bezugs in Wh. Nur bei vollständiger Abdeckung als vergleichbar ausgewiesen; historische Phasenzeiten der v0.3.18 sind näherungsweise aus dem ersten Profilvektor rekonstruiert. Ergänzend bleiben die bisherigen Heizenergie- und Kostenschätzungen vorhanden. Der Vergleich ist keine Messung echten PV-Überschusses und keine Abrechnung.
- Quelle, Messmodell, Variante und Vergleich sind als Attribute des vorhandenen Sensors **PV-Hardwaretest – Status** einsehbar. Nach Abschluss und bestätigtem Nullzustand genügt für die Auswertung die aktualisierte `observer.db`. Keine neue Datenbank und keine Änderungen an den realen Kalibrierkennlinien.

## Beaufsichtigter PV-Hardwaretest (v0.3.18)

Dieser Versuch ist **kein normaler PV-Regelbetrieb**: Er darf gezielt Netzstrom in Wärme umwandeln, auch ohne Sonne. Nur die verfügbare PV-Leistung ist fiktiv. Die gemessene Netzleistung (ggf. Einspeisung und Bezug getrennt), WP, Stellwerte, Rückmeldung, elektrische Grenzen und Puffertemperaturen bleiben echte HA-Quellen und werden nicht überschrieben. Der bestehende virtuelle `capture_fast`-Regler erhält reales WP-Feedback für ein abgegrenztes Testprofil; seine nominale Kurve ist weiterhin ein Modell. Keine Übernahme als Kalibrierkennlinie, keine automatische Freigabe für den PV-Dauerbetrieb.

- L1, L2, L3 werden einzeln und nacheinander geprüft; vor dem nächsten Heizstab ist der gemessene Nullzustand aller drei erforderlich. Je Phase 160 s mit Nullabschnitten, ansteigenden und fallenden fiktiven Überschussstufen. Rund 8 Minuten Profilzeit plus Nullprüfungen, ohne gleichzeitigen Heizbetrieb. Software-Zeitgrenze höchstens 15 Minuten und niemals länger als das genehmigte Live-Profil vor der abschließenden Nullprüfung.
- 10 kWh sind eine Software-Planungsobergrenze, **kein Verbrauchsziel**. Der Test blockiert, falls sich aus den genehmigten elektrischen Grenzwerten, der Laufzeit und einem konservativen Zuschlag für Abschaltung und den eingetragenen unabhängigen Watchdog kein kleinerer rechnerischer Rahmen ergibt. Zusätzlich wird aus gültigen WP-Meldungen die elektrische Heizenergie geschätzt; Messlücken werden separat erfasst. Der Kostensensor berechnet den Schätzwert unter der Annahme, dass die gesamte Heizenergie zum eingestellten Bezugstarif gekauft wird. Das ist keine geeichte Abrechnung und keine physikalisch garantierte Verbrauchsgrenze bei einem Fehler. Bei 0,33 €/kWh wären 10 kWh 3,30 €; ein 2,2-kW-Heizstab mit 15 Minuten ununterbrochener Nennleistung würde beispielsweise 0,55 kWh bzw. rund 0,18 € benötigen. Die tatsächliche Leistungsaufnahme kann abweichen; der Versuch hat zudem Null- und Teillastabschnitte.
- Nur bei fachlich bestätigter Eignung, funktionsfähigem unabhängigem Temperaturbegrenzer und Kommunikations-Watchdog mit manueller Rücksetzung, exklusiver Stellwertkontrolle und fortlaufender persönlicher Beaufsichtigung. Keine Schutzgrenzen oder Watchdog-Zeiten für diesen Test lockern. Das gültige bestehende Live-Profil muss mindestens 9 Minuten erlauben; eine Schutzsperre, unpassende Einstellungen, nicht bestätigte Nullwerte oder ungültige Netz-/Last-/Temperaturmeldungen verhindern den Start bzw. lösen die Nullprüfung aus. Die Software ist keine unabhängige Notabschaltung. Bei unbestätigtem AUS muss die Anlage unabhängig sicher abgeschaltet und fachlich geprüft werden.
- Zum expliziten Start im HA-Gerät **PV-Hardwaretest 60 s freigeben (Netzbezug, noch kein Start)** drücken, dann innerhalb der Freigabezeit **PV-Hardwaretest starten (3 Phasen nacheinander)**. Abbruch über **PV-Hardwaretest abbrechen**; die vorhandene Schutzsperre, dauerhaft gespeicherte Besitzmarkierung und Nullprüfung werden gemeinsam mit der realen Kalibrierung genutzt. Keine automatische Wiederaufnahme nach Neustart. Die Kalibrierfreigabe startet keinen Hardwaretest und umgekehrt. Bei der Installation/Aktualisierung wird kein Test gestartet.
- Fortschritt, gemessener Nullzustand, geschätzte Heizenergie (Wh) und geschätzte Stromkosten (EUR) erscheinen als vier eigene Diagnose-Sensoren. In `observer.db`, Tabelle `observer_runs`, werden `hardware_pv_test_started`, `hardware_pv_test_phase` und `hardware_pv_test_result` mit echten Messvektoren, Quellenzeitstempeln, Befehlen, Rückmeldungen, fiktivem Profil und Energiebilanz gespeichert. Phasen werden erst im bestätigten Nullzustand gespeichert; bei hartem Ausfall können die noch nicht gespeicherten Daten fehlen. Keine neue Datenbank oder Änderung der Kalibrierkennlinie. Für die spätere Auswertung `observer.db` nach sicher beendetem Test bereitstellen.

## Installation über den Marketplace

[In Home Assistant Marketplace öffnen](https://my.home-assistant.io/redirect/marketplace_repository/?owner=idefix70&repository=adaptive-power-manager&category=integration)

1. In Home Assistant 2026.11 oder neuer **Einstellungen → Marketplace** öffnen. GitHub-Verbindung herstellen, falls noch nicht vorhanden.
2. **Aus Link hinzufügen** wählen und `https://github.com/idefix70/adaptive-power-manager` eingeben, Typ Integration.
3. Integration installieren; für diese Vorschau den Stand des Standardbranches auswählen, falls die Versionsauswahl ihn verlangt.
4. Über **Einstellungen → Geräte & Dienste → Integration hinzufügen** „Adaptive Power Manager“ auswählen, sofern der Einrichtungsdialog nicht bereits beim Installieren startet. Bei einer Aufforderung von HA die Integration neu laden bzw. HA neu starten.
5. In vier Dialogschritten die vorhandenen Entitäten zuordnen. Pro Phase werden SLP (number), ILP, WP, AP, VP (sensor) benötigt. RP und LFP sowie die gemeinsame Frequenz sind optional. Beide Temperatursensoren müssen in °C vorliegen. Werden alle optionalen Werte ausgewählt, überwacht das Modul 22 elektrische und 2 thermische Entitäten.
6. Temperaturobergrenze und Vorsichtsabstand eintragen. 95 °C und 2 °C sind voreingestellte Software-Prüfwerte, **keine** Aussage über die Eignung einer Anlage. Zusätzlich können das maximale Meldealter der Puffertemperaturen (120 s, einstellbar 15–300 s) und der angestrebte Interpolationsfehler (10 W, einstellbar 1–100 W) konfiguriert werden.

**Update von v0.1.x / v0.2.0:** Den aktualisierten Standardbranch im Marketplace installieren bzw. aktualisieren und Home Assistant bei Aufforderung neu starten. Die vorhandene Entitätszuordnung und lokalen Datenbanken bleiben erhalten. Die Beobachter- und Simulationseinstellungen bleiben erhalten. Echte Kalibrierung bleibt nach dem Update deaktiviert; über *Neu konfigurieren* kann ein Live-Profil eingerichtet werden. Für reale elektrische Betriebsgrenzen gibt es bewusst keine Standardwerte.

Die native Integration benötigt kein AppDaemon und keine Report-Bridge, um ihre eigenen Quellen zu lesen. Eine bereits vorhandene AppDaemon-Lösung kann nach erfolgreichem Vergleich deaktiviert werden. Sie und die vorhandenen Datenbanken werden durch diese Vorschau weder verändert noch importiert. Keine andere schreibende Kalibrierungsautomation parallel betreiben.

## Funktionsumfang

- Home-Assistant-Konfigurationsdialog mit Entitätsauswahl für alle drei Phasen, Temperatur und Frequenz. Die Zuordnung ist über Neu konfigurieren änderbar.
- Sekündliches Lesen der nativen HA-Quellzustände und Prüfung von `last_reported`. Maximales Meldealter elektrisch 10 s, thermisch separat (Standard 120 s). Ein unveränderter, erneut gemeldeter Temperaturwert gilt als frisch; das Alter bezieht sich auf HA-Meldungen und nicht zwingend auf den Gerätezeitstempel.
- Phasenweise, ereignisbasierte SQLite-Messpunkte: SLP/ILP 0,01 Prozentpunkte, WP 1 W, AP 0,01 A. Änderungen gegenüber dem zuletzt gespeicherten Wert zählen kumulativ.
- Keine normalen Messpunkte bei komplettem Nullzustand; Übergang aktiv → vollständig null wird gespeichert.
- Ein zusätzlicher Stabilitätspunkt nach mindestens 60 Sekunden unverändertem Zustand, nur bei wiederholt aktualisierten Quellmeldungen.
- Fehler, Wiederherstellung und minütliche Heartbeats getrennt protokolliert. Frische Quellzustände werden auch bei Nullbetrieb überwacht.
- Puffertemperaturen und Differenz als Kontext des Messpunkts; ungültige Temperaturen blockieren die elektrische Erfassung nicht. Keine zusätzliche thermische Zeitreihendatenbank. Die allgemeine Temperaturhistorie wird weiterhin von HA Recorder verwaltet, soweit die Quellen dort aufgezeichnet werden.
- Lesende Vorprüfung (Nullzustand, Quellenfrische, beide Puffertemperaturen). Die Software kann eine unabhängige Schutzfunktion nicht ersetzen.
- Manuell start- und abbrechbare **Simulation**, ausschließlich synthetische Daten, mit bestätigtem virtuellem AUS aller Phasen, bestätigter Stellwertrückmeldung, mindestens 15 s virtuellem Einschwingen nach Bestätigung, adaptiven 15–60 s virtuellen Messfenstern und bei Bedarf verlängerter Stabilisierungsphase und neuen Quellzeitstempeln. Beide virtuellen Temperaturwerte und alle drei virtuellen Phasen werden in jedem Simulationsschritt geprüft. Vor und nach jedem Messfenster werden alle drei virtuellen Phasen auf null gesetzt und mit zwei frischen Messvektoren verifiziert.

### Passive Driftdiagnose (ab v0.3.3)

Die drei Diagnose-Sensoren **Leistungsdrift L1/L2/L3** beobachten ausschließlich bereits vorhandene Telemetrie. Sie starten keine Messfahrt, ändern keinen Sollwert und beeinflussen keine Freigabe, Schutzsperre, Stabilitätsentscheidung oder Kennlinienübernahme. Ein ermittelter Trend ist kein Nachweis eines Hardwarefehlers, einer bestimmten thermischen Ursache oder einer sicheren Anlage.

- Jeder Kanal wird unabhängig ausgewertet, solange SLP und ILP unverändert (Änderungsschwelle 0,01 Prozentpunkte) sind und die Rückmeldung zum Sollwert passt (max. 0,02 Prozentpunkte Abweichung).
- Nach 15 s Beobachtungs-Einschwingzeit werden frische, unabhängig fortgeschrittene Meldungen für SLP, ILP, WP, AP, VP zusammengefasst. Maximaler Meldungsversatz 2 s, Lücke zwischen frischen Vektoren höchstens 10 s. Bei Datenlücke, ungültigen Werten, Stellwertwechsel, Rückmeldefehler oder Null-Sollwert endet das Segment; keine Interpolation über Lücken.
- In einem rollenden, mindestens 60 s umfassenden Fenster (mindestens zehn Vektoren und mindestens drei im ersten und letzten Zeitdrittel) wird die Leistungsdifferenz der Medianwerte der beiden Zeitdrittel ermittelt. Daraus wird der Trend in W/min, einmal roh und einmal näherungsweise auf 230 V normiert, berechnet. Der bereits konfigurierte Interpolationsfehler (mindestens 1 W) dient ausschließlich als diagnostische Schwelle für die Differenz der normierten Medianwerte. Eine unauffällige Klassifizierung bedeutet **kein eindeutiger Trend**, nicht garantiert stabil. Die Normierung setzt näherungsweise einen ohmschen Zusammenhang voraus.
- Zusätzlich: Segmentdauer, Vektoranzahl, erste und letzte Leistungsgruppen, Fensterspanne, Strom, Spannung sowie verfügbare Puffertemperaturen als Kontext. Puffertemperaturen sind kein Ersatz für SSR-Temperaturen; fehlende Temperaturmeldungen werden nicht als Null gespeichert.
- Sensorattribute werden während eines Segments höchstens alle 15 s aktualisiert. Aktuelle Segmentdaten werden im minütlichen Heartbeat von `observer.db` gespeichert; abgeschlossene Segmente als `drift_segment_end` in `diagnostic_events` (Quelle `drift_l1`/`drift_l2`/`drift_l3`). Kein neues Datenbankschema, keine zusätzliche Datenbank, keine automatische Rückrechnung alter Messungen. Nach Neustart wird ein neues Segment begonnen. Die letzten abgeschlossenen Segmente bleiben in der Datenbank.
- Für eine spätere Regelung sind echte, vergleichbare Messdaten je Phase und eine geklärte Eignung der Hardware erforderlich. Aktive Kompensation einer Drift ist nicht Bestandteil dieser Version. Die Schutzlogik der v0.3.2 bleibt unverändert.

### Zeitabhängige Kennlinienanalyse (ab v0.3.4)

Zwei neue Tasten: **Vorhandene Messdaten analysieren** und **Driftmodell simulieren (alle Phasen)**. Beide sind Diagnosefunktionen. Sie erfordern keine Freigabe und funktionieren unabhängig von einer bestehenden Schutzsperre. Sie ändern weder Sollwerte, reale Kennlinien, Hardwareprofile noch Schutzgrenzen. Während eine Kalibrierung bereits läuft, wird keine Analyse gestartet.

- Historisch werden vollständige reale Rohdaten aus `calibration_attempts` (auch abgebrochene/fehlgeschlagene Messpunkte) und ältere akzeptierte Messfenster ohne vorhandenen Versuch berücksichtigt. Simulationswerte werden nicht in die historische Analyse übernommen. Zusätzlich werden zusammenhängende ereignisbasierte Observer-Messwerte außerhalb realer Messfahrten ausgewertet, separat gekennzeichnet.
- Pro Phase, Sollwert und Zeitabschnitt werden Median und Spannweite der gemessenen Wirkleistung bzw. näherungsweise auf 230 V normierten Leistung ermittelt. Es gibt 30-s-Zeitabschnitte bis 600 s; nur vorhandene Werte (mindestens drei pro Abschnitt) werden dargestellt. Erste/letzte tatsächliche Alterswerte und Vektoranzahl zeigen die Abdeckung. Bei bekannten Befehlszeitpunkten wird das Alter seit Befehl genutzt, bei älteren Daten und Observer-Ereignissen nur die Zeit seit erster gültiger Meldung. Diese Zeitursprünge und Quellen bleiben getrennt. Datenlücken und ungültige oder nicht fortgeschrittene Meldungen beenden den Abschnitt. Es erfolgt keine Extrapolation oder automatische Korrektur.
- Ab mindestens 30 s und zehn Vektoren gibt es eine beschreibende lineare Trend-Schätzung in W/min. Für dichte Kalibrierungsdaten bzw. synthetische Reihen wird zusätzlich das erste und letzte vorhandene 60-s-Fenster nach den **unveränderten** Stabilitätskriterien ausgewertet. Das ist keine neue Akzeptanzentscheidung. Observer-Ereignisdaten haben eine ungleichmäßige Abtastung; Trend und Mediane sind hier nur deskriptiv.
- Das virtuelle Beispiel enthält 126 synthetische Reihen, je 21 Sollwerte pro Phase (0–100 %), zwei fiktive Vorbelastungsfälle, je 300 s virtuelle Zeit. Die Kennlinien enthalten absichtlich verschiedene steigende und sinkende Verläufe. Keine echten Messdaten werden zur Simulation eingesetzt, kein Hardwaremodell wird unterstellt.
- Die Sensoren **Zeitabhängige Kennlinienanalyse** und **Driftmodell – Simulation** zeigen die kompakte Auswertung und Abdeckung pro Phase. Historische Ergebnisse sind grundsätzlich begrenzte Beobachtungen, keine freigegebenen Kennlinien. Die vollständigen Einzelreihenstatistiken und nach Quelle/Zeitursprung gruppierten Zellen stehen in `observer.db`, Tabelle `observer_runs`, Ereignisse `historical_drift_analysis` bzw. `virtual_drift_analysis`. Kein neues Datenbankschema. Nach einem Neustart kann die Analyse erneut ausgeführt werden; die bisherigen Berichte bleiben in der Datenbank.
- Für begrenzte Laufzeit werden die neuesten 512 realen Versuche/älteren Messfenster sowie die neuesten 20.000 Observer-Zeilen berücksichtigt. Eine mögliche Begrenzung ist im Bericht ausgewiesen. Fehlende Daten werden nicht ergänzt. Die Temperaturwerte sind ausschließlich Pufferkontext; sie zeigen keine SSR-Gehäusetemperatur.

### Virtuelle Leistungsregelung (ab v0.3.5)

Mit **Virtuelle Leistungsregelung testen (alle Phasen)** wird eine vom realen System vollständig getrennte Simulation gestartet. Keine Live-Freigabe erforderlich, keine realen Stellwerte, keine Änderung an Schutzsperren, Sicherheitsparametern oder bestehenden Kalibrierungsdaten. Der bisherige Beobachter läuft unverändert weiter.

- Drei unabhängige fiktive nichtlineare Kennlinien mit Totzone und Sättigung, unterschiedlichen Reaktionszeiten und wechselnden Sollleistungen in Watt. Ein nominaler inverser Modellwert und eine begrenzte integrale Wirkleistungsrückkopplung werden ausschließlich im virtuellen Modell verglichen; offene Vergleichssteuerung ohne Rückkopplung mit identischen Sollwerten und Störungen.
- Acht Szenarien: nominal, steigende/fallende Drift, Drift mit Spannungsschwankungen, nicht erreichbare Sollleistungen, Kommunikationsausfall mit/ohne Wiederkehr, ungültige und veraltete Messwerte. Je 480 s virtuelle Zeit, Schrittweite 1 s. Keine realen Wartezeiten.
- Bei Fehlern fordert das virtuelle Modell auf allen drei Phasen sofort null an und verriegelt sich. Ein totaler virtueller Kommunikationsverlust kann den Befehl nicht übertragen; ein fiktiver separater Watchdog setzt die simulierten Ausgänge nach 12 s auf null. Diese 12 s sind **kein Wert für reale Hardware**. Die AUS-Bestätigung erfordert drei gültige, frische virtuelle Nullvektoren; bei anhaltendem Kommunikationsverlust bleibt sie unbestätigt, auch wenn das Modell intern ausgeschaltet ist. Keine automatische Wiederaufnahme.
- Der Sensor **Virtuelle Leistungsregelung** zeigt den Status und Ergebnisattribute mit mittlerem absoluten Fehler nach 30 s Settling, offenem Vergleich, Sättigung und nicht erreichbaren Sollwerten, getrennt pro Phase. Ein gesonderter Mittelwert berücksichtigt nur im Modell erreichbare Sollleistungen. Der Status „Simulation abgeschlossen“ bedeutet, dass die Simulation und die erwarteten Fehlerreaktionen abgeschlossen sind, **nicht**, dass jeder Sollwert erreichbar ist oder die reale Anlage hinreichend genau oder sicher regelt.
- Detailbericht in der bestehenden `observer.db`, Tabelle `observer_runs`, Ereignistyp `virtual_feedback_test`: Vergleichsmetriken, fiktive Soll-/Ist-Leistung, Stellwerte (angefordert/angewendet), Meldungszeitstempel, Spannung, Drift, Fehlerzustände und virtuelle Energie. Zeitreihen alle 5 s plus Übergänge; Metriken aus allen 1-s-Ticks. Bei jedem Test wird ein eigener Bericht gespeichert, keine weitere Datenbank.
- Keine realen Messdaten, Kalibrierkurven, PV-Daten oder Hardwareparameter gehen in die Simulation ein. Sämtliche Regelparameter, Störprofile und Testbedingungen sind ausschließlich exemplarisch; keine Freigabe zur Übernahme in die reale Anlage. Nach einem Neustart kann der Test erneut ausgeführt werden, frühere Berichte bleiben erhalten.

### Rotierende PV-Kaskadenregelung (ab v0.3.6)

Die neue Kaskade füllt pro virtuellem Überschusszyklus zunächst einen Heizstab bis zu seiner individuellen **virtuellen** Leistungskapazität, dann den zweiten, dann den dritten. Bei sinkender Leistung wird in umgekehrter Reihenfolge reduziert. Das Zuschalten einer weiteren Phase erfordert eine kleine konfigurierbare Überschussreserve; beim Rückgang wird nie absichtlich ein negatives Restbudget zugeteilt. Die Zielverteilung enthält höchstens einen teilbelasteten Heizstab; die fiktiven rückgekoppelten Istwerte können aufgrund ihrer Reaktionszeit davon abweichen.

- Zyklus 1: L1 → L2 → L3; Zyklus 2: L2 → L3 → L1; Zyklus 3: L3 → L1 → L2; anschließend wieder L1.
- Der Startheizstab wechselt **genau einmal** nach einem regulär abgeschlossenen aktiven Zyklus mit mindestens einem gültigen modellierten Leistungswert oberhalb 1 W bei einem aktiven Stellwert: kein nutzbarer Überschuss (seit v0.3.7 nach Abzug der Reserve), virtuell bestätigter Nullzustand (alle modellierten Stellwerte null, alle modellierten Leistungen höchstens 1 W) und mindestens die konfigurierte Wartezeit (Standard 15 s, 0–600 s) mit fortschreitenden Meldungszeitstempeln. Ein kurzer PV-Einbruch kann je nach Dauer und bestätigtem Modellzustand überbrückt werden. Ein Datenfehler, eine Unterbrechung, deaktivierter Schattenbetrieb oder ein Neustart zählt nicht als reguläres Zyklusende. Bei einer Unterbrechung bleibt der aktuelle Startheizstab erhalten.
- **Rotierende Kaskade simulieren (alle Phasen)**: deterministischer, eigenständiger Test mit vier vollständigen fiktiven Überschusszyklen, variierenden Leistungsbudgets, Spannungs-/Driftprofil, kurzen Nulleinbrüchen und Ausfall-/Neustartprüfungen. Kein Netzsensor nötig. Der Sensor **Kaskadenregelung – Simulation** zeigt u. a. die Startfolge L1/L2/L3/L1 und die Einzelprüfungen. Der vollständige Bericht steht in `observer.db`, Ereignistyp `virtual_cascade_test`. Dieser Test verändert niemals die gespeicherte Schatten-Reihenfolge.

**Optionaler, rein lesender PV-Schattenbetrieb:**

1. Nach dem Update über **Einstellungen → Geräte & Dienste → Adaptive Power Manager → Konfigurieren** (Optionen, nicht „Neu konfigurieren“) die Netzleistungsentität am Netzanschlusspunkt auswählen. Sie muss den saldierten Netzleistungswert in W oder kW liefern, nicht die Heizstableistung oder nur PV-Erzeugung.
2. Vorzeichen ausdrücklich auswählen: Einspeisung positiv oder negativ. Ohne gewählte Entität und Vorzeichen kann der Schattenbetrieb nicht aktiviert werden.
3. Seit v0.3.7 einen Zahlen-Helfer (`input_number`) mit Einheit W für die **Überschussreserve** auswählen und den Schattenbetrieb aktivieren. Virtuelle Maximalleistungen je Phase, Null-Wartezeit und Zuschaltreserve (Standard 25 W) sind unabhängig einstellbar. Standard-Modellkapazitäten betragen 1900/2000/2100 W, **keine ermittelten realen Leistungsgrenzen**. Der tatsächliche Leistungsbereich der Anlage ist noch nicht ausreichend vermessen. Diese Optionen sind keine Live- oder Schutzparameter; aktuelle reale Phasenreserven des Haushalts sind nicht bekannt.
4. Der Sensor **PV-Kaskadenregelung – Schattenbetrieb** zeigt tatsächliche Netzleistung (Einspeisung positiv), rohe Einspeisung, Reserve, nutzbaren Überschuss, nächsten/aktuellen Startheizstab, Modell-Zielwerte und rückgekoppelte modellierte Leistung je Phase sowie geschätzte virtuelle Nutzung/zusätzlichen Netzbezug. Die Messdaten des Netzsensors werden nicht um eine fiktive Last bereinigt; die Modellrückkopplung verwendet ausschließlich eigene simulierte Istwerte. Ohne echten Netzsensor ist nur der synthetische Test sinnvoll.

Der Schattenbetrieb pausiert bei ungültigen oder mehr als 10 s alten Netzmeldungen, nicht bestätigtem realem Heizungs-Nullzustand, ungültigen sonstigen Messdaten, zu hoher Puffertemperatur, laufenden Kalibrierungen sowie Datenbankfehlern. Er zählt solche Unterbrechungen nicht als Zyklusabschluss. Nach Neustart wird der zuletzt dauerhaft gespeicherte Startheizstab übernommen; ein unterbrochener Zyklus wird nicht als beendet gewertet. Es werden keinerlei reale Befehle gesendet. Seit v0.3.8 werden regulär beendete Zyklen ohne modellierte Heizleistung separat gezählt, ohne Rotation. Bereits gespeicherte Rotationen werden unverändert übernommen. Die Schatten-Startfolge wird nur bei erfolgreich persistierter Rotation geändert, in der bestehenden `observer.db` unter `shadow_cascade_rotation`; periodische Diagnosesätze werden im selben `observer_runs` unter `shadow_cascade_sample` abgelegt. Die bestehenden Kalibrierungsdatenbanken und die Phasen-Entitätszuordnung werden nicht verändert. Durch die separaten Optionen ist kein Neuladen der realen Live-Konfiguration nötig.

Die Energiewerte im Schattenmodell sind Näherungen innerhalb der seit Sitzung/Optionsänderung beobachteten gültigen Zeitabschnitte; keine tatsächliche Einsparung oder kontrollierte Anlagenleistung. Keine Daten werden für ungültige Intervalle ergänzt. Das Modell nutzt fiktive Kennlinien, keine realen Stellwerte.

### Überschussreserve (ab v0.3.7)

- In Home Assistant unter Einstellungen → Geräte & Dienste → Helfer einen **Zahlen-Helfer** (`input_number`) mit Einheit **W** anlegen. Im separaten Optionsdialog **Virtuelle PV-Kaskadenregelung** das Feld **Überschussreserve (Zahlen-Helfer in W)** auswählen. Der Entitätsname ist frei wählbar. Kein automatisches Anlegen oder Beschreiben des Helfers, keine Änderung der bisherigen Live-Konfiguration.
- Der Helfer wird bei jedem regulären Observer-Tick (typisch 1 s) gelesen. Der numerische Wert muss endlich, nicht negativ und in W angegeben sein. Eine gültige unveränderte Einstellung verfällt nicht. Bei fehlendem Helfer, unbekanntem/unverfügbarem Zustand, ungültigem Wert oder falscher Einheit pausiert der Schattenbetrieb, ohne Drehung der Startreihenfolge. Ein alter aktivierter v0.3.6-Eintrag ohne Helfer geht ebenfalls in den Zustand **Warte auf gültigen Überschussreserve-Helfer**, nicht in einen Betrieb mit angenommener Nullreserve. Die rein synthetische Kaskadensimulation funktioniert unabhängig davon.
- Budget = max(0, tatsächliche vorzeichenbereinigte Netzeinspeisung − gewählte Reserve). Bei Netzbezug, Einspeisung unterhalb oder genau auf Höhe der Reserve wird kein neuer Zyklus gestartet. Ein bestehender Zyklus endet erst nach dem unveränderten bestätigten virtuellen Nullzustand und der konfigurierten Wartezeit. Auch eine Erhöhung der Reserve kann den nutzbaren Überschuss auf null bringen; sie löst keine unmittelbare Rotation ohne Nullbestätigung aus. Eine Änderung der Helferentität selbst unterbricht einen Zyklus ohne Rotation; eine Änderung ihres Wertes greift im laufenden Modell.
- Beispiel: 1.000 W Einspeisung, 100 W Reserve → 900 W Kaskadenbudget. Eine Einstellung von 0 W ist zulässig und bedeutet bewusst keine Reserve. 100 W ist ein **fiktiver Testwert der Offline-Simulation**, keine implizite Ersatzreserve und keine Empfehlung zur Sicherheit realer Hardware.
- Die Zielzuweisung überschreitet das nach Reserve verfügbare Budget nicht. Die modellierte Istleistung kann bei Lastsprüngen vorübergehend von der Zielzuweisung abweichen; selbst eine positive Reserve ist keine Garantie gegen Netzbezug. In der Realität wären u.a. Mess- und Stellverzögerungen, andere Lasten, tatsächliche Kennlinien und Phasenreserven zu berücksichtigen. Keine reale PV-Regelung.
- Neue Diagnoseattribute in `shadow_cascade_sample`: `grid_export_w` (vorzeichenbehaftet), `available_surplus_w` (rohe positive Einspeisung, wie zuvor), `reserve_w`, `usable_surplus_w` (Budget nach Reserve), `modeled_remaining_grid_export_w` (hypothetischer Netzfluss), `modeled_reserve_consumption_w` und `modeled_extra_import_w` (getrennt). Änderungen des Reservewerts werden zusätzlich protokolliert. Die Energieauswertung trennt rohe Einspeisung, nutzbaren Überschuss, modellierte Nutzung, Nutzung innerhalb des Budgets, Verbrauch eines Teils der vorgesehenen Reserve sowie modellierten zusätzlichen Netzbezug.
- Der vorhandene Button **Rotierende Kaskade simulieren (alle Phasen)** prüft zusätzlich winterliche Schwankungen unter/auf Reserve, Änderungen der Reserve, Ausfall der Reserve und die unveränderte Round-Robin-Folge. Der Bericht bleibt getrennt vom gespeicherten Schattenzustand in `observer.db`. Keine Datenbankschemamigration.

### Adaptive Kalibrierung

1. **Grobkalibrierung:** alle drei Phasen unabhängig, jeweils 0–100 % in 5-Prozentpunkte-Schritten (63 Messpunkte).
2. **Interpolationskontrolle:** zwischen jedem benachbarten Grobpunktpaar wird ein Mittelpunkt gemessen (60 weitere Kontrollpunkte über alle drei Phasen). Dies prüft auch flache Bereiche ohne feste hardwareabhängige Stellwertschwellen.
3. **Adaptive Verfeinerung:** die bei einem Kontrollpunkt gemessene, auf 230 V normierte Medianleistung wird mit der linearen Interpolation der Intervallgrenzen verglichen. Überschreitet die Abweichung die größere von Zielwert und lokaler Streuungszulage, werden beide Teilintervalle erneut geprüft. Größere beobachtete Überschreitungen werden priorisiert; ein steiler, aber linearer Verlauf allein löst keine weitere Verfeinerung aus.
4. **Stopp:** sobald keine weiteren Prüfintervalle erforderlich sind oder die Auflösung von 0,5 Prozentpunkten bzw. das zusätzliche Budget von 40 Verfeinerungspunkten pro Phase erreicht ist. Bei Streuungs-, Auflösungs- oder Budgetbegrenzung zeigt das Prüfergebnis ausdrücklich „Genauigkeit begrenzt“.

Die Streuungszulage berücksichtigt die normalisierten Leistungsbereiche der drei beteiligten Messfenster (halbe Spannweite des Kontrollpunkts plus gewichtete halbe Spannweiten der Intervallgrenzen). Sie ist eine Heuristik, keine metrologische Unsicherheitsbestimmung. „Kontrollpunkte geprüft“ bedeutet nicht, dass die Toleranz zwischen allen Messpunkten oder in der realen Anlage garantiert ist. Unentdeckte Strukturen sind möglich. Die Änderungsschwelle des Observers (1 W) bleibt von der konfigurierbaren Interpolationstoleranz unabhängig.

Das synthetische Beispiel benötigt bei 10 W 123 Messpunkte statt bisher 243. Bei 1 W werden im Beispiel alle 243 Punkte genutzt und noch offene Prüfintervalle als budgetbegrenzt ausgewiesen. Diese Zahlen sind keine Vorhersage für reale Hardware.

### Adaptive Messdauer und Einschwingzeit

Die Messdauer wird unabhängig vom Stellwert und pro Phase neu entschieden.
Die Einschwingzeit beträgt weiterhin mindestens 15 s nach bestätigter Rückmeldung.
Alle bestehenden Sicherheits-, Stellwert-, Frische- und AUS-Prüfungen
bleiben unverändert.

- **Kurzes Fenster:** mindestens 15 s und 10 neue vollständige elektrische
  Messvektoren, alle fünf Quellzeitstempel müssen weiterlaufen; zwischen den
  Messvektoren höchstens 3 s. Geprüft wird das gesamte bisherige Fenster,
  nicht nur ein ausgewählter ruhiger Ausschnitt.
- **Stabilität:** bei 10 W konfigurierter Interpolationstoleranz höchstens
  5 W Spannweite der auf 230 V normierten Leistung und höchstens 2,5 W
  Medianänderung zwischen dem ersten und letzten Drittel (sowie die
  bestehenden Stabilitätskriterien und zusätzliche Strom-/ILP-Trendprüfungen).
  Die Grenzen für Leistung werden bei anderen Toleranzen entsprechend
  berechnet: min(20 W, Toleranz / 2) bzw. min(20/3 W, Toleranz / 4).
- **Volle Referenzen:** erster Messpunkt je Phase, Wechsel und bekanntes Ende
  einer Messstufe, erste beobachtete Stromaufnahme über 0,02 A bzw. messbare
  Wirkleistung ab 1 W, spätestens nach vier kurzen Messpunkten oder wenn
  eine vorherige Referenz kein geeignetes Kurzfenster hatte. Keine im Voraus
  festgelegten Leistungs- oder Stellwertbereiche für Kurzfenster.
- **Referenzvergleich:** Median des ersten geeigneten kurzen Fensters gegen
  den Median des vollständigen 60-s-Fensters am gleichen Stellwert (normalisierte
  Leistung, Strom und Rückmeldung). Bei zu großer Abweichung werden für
  diese Phase im restlichen Lauf ausschließlich volle Fenster benutzt.
  Vorher dort kurz gemessene Punkte werden als nicht bestätigt markiert;
  falls solche Punkte existieren, ersetzt der Lauf die aktuelle reale
  Kennlinie nicht. Rohdaten und Kandidat bleiben zur Auswertung erhalten.
- Wird keine vorzeitige Stabilität festgestellt, läuft das Messfenster bis
  mindestens 60 s weiter. Bei instabilem ersten Vollfenster (v0.3.2) wird
  anhand der fortlaufend erfassten Werte das jeweils jüngste zusammenhängende
  vollständige 60-s-Fenster geprüft. Es wird nicht nachträglich auf 15 s
  verkürzt. Die bisherigen Kriterien bleiben unverändert: 20 W Spannweite
  der normalisierten Leistung, 20/3 W Differenz der Halbfenster-Mediane,
  0,15 A Stromspannweite, 0,02 Prozentpunkte ILP-Spannweite. Der erste
  passende vollständige Abschnitt wird akzeptiert. Eine bereits eingefrorene
  frühe Referenz bleibt für den Vergleich erhalten, auch wenn sie nicht mehr
  zum akzeptierten Fenster gehört.
- Feste Obergrenze von 180 s ab dem ursprünglichen Stellbefehl
  (einschließlich Rückmeldebestätigung und Mindest-Einschwingzeit).
  Wenn bis dahin kein geeignetes Fenster gefunden wird, löst die Software
  die bestehende AUS-Prozedur aus und beendet die Fahrt als fehlgeschlagen,
  ohne erneuten Heizversuch. Die gesamte konfigurierte maximale Laufzeit
  gilt zusätzlich. Die 180 s sind ein Software-Zeitbudget, keine
  hardwareseitige Schutzgrenze oder Zusage einer physischen Abschaltung.
  Die Vergleiche sind empirische Plausibilitätsprüfungen, keine Garantie
  für später eintretende Verläufe zwischen Referenzen.
- Die Dauer des letzten abgeschlossenen Messfensters und die tatsächlich
  beobachtete Einschwingzeit sind als Sensoren für Simulation und reale
  Kalibrierung sichtbar. Im Attribut `quality.measurement_timing` und in
  der Laufdatenbank stehen Fensteranzahlen, tatsächliche Messzeit inkl.
  verworfener Präfixe, verlängerte Messpunkte, Referenzfehler, Rückfallzustand
  und eventuell nicht bestätigte Kurzfenster pro Phase. Jeder Messpunkt
  speichert unter `measurement_window` die Fensterentscheidung, Anzahl
  der Messvektoren, Dauer, verworfene Präfixlänge und Referenzvergleich.
- Die neue Tabelle `calibration_attempts` enthält alle empfangenen frischen
  Messvektoren nach der 15-s-Mindest-Einschwingzeit, auch die eines
  verworfenen Abschnitts bzw. eines fehlgeschlagenen Messpunkts.
  `calibration_points.raw_json` enthält weiterhin nur das akzeptierte
  Messfenster. Diagnose und Rohdaten werden nach der AUS-Prüfung bzw.
  dem begrenzten AUS-Versuch persistiert; ein harter HA-/Speicherausfall
  kann noch nicht gespeicherte Daten kosten. Ein abgelehnter Messpunkt
  wird nicht in die Kennlinie übernommen. Das Live-Statusattribut
  `fault_details` und Lauf-JSON enthalten bei Grenzwertverletzungen
  Messgröße, Wert und Grenze sowie bei Stabilitätszeitüberschreitung
  den letzten Fenstervergleich.

Die Option *Adaptive Messdauer (15–60 s mit Referenzmessungen)* ist bei
Bestandseinträgen ab dem Update standardmäßig aktiv. Über *Neu konfigurieren*
kann sie deaktiviert werden, um ausschließlich volle 60-s-Fenster zu nutzen;
die begrenzte dynamische Einschwingphase bleibt möglich. Die bestehenden Live-Freigaben werden durch ein Update nicht
erweitert. Die beiden absichtlich fehlschlagenden virtuellen Sicherheitstests
nutzen weiterhin volle Fenster für reproduzierbare Testabläufe.

### Virtuelle Sicherheitstests

Die virtuellen Szenarien aus v0.2.0 bleiben unverändert getrennt von realen
Messfahrten. Sie steuern keine Home-Assistant-Entitäten.

| Schaltfläche | Erwarteter Ablauf in der **Simulation** |
|---|---|
| Kalibrierung simulieren (alle Phasen) | 123 Punkte bei 10 W im Beispiel; simulierter AUS-Zustand bestätigt |
| Sicherheitstest simulieren – Übertemperatur | Lauf schlägt absichtlich fehl; simulierter AUS-Zustand bestätigt; Fehlerverhalten wie erwartet |
| Sicherheitstest simulieren – Kommunikationsausfall | Lauf schlägt absichtlich fehl; simulierter AUS-Zustand **NICHT bestätigt**; Fehlerverhalten wie erwartet |
| Simulation abbrechen | Beendet die virtuelle Messfahrt und prüft erneut alle virtuellen Nullzustände |

Die virtuellen Tests weisen weder die Eignung realer Schutzorgane noch die
Zuverlässigkeit der tatsächlichen Kommunikation nach.

### Reale Kalibrierung (experimentell)

**Nur nach fachlicher Freigabe und unter kontinuierlicher Aufsicht.** Die
Integration darf niemals allein den elektrischen oder thermischen Schutz
sicherstellen. Eine Fachkraft muss die unabhängigen Schutzfunktionen und die
zulässige Betriebsweise einschließlich des vollen Stellbereichs prüfen.

1. Über *Neu konfigurieren* an den vorhandenen Entitätszuordnungen vorbeigehen;
   auf der Kontextseite *Echte Kalibrierung konfigurieren (noch nicht starten)*
   aktivieren. Auf der zusätzlichen Seite alle tatsächlich erfüllten
   Sicherheitsvoraussetzungen bestätigen und die bestätigten Betriebsgrenzen
   pro Phase (min./max. Spannung, max. Strom, max. Wirkleistung) eintragen.
   Die Sicherungsnennwerte und die Nennleistung eines Geräts ersetzen diese
   Angaben nicht; es gibt keine vorgegebenen realen elektrischen Grenzen.
2. Geprüfte Hardware-Watchdog-Zeit, maximale Temperatur-Meldezeit für die
   zusätzliche Software-Überwachung und maximale beaufsichtigte Laufzeit
   eintragen. Die Watchdog-Zeit wird dokumentiert, nicht durch Software ersetzt.
   Eine Überwachung auf fehlenden Modbus-Verkehr erkennt nicht zwingend einen
   Steuerungsfehler, wenn andere Prozesse noch kommunizieren.
3. Andere schreibende Regler ausschließen und eine unabhängig wirksame
   Abschaltung bereithalten; bei einer Störung nicht auf Home Assistant warten.
   Die beiden Puffertemperaturen müssen frisch und unter Grenze minus
   Vorsichtsabstand sein. Alle drei Ausgänge müssen bereits null melden.
4. *Echte Kalibrierung 60 s freigeben (noch kein Start)* drücken. Nur bei
   erfolgreicher Vorprüfung ist die kurze Freigabe aktiv. Innerhalb dieser
   Frist separat *Echte Kalibrierung starten (alle Phasen)* drücken. Ein Update,
   Neustart, Reload oder die Simulation startet niemals eine reale Messfahrt.
5. Die Messfahrt überwachen. Zu jedem Punkt werden ausschließlich die
   zugeordneten SLP-Number-Entitäten über die HA-Aktion `number.set_value`
   angesprochen. Die Sollwert-Entitäten müssen 0–100 % und die 0,5-Prozentpunkte-
   Rasterung unterstützen. Vor und nach jedem Punkt werden alle drei Phasen
   auf null gesetzt und zwei neue post-command Messvektoren mit SLP, ILP, WP,
   AP und VP überprüft. Die Nullprüfung nutzt Messwerttoleranzen und bestätigt
   **keine physische Trennung**. Während einer Messung werden alle Phasen,
   die Temperaturen, Meldealter, der bestätigte Sollwert, tatsächliche
   Rückmeldung und die geprüften Grenzen überwacht. Nach Rückmeldebestätigung
   folgen mindestens 15 s Einschwingen und 15–60 s Messfenster mit neuen Meldungen
   (bei deaktivierter adaptiver Messdauer ausschließlich vollständige 60-s-Fenster).
   Bei anhaltend instabilem Messfenster gilt das begrenzte Zeitbudget von 180 s
   ab Stellbefehl. Überwachung und Abbruchbedingungen gelten auch während
   der verlängerten Einschwingphase. Danach erfolgt die AUS-Prozedur, nicht
   ein automatisch wiederholter Heizversuch.
6. *Echte Kalibrierung abbrechen* beendet die Messfahrt mit einem begrenzten
   Nullsetz-/Prüfversuch. Bei nicht bestätigtem Nullzustand, unklarer
   Stellbefehlsausführung, unerwartetem Fehler oder unterbrochener Messfahrt
   bleibt die Anlage softwareseitig für weitere Messfahrten gesperrt.
   Die unabhängige Abschaltung muss in solchen Fällen wirksam sein bzw.
   manuell erfolgen. Eine erfolgreiche Software-Nullprüfung allein beweist
   keine elektrische Sicherheit. Erst nach manueller Anlagenprüfung durch
   eine geeignete Person darf *Nach manueller Anlagenprüfung: AUS prüfen
   und Sperre zurücksetzen* benutzt werden. Diese Taste sendet nur Nullwerte,
   prüft die Rückmeldung und schaltet die Hardware **nicht** wieder ein.

Der Ablauf speichert vor dem ersten Stellbefehl eine persistente
Besitz-/Sperrmarkierung in `live_guard.db`. Ein Zeiger in der Datenbank wird
nur nach abgeschlossener, geprüfter echter Messfahrt und bestätigtem
Nullzustand atomar aktualisiert. Unvollständige Läufe bleiben als Diagnose
gespeichert, aber erhalten keine Kennlinie. Bei begrenzter Interpolationsgüte oder nicht bestätigten früheren Kurzfenstern
werden fertige Kandidaten gespeichert, ohne die aktuelle Live-Kennlinie
zu ersetzen. Es findet keine automatische Leistungsregelung statt.

Nach einem Neustart mit offener Besitzmarkierung wird **nicht** weitergefahren.
Bei identischer Zuordnung versucht die Integration lediglich, alle drei
ehemals übernommenen Ausgänge auf null zu setzen. Auch bei bestätigtem
Nullzustand bleibt die Schutzsperre bis zur manuellen Prüfung bestehen.
Ein HA-/Netz-/Kommunikationsausfall kann die Software-Nullsetzung verhindern;
darum sind die unabhängigen Schutzmaßnahmen zwingend. Für eine abweichende
Entitätszuordnung wird kein automatischer Nullbefehl gesendet und das
Interlock bleibt bestehen. Datei `live_guard.db` nicht entfernen oder als
Umgehung einer Schutzsperre ändern.

## Datenhaltung

Die Integration speichert Daten lokal in `<HA-Konfiguration>/adaptive_power_manager/<Zuordnungs-Hash>/`:

| Datei | Inhalt |
|---|---|
| `observer.db` | `phase_samples`, `diagnostic_events`, `observer_runs` |
| `calibration.db` | Getrennt gekennzeichnete Simulations- und reale Läufe, Messpunkte, Messversuche (auch verworfene Rohdaten), Kennlinien und Prüfdaten; nur geprüfte reale Läufe können den Live-Kennlinienzeiger aktualisieren |

Der Zuordnungs-Hash verhindert, dass verschiedene Hardware-Zuordnungen versehentlich zusammengeführt werden. Bei Updates oder derselben Zuordnung bleiben die Daten erhalten. v0.1.1 ergänzt bestehende Kalibrierungsläufe um eine optionale JSON-Spalte (`details_json`); alte Läufe bleiben unverändert und werden nicht rückwirkend als geprüft ausgegeben. v0.3.2 ergänzt die Tabelle `calibration_attempts` additiv; bestehende Tabellen und historische Rohdaten werden nicht verändert. Bei einer geänderten Zuordnung wird ein neues Verzeichnis verwendet; das alte wird nicht gelöscht. Beim Neustart werden unterbrochene Simulationen und reale Läufe als unterbrochen markiert und **nicht** fortgesetzt. Die übergeordnete Datei `<HA-Konfiguration>/adaptive_power_manager/live_guard.db` enthält ausschließlich die persistente Übernahme-/Schutzsperre, auch unabhängig vom Zuordnungs-Hash. Die Zähler auf den Statusentitäten beziehen sich auf die aktuelle Laufzeit.

Es gibt keine Übertragung von Messwerten, Entitäts-IDs, Temperaturen, Zugangsdaten oder Datenbanken an GitHub oder andere Server. Quellmeldungen werden durch Vergleich der Originalzeitstempel im Sekundentakt beobachtet; der gespeicherte Zähler entspricht **nicht** der exakten Anzahl aller HA-Ereignisse. `last_reported` beschreibt eine HA-Schreibmeldung; die tatsächliche Frequenz und Zuverlässigkeit der Geräte muss vor einer späteren Live-Kalibrierung geprüft werden.

## Prüfung nach Installation

1. Heizlasten unverändert lassen. Mindestens 10–15 Minuten laufen lassen.
2. Gerät „Adaptive Power Manager“ öffnen. Diagnosen ggf. unter den deaktivierten/diagnostischen Entitäten anzeigen.
3. Erwartet nach Update ohne Live-Profil: Observer-Status „Überwacht“, frische elektrische Entitäten 22/22 (wenn alle zugeordnet), beide Temperatursensoren frisch, keine Phasenmesspunkte bei dauerhaft null; echte Kalibrierung „Gesperrt“.
4. Die Taste **Kalibrierung simulieren (alle Phasen)** betätigen. Dadurch werden ausschließlich synthetische Werte lokal erzeugt. Simulation jederzeit abbrechbar. In Simulationen werden die Quell-Entitäten weder gesetzt noch verändert.
5. Optional die beiden virtuellen Sicherheitstests nacheinander starten und das erwartete Ergebnis aus der Tabelle prüfen. Es wird keine reale Hardware aktiviert.
6. Prüfe Integrationsprotokoll, Zustand *Kalibrierungssimulation – Prüfergebnis* sowie ggf. die lokalen SQLite-Datenbanken. Der Status-Sensor enthält die Prüfdaten aller Phasen als Attribut `quality`. Im Lauf-JSON stehen Algorithmusversion, angeforderte Toleranz, Punktzahlen, maximale gemessene Abweichung und Limitierungen; Kontrollpunkte dokumentieren Intervallgrenzen, Interpolationswert, Abweichung und verwendete Toleranz. Für ein sicheres Offline-Backup die Integration zuerst entladen oder eine SQLite-Backup-Funktion verwenden.

## Sicherheit und Entwicklungsstand

Die unabhängige, automatisch wirksame Temperaturabschaltung, der überprüfte
Kommunikationsausfall-Schutz mit manuellem Wiederanlauf, fachlich bestätigte
Betriebsgrenzen, exklusive Steuerhoheit und beaufsichtigte Betriebsmöglichkeit
sind Voraussetzungen für jede echte Messfahrt. Diese Integration ist kein
zugelassener Temperaturbegrenzer, Leistungsregler oder Ersatz für separat
wirksame Schutzorgane. Die Statuswerte und die Vorprüfung sind Diagnosewerte;
ein bestätigter gemessener Nullwert ist kein Nachweis einer physischen
Netztrennung. Software- oder HA-Ausfall kann die Abschaltanforderung verhindern.
Die Temperatur-Meldezeit dient nur als zusätzliche Softwarediagnose.

Die reale Ablaufsteuerung wurde bisher ausschließlich mit einem simulierten
HA-/Telemetrieadapter und einer beschleunigten Testuhr geprüft, nicht mit
echter Hardware. Keine Anlage wurde durch die Entwicklung angesprochen.
Die automatische PV-Regelung ist noch nicht implementiert.

## Entwicklung

```sh
python -m unittest discover -s tests -v
python -m compileall -q custom_components
```

Die Tests prüfen den reinen Beobachter, Datenbanken, Kalibrierungsalgorithmus, virtuelle Messfahrt einschließlich Fehlerfällen und die Integrationslogik mit einem simulierten HA-Adapter. Sie ersetzen keinen Test mit der echten Home-Assistant-Laufzeit. Keine Betriebsfreigabe.

Dokumentation: [HA Marketplace repository structure](https://contributors.home-assistant.io/marketplace/reference/repository-structure/), [state object](https://www.home-assistant.io/docs/configuration/state_object/).

MIT-Lizenz, siehe LICENSE.

### Qualifizierte Rotation und schnellere virtuelle Abregelung (ab v0.3.8)

- Kurze Zyklen mit positivem Budget, aber ohne modellierte Heizleistung oberhalb der vorhandenen 1-W-Nulltoleranz auf mindestens einer aktiv gestellten Phase, wechseln den Startheizstab nicht. Das bisherige bestätigte Nullende, die Wartezeit und der persistierte Startheizstab bleiben unverändert. Kein zusätzlicher hardwareabhängiger Mindest-Sollwert.
- Im Modell bleibt die bisherige Anstiegsbegrenzung bestehen. Bei sinkendem Ziel kann die Stellgröße schneller reduziert werden; bei bereits überschrittenem Gesamt-Zielbudget wird kein Stellwert erhöht. Fiktive Anlagenreaktion, Zeitkonstanten und Leistungsmodell bleiben unverändert.
- Derselbe Kaskadensimulationsbutton vergleicht die bisherige symmetrische Stellwertbegrenzung mit der schnelleren Abregelung bei abrupten, allmählichen, stark schwankenden und verzögert gemeldeten Änderungen. Beide Varianten verwenden identische fiktive Anlagen und Eingaben, dieselbe qualifizierte Rotation und 100 W rein synthetische Reserve. Vergleichsbericht in `observer_runs`, Ereignistyp `virtual_cascade_test`: `response_comparison`; u. a. modellierter zusätzlicher Netzbezug, dessen Spitzenwert und Dauer sowie nutzbare erfasste Energie. Schnellere Abregelung kann auf Kosten der PV-Nutzung gehen. Auch mit Reserve und schneller Abregelung kann zusätzlicher Netzbezug entstehen.
- Der Schattenbetrieb liefert zusätzlich Zyklusqualifikation, Spitzenwert bei aktiver Stellgröße, Zahl der ignorierten Zyklen seit Start, letzte Zyklusentscheidung und Reaktionsstatistik auf Basis der **gemeldeten** Netzleistung. Er kann die echte Leistung zwischen Meldungen nicht kennen. Alle Werte bleiben Modellwerte, nicht reale Heizstablaufzeiten. Kein Eingriff in Live-Kalibrierung, Schutzparameter, Heizstabsteuerung oder Datenbankschema.
- Nach dem Update ist keine neue Konfiguration erforderlich. Reserve-Helfer, Netzsensor, Vorzeichen und vorhandene Optionen bleiben erhalten.

### Historische PV-Kaskadensimulation (ab v0.3.9)

Die Integration kann ohne aktuellen PV-Überschuss arbeiten. Der neue Button **Historische PV-Kaskade simulieren** liest die vorhandene Zustands-Historie des ausgewählten Netzleistungssensors aus dem Home-Assistant-Recorder (W/kW und konfiguriertes Vorzeichen). Kein Zugriff auf physische Heizstäbe, kein Netzsensor-Ersatz, keine neue Datenbank und keine Änderungen am Recorder, an der realen Kalibrierung, den Schutzgrenzen oder an der gespeicherten Schatten-Startfolge.

1. Netzleistungssensor, Vorzeichen und Überschussreserve-Helfer sind dieselben wie im Schattenbetrieb. Der Helferwert wird beim Start einmal gelesen und für jede Vergleichsrechnung eingefroren; der Helfer wird nicht beschrieben. Der Schattenbetrieb muss dafür nicht aktiviert sein.
2. Unter **Konfigurieren → Virtuelle PV-Kaskadenregelung** kann die historische Zeitspanne gewählt werden: Dauer 1–24 h (Standard 24), Ende vor 0–8760 h (Standard 0 = vor etwa 60 s, um noch nicht gespeicherte Recorder-Daten zu meiden). Beispiel: Dauer 24 h, Ende vor 48 h = der 24-Stunden-Abschnitt, der vor zwei Tagen endet. Verfügbare Daten hängen von der tatsächlichen Recorder-Aufbewahrung und dessen Entitätsfiltern ab.
3. **Maximale angenommene Haltedauer eines Werts** (Standard 10 s, 1–60 s): Historische Zustandsänderungen belegen nicht, dass die Entität in der Zwischenzeit erneut gemeldet hat. In der 1-s-Wiedergabe wird nur ein vorausgegangener gültiger historischer Zustand innerhalb dieser Frist als Referenz angenommen. Ungültige Zustände, unaufgezeichnete Zeit und größere Lücken werden ausgespart; sie sind ausdrücklich keine Nullwerte. Bei Lücken werden die fiktiven Anlagenmodelle und Zyklusqualifikation unterbrochen, Restleistung während der Lücke ist unbekannt. Die Option verändert **keine Live-Meldefrist**. Keine künstliche Interpolation, keine Nutzung stündlicher Langzeitstatistik für Sekunden-Transienten.
4. Button drücken. Das Abrufen erfolgt in stundenweisen, beschränkten Recorder-Abfragen (max. 24 h und 150.000 Zustandsdatensätze pro Lauf), die Rechenarbeit außerhalb des HA-Ereignisloops. Bei Überschreitung der Grenze kürzeres Fenster wählen. Den Sensor **PV-Kaskade – historische Simulation** und seine Attribute prüfen. Zustände: abgeschlossen, begrenzte Aussagekraft, keine auswertbaren historischen Messwerte oder fehlgeschlagen. `coverage_pct` und `covered_seconds` beziehen sich nur auf nach obiger Annahme auswertbare Zeit; 100 % sind kein Nachweis echter lückenloser Gerätemeldungen. Auch bei vorhandenen gültigen Null-/Bezugswerten ohne Überschuss ist keine Aussage über den Heizbetrieb möglich.
5. Verglichen werden bei aktuell eingestellter Reserve die v0.3.7-Stellwertstrategie und die v0.3.8-Abregelung, jeweils ohne zusätzliche Verzögerung und mit künstlich 4 s Verzögerung plus 2-s-Abtastung. Zusätzlich werden die v0.3.8-Variante mit 0 W und einer höheren Reserve (aktuelle Reserve + den größeren Wert aus 50 W und aktueller Reserve; bis zu 100.000 W numerische Auswertungsgrenze) berechnet, soweit verschieden. Die Reservevarianten sind rein fiktiv, keine Empfehlungen und keine Änderungen des Helfers. Alle Varianten starten separat bei L1 und verwenden dieselbe angenommene Anlagenreaktion, denselben historischen Referenzabschnitt und die qualifizierte Rotation. Fortgeschriebene alte Zustände sind keine neuen Meldungen; eine Rotation braucht fortschreitende historische Zeitstempel wie im Modell v0.3.8.
6. Im bestehenden `observer.db` unter `observer_runs`, Ereignistyp `historical_grid_replay`, stehen vollständige Vergleichskennzahlen, begrenzte Zeitreihen (höchstens 360 Referenzpunkte, max. 100 Rotationsdetails je Variante), Auswertungszeitraum, Reserve, Aufzeichnungsabdeckung, Spitzenwert/Dauer des modellierten zusätzlichen Netzbezugs, modellierte Energie, Reserveverbrauch und Zyklusdiagnosen. Kennzahlen werden aus allen auswertbaren 1-s-Schritten, nicht aus der reduzierten Zeitreihe, berechnet. Fehler beim Abruf werden dort ebenfalls vermerkt, soweit die Observer-Datenbank verfügbar ist.

**Interpretation:** Die Zeitreihe ist der tatsächlich aufgezeichnete historische Netto-Netzaustausch einschließlich aller damaligen Verbraucher. Eine damals bereits eingeschaltete Heizung kann in den Werten enthalten sein; es wird nicht die ursprüngliche PV-Erzeugung rekonstruiert. Die Simulation fügt nur hypothetische zusätzliche Last hinzu. Die Modellleistung ist nicht die echte, spannungs- und temperaturabhängige Heizstab-Kennlinie. Die künstliche Verzögerung ist eine Stressannahme, nicht gemessene Netzwerklatenz. Die Ergebnisse sind für Strategie-Vergleiche unter denselben Annahmen gedacht; weder Netzbezugsfreiheit noch reale Eignung oder elektrische/thermische Sicherheit wird nachgewiesen. Keine automatische Optimierung, keine tatsächliche PV-Steuerung.

### Getrennte Netzleistungssensoren und automatische Historiensuche (ab v0.3.10)

**Einstellungen → Geräte & Dienste → Adaptive Power Manager → Konfigurieren (Optionen) → Virtuelle PV-Kaskadenregelung:**

- Ein einzelner vorzeichenbehafteter Netzsensor kann wie zuvor verwendet werden. Keine Migration und keine Änderung bisheriger Einstellungen erforderlich.
- Bei zwei separaten, **nichtnegativen** Leistungssensoren, im Feld **Netzleistung oder Einspeisung** die Einspeiseentität, im Feld **Separater Netzbezug** die Bezugsentität auswählen. **Vorzeichen der Netzeinspeisung: Einspeisung +**. Beide Entitäten müssen verschieden und unabhängig von der Heizstabmessung sein, W oder kW melden. Nettoeinspeisung = Einspeisung − Bezug. Nutzbares Budget = max(0, Nettoeinspeisung − gewählte Reserve). Die reale Helfereinstellung wird niemals beschrieben.
- Der Schattenbetrieb prüft die beiden echten Zustände unabhängig auf gültige Einheit, nichtnegative Werte (bei zwei Sensoren), endliche Zahlen und Meldealter (jeweils max. 10 s, nach dem Start). Fehlende, alte oder zurücklaufende Meldezeitstempel unterbrechen die virtuelle Berechnung, ohne Rotation. Eine neue Nullbestätigung für die Rotation erfordert fortgeschrittene Meldungen beider Sensoren. Die reale Gleichzeitigkeit der Werte ist dadurch nicht bewiesen; `grid_component_skew_s` zeigt den zeitlichen Abstand der verwendeten Meldungen. Im Schattenstatus `grid_net_w` bzw. `grid_export_w` ist die vorzeichenbehaftete Nettoleistung; `grid_feed_in_w` und `grid_import_w` sind die beiden Komponenten (beim Einzelsensor abgeleitet). Modellierter gesamter Netzbezug und zusätzlicher Modell-Netzbezug werden separat ausgewiesen.
- Bei der historischen Simulation wird die maximal angenommene Haltedauer **pro Kanal** angewandt. Eine Meldung des Einspeisesensors verlängert nicht die Gültigkeit eines alten Bezugswerts oder umgekehrt. Der Vergleich benutzt nur die gemeinsame Auswertungszeit. Auch wenn ein Kanal viele Tage lang unverändert 0 W meldet, speichert der Recorder nicht zwingend eine lückenlose Meldehistorie. Eine unbekannte Größe wird niemals als 0 W ergänzt. Höhere angenommene Haltedauer (1–60 s) verändert nur die Offline-Annahme, nicht die Meldefrist im laufenden Schattenbetrieb. Roh- und gemeinsame Abdeckung werden für die Interpretation getrennt protokolliert.
- Der neue Button **PV-Historie automatisch durchsuchen und simulieren** sucht in den letzten gewählten 1–10 Tagen (Standard 7, zeitlicher Versatz wie bei der manuellen Historie, beendet zur letzten vollständigen UTC-Stunde vor dem Aufzeichnungspuffer). Er bewertet einzelne 1-h-Fenster nach nutzbarer Energie innerhalb gültiger Zeitabschnitte, Dauer über Reserve und Abdeckung. Bei Gleichstand gewinnt der spätere Zeitraum. Die historisch beste Stunde wird mit allen v0.3.9-Vergleichsstrategien simuliert; keine Hochrechnung auf fehlende Stunden. Rekorder-Abfragen stückweise max. 6 Stunden, je Sensor und Tag max. 150.000 Zustandsdatensätze; gegebenenfalls kleinerer Suchzeitraum/gezielte manuelle Auswertung. Der Statussensor **PV-Kaskade – automatische Historiensuche** zeigt den Fortschritt pro Tag und nach Abschluss die Ergebnisse. Der Button startet eine Hintergrundauswertung, keine echte Steuerung.
- Unabhängig vom besten realen Überschussfenster wird der am besten abgedeckte Verlauf für zwei **synthetische** Stressprofile gewählt: ein gleichmäßiger fiktiver Solarverlauf und ein fiktiver Solarverlauf mit wiederholten abrupten Wolkeneinbrüchen. Die hinzugefügte fiktive PV-Leistung ist an die Summe der angenommenen virtuellen Phasenkapazitäten skaliert. Sie wird punktweise auf den historischen Referenzverlauf addiert, ohne unbekannte Zeiten auszufüllen oder neue echte Meldezeitstempel zu erfinden. Wenn bei zwei Sensoren nur eine Richtung besser abgedeckt ist, kann deren Verlauf als reine **synthetische Musterbasis** verwendet werden: weder fehlende Gegenrichtung noch der so erzeugte Nettoverlauf sind echte Messwerte. Das ist explizit vom historischen Ergebnis getrennt. Bei gleicher Abdeckung wird eine echte gemeinsame Netto-Musterbasis bevorzugt. Diese Szenarien sind kein Nachweis realer PV-Verfügbarkeit, echter Heizstab-Kennlinien oder realer Netzbezugsfreiheit.
- Alle Berichte in derselben `observer.db`: manuelle historische Simulation = `historical_grid_replay`, automatische Suche mit getrennten historischen und synthetischen Ergebnissen = `historical_grid_search`. Das reale Kalibrierungsmodul, die Schutzmechanismen, Datenbankschemata, gespeicherte Schatten-Rotation und die Regelparameter der v0.3.8-Kaskade bleiben unverändert. Kein automatischer realer Regelbetrieb.

### Virtueller Regelvergleich (ab v0.3.11)

- **Regelparameter virtuell optimieren** startet einen eigenständigen Hintergrundvergleich mit zwölf Parametervarianten. Die bisherigen schnellen Abregelungseigenschaften sind die Referenz (0 s Vorausschau, 4 Prozentpunkte/s Anstieg). Ausschließlich im Offline-Modell werden 0, 1, 3 und 5 s Vorausschau bei fallender gemeldeter Leistung sowie drei Anstiegsvarianten (fest 4, dynamisch 1,5–4 oder 2–8 Prozentpunkte/s) getestet. Der dynamische Anstieg ist bei wenig Spielraum oder schwankender Leistung kleiner.
- Die eingestellte Überschussreserve wird einmal gelesen, weder verändert noch durch eine andere Reserve ersetzt. Bei fallender gemeldeter Nettoeinspeisung kann das Modell vorübergehend einen Teil des nutzbaren Budgets nicht ausschöpfen. Die tatsächliche Startphasenrotation im Schattenbetrieb bleibt unverändert; auch im Vergleich zählt für das Zyklusende das beobachtete Budget statt der Prognose.
- Sechs unabhängige fiktive Verläufe (je drei zum Vergleich und zur separaten Überprüfung) werden ohne zusätzliche Verzögerung sowie mit 4 s Verzögerung und 2-s-Abtastung gerechnet. Nur die Vergleichsprofile entscheiden über Kandidaten. Der Bericht weist Optionen mit mindestens 90, 95, 98 und 100 % nutzbarer Energie gegenüber der Basis aus; innerhalb jeder Gruppe wird nach zusätzlichem Modell-Netzbezug, dessen Spitzenwert und dann höherer nutzbarer Energie sortiert. Die 95-%-Option ist ein ausdrücklich beispielhafter Vergleich, keine Betriebsanforderung. Die übrigen Profile prüfen die ausgewählte Strategie, einschließlich Verschlechterungen in einzelnen Tests.
- Wenn eine automatische Historiensuche vorliegt, werden deren ausgewählte Stunden mit den aktuell konfigurierten Sensoren neu abgefragt. Die tatsächliche historische Referenz und die künstlichen Solar-/Wolkenverläufe bleiben separat und fließen ausschließlich in die Überprüfung ein; vorhandene Recorder-Lücken bleiben ausgeschlossen. Wenn keine historischen Daten verfügbar sind, läuft der rein fiktive Vergleich trotzdem und zeigt begrenzte Aussagekraft. Er kann keinen realen PV-Überschuss, reale Anlagendynamik oder Netzbezugsfreiheit belegen.
- Status: **PV-Kaskade – Regelvergleich**. Ausführliche Ergebnisse in der vorhandenen `observer.db`, Tabelle `observer_runs`, Ereignis `virtual_strategy_optimization`. Fiktive Profile, historische Ergebnisse und Energiekennzahlen sind getrennt. Es werden keine Kandidaten automatisch übernommen, keine Geräte mit Stellbefehlen angesprochen und keine bestehenden Sicherheits- oder Kalibrierparameter verändert. Die neue Funktion benötigt keine neue Konfiguration.

### Stabilitätsbasierter virtueller Regelvergleich (ab v0.3.12)

Der bestehende Button **Regelparameter virtuell optimieren** startet jetzt den erweiterten Vergleich; neue Konfiguration oder Kalibrierung ist nicht nötig. Gegenüber der virtuellen v0.3.11-Auswahl wird die konservative Referenz mit 1 s Vorausschau und 4 Prozentpunkten/s Anstieg verwendet, zusätzlich zur ursprünglichen 0-s/4-pp/s-Basis. Die frühere 2–8-pp/s-Auswahl bleibt zum Vergleich erhalten, ist aber nicht auswählbar.

- 17 Varianten: feinere Vorausschau (0,5/1/1,5/2 s um die Referenz), feste oder begrenzte dynamische Anstiegsrate sowie 2/4/6 s Bestätigung des positiven **nutzbaren** Budgets. Die Stabilitätsvariante erlaubt nur die kleinste durch fortgeschrittene Meldungen gestützte Budgetleistung im Bestätigungsfenster. Null, ungültige Daten oder eine Bestätigungslücke größer als das Minimum aus 5 s und der konfigurierten historischen Haltedauer setzen die Bestätigung zurück. Ein kleineres Budget wirkt sofort; gehaltene Meldungen können keine neue Leistungserhöhung freigeben. Getestet werden sowohl eine fortgesetzte Annäherung an bereits bestätigte Budgets als auch eine strengere Variante, die Stellwerte nur bei neuer bestätigender Meldung erhöhen darf.
- Beim erkannten negativen Netto-Netzaustausch geht das Ziel sofort auf 0, ebenso wenn die gemeldete Nettoeinspeisung höchstens der Reserve entspricht (nutzbares Budget = 0). Dies garantiert keine Netzbezugsfreiheit: die Reaktionszeit des fiktiven Anlagenmodells und nicht sichtbare Änderungen zwischen Messungen bleiben bestehen. Die feste aktuelle Reserve wird in allen Varianten beibehalten; eine prognostizierte oder wegen Stabilität begrenzte Nullleistung ist **kein** Grund für den Wechsel der Startphase. 
- Zusätzliche fiktive Kurven mit kurzen Spitzen, unsteter Erholung, Wolkenkante und Datenlücken werden mit 0/4/6 s zusätzlicher Meldungsverzögerung untersucht. Die v0.3.11-Kontrollprofile sowie deren historische Stunden bleiben als bereits bekannte Regressionstests von den neu entworfenen Kontrollprofilen getrennt. Nur Vergleichsprofile entscheiden über Kandidaten. Energie-Untergrenzen 85/90/95/98/100 % beziehen sich auf die konservative Referenz; zuerst wird die Anzahl von Vergleichsfällen mit erhöhtem zusätzlichem Netzbezug oder erhöhtem Spitzenwert minimiert, dann zusätzlicher Netzbezug in Wh, Spitzenwert, Dauer und nutzbare Energie. Eine zweite, energieorientierte Auswahlliste minimiert den zusätzlichen Bezug bei einem gegenüber der Referenz nicht erhöhten **maximalen** Spitzenwert der Vergleichsprofile. Einzelne Fälle können hierbei dennoch schlechter werden. Zusätzlich wird eine Liste der besten Kandidaten mit Stabilitätsbestätigung je Energie-Untergrenze ausgewiesen. Die Auswahl bei 95 % bleibt ein **illustrativer** Vorschlag, nicht eine Betriebsanforderung. Neue Kontrollfälle können zeigen, dass der Vorschlag ungeeignet ist; kein automatisches Umstellen.
- Der vollständige Bericht im vorhandenen `observer.db`, Tabelle `observer_runs`, Ereignis `virtual_strategy_optimization`, hat Berichtsformat `schema: 2` und `algorithm_version: 0.3.12`. Frühere Berichte bleiben erhalten. Er enthält u.a. separat anhand der Stabilität zurückgehaltenes Zielbudget, Anlaufanzahl, erfasste und nutzbare Wärmeenergie, modellierten Zusatzbezug, dessen Spitzenwert und Dauer sowie Prüfungen, ob bei gemeldetem Bezug dennoch Stellwerte oder ohne erforderliche Bestätigung Stellwerterhöhungen auftraten. Die Sensoranzeige **PV-Kaskade – Regelvergleich** bleibt gleich und zeigt während der Rechnung den Fortschritt der getesteten Kandidaten in den Attributen. Keine Live-Freigabe, keine Veränderung des realen Schattenreglers, Schutzes oder der Kalibrierung.



### Schneller PV-Schattenregler (ab v0.3.17)

- Nach dem Marketplace-Update läuft der neue Sensor **Schneller PV-Schattenregler** automatisch parallel zum bestehenden PV-Schattenbetrieb, sofern dieser in den Integrationsoptionen aktiviert ist. Kein zusätzlicher Startknopf, keine neue Zuordnung, kein echter Stellbefehl. Ohne PV-Überschuss wird „Kein nutzbarer Überschuss“ angezeigt; auch bei ausbleibendem PV-Überschuss lässt sich der lesende Betrieb überprüfen.
- Der Gewinner des virtuellen wirtschaftlichen Vergleichs (`capture_fast`) erhält pro beobachtetem vollständigem Netzmeldesatz eine synthetische Wirkleistungsrückmeldung. Die drei Heizstäbe werden dabei **nicht** eingeschaltet. Der reale Netzsensor liefert den Nettoüberschuss ohne die innerhalb der bestehenden Nullzustandstoleranzen ausgeschalteten Heizstäbe. Das Modell zieht seine eigene fiktive Heizleistung ab, um den rückgekoppelten Netzsensor zu simulieren. Die Wirkleistung und Stellwerte des Modells werden getrennt von den wirklichen Messwerten angegeben. Vorerst wird die bisherige fiktive elektrische Reaktionsannahme (`legacy`) eingesetzt, nicht eine gemessene reale Reaktionszeit.
- Beide Experimente erhalten denselben gültigen Netzdatensatz des bisherigen Schattenreglers. Bei getrennten Einspeise-/Bezugssensoren müssen beide Zeitstempel fortschreiten, um eine neue Erhöhung zu ermöglichen; bei zu großem Zeitversatz, einer zukünftigen Meldung, rückwärts laufenden Zeitstempeln oder fehlender Historie wird der neue virtuelle Regler nicht mit einem gemischten Messvektor hochgeregelt. Die fiktive WP-Rückmeldung wird anhand der bis zum HA-Meldezeitpunkt bereits simulierten Leistung und Befehle gebildet. Die HA-Meldezeitpunkte beweisen keine physikalisch gleichzeitige Erfassung und keine tatsächliche Transportlatenz. Das Modell berechnet die virtuelle Reaktion am Zeitpunkt der Abfrage, nicht an einem realen Stellgerät.
- Die virtuelle Höchstaltergrenze verwendet nach fünf beobachteten Intervallen den Median jüngster gültiger Paarabstände (höchstens 40 Intervalle, maximal 10 s Alter). Ein plötzliches Absinken des gemeldeten Überschusses kann die Leistung auch zwischen vollständigen Paarmeldungen reduzieren; ein gemeldeter tatsächlicher oder fiktiver Netzbezug setzt die virtuellen Befehle auf null. Das ist keine Garantie für realen Nullbezug. Nach einer Unterbrechung wird das Modell nicht über unbekannte Netzwerte hinweg fortgeschrieben. Es gelten weiterhin die unveränderten Voraussetzungen des bisherigen Schattenbetriebs (insbesondere Nullzustand der realen Heizstäbe, frische elektrische und thermische Messwerte, kein laufender Kalibrierungsvorgang). Dies sind reine Diagnosevoraussetzungen, keine Änderung der realen Sicherheitsprüfungen.
- Die neue virtuelle Phasenrotation wird beim ersten gültigen Betrieb aus der bisherigen gespeicherten Startphase initialisiert und danach **separat** im Observer gespeichert. Nur ein bestätigter regulärer Nullzustand nach virtueller Heizleistung zählt als abgeschlossenes Heizintervall; Abbrüche oder fehlende Meldungen erzeugen keine Rotation. Die bisherige Schattenrotation und die Live-Schutzlogik bleiben unberührt.
- Die Attribute `comparison_energy` zeigen gemeinsame gültige Beobachtungszeit, Zeit mit nutzbarem Überschuss, PV-Nutzungsgrad, zusätzliche modellhafte Bezugs-Wh, verbrauchte Reserve, verbleibende Einspeisung und länger als 20 s über 10 W anhaltenden hypothetischen Zusatzbezug getrennt für Referenz und neuen Regler. Die Auswertung nutzt dieselben links gehaltenen, zuvor gemeldeten Netzleistungen und zuvor beobachteten virtuellen Leistungen auf gemeinsamen gültigen Intervallen. Sie integriert keine fehlenden Zeiträume und extrapoliert keine unbekannte Messkurve; die Referenz und das neue Modell haben unterschiedliche fiktive Antwortberechnung. Keine reale Messung von Heizleistung, tatsächlichen Einsparungen oder Reaktionszeit. Bei Neustart oder geänderten Optionen/Reserve beginnt eine neue Vergleichssitzung.
- Die vollständigen Diagnosen stehen in `observer.db`, Tabelle `observer_runs`, Ereignistyp `shadow_capture_fast_sample` (mindestens einmal pro Minute sowie bei Zustandswechseln; bei geordnetem Neustart wird der Abschluss geschrieben). Relevante positive bzw. noch nachlaufende, vollständig fortgeschrittene Meldungen werden als begrenzte Liste `paired_vectors` mit Zeitstempeln, realem Netzreferenzwert, virtuell gemessener WP, Sollwert und Vergleichsleistung protokolliert. Die HA-Anzeige wird bei Zustands-/Nullwechsel sofort, ansonsten etwa alle 10 s aktiv bzw. alle 60 s inaktiv aktualisiert, damit Leerlauf nicht unnötig Recorder-Einträge erzeugt. Die Modellberechnung selbst bleibt im Beobachtertakt. Rotationsereignisse `shadow_capture_fast_seed` und `shadow_capture_fast_rotation` sind von der bisherigen Rotation getrennt.
- Die alten Simulations-, Analyse- und Kalibriertasten bleiben unverändert nutzbar. Es gibt noch keine automatische reale PV-Leistungssteuerung und keine Freigabe durch den neuen Schattenregler.

### Wirtschaftlich gewichteter PV-Regelvergleich (ab v0.3.16)

- Nach dem Marketplace-Update ca. fünf Minuten auf die aktuelle Meldestatistik warten. Dann **PV-Wirtschaftlichkeit simulieren (alle Phasen)** drücken. Fortschritt und Abschluss im Sensor **PV-Wirtschaftlichkeit – Simulation**. Die älteren Vergleichstasten bleiben verfügbar. Keine erneute Einrichtung nötig; die voreingestellten Tarife sind 0,33 EUR/kWh Netzbezug und 0,082 EUR/kWh Einspeisevergütung. Beide lassen sich in den Integrationsoptionen ändern (nur für die Simulation, nicht die Live-Konfiguration).
- Vergleich der sechs bisherigen Kandidaten mit drei neuen Varianten: schnellere rückmeldungsgeführte Steigerung, dynamisch schneller bei mindestens drei neuen hinreichend stabilen Meldungen über mindestens sechs Sekunden bzw. drei Meldeintervalle, sowie dieselbe dynamische Idee mit kleinem vorübergehenden Zusatzabstand bei beobachteten Schwankungen. Die neuen Varianten verkürzen bei bekannter Meldestatistik die virtuelle Höchstaltergrenze für vollständige Netz-/WP-Meldungen. Beobachteter Netzbezug oder ungültiger Messvektor führt weiterhin sofort zum virtuellen Nullbefehl. Die reale Abschaltlogik ist unverändert. Unveränderte oder fehlende Meldungen dürfen keine Erhöhung auslösen.
- Neun Kandidaten × zehn fiktive Verläufe (acht bisherige, zusätzlich langes Solarfenster und wiederholte Haushaltslaständerungen) × drei alternative elektrische Reaktionsprofile × vier feste Meldetakte (1/2/3/6 s) und optional aktuell beobachteter Meldetakt: 1080 bzw. 1350 Läufe. Es werden gleiche Testbedingungen je Kandidat verglichen. Alle fiktiven Anlagen laufen nur im Modell, nicht am tatsächlichen Heizstab.
- Bewertet werden die innerhalb der Helferreserve genutzten PV-Wh, zusätzliche Bezugs-Wh, verbleibende Netzeinspeisung, Reserveverzehr und zusätzliche Heizenergie. Kosten des zusätzlichen Netzbezugs = Bezugs-kWh × Bezugspreis; entgangene Vergütung = gesamte genutzte PV-kWh (einschließlich etwaigem Reserveverzehr) × Einspeisevergütung. Summe ist die Opportunitätskosten-Schätzung der modellierten Heizenergie, kein Gewinn. Der zusätzlich ausgewiesene Break-even-Preis gegenüber dem Referenzregler setzt die Differenz dieser Kosten ins Verhältnis zur zusätzlich gelieferten Heizenergie; tatsächliche Pelletkosten, Wirkungsgrad und eingesparte Pellets werden nicht angenommen.
- **Vergleichsindex** = innerhalb der Reserve genutzte PV-kWh × Einspeisevergütung − zusätzliche Bezugs-kWh × Bezugspreis. Dies ist eine tarifgewichtete Präferenzkennzahl (bei 0,33/0,082 wird eine zusätzliche Bezugs-Wh rund viermal so stark gewichtet wie eine genutzte PV-Wh), ausdrücklich keine Einsparungs- oder Gewinnrechnung. Die Kandidaten werden diagnostisch nach diesem Index sortiert, bei Gleichstand nach nutzbarer PV-Energie, längerem Bezug und Reserveverzehr. Kandidaten mit Invariantenverletzung werden nicht gerankt. Der bestehende Referenzregler bleibt erhalten. Keine Auswahl oder Übernahme in die reale Regelung.
- Kurze Bezugsspitzen und längere zusätzliche Bezugsepisoden werden getrennt ausgewiesen. Längerer Bezug bedeutet für diesen Vergleich die Energie **nach** 20 ununterbrochenen Sekunden oberhalb von 10 W zusätzlichem Bezug, nicht die normale Haushaltslast; zusätzlich wird die längste solche Episode angegeben. Das sind Auswerteschwellen und keine echten Freigabe- oder Abschaltgrenzen. Modellhafte Nachlaufleistung kann auch nach einem Nullbefehl noch Bezug erzeugen.
- Vollständige Einzelwerte und Kostenbilanzen stehen in `observer.db`, Tabelle `observer_runs`, Ereignistyp `virtual_pv_economic_comparison`. Die kompakte Anzeige enthält die Ergebnisse des gewählten Meldetakts und getrennte Rangfolgen je Reaktionsmodell und Meldetakt. Die Gesamtsummen über alternative fiktive Szenarien sind Vergleichsgrößen, keine Haushaltsprognose. Keine Änderung von Reserve-Helfer, Sicherheitsgrenzen, Kalibrierung, Schattenregler, gespeicherter Phasenrotation oder Datenbankschema.

### Rückmeldungsgeführte PV-Regelqualität (ab v0.3.15)

- Nach dem Update bei laufendem Beobachter ca. 5 Minuten warten (bei langsameren Sensoren ggf. länger). Dann **PV-Regelqualität simulieren (alle Phasen)** drücken. Ergebnis im Sensor **PV-Regelqualität – Simulation**. Die v0.3.14-Simulation bleibt separat verfügbar. Kein realer Stellbefehl und keine Änderung einer Kalibrierung oder Freigabe.
- Zwei bisherige Rückkopplungsvarianten als Vergleich und vier neue virtuelle Kandidaten. Statt dieselbe gehaltene Wirkleistungsrückmeldung in jedem Modell-Tick erneut zu integrieren, erhöhen die neuen Kandidaten ihre Leistung nur bei einem fortgeschrittenen, ausreichend jungen, vollständigen Messvektor. Der virtuelle Sollwert wird in nominalen Modell-Watt erhöht, die noch nicht beobachtete Differenz zwischen nominal angeforderter und gemeldeter Wirkleistung vorsorglich abgezogen. Nach einer Erhöhung wird auf beobachtete Reaktion bzw. mehrere fortgeschrittene, stabile Messungen gewartet; bei fehlender Rückmeldung bleibt der Anstieg gehemmt. Der nominelle Stellwert folgt der fiktiven Kennlinie, nicht einer real kalibrierten Kurve.
- Annäherung an die konfigurierte Überschussreserve bremst weitere Erhöhungen; eine gemeldete Unterschreitung kann sofort eine Reduktion auslösen. Derselbe gehaltene Fehler löst keine wiederholte Reduktion aus. Die gemeldete Reaktion liefert eine modellhafte, begrenzte Schätzung für den Vorhersagehorizont bei fallendem Überschuss. Drei Kandidaten berücksichtigen zusätzliche modellhafte Unsicherheit; eine Variante merkt sich frühere fallende Überschusswerte mit abklingendem Zusatzabstand. Der Reserve-Helfer bleibt unverändert. Kein reales Nachstellen von Grenzen oder Fristen.
- Sechs Varianten × acht fiktive Szenarien × drei elektrische Reaktionsannahmen (sofortiges Folgen, bisherige verzögerte Antwort, langsamere asymmetrische Antwort) × 1/2/3/6 Sekunden und optional gemessenes jüngstes HA-Meldeintervall: 576 bzw. 720 Einzelläufe. Für den Vergleich werden dieselben Szenarien und Reaktionsmodelle für alle Kandidaten verwendet. Hinzu kommen ein langer positiver Plateau-Test mit Anstieg und ein Niedriglasttest nahe der Reserve. Das Modell nutzt weiterhin idealisiert zusammengehörende virtuelle Netz-/WP-Messwerte; die tatsächliche Abtastung und Reaktionszeit der drei Heizstäbe ist damit nicht ermittelt. Es handelt sich nicht um ein thermisches Wassermodell.
- Berichtet werden u. a. Überschussnutzung, zusätzlicher simulierter Bezug, Bezugsspitzen und separat Bezug bei mindestens 20 s unverändertem positivem Überschuss. Aggregierte Werte sind Summen über getrennte, teilweise alternative Modellannahmen und keine tatsächlichen Energiebilanzen. Der Bericht in `observer.db`, Tabelle `observer_runs`, Ereignistyp `virtual_response_quality_comparison`, enthält je Modell und Szenario die Einzelwerte, zwei exemplarische Zeitspuren am gewählten Vergleichsintervall sowie Kennzahlen der Rückmeldebestätigung. Keine automatische Auswahl; „abgeschlossen“ bedeutet alle virtuellen Prüfungen ausgeführt, nicht nachgewiesenen Null-Netzbezug.
- Echte Stellwertrückkopplung, reale Kalibrierung, Schattenregelung, Startphasenpersistenz und Schutzsperren bleiben unverändert. Auch bei bestandenen Tests können ungeplante externe Lastsprünge kurzfristig zusätzlichen Netzbezug verursachen; eine reale Freigabe wird dadurch nicht begründet.

### Geschlossener virtueller PV-Regelkreis (ab v0.3.14)

- Nach dem Update bei laufendem Beobachter ca. 5 Minuten auf ausreichende aktuelle Meldestatistik warten (bei langsameren Sensoren ggf. länger). Dann **Geschlossenen PV-Regelkreis simulieren (alle Phasen)** drücken. Ergebnis im neuen Sensor **PV-Regelkreis – Simulation**. Ausführung im Hintergrund, kein echter Stellbefehl. Die alte Taste für den Regelvergleich bleibt verfügbar.
- Neu: Der fiktive Netzsensor misst den Überschuss *nach* Abzug der virtuellen Heizleistung. Aus einer vollständig zugestellten, zeitlich zusammengehörenden virtuellen Netz- und Heizleistungsmessung wird der verfügbare Überschuss vor dem Heizverbrauch rekonstruiert (Einspeisung − Bezug + Heizleistung), dann die eingestellte Reserve abgezogen. Keine verdeckte Anlagenleistung als Controller-Eingang. Ein zusätzlicher Vergleich benutzt nur den bereits verminderten Nettowert. Der virtuelle Heizleistungsrückkanal, die gemeinsame Abtastung und die Reaktion sind Modellannahmen; reale WP-Messlatenzen sind noch nicht bestimmt.
- Sechs Varianten (Nettovergleich, Rückkopplung, adaptive 2-/4-s-Bestätigung, vorsichtigerer adaptiver Kandidat mit/ohne nominelle Modell-Stellwertobergrenze) × sechs fiktive Last-/PV-/Verzögerungs-/Ausfallszenarien × 1/2/3/6 Sekunden, optional ein fünftes Profil aus den letzten bis zu 60 gültigen gepaarten HA-Meldeintervallen und dem beobachteten Versatz. Mindestens 30 Intervalle, kontinuierliche jüngste Paarfolge und hinreichend einheitliches Timing erforderlich. Median und p95 bleiben gebrochene Sekunden; Modellintegration mit 0,2 s und Abtastung am Folgetick. Das ist keine Messung der tatsächlichen Geräte-Latenz. Die vorsichtigeren Kandidaten ziehen zusätzlich eine modellhafte dynamische Unsicherheitsmarge ab und begrenzen den Anstieg stärker; eine Variante begrenzt zusätzlich den virtuellen Stellwert nach der fiktiven Nominalkennlinie. Sie verändern den Reserve-Helfer nicht.
- Je Szenario frischer Start L1, sequentielle Kaskade, reguläre Zyklusrotation, Störungen unterbrechen die Rotation. Alle Varianten setzen bei gemeldetem Bezug oder veralteter vollständiger Messung virtuelle Stellwerte sofort null; die fiktive Anlagenleistung klingt weiterhin ab. Der langsamere vorsichtige Kandidat kann die Modell-Altersgrenze anhand vergangener Meldungen verkürzen, niemals über 10 s verlängern. Keine neue reale Sicherheitsfrist. Keine Garantie, dass unerwartete Bezugsimpulse vermieden werden.
- Vollständige Ergebnisse je Variante, Timing und Szenario inkl. Energie, Bezugsspitzen, Bezugsdauer, Reserveerosion, virtuelle Starts und Invarianten in `observer.db`, `observer_runs`, Ereignistyp `virtual_closed_loop_comparison`. Metriken im Sensor als kompakte Summen über getrennte Szenarien; keine tatsächliche PV-Ausbeute. Nur die 2-s- und gemessen passende Variante protokolliert zusätzliche 5-s-Modellspuren. Ohne passende jüngste HA-Meldestatistik läuft der fiktive Vergleich trotzdem, Status „begrenzte Aussagekraft“. Es wird keine Variante automatisch ausgewählt oder übernommen.
- Keine Änderung an bestehenden Schattenreglern, realem Kalibrierungsmodul, Freigaben, unabhängigen Schutzvoraussetzungen oder Datenbankschema.

### Netzsensor-Meldeintervalle und adaptive virtuelle Bestätigung (ab v0.3.13)

**Netzsensoren – Meldeintervalle** wird automatisch als Diagnosesensor angelegt. Die bereits konfigurierten Netzsensoren werden ausschließlich lesend beobachtet, auch bei ausgeschaltetem Schattenbetrieb und ohne PV-Überschuss. Keine neue Konfiguration oder Kalibrierung.

- Nur für die ausgewählten Netzentitäten werden die gefilterten Home-Assistant-Ereignisse `state_changed` und `state_reported` abonniert. Auch unveränderte 0-W-Zustände können damit zählen, wenn die liefernde Integration sie erneut an HA schreibt. Ausgewertet werden die tatsächlich beobachteten HA-Meldezeitstempel, nicht die bloße Wiederholung eines alten Zustands. HA-Meldungen sind kein Beleg für neue physikalische Messungen des Geräts oder für dessen Transportlatenz. Sind die gefilterten Ereignis-APIs nicht verfügbar, wird `last_reported` bei der bestehenden 1-s-Abfrage ausgewertet. Das ist eine ausdrücklich begrenzte Näherung, die mehrere Meldungen zwischen Abfragen verpassen kann; kein cadence-matched Modell auf dieser Basis.
- Separat für Einspeisung/Nettoleistung, optional Bezug und das Fortschreiten der gültigen gemeinsamen Meldungszeitstempel werden Anzahl, Median, 95-/99-Perzentil, Minimum, Maximum, Verhältnis p95/Median, Lücken über 10 s und ungültige/doppelte/rückläufige Meldungen angegeben. Die letzten 600 Intervalle je Statistik werden gehalten; Zähler gelten seit Start dieser Sensor-Zuordnung. Keine Verbindung über Neustart oder Wechsel der Entitäten. Die Datenbank `observer.db` enthält höchstens einen regulären aggregierten Bericht pro Minute (plus explizite Snapshots beim Start des Regelvergleichs bzw. beim Herunterfahren) im Ereignis `grid_report_cadence`. Es werden keine Rohdaten pro Report auf Platte geschrieben. Statistiken in den Sensorattributen aktualisieren sich bei Statusänderung und ansonsten etwa minütlich.
- Vor der virtuellen Optimierung idealerweise warten, bis der Diagnosesensor **Meldeintervalle erfasst** anzeigt (mindestens 120 s Sitzung plus 30 gültige Intervalle pro Sensor und 30 gemeinsame Fortschritte, alle aktuell gültig/frisch). Bei einem separaten Sensor ohne neue HA-Meldungen kann der Status länger auf **Warte auf Meldungen** bleiben. Das ist kein Grund, alte Zustände künstlich zu verlängern. Bei fehlender hinreichender Ereignisstatistik läuft der fiktive Vergleich auf Wunsch trotzdem weiter, ohne aus der realen Statistik abgeleitetes Timing-Profil.
- **Regelparameter virtuell optimieren** untersucht 18 Kandidaten, darunter die vorherigen ungated Referenzen, die alte 5-s-Stabilitätsgrenze als Vergleich (nicht mehr auswählbar), und adaptive Varianten. Neu gilt für die Controller-Eingaben im Vergleich die kleinere der historischen Haltedauer und der vorhandenen 10-s-Frischegrenze. Die adaptive Bestätigung lernt aus den letzten bis zu 40 fortschreitenden Zeitstempelintervallen, auch bei beobachtetem Null-/Bezugsbetrieb. Nach mindestens fünf Intervallen ist die Bestätigungslückengrenze `min(Haltedauer, 10 s, max(1 s, 1,25 × bisheriges p95 + 0,5 s))`; davor gilt die unveränderte absolute Grenze. Das Bestätigungsfenster ist mindestens der Kandidatenwert (2/4/6 s) und ggf. 80 % des bisherigen Medians. Eine neue zu große Lücke darf sich nicht selbst nachträglich qualifizieren. Nur innerhalb der absoluten Frist beobachtete Intervalle gehen in den Lernpuffer ein. Fehlende/ungültige Eingaben, ein auch durch die Prognose auf null begrenztes nutzbares Budget oder eine zu große Lücke unterbrechen die positive Bestätigung; die festgelegte Überschussreserve und die Rotation nach real beobachtetem Budget bleiben in allen virtuellen Varianten wie zuvor.
- Zusätzliche fiktive Netzverläufe mit ca. 5–6 s Meldeabständen, asynchronen Quellen, Abstandswechsel und Kommunikationslücken trennen den tatsächlichen fiktiven Referenzwert von den zeitweise gehaltenen Controller-Eingaben. Ausreichende aktuelle Ereignisstatistiken liefern zusätzlich ein anhand von Median/p95 der einzelnen Quellen konstruiertes, auf ganze Sekunden gerundetes **rein fiktives** Timing-Profil für neue Kontrollfälle. Dieses dient nicht zur Kandidatenauswahl; frühere Kontrollfälle und Recorder-Stunden sind bekannte Regressionstests. Es werden keine fehlenden historischen Daten erfunden und keine reale Netzeinspeisung oder Heizleistung aus dem Timing abgeleitet.
- Ergebnis unverändert im Sensor **PV-Kaskade – Regelvergleich**; im bestehenden `observer.db`, Ereignis `virtual_strategy_optimization`, `schema: 3`, `algorithm_version: 0.3.13` werden die eingefrorene Meldestatistik, die getrennten Profile und pro adaptivem Versuch die erlernten Lückengrenzen, Intervalle und Rücksetzungen protokolliert. Der Bericht ist rein virtuell. Kein Kandidat wird automatisch übernommen, keine Änderung an tatsächlicher Schattensteuerung, Kalibrierung, Temperatur-, Kommunikations- oder sonstigen Schutzfristen. Die Messung kann keinen realen Netzbezug ausschließen.
