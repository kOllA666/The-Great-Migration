# Plan 0 – Phase 0: Spikes in der Testumgebung

> **Für ausführende Personen/Agenten:** Dies ist ein **Labor-Runbook**, kein TDD-Plan. Die Spikes sind Wegwerf-Versuche. Code daraus wird **nicht** übernommen, sondern nur das Wissen. Jeder Spike endet mit einem ausgefüllten Abschnitt in der Befund-Datei. Schritte nutzen Checkboxen (`- [ ]`).

**Ziel:** Die **[Prüfen]**-Punkte der Spec an echter Hardware bzw. an Primärquellen klären, damit Plan 4 (echte Pipeline-Schritte) und Plan 5 (Image/Pakete) verbindlich geplant werden können.

**Aufbau:** Fünf Labor-Spikes (S1–S5) in der Testumgebung der Firma und drei Schreibtisch-Prüfungen (D1–D3), die niemand im Labor braucht.

**Werkzeuge:** Proxmox VE 9, ESXi (6.5–8.0.x), Hyper-V (Windows Server 2016+), Test-VMs aus der Gast-Matrix, PVE-9-API-Doku (`https://pve.proxmox.com/pve-docs/api-viewer/`).

**Spec:** `docs/superpowers/specs/2026-12-05-proxmox-migrator-teilprojekt-1-design.md`

## Globale Vorgaben

- Nur in der **Testumgebung**, nie an Kundensystemen.
- Proxmox-Parameter und Berechtigungen gegen die **PVE-9-API-Doku** prüfen, nicht aus dem Gedächtnis.
- Keine Zugangsdaten in die Befund-Datei, in Screenshots oder in Skripte schreiben.
- Gast-Matrix: Windows Server 2016, 2019, 2022, 2025; Debian 11+, Ubuntu 20.04+, RHEL/Rocky/Alma 8+.
- Befund-Datei: `docs/superpowers/findings/2026-12-phase0-befunde.md`. Pro Spike gibt es einen Abschnitt mit **Ergebnis (bestanden / nicht bestanden / teilweise)**, **Nachweis** (Befehl + Ausgabe, gekürzt), **Folge für die Spec** und **Datum, Versionen**.

## Was jeder Spike freischaltet

| Spike | Spec-Abschnitt | Schaltet frei |
|---|---|---|
| S1 ESXi-Import über die API | 7.4 Schritt 4 (VMware), 5 | VMware-Übertragung in Plan 4 |
| S2 Temporäre ESXi-Anbindung | 7.4 Schritt 4 „Spannung zu 3.2“ | Anlegen/Entfernen der ESXi-Anbindung in Plan 4 |
| S3 Hyper-V-Datenweg | 7.4 Schritt 4 (Hyper-V), 7.5 | Hyper-V-Übertragung in Plan 4, Software auf dem Node |
| S4 virt-v2v auf PVE 9 | 7.4 Schritt 6, 7.5 | Treiber-Fallback in Plan 4, Inhalt des Worker-Images |
| S5 Gastvorbereitung + IP über `guest-exec` | 7.4 Schritte 2, 7, 8 | Gastvorbereitung, IP-Skripte, Erfolgsprüfung in Plan 4 |
| D1 virtio-win-Lizenz | 7.1 Offline-Pakete | Paketstände in Plan 5 |
| D2 Teams-Webhook | 7.8 | Teams-Sender in Plan 2 |
| D3 Monitoring-System | 7.8 | Format des Zustands-Endpunkts in Plan 2 |

---

### S0: Befund-Datei anlegen

- [ ] Datei `docs/superpowers/findings/2026-12-phase0-befunde.md` anlegen: eine Überschrift pro Spike (S1–S5, D1–D3) mit den vier Feldern aus den globalen Vorgaben, dazu oben die Versionen der Testumgebung (PVE, ESXi, Hyper-V, Gast-OS).

### S1: ESXi-Import über die PVE-9-API

**Frage:** Lässt sich der Import einer ausgeschalteten ESXi-VM vollständig über die API steuern (ohne Weboberfläche), und welche Aufrufe sind das genau?

