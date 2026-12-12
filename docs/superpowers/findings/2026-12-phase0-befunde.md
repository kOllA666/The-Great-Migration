# Phase 0 – Befunde

Plan: `docs/superpowers/plans/2026-12-05-plan-0-phase0-spikes.md`. Keine Zugangsdaten in dieser Datei.

**Testumgebung (Versionen):** noch nicht erfasst – wird beim ersten Labor-Spike eingetragen (PVE, ESXi, Hyper-V, Gast-OS).

## S1: ESXi-Import über die PVE-9-API
offen

## S2: Temporäre ESXi-Anbindung
offen

## S3: Hyper-V-Datenweg
offen

## S4: virt-v2v auf PVE 9 / Debian 13
offen

## S5: Gastvorbereitung und IP über `guest-exec`
offen

## D1: Weitergabe-Lizenz von virtio-win
offen

## D2: Teams-Webhook

**Ergebnis:** teilweise. Die Schreibtisch-Recherche ist erledigt. Die Testnachricht in einen Test-Kanal und die Frage nach der IT-Richtlinie stehen noch aus. Der User weiß nicht, ob die Workflows-App erlaubt ist.

**Nachweis:**

- **Klassische Webhooks:** Die „Incoming Webhooks“ über Office-365-Connectors sind seit Mai 2026 abgeschaltet. Quellen:
  - Microsoft Learn, „Create an Incoming Webhook“, Stand 2026-10-28
  - Microsoft-365-Dev-Blog zur Abschaltung, letzte Aktualisierung 2026-04-14
- **Anlage:** im Kanal über „…“ → Workflows, Vorlage „Post to a channel when a webhook request is received“ / „Send webhook alerts to a channel“. Der Auslöser nimmt nur POST an.
- **„Who can trigger“:** Wir nutzen **„Anyone“**; dann wird kein Token-Header gesendet. Mit einem Token-Header scheitert der Aufruf.
- **Adresse:**
  - Neue Adressen haben die Form `https://<env>.environment.api.powerplatform.com/powerautomate/automations/direct/workflows/<id>/triggers/manual/paths/invoke?…&sig=…`. Alte `*.logic.azure.com`-Adressen wurden bis 2025-11-30 umgezogen.
  - Der Host ist nicht stabil. Die Adresse ist länger als 255 Zeichen.
  - Der Parameter **`sig` ist der Schlüssel**, die Adresse ist also ein Geheimnis. Erzeugt man den Schlüssel neu, wird der alte ungültig.
- **Nachrichtenformat:**

  ```
  {"type":"message","attachments":[{"contentType":"application/vnd.microsoft.card.adaptive","contentUrl":null,"content":{AdaptiveCard}}]}
  ```

  Die Beispiele von Microsoft nutzen Adaptive Card 1.2. Unterstützt sind alle Elemente außer `Action.Submit`.
- **Grenzen:**
  - Nutzlast höchstens 28 KB.
  - Ab mehr als 4 Anfragen pro Sekunde wird gedrosselt. Die Tabelle stammt aus der Zeit der Connectors, ob sie für Workflows genau gilt, ist unbestätigt.
  - `Retry-After` ist nicht dokumentiert.
  - Als Erfolgscode berichten Nutzer 202; Microsoft dokumentiert ihn nicht. 202 heißt nur „angenommen“: Fehler bei der Zustellung sieht man erst im Ausführungsverlauf des Flows.
- **Absender und Betrieb:**
  - Als Absender erscheint der Bot „Workflows“.
  - Ein Flow gehört seinem Ersteller. Verlässt dieser die Firma, kann er verwaisen, deshalb Mitbesitzer eintragen.
  - Funktioniert nur in kommerziellen Tenants.
  - Kann durch DLP-Richtlinien gesperrt sein (Connector „TeamsWebhookRequestReceived“). Dafür gibt es nur Sekundärquellen.

**Folge für die Spec:**
- 7.8 wird umgesetzt mit Workflows-Webhook, Auslöser „Anyone“, Adaptive Card 1.2, höchstens eine Nachricht pro Sekunde und Wiederholung bei 429/5xx.
- Die Adresse wird wie ein Passwort behandelt, samt Schwärzung von `sig`.
- Siehe Plan 2, Task 5.

**Datum, Versionen:** 2026-12-11, Schreibtisch. Quellen: Microsoft Learn (connectors/teams, add-incoming-webhook, regenerate-sas-key, triggers-troubleshoot, limits-and-config) und Microsoft-Support-Seite „Send messages in Teams using incoming webhooks“.

## D3: Monitoring-System der Firma

**Ergebnis:** teilweise. Das System ist geklärt: **PRTG** (Angabe des Users). Folgendes ist noch nicht im Labor geprüft:
- ob der Sensor selbstsignierte Zertifikate annimmt
- ob er Bearer per Header-Feld sendet

**Nachweis:**
- **Sensor:** „HTTP Data Advanced“ liest das native PRTG-Format `{"prtg":{"result":[{"channel":…,"value":…,"unit":…,"limitmode":1,"limitmaxerror":…}],"text":"…"}}`.
  - Höchstens 50 Kanäle.
  - Eigene Header-Felder sind möglich. Als Anmeldung sind Basic, NTLM und Digest dokumentiert.
  - Der Sensor ist nicht abgekündigt.
- **Fehler und Text:** `"error":1` mit `"text"` setzt den Sensor auf „Fehler“. `text` hat höchstens 2000 Zeichen, und ein `#` schneidet ihn ab.
- **Kanäle:**
  - Grenzwerte gelten nur beim **Anlegen** eines Kanals.
  - Kanalnamen müssen eindeutig sein.
  - Kanäle sollten fest bleiben: Bei „REST Custom“ ist belegt, dass sie nicht wieder verschwinden.
- **Alternativen:**
  - „REST Custom“ braucht eine Vorlagendatei auf der Probe.
  - „REST Custom v2“ (Multi-Plattform-Probe) erlaubt höchstens 10 Kanäle.

**Folge für die Spec:**
- 7.8 wird umgesetzt mit festen Kanälen; der Zustand je Plan steht im Feld `text`.
- Anmeldung über ein eigenes Monitoring-Token, als Bearer oder als Basic-Passwort.
- Siehe Plan 2, Task 6.

**Datum, Versionen:** 2026-12-11, Schreibtisch. Quellen: Paessler-Handbuch (http_data_advanced_sensor, custom_sensors, rest_custom_sensor, rest_custom_v2_sensor, define_lookups), Seitenfuß 2026, ohne Revisionsdatum.
