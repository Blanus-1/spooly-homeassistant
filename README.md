# Spooly für Home Assistant

Zeigt deine Spulen und Slots aus [Spooly](https://spooly.eu) in Home Assistant an und kann sie ändern (Gewicht, Slots, Lagerort, Archiv). Dazu kommt die Wartung deiner Drucker.

[English version below](#spooly-for-home-assistant)

## Was du siehst

- **Je Spule ein Gerät** (`#Nummer Name`, ohne Nummer nur der Name) mit
  - Sensor **Restgewicht** in Gramm. Attribute: Hersteller, Material (mit Variante wie PLA Basic), Finish, Farbe, Farbname, Lagerort (`location`, dazu `location_id` und `place`), Spulengröße, Leergewicht und Füllstand in Prozent.
  - Binärsensor **Niedrig**. Er ist an, wenn Spooly die Spule als niedrig oder kritisch meldet (Attribut `level`). Die Schwellen stellst du in Spooly ein, die Integration rechnet nichts selbst.
  - Sensor **Feuchte** mit `Trocken`, `Gut`, `Warnung`, `Kritisch` oder `Trocknet`, so wie Spooly sie schätzt. Attribute: `estimated_percent` (geschätzte Feuchte in Prozent) und `last_dried` (zuletzt getrocknet). Ohne Schätzung bleibt der Zustand leer.
- **Je Drucker ein Gerät** mit einem Sensor pro Slot. Der Zustand ist der Name der Spule im Slot, bei leerem Slot `unbekannt`. Attribute: Spulen-ID, Nummer, Material, Farbe und `slot_id` (nur mit aktivem Slot-Autopilot).
- **Je Drucker aus der Wartung ein Gerät** (dasselbe wie für seine Slots) mit
  - einem Sensor **Fällige Wartungen** (Anzahl, Attribut `soon_count` für „bald fällig“),
  - einem Sensor **Druckstunden** in Stunden,
  - **einem Sensor je Wartungsaufgabe** mit dem Zustand `Fällig`, `Bald` oder `OK`. Attribute: `metric`, `interval`, `used`, `remaining`, `eta_days`, `last_done_at`, `snoozed_until`, `default_action`.
- **Je Drucker aus Spooly** (dasselbe Gerät wie für Slots und Wartung) mit
  - **Zustand** (`Online` oder `Offline`, Attribute `printing` und `live_at`), **Fortschritt** in Prozent, **Restzeit** in Minuten, **Schicht** (Attribut `total` für die Gesamtzahl) und **Aktive Spule** (Name wie beim Spulengerät, Attribute `spool_id` und `number`),
  - je Einheit (Bambu AMS, Creality CFS, Anycubic ACE) **Luftfeuchte** in Prozent und **Temperatur**, beide mit dem Attribut `measured_at` (Messzeit). Bambu meldet nur eine Stufe von 1 bis 5 (5 ist trocken): dann gibt es statt der Prozente die **Feuchte-Stufe**.

  Was ein Drucker nicht liefert, bleibt leer.
- Am Spooly-Gerät: **Filament diesen Monat** in Gramm (zählt im Kalendermonat deiner Home-Assistant-Zeit, am Monatsanfang wieder bei 0), **Lagerwert** in deiner Währung, **Filamentkosten diesen Monat** und **Kosten letzter Druck** (Attribute `print_name` und `finished_at`).
- **Mit echtem Pro, nicht in der Testphase:** am Spooly-Gerät **Offene Aufträge** (Anzahl), **Nächste Frist** (Attribut `order` mit dem Namen des Auftrags) und **Überfällige Aufträge**. Dazu
  - **je offenem Auftrag ein Gerät** (`Name des Auftrags`) mit **Frist**, **Fortschritt** (Attribute `customer`, `budget` und `status`), **Selbstkosten**, **Preis** und **Gewinn**,
  - **je aktivem Projekt ein Gerät** mit **Status** (`In Planung`, `Druckt`, `Pausiert`), **Fortschritt**, **Drucke** (Zustand: fertige Drucke, Attribut `total`), **Restzeit**, **Frist** und dem Binärsensor **Filament fehlt**.

  Ist ein Auftrag oder Projekt in Spooly nicht mehr offen, verschwindet sein Gerät. Öffnest du es wieder, kommt es zurück.
- **Aufrufe heute** (Konto-Diagnose, standardmäßig deaktiviert). Zeigt, wie viele der erlaubten Abrufe verbraucht sind.

Neue Spulen und Slots erscheinen ohne Neustart. Archivierte oder gelöschte Spulen werden `nicht verfügbar`. Ihr Gerät kannst du dann in Home Assistant von Hand löschen.

## Drucker im Heimnetz

Die Integration liest Bambu-Lab-Drucker direkt im Heimnetz und meldet Spooly Druckstand, Materialplätze und Verbrauch. Dafür brauchst du weder ein Bambu-Konto noch Pro, ein gratis Spooly-Konto reicht.

Du brauchst Home Assistant im selben Netz wie der Drucker (es muss durchgehend laufen), die Integration ab 0.7.0 und den Zugangscode des Druckers (acht Zeichen, am Display in den Netzwerk-Einstellungen).

1. In Spooly unter Einstellungen, Geräte & Schlüssel Home Assistant verbinden. Spooly fragt dabei, ob Home Assistant deine Drucker mitlesen darf.
2. In Home Assistant bei Spooly **Drucker hinzufügen**, dann Bambu Lab. Gefundene Drucker werden angezeigt, sonst gibst du Adresse und Seriennummer selbst ein.
3. Zugangscode eingeben, einen Namen vergeben. Der Drucker erscheint in Spooly unter Drucker.

Zugangscode und Adresse bleiben in Home Assistant, Spooly bekommt sie nie. Spooly liest nur mit und steuert den Drucker nie. Die Gramm stammen aus der Druckdatei auf dem Drucker.

**Bambu über das Bambu-Konto:** Läuft der Drucker in Spooly schon über dein Bambu-Konto, lässt er sich ab Integration 0.8.0 trotzdem hier hinzufügen, wenn Spooly das für dein Konto freigeschaltet hat. Den Zugangscode holt Home Assistant dann von Spooly, du tippst ihn nicht ein (Spooly kennt ihn über das Konto, er geht nur von Spooly zu Home Assistant). Klappt das nicht, fragt Home Assistant wie sonst danach. Home Assistant hat Vorrang: Solange es den Drucker im Heimnetz liest, ruht die Cloud-Verbindung für ihn. Ist Home Assistant aus, springt die Cloud nach einigen Minuten wieder ein.

Die Option „Drucker im Heimnetz mitlesen“ ist ab 0.8.0 standardmäßig an. Eine in den Optionen gespeicherte Wahl bleibt, wie sie ist.

Geprüft ist der X1 Carbon, alle anderen Bambu-Modelle laufen als Beta. Bei einem Beta-Modell fragt Home Assistant, ob die nächsten drei Drucke als Mitschnitt an mich gehen dürfen (ohne Adresse und Zugangscode, nach 30 Tagen gelöscht). Einmal pro Stunde gehen kurze Betriebsdaten raus (Versionen, je Drucker Hersteller, Modell, Firmware, Verbindung, Fehler und Zähler, nach 90 Tagen gelöscht). Abschalten in den Optionen unter „Betriebsdaten an Spooly senden“.

Grenzen:

- Endet ein Druck, während Home Assistant aus ist, kann er in Spooly fehlen.
- Hat Spooly das Mitlesen für dein Bambu-Konto noch nicht freigeschaltet, meldet Home Assistant beim Hinzufügen „Läuft schon“: Die Drucke kommen dann über das Bambu-Konto an. Drucke vom Display oder von der Speicherkarte liest Home Assistant trotzdem nach, wenn in den Einstellungen „Drucker im Heimnetz mitlesen“ an ist. Im LAN-Modus („Nur LAN“ am Display) fügst du den Drucker wie bisher mit dem Zugangscode hinzu.
- Für die Gramm braucht der Drucker die Druckdatei auf Speicherkarte oder USB-Stick. Fehlt sie, landet der Druck in der Nachkontrolle.
- Manche Modelle lassen nur ein Programm gleichzeitig mitlesen.
- Höchstens 20 Drucker pro Konto. Nicht dabei sind Anycubic mit Original-Firmware, Elegoo Centauri Carbon und FlashForge AD5X.

Mehr dazu in der [Doku](https://spooly.eu/docs/home-assistant/printers).

## Anmeldung

*Einstellungen, Geräte & Dienste, Integration hinzufügen, Spooly*, dann **Mit Spooly anmelden**. Spooly öffnet sich im Browser, du klickst auf „Erlauben“, fertig. Home Assistant sieht dein Passwort nie. Die Rückleitung läuft über [My Home Assistant](https://my.home-assistant.io), das muss auf deiner Instanz eingerichtet sein (bei den meisten ist es das).

Alternativ **Schlüssel eingeben**: In Spooly unter **Einstellungen, Geräte & Schlüssel** einen Schlüssel anlegen (Art: Home Assistant), er beginnt mit `spk_`. Soll Home Assistant auch ändern dürfen, „Darf auch ändern“ einschalten. Bestehende Einträge mit Schlüssel laufen unverändert weiter.

Wird die Verbindung in Spooly widerrufen, fragt Home Assistant nach einer neuen Anmeldung. Ein Konto lässt sich nur einmal einrichten.

## Dienste

Alle Dienste brauchen das Recht zu ändern. Fehlt es, kommt eine Meldung, und Home Assistant bietet die erneute Anmeldung an.

| Dienst | Was er tut |
|---|---|
| `spooly.set_weight` | Restgewicht setzen, entweder `grams` (nur Filament) oder `gross_grams` (Spule auf der Waage, braucht eine bekannte Tara) |
| `spooly.refill` | `grams` zum Restgewicht addieren |
| `spooly.assign_slot` | Spule in einen Slot legen, bei abweichender Farbe mit `confirm_color` |
| `spooly.clear_slot` | Spule aus einem Slot nehmen (sie bleibt in Spooly) |
| `spooly.move` | Spule in einen Lagerort legen, `location` ist der Name wie in Spooly (mit Pfad) oder die Kennung, ein Platz kommt dahinter: `Schrank · Fach 1 · Platz 2` |
| `spooly.archive`, `spooly.restore` | Spule archivieren oder zurückholen |
| `spooly.complete_maintenance` | Wartungsaufgabe als erledigt melden. `task` ist der Sensor der Aufgabe, optional `action` (`replace`, `clean`, `check`) und `notes` |
| `spooly.snooze_maintenance` | Wartungsaufgabe zurückstellen. `task` ist der Sensor der Aufgabe, `days` ist 7, 14 oder 30, optional `reason` |

Die Spule wählst du über ihr Gerät (`device_id`), den Slot und die Wartungsaufgabe über ihren Sensor (`slot`, `task`). `assign_slot` und `clear_slot` gehen nur mit aktivem Slot-Autopilot. Endgültig löschen kann die Integration nichts.

```yaml
action: spooly.set_weight
data:
  device_id: 0123456789abcdef
  gross_grams: 742
```

Einen fertigen Knopf je Aufgabe gibt es mit Absicht nicht, damit nichts aus Versehen als erledigt gilt. Eine Karte mit Rückfrage geht so:

```yaml
type: button
name: Düse gewechselt
entity: sensor.bambu_x1c_duse_wechseln
tap_action:
  action: perform-action
  perform_action: spooly.complete_maintenance
  data:
    task: sensor.bambu_x1c_duse_wechseln
    action: replace
  confirmation:
    text: Wartung wirklich als erledigt melden?
```

## Was nicht geht

- **Drucker alle 5 Minuten, solange einer druckt jede Minute.** Spulen und Slots höchstens alle 5 Minuten, Wartung, Statistik, Konto, letzter Druck, Aufträge und Projekte stündlich, nicht in Echtzeit. Nach einem Dienst wird sofort alles neu abgerufen.
- **Sensoren und Dienste brauchen Spooly Pro** (die Testphase zählt mit). Aufträge und Projekte gibt es nur mit echtem Pro, in der Testphase fehlen sie. Drucker im Heimnetz lesen geht ohne Pro. Läuft Pro ab, bleiben die Entitäten stehen und melden `nicht verfügbar`, bis Pro wieder aktiv ist.
- **Gleicher Druckername:** Spooly liefert keine Drucker-ID. Zwei Drucker mit demselben Namen sind deshalb nicht zu trennen, es erscheint nur der erste Slot gleichen Namens (mit einer Warnung im Protokoll). Benenne die Drucker in Spooly unterschiedlich.
- Pro Tag sind 10.000 Aufrufe erlaubt, die Integration braucht rund 1.450, bei Dauerdruck rund 2.100.

## Installation

Voraussetzung: Home Assistant 2026.8 oder neuer.

**Mit dem Marketplace (Home Assistant 2026.11 und neuer):** HACS ist dort eingebaut. Unter Einstellungen › Marketplace oben rechts „Add from link“ wählen, `https://github.com/Blanus-1/spooly-homeassistant` eintragen (Typ *Integration*, falls er nicht erkannt wird), Spooly installieren, Home Assistant neu starten. Für eigene Repositories will der Marketplace eine GitHub-Verbindung.

**Mit HACS (bis Home Assistant 2026.10):** dieselbe Adresse als benutzerdefiniertes Repository vom Typ *Integration* eintragen, Spooly installieren, Home Assistant neu starten.

**Von Hand:** Den Ordner `custom_components/spooly` in dein Konfigurationsverzeichnis kopieren (dorthin, wo `configuration.yaml` liegt), Home Assistant neu starten.

---

# Spooly for Home Assistant

Shows your spools and printer slots from [Spooly](https://spooly.eu) in Home Assistant and can change them (weight, slots, storage location, archive). It also covers the maintenance of your printers.

## What you get

- **One device per spool** (`#number name`, just the name without a number) with
  - a **Remaining weight** sensor in grams. Attributes: manufacturer, material (with its variant such as PLA Basic), finish, color, color name, location (`location`, plus `location_id` and `place`), spool size, empty spool weight and fill level in percent.
  - a **Low** binary sensor. It is on when Spooly reports the spool as low or critical (attribute `level`). You set the thresholds in Spooly, the integration calculates nothing itself.
  - a **Moisture** sensor with `Dry`, `Good`, `Warning`, `Critical` or `Drying`, as Spooly estimates it. Attributes: `estimated_percent` (estimated moisture in percent) and `last_dried`. Without an estimate the state stays empty.
- **One device per printer** with a sensor per slot. The state is the name of the spool in the slot, `unknown` for an empty slot. Attributes: spool id, number, material, color and `slot_id` (only with the slot autopilot active).
- **One device per printer from the maintenance plan** (the same one that holds its slots) with
  - a **Due maintenance** sensor (count, attribute `soon_count` for "due soon"),
  - a **Print hours** sensor in hours,
  - **one sensor per maintenance task** with the state `Due`, `Soon` or `OK`. Attributes: `metric`, `interval`, `used`, `remaining`, `eta_days`, `last_done_at`, `snoozed_until`, `default_action`.
- **One device per printer from Spooly** (the same one that holds its slots and maintenance) with
  - **State** (`Online` or `Offline`, attributes `printing` and `live_at`), **Progress** in percent, **Time remaining** in minutes, **Layer** (attribute `total` for the layer count) and **Active spool** (named like the spool device, attributes `spool_id` and `number`),
  - per unit (Bambu AMS, Creality CFS, Anycubic ACE) **humidity** in percent and **temperature**, both with the attribute `measured_at` (time of the reading). Bambu only reports a level from 1 to 5 (5 is dry): then you get a **humidity level** instead of percent.

  Whatever a printer does not report stays empty.
- On the Spooly device: **Filament this month** in grams (counts in the calendar month of your Home Assistant time, back to 0 at the start of a month), **Stock value** in your currency, **Filament cost this month** and **Last print cost** (attributes `print_name` and `finished_at`).
- **With real Pro, not in the trial:** on the Spooly device **Open orders** (count), **Next deadline** (attribute `order` with the name of the order) and **Overdue orders**. Plus
  - **one device per open order** (named like the order) with **Deadline**, **Progress** (attributes `customer`, `budget` and `status`), **Cost price**, **Price** and **Profit**,
  - **one device per active project** with **Status** (`Planning`, `Printing`, `Paused`), **Progress**, **Prints** (state: finished prints, attribute `total`), **Time remaining**, **Deadline** and the **Filament missing** binary sensor.

  When an order or project is no longer open in Spooly, its device disappears. If you open it again, it comes back.
- **Calls today** (account diagnostic, disabled by default). Shows how much of the allowed API usage is spent.

New spools and slots appear without a restart. Archived or deleted spools become `unavailable`, and you can then delete their device by hand.

## Printers on your network

The integration reads Bambu Lab printers directly on your home network and reports print status, material slots and usage to Spooly. You need neither a Bambu account nor Pro, a free Spooly account is enough.

You need Home Assistant on the same network as the printer (it has to run all the time), the integration 0.7.0 or newer and the access code of the printer (eight characters, on the display in the network settings).

1. In Spooly under Settings, Devices & keys, connect Home Assistant. Spooly asks whether Home Assistant may read your printers.
2. In Home Assistant, choose **Add printer** on Spooly, then Bambu Lab. Printers it finds are listed, otherwise you enter address and serial number yourself.
3. Enter the access code and give it a name. The printer appears in Spooly under Printers.

Access code and address stay in Home Assistant, Spooly never gets them. Spooly only reads along and never controls the printer. The grams come from the print file on the printer.

**Bambu through your Bambu account:** If the printer already runs in Spooly through your Bambu account, you can still add it here from integration 0.8.0 on, once Spooly has enabled that for your account. Home Assistant then fetches the access code from Spooly, so you don't type it (Spooly knows it through the account, it only travels from Spooly to Home Assistant). If that doesn't work, Home Assistant asks for the code as usual. Home Assistant takes priority: while it reads the printer on your home network, the cloud connection rests for that printer. When Home Assistant is off, the cloud takes over again after a few minutes.

The option "Read printers on the home network" is on by default from 0.8.0. A choice saved in the options stays as it is.

The X1 Carbon is tested, all other Bambu models run as beta. For a beta model Home Assistant asks whether the next three prints may go to me as a recording (without address and access code, deleted after 30 days). Once an hour short operating data is sent (versions, and per printer manufacturer, model, firmware, connection, errors and counters, deleted after 90 days). You can switch it off in the options under "Send operating data to Spooly".

Limitations:

- If a print ends while Home Assistant is off, it can be missing in Spooly.
- If Spooly has not enabled reading along for your Bambu account yet, Home Assistant says "Already connected" when you add the printer: its prints arrive through the Bambu account. Home Assistant still reads prints started on the display or from the memory card when "Read printers on the home network" is on in the settings. In LAN mode ("LAN Only" on the display) you add the printer as before, with the access code.
- For the grams the printer needs the print file on a memory card or USB stick. If it is missing, the print ends up in the review queue.
- Some models only allow one program to read along at a time.
- At most 20 printers per account. Not included are Anycubic with stock firmware, Elegoo Centauri Carbon and FlashForge AD5X.

More in the [docs](https://spooly.eu/en/docs/home-assistant/printers).

## Signing in

*Settings, Devices & services, Add integration, Spooly*, then **Sign in with Spooly**. Spooly opens in your browser, you click "Allow", done. Home Assistant never sees your password. The redirect goes through [My Home Assistant](https://my.home-assistant.io), which has to be set up on your instance (it is on most).

Or choose **Enter a key**: create a key in Spooly under **Settings, Devices & keys** (type: Home Assistant), it starts with `spk_`. Switch on "Can also change" if Home Assistant should be allowed to change things. Existing entries with a key keep working unchanged.

If the connection is revoked in Spooly, Home Assistant asks you to sign in again. An account can only be set up once.

## Services

All services need the permission to change. If it is missing you get a message, and Home Assistant offers to sign in again.

| Service | What it does |
|---|---|
| `spooly.set_weight` | Set the remaining weight, either `grams` (filament only) or `gross_grams` (spool on the scale, needs a known tare) |
| `spooly.refill` | Add `grams` to the remaining weight |
| `spooly.assign_slot` | Put a spool into a slot, `confirm_color` if the printer reports another color |
| `spooly.clear_slot` | Take the spool out of a slot (it stays in Spooly) |
| `spooly.move` | Put a spool into a storage location, `location` is the name as shown in Spooly (with path) or the id, a place goes after it: `Cabinet · Shelf 1 · Platz 2` |
| `spooly.archive`, `spooly.restore` | Archive a spool or bring it back |
| `spooly.complete_maintenance` | Report a maintenance task as done. `task` is the sensor of the task, optional `action` (`replace`, `clean`, `check`) and `notes` |
| `spooly.snooze_maintenance` | Postpone a maintenance task. `task` is the sensor of the task, `days` is 7, 14 or 30, optional `reason` |

You pick the spool through its device (`device_id`) and the slot and the maintenance task through their sensors (`slot`, `task`). `assign_slot` and `clear_slot` only work with the slot autopilot active. The integration cannot delete anything for good.

```yaml
action: spooly.set_weight
data:
  device_id: 0123456789abcdef
  gross_grams: 742
```

There is no ready-made button per task on purpose, so nothing counts as done by accident. A card with a confirmation looks like this:

```yaml
type: button
name: Nozzle replaced
entity: sensor.bambu_x1c_replace_nozzle
tap_action:
  action: perform-action
  perform_action: spooly.complete_maintenance
  data:
    task: sensor.bambu_x1c_replace_nozzle
    action: replace
  confirmation:
    text: Really report this maintenance as done?
```

## What it does not do

- **Printers every 5 minutes, every minute while one is printing.** Spools and slots at most every 5 minutes, maintenance, statistics, account, last print, orders and projects hourly, not real time. After a service call it fetches everything again right away.
- **Sensors and services need Spooly Pro** (the trial counts). Orders and projects need real Pro, they are missing in the trial. Reading printers on your network works without Pro. If Pro expires, the entities stay and show `unavailable` until Pro is active again.
- **Same printer name:** Spooly gives no printer id. Two printers with the same name cannot be told apart, only the first slot of that name is shown (with a warning in the log). Give your printers different names in Spooly.
- The daily limit is 10,000 calls, the integration uses about 1,450, about 2,100 with a printer running all day.

## Installation

Requires Home Assistant 2026.8 or newer.

**With the Marketplace (Home Assistant 2026.11 and newer):** HACS is built in there. Under Settings › Marketplace pick "Add from link" in the upper right, enter `https://github.com/Blanus-1/spooly-homeassistant` (type *Integration* if it isn't detected), install Spooly, restart Home Assistant. For custom repositories the Marketplace wants a GitHub connection.

**With HACS (up to Home Assistant 2026.10):** add the same address as a custom repository of type *Integration*, install Spooly, restart Home Assistant.

**Manually:** Copy the folder `custom_components/spooly` into your configuration directory (next to `configuration.yaml`) and restart Home Assistant.
