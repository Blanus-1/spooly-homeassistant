# Echte Bambu-MQTT-Payloads

Diese Dateien sind echte `push_status`-Meldungen (nur der `print`-Block, gekürzt auf `gcode_state`, `ams`, `vt_tray`,
`vir_slot`, `mapping` und `device.extruder`), kein selbst ausgedachtes Format.

Herkunft: Mock-Daten des Projekts ha-bambulab (https://github.com/greghesp/ha-bambulab,
`custom_components/bambu_lab/pybambu/mock_data/MOCK-*.json`, Abschnitt `pushall.print`), MIT-Lizenz,
Copyright (c) 2023 ha-bambulab contributors. Die Lizenz erlaubt Nutzung und Weitergabe, solange dieser
Hinweis erhalten bleibt.

| Datei | Modell |
|---|---|
| a1.json | A1 (AMS lite, `vt_tray` id 254) |
| a2l.json | A2L (Einheit 16, `vir_slot` mit einem Eintrag 255) |
| h2c.json | H2C (zwei Düsen, `vir_slot` 254 und 255) |
| h2d.json | H2D (zwei Düsen, `vt_tray` id 255, `vir_slot` 254 und 255, gepacktes `mapping`) |
| h2d_externe_spule_aktiv.json | H2D mit Spulen in beiden externen Haltern, AMS HT |
| h2d_pro.json | H2D Pro (zwei Düsen, AMS HT) |
| h2s.json | H2S (eine Düse, `vir_slot` mit einem Eintrag 255) |
| ams_ht_vt_tray.json | AMS HT mit `vt_tray` id 254 |
| p1p_ohne_ams.json | P1P ohne AMS (nur `vt_tray`) |
| p2s.json | P2S (eine Düse, `vir_slot` mit einem Eintrag 255) |
| x1c_mehrere_ams.json | X1C mit drei AMS und AMS HT |
| x2d.json | X2D (zwei Düsen, `vir_slot` 254 und 255) |
| duesen_platte.json | Düsen-, Extruder-, Wechsler- und Platten-Blöcke (`device.nozzle/extruder/holder/plate`, `nozzle_*`, `xcam.buildplate_marker_detector`) von H2C, X2D, H2D, X1C und A1 |
| hotends.json | Echte `device.nozzle`-Blöcke (Mitschnitt 29.10. bis 09.11.2026) von H2C (Ruhe, Greifer-Zwischenstand, Kauf eines Hotends, Wechsel, Druckzeit, nur linke Düse) und H3C (neun Hotends); Hotend-Seriennummern verfremdet, keine Geräte-IDs. Quelle ist nicht ha-bambulab, sondern Spoolys eigener Mitschnitt |

Regel: neue oder geänderte Drucker-Felder werden nur mit einem echten Payload als Fixture getestet
(Hersteller-Referenz, ha-bambulab-Mocks oder anonymisierte Live-Daten), nie mit einer selbst gebauten Struktur.
Getestet in `tests/test_bambu_echte_payloads.py`.