- [ ] In der API-Doku nachschlagen und notieren: Storage-Typ `esxi` (Parameter zum Anlegen), den Endpunkt für die Import-Metadaten einer VM (`/nodes/{node}/storage/{storage}/import-metadata`), den VM-Anlage-Aufruf mit `import-from` für Disks und die nötigen Rechte (Privilegien) für den API-Token.
- [ ] Mit einem Test-Token (eigene Rolle, nur die notierten Rechte) eine ESXi-Anbindung anlegen, die Metadaten einer Windows- und einer Linux-Test-VM lesen und beide VMs über die API importieren.
- [ ] Notieren, was die Metadaten liefern (CPU, RAM, Firmware, Disks, Netzwerkkarten, MACs) und was fehlt. Daraus entsteht später die Übersetzungstabelle (7.4 Schritt 5).
- [ ] Gegenprobe: Import einer VM **mit Snapshot** und einer **verschlüsselten bzw. vTPM-VM**. Fehlerbild notieren (Vorprüfung, 7.4 Schritt 1).
- [ ] Dauer und Durchsatz für eine Test-Disk notieren (z. B. 40 GB).

**Bestanden, wenn:** Beide VMs nur über die API importiert sind, starten, und Aufrufe sowie Rechte vollständig notiert sind.

### S2: Temporäre ESXi-Anbindung – wo liegt das Passwort?

**Frage:** Wo speichert Proxmox das ESXi-Passwort, und ist es nach dem Entfernen der Anbindung restlos weg?

- [ ] Nach dem Anlegen der Anbindung aus S1 auf dem Node suchen, wo das Passwort liegt (erwartet: unter `/etc/pve/priv/`). Dateipfad und Rechte notieren, **nicht den Inhalt**.
- [ ] Anbindung über die API entfernen. Prüfen, dass die Datei weg ist und das Passwort auch nicht in `/etc/pve/storage.cfg` oder in Task-Logs steht (`grep -r` nach einem Test-Passwort, das nur für diesen Spike angelegt wurde).
- [ ] Prüfen, ob ein laufender Import das Entfernen verhindert, und was bei einem Abbruch mitten im Import übrig bleibt.

**Bestanden, wenn:** Nach dem Entfernen kein Rest des Test-Passworts auf dem Node zu finden ist.

### S3: Hyper-V-Datenweg

**Frage:** Welcher der drei Wege aus Spec 7.5 bringt eine VHDX am zuverlässigsten auf ein Proxmox-Storage, mit möglichst wenig Software auf dem Node?

- [ ] Über WinRM vom Worker-Testrechner (Debian 13) auf dem Hyper-V-Host `Get-VM`, `Get-VMHardDiskDrive`, `Get-VMNetworkAdapter` und `Get-VMFirmware` ausführen. Notieren, welche Felder für die Übersetzungstabelle nötig sind (Gen 1/Gen 2, Secure Boot, vTPM).
- [ ] **Weg a – Disk an den Worker hängen:** Leere Disk passender Größe über die API anlegen und an die Worker-VM hängen. VHDX über SMB lesen, mit `qemu-img convert` direkt auf das angehängte Gerät schreiben, abhängen und an die Ziel-VM hängen. Dauer notieren.
- [ ] **Weg b – SSH zum Node:** VHDX über SMB auf den Node holen bzw. dort mounten, `qemu-img convert` auf dem Node, dann `qm disk import`. Notieren, welche Pakete auf dem Node nötig waren.
- [ ] **Weg c – gemeinsamer Speicher:** NFS/SMB-Storage in Proxmox einbinden, VHDX dorthin, Import mit `import-from`.
- [ ] Für jeden Weg festhalten: Dauer, nötige Rechte, installierte Software auf dem Node, Verhalten bei LVM-thin und bei ZFS als Ziel.
- [ ] Empfehlung mit Begründung in die Befund-Datei schreiben.

**Bestanden, wenn:** Mindestens ein Weg eine Gen-1- und eine Gen-2-VM lauffähig auf Proxmox bringt. Sonst greift die Spec-Regel „VMware zuerst“ (Abschnitt 10).

### S4: virt-v2v auf Proxmox VE 9 / Debian 13

**Frage:** Ist `virt-v2v` (bzw. `virt-v2v-in-place`) auf Debian 13 verfügbar, und baut es VirtIO-Treiber zuverlässig in eine ausgeschaltete Windows-VM ein?

- [ ] Auf dem Worker-Testrechner (Debian 13) und auf einem PVE-9-Node `apt-cache policy virt-v2v libguestfs-tools` ausführen und die Ausgabe notieren.
- [ ] virtio-win-ISO bzw. -Verzeichnis bereitstellen (Pfad über `VIRTIO_WIN` setzen) und `virt-v2v-in-place` auf die Disk einer Windows-Server-2019-VM **ohne** vorinstallierte VirtIO-Treiber anwenden.
- [ ] VM auf Proxmox mit VirtIO SCSI starten. Erwartet: kein Bluescreen INACCESSIBLE_BOOT_DEVICE.
- [ ] Dasselbe mit einer Linux-VM, deren initramfs keine VirtIO-Module enthält.
- [ ] Notieren, ob es auf dem Worker oder nur auf dem Node läuft und welche Pakete nötig sind.

