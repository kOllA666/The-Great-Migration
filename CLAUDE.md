# Proxmox Migrator

## Testbefehl (maßgeblich)

```
.venv\Scripts\python.exe -m pytest -q
```

In Git Bash: `.venv/Scripts/python.exe -m pytest -q`. Geprüft mit `--collect-only -q`: erfasst alle Tests unter `tests/`.

Stand nach Plan 1 (Worker-Kern, inkl. Abschluss-Fix-Welle): 243 Tests gesammelt, 243 bestanden, nichts übersprungen.

## Hinweise

- Spec: `docs/superpowers/specs/2026-12-05-proxmox-migrator-teilprojekt-1-design.md`
- Pläne: `docs/superpowers/plans/` (Plan 0: Phase-0-Spikes, Plan 1: Worker-Kern, Fahrplan Teilprojekt 1)
- Pakete unter `src/`: `pmcore` (gemeinsame Modelle), `pmworker` (Worker-Engine).
- Python 3.12, venv in `.venv`. Abhängigkeiten: `requirements.txt` (Laufzeit, gepinnt), `requirements-dev.txt` (Test, gepinnt).
- Commits nur auf Wunsch, kein Push.

## Fallen

- `zoneinfo` findet unter Windows keine Zeitzonen ohne das Paket `tzdata` → `tzdata` ist Laufzeit-Abhängigkeit, nicht entfernen.
- Step-Thread läuft nach Timeout weiter → Plan-4-Schritte müssen `ctx.cancel` zügig beachten; die Pipeline setzt erst zurück, wenn der Thread beendet ist (sonst NEEDS_ADMIN).
- `StepOutcome.data` wird als JSON im Store gespeichert → nur JSON-fähige Werte liefern, sonst endet die VM in NEEDS_ADMIN.
- Absturz zwischen Ende von `run()` und dem Speichern von DONE → `probe` meldet DONE, aber `data` ist verloren. Schritte, die Daten erzeugen (z. B. GUEST_PREP liest IP-Konfiguration), liefern in `probe` NOT_DONE, außer sie können die Daten neu ableiten.
- Schwärzung ändert Typen in Schrittdaten: Trifft ein Geheimnis eine Zahl/bool (z. B. Geheimnis „9001“ und `vmid: 9001`), wird sie zur Zeichenkette `"***"` → Folgeschritte lesen Werte aus `ctx.shared` typprüfend, nicht blind als `int`.
