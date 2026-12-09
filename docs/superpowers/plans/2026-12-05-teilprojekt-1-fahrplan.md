# Teilprojekt 1 – Fahrplan der Umsetzungspläne

**Spec:** `docs/superpowers/specs/2026-12-05-proxmox-migrator-teilprojekt-1-design.md` (freigegeben 2026-12-05)

Teilprojekt 1 besteht aus mehreren Teilen, die sich einzeln testen lassen. Ein Teil davon darf laut Spec (Abschnitt 8) erst nach Phase 0 verbindlich geplant werden. Deshalb gibt es mehrere Pläne statt eines großen.

| # | Plan | Hängt ab von | Status |
|---|---|---|---|
| 0 | **Phase 0 – Spikes in der Testumgebung** (Labor-Runbook + Schreibtisch-Prüfungen) | – | geschrieben: `2026-12-05-plan-0-phase0-spikes.md` |
| 1 | **Worker-Kern** (Modelle, Zustandsablage, Zugangsdaten-Tresor, Alarm-Schnittstelle, Schritt-Vertrag, Pipeline, Wellen-Engine, Zeitplaner; alles mit Fake-Schritten) | – | geschrieben: `2026-12-05-plan-1-worker-kern.md` |
| 2 | Worker-API + Admin-Identitäten (HTTPS mit Fingerabdruck, Schlüssel pro Admin, Freischaltung, Zustands-Endpunkt fürs Monitoring, Teams-Sender) | 1; Schreibtisch-Prüfungen D2/D3 aus Plan 0 | offen |
| 3 | Steuer-App (PySide6, übernimmt VM-Creator-Teile; **behebt dabei die zwei offenen Sicherheitsbefunde** Host-Feld und nicht entfernbarer Fingerabdruck) | 2 | offen |
| 4 | Echte Pipeline-Schritte (Vorprüfung, Gastvorbereitung, ESXi-Import, Hyper-V-Datenweg, Treiber-Fallback, IP-Skripte, Erfolgsprüfung, Rücksetzen) | 1; **Ergebnisse von Plan 0** | wartet auf Phase 0 |
| 5 | Worker-Image, Einrichtung, Update durch Festplattentausch, signierte Paketstände | 1, 2; D1 aus Plan 0 | offen |

Plan 0 und Plan 1 können parallel laufen: Plan 0 braucht jemanden in der Testumgebung, Plan 1 nur einen Entwicklungsrechner.