**Bestanden, wenn:** Eine Windows- und eine Linux-VM ohne vorbereitete Treiber nach dem Einbau mit VirtIO starten. **Nicht bestanden** heißt: Der Treiber-Fallback entfällt in Teilprojekt 1, und eine VM ohne Gastvorbereitung wird von der Vorprüfung blockiert.

### S5: Gastvorbereitung und IP-Setzen über `guest-exec`

**Frage:** Lassen sich Treiber und Gastagent unbeaufsichtigt installieren, und lässt sich die alte feste IP nach dem Umzug über `guest-exec` zuverlässig auf die neue VirtIO-Netzwerkkarte setzen, für jedes System der Gast-Matrix?

- [ ] **Windows (2016, 2019, 2022, 2025):** über WinRM `virtio-win-guest-tools.exe` unbeaufsichtigt installieren (Schalter notieren), IP-Konfiguration auslesen (`Get-NetIPConfiguration`, `Get-DnsClientServerAddress`), VM umziehen (Weg aus S1 bzw. S3), dann über die PVE-API `agent/exec` ein PowerShell-Skript ausführen, das die IP auf den neuen Adapter setzt. Prüfen:
  - ob die alte IP noch am „versteckten“ alten Adapter hängt und Windows deshalb meckert („IP wird bereits verwendet“),
  - wie man den alten Geister-Adapter entfernt,
  - ob die Netzwerkerkennung (Domänen-Profil) wieder greift.
- [ ] **Linux (je ein Vertreter pro Netzwerk-Stack):** Debian mit ifupdown, Ubuntu mit netplan, Rocky/Alma mit NetworkManager. Gastagent installieren, IP auslesen, umziehen, dann `agent/exec`: Wie heißt die neue Karte (`ens18` statt `ens192`/`eth0`), welches Skript setzt die alte IP dauerhaft?
- [ ] Für jedes System notieren: Befehlsfolge, Stolperstellen, ob ein Neustart nötig war.
- [ ] Prüfen, ob `agent/exec` mit langer Ausgabe oder langer Laufzeit Grenzen hat (Ausgabe abholen über `agent/exec-status`).
- [ ] BitLocker-Test-VM (Windows): Kommt nach dem Umzug die Wiederherstellungsabfrage? Wie erkennt man BitLocker vorab über WinRM (`manage-bde -status` / `Get-BitLockerVolume`)?

**Bestanden, wenn:** Für jedes System der Gast-Matrix eine geprüfte Befehlsfolge in der Befund-Datei steht, die die alte IP ohne manuellen Eingriff setzt.

### D1: Weitergabe-Lizenz von virtio-win (Schreibtisch)

- [ ] Lizenzbedingungen der virtio-win-Binärdateien (Fedora-/Red-Hat-Verteilung) nachlesen: Dürfen sie in einem eigenen Worker-Image an Kunden weitergegeben werden? Quelle mit Link und Datum notieren.

### D2: Teams-Webhook (Schreibtisch)

- [ ] Aktuellen Weg für eingehende Nachrichten in einen Teams-Kanal ermitteln (Workflows-App statt klassischer „Incoming Webhooks“). Notieren: Anlage, Nachrichtenformat (Adaptive Card), Grenzen (Rate-Limits), und ob die Firma das darf (IT-Richtlinie).
- [ ] Mit einem Test-Kanal eine Testnachricht per `curl` senden.

### D3: Monitoring-System der Firma (Schreibtisch)

- [ ] Mit der Firma klären, welches Monitoring-System eingesetzt wird (z. B. PRTG, Checkmk, Zabbix) und welches Format es für einen HTTP-Zustandscheck erwartet (JSON-Feld, Statuscode, Prometheus-Format).

### Abschluss

- [ ] Befund-Datei vollständig. Jede Zeile der Freischalt-Tabelle hat ein Ergebnis.
- [ ] Spec-Abschnitte mit **[Prüfen]** anhand der Befunde aktualisieren. Änderungen, die eine Entscheidung des Auftraggebers berühren (z. B. „VMware zuerst“, Wegfall des Treiber-Fallbacks), dem User vorlegen, bevor Plan 4 geschrieben wird.
- [ ] Commit der Befund-Datei und der Spec-Änderungen – **nur nach Freigabe durch den User**.
