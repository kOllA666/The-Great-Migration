# Proxmox Migrator – Design (Gesamtbild + Teilprojekt 1)

Stand: 2026-12-05 · Status: vom Auftraggeber freigegeben (2026-12-05) · Arbeitstitel „Proxmox Migrator“ (Name ist eine Annahme)

Kennzeichnung in diesem Dokument:
- **[Entschieden]** – vom Auftraggeber im Gespräch entschieden.
- **[Vorschlag]** – vom Designer gesetzt, mit Begründung; korrigierbar.
- **[Prüfen]** – technische Annahme, die vor bzw. in der Umsetzung gegen Primärquellen oder einen echten Cluster verifiziert werden muss.

---

## 1. Absicht und Warum

Die Firma betreut Kunden, deren VMs auf **VMware ESXi** oder **Microsoft Hyper-V** laufen und auf **Proxmox VE** umziehen sollen. Admins der Firma führen diese Umzüge **per Fernzugriff** für **verschiedene Kunden** durch. Heute ist das Handarbeit pro VM. **[Entschieden]**

Das Tool soll diese Umzüge **so universell wie möglich** und **so weit wie möglich automatisiert** erledigen, mit **grafischer Oberfläche**. Es deckt Windows- und Linux-VMs sowie virtuelle **SonicWall-Firewalls (NSv)** ab. Kunden haben unterschiedliche Anforderungen an die Ausfallzeit, deshalb müssen mehrere Umzugswege wählbar sein. Eine **KI** darf als Helfer mitarbeiten. **[Entschieden]**

Erfolg heißt: Ein Admin legt für einen Kunden einen Umzugsplan an, startet ihn (auch zeitgesteuert nachts), und am Ende laufen die VMs auf Proxmox mit denselben IP-Adressen. Es gibt ein Protokoll und einen Bericht, und der Kunde hatte keinen Ausfall über das geplante Wartungsfenster hinaus.

## 2. Gesamtprogramm: fünf Teilprojekte

Das Vorhaben besteht aus mehreren eigenständigen Projekten. Jedes wird einzeln entworfen, sobald es dran ist. **[Vorschlag, vom Auftraggeber nicht widersprochen]**

| # | Teilprojekt | Kern |
|---|---|---|
| **1** | **Kern + kalter Umzug (Weg A)** | Steuer-App, Worker, Kundenprofile, Umzugspläne mit Wellen, Windows/Linux von VMware und Hyper-V, gemeinsamer Abschluss (Treiber, Netzwerk, IP, Erfolgsprüfung), Protokoll und Bericht |
| 2 | Live-Import (Weg B) | Nur VMware, über den Live-Import von Proxmox. Für Hyper-V gibt es keine fertige Lösung, ein Eigenbau ist groß und riskant. **[Vorschlag]** |
| 3 | Vorab kopieren + Änderungen nachziehen (Weg C) | VMware über CBT, Hyper-V über RCT (ab Server 2016, VM-Konfigurationsversion ≥ 6.2). Hyper-V braucht ein Hilfsprogramm auf dem Host, weil RCT nur über die WMI- und VHD-Win32-API erreichbar ist. **[Prüfen]** |
| 4 | SonicWall NSv | Eigener Ablauf: Lizenz auf der alten Instanz abmelden (nur bei online registrierter NSv möglich), frisches NSv-KVM-Image auf Proxmox (SeaBIOS, q35), neu registrieren, Einstellungen einspielen. Den direkten Lizenzumzug von ESXi oder Hyper-V auf KVM dokumentiert SonicWall nicht, das muss mit dem Support oder an einer Test-Instanz geklärt werden. Reboot und Shutdown über die Proxmox-Oberfläche funktionieren bei NSv laut Doku nicht. |
| 5 | KI-Worker | Fehleranalyse und Behebung bei hängenden Umzügen, Berichte (Details in Abschnitt 3) |

Alle drei Wege (A, B, C) sollen pro VM wählbar sein. **[Entschieden]** Teilprojekt 1 baut nur Weg A, legt aber die Struktur so an, dass B und C als weitere Wege derselben Pipeline dazukommen (siehe 7.4).

## 3. Leitplanken für das Gesamtprogramm (gelten schon für Teilprojekt 1)

### 3.1 KI (gebaut in Teilprojekt 5; Teilprojekt 1 lässt Platz dafür)
- **Aufgaben:** Fehler analysieren und beheben, wenn ein Umzug hängt, sowie Berichte erstellen. **[Entschieden]**
- **Befugnis „Stufe 2“:** Die KI handelt selbstständig **nur auf der Proxmox-Seite** (neue VM, Umwandlung, Treiber, Schritt wiederholen). Für jeden Eingriff an der **alten VM**, am alten Host oder an der SonicWall braucht sie die Zustimmung des Admins. Jede KI-Aktion wird protokolliert. **[Entschieden]**
- **Die KI sieht keine Passwörter.** **[Entschieden]** Sie arbeitet nur über Werkzeuge, die der Worker bereitstellt. Der Worker meldet sich selbst an und gibt nur gefilterte Ergebnisse zurück. **[Vorschlag]**
- **Anonymisierung:** Wo möglich, werden Daten vor dem Senden anonymisiert. **[Entschieden]** Kundenname, Hostnamen, IPs, Domänen und Benutzernamen werden durch Platzhalter ersetzt (`HOST-03`, `NETZ-A`). Die Zuordnung bleibt lokal im Worker, und für den Bericht setzt der Worker die echten Namen wieder ein. Passwörter, Schlüssel und Tokens werden zusätzlich aus allen Texten herausgefiltert. **[Vorschlag]**
- **Folge für Teilprojekt 1:** Jeder Pipeline-Schritt hat klare Ein- und Ausgaben und ein strukturiertes Log, damit eine KI später Schritte lesen, wiederholen und einzeln ausführen kann. Die Werkzeugschicht für die KI wird in Teilprojekt 1 **nicht** gebaut.
- **Rechtliches (Hinweis an den Auftraggeber):** Daten an ein externes Modell zu senden berührt DSGVO, Auftragsverarbeitung und die Zustimmung des Kunden. Das muss vor Teilprojekt 5 geklärt sein.

### 3.2 Zugangsdaten
- Zugangsdaten werden **nicht fest eingetragen**, sondern **vom Admin eingegeben**. **[Entschieden]**
- Der Admin kann sie optional in **seinem eigenen** Schlüsselspeicher des Betriebssystems ablegen, wie beim VM Creator über `keyring`. Sie stehen nie in Kundenprofilen, Plänen, Dateien, Logs oder Berichten. **[Vorschlag]**
- An den Worker werden sie über eine verschlüsselte Verbindung mit Fingerabdruck-Prüfung übertragen. Dort liegen sie **nur im Arbeitsspeicher**, solange ein Plan sie braucht. **[Vorschlag]**
- **Folge:** Startet der Worker mitten in einem Plan neu, hält der Plan sicher an (siehe 7.7) und wartet, bis der Admin die Zugangsdaten neu eingibt. **[Vorschlag]**

Zugangsdaten pro Kunde in Teilprojekt 1:
- Proxmox-API-Token (wie beim VM Creator: `USER@REALM!TOKENID=SECRET`)
- ggf. SSH zum Proxmox-Node (siehe 7.5) **[Prüfen]**
- ESXi-Host-Login
- Hyper-V-Host-Login (für Freigabe/SMB und PowerShell-Fernzugriff/WinRM)
- Gast-Admin-Login pro VM oder pro Gruppe von VMs, für Gastvorbereitung und IP-Auslesen (siehe 7.4)

## 4. Ziele, Nicht-Ziele, Anti-Ziele (Teilprojekt 1)

**Ziele**
- Kundenprofile mit Netzwerk-Zuordnung und Verhalten im Fehlerfall.
- Umzugspläne mit Wellen, Zeitsteuerung und paralleler Ausführung innerhalb einer Welle.
- Kalter Umzug (Weg A) von Windows- und Linux-VMs aus **VMware ESXi** und **Hyper-V** auf **Proxmox VE**.
- Gemeinsamer Abschluss: VirtIO-Treiber, Netzwerkkarten, feste IPs, Gastagent, Erfolgsprüfung.
- Vorprüfung jeder VM vor dem Planstart (Blocker und Warnungen).
- Protokoll pro Schritt und Bericht pro Plan.
- Pläne laufen unbeaufsichtigt weiter, auch wenn die Steuer-App geschlossen oder die VPN-Verbindung weg ist.

**Nicht-Ziele (Teilprojekt 1)**
- Wege B und C, SonicWall NSv, KI (eigene Teilprojekte).
- Physische Server (P2V), LXC-Container, Proxmox→Proxmox, andere Quell-Hypervisoren.
- Löschen alter VMs. Die App löscht nie etwas auf der Quellseite. **[Vorschlag]**
- Automatische Kommunikation mit dem Kunden (E-Mails o. ä.).
- Überwachung (Monitoring) nach dem Umzug.

**Anti-Ziele (wäre ein Fehlschlag, auch wenn es technisch funktioniert)**
- Ein Kunde hat einen Ausfall über das geplante Wartungsfenster hinaus, weil das Tool hängt und niemand es merkt.
- Zugangsdaten landen in Dateien, Logs, Berichten oder (später) bei der KI.
- Die alte VM wird so verändert, dass kein Rückweg mehr möglich ist.
- Alte und neue VM laufen gleichzeitig mit derselben IP.
- Admins müssen jede VM einzeln durchklicken. Dann wäre das Tool nicht besser als Handarbeit.

## 5. Rahmenbedingungen

- **Nutzer:** Admins der Firma, Oberfläche nur auf Deutsch (wie VM Creator). **[Vorschlag]**
- **Netz:** Der neue Proxmox steht **meistens im selben Netz** wie der alte Host. Die Admins arbeiten **per Fernzugriff**. **[Entschieden]** Die Festplattendaten fließen deshalb direkt im Kundennetz und nie über die Fernzugriffsleitung. Fälle, in denen Proxmox und alter Host **nicht** im selben Netz stehen (Daten über geroutete Strecke oder VPN), sind in Teilprojekt 1 nicht unterstützt. Die Vorprüfung meldet sie als Blocker. **[Vorschlag des Designers]**
- **Ziel:** Proxmox VE 9 (Debian 13), wie beim VM Creator. **[Vorschlag; Prüfen, ob Kunden auch PVE 8 haben]**
- **Quellen:** ESXi 6.5–8.0.x. Getestet hat Proxmox den Import mit 6.5 bis 8.0, Nutzer berichten, dass 8.0.3 nach PVE 9 funktioniert. Der Import läuft **direkt vom ESXi-Host**, nicht über vCenter, wie im Proxmox-Forum empfohlen. **[Prüfen]** Hyper-V: Windows Server 2012 R2 und neuer, Gen-1- und Gen-2-VMs. **[Vorschlag; Prüfen]**
- **Worker beim Kunden:** Es wird vorausgesetzt, dass auf dem Proxmox des Kunden eine zusätzliche kleine VM laufen darf. **[Vorschlag – Annahme]**
- **Internet:** Teilprojekt 1 braucht aus dem Kundennetz nur **ausgehendes HTTPS zu Microsoft Teams** für die Alarmierung (7.8). Der Umzug selbst funktioniert ohne Internet (Offline-Pakete im Worker-Image). Ab Teilprojekt 5 braucht der Worker ausgehendes HTTPS zur KI, direkt oder über eine Weiterleitung bei der Firma. Das ist pro Kunde zu klären.
- **Code-Basis:** Der bestehende **Proxmox VM Creator** (`C:\code\Proxmox_vm`, Python 3.12, PySide6 6.12, requests, keyring) darf wiederverwendet werden. **[Entschieden]** Er wurde **nie gegen einen echten Cluster getestet**, alle rund 500 Tests laufen gegen gemockte Antworten. Seine letzte Prüfung hat offene Sicherheitsbefunde (siehe 8).
- **Proxmox-Parameter und Berechtigungen** immer gegen die PVE-9-API-Dokumentation prüfen, nicht aus dem Gedächtnis (Regel aus dem VM-Creator-Projekt, übernommen).

## 6. Ansätze

Betrachtet wurden drei Bauweisen:

| Ansatz | Kern | Abwägung |
|---|---|---|
| A. Reine Desktop-App | App auf dem Admin-PC steuert alles direkt | Am wenigsten Teile, viel VM-Creator-Code nutzbar. **Aber:** Nächtliche Pläne hängen am Admin-PC und am VPN. Schläft der Laptop ein oder reißt die Verbindung ab, stoppt der Umzug. Passt nicht zu unbeaufsichtigten Plänen. |
| **B. Steuer-App + Worker beim Kunden** | Desktop-App als Bedienpult, Worker-VM im Kundennetz führt aus | Läuft unabhängig vom Admin, Daten bleiben beim Kunden, trägt auch B, C, SonicWall und KI. **Kosten:** ein Worker pro Kunde mit Versions- und Zustandsprüfung, eine zusätzliche VM beim Kunden, und ab Teilprojekt 5 Internet nach außen. |
| C. Zentraler Server mit Web-Oberfläche | Ein Server bei der Firma, alle Admins im Browser | Überblick fürs Team. **Aber:** Ein Server mit Zugang zu allen Kundennetzen ist ein lohnendes Angriffsziel. Man bräuchte trotzdem etwas beim Kunden (am Ende also B plus einen Server), und die vorhandene PySide6-Oberfläche ließe sich nicht weiterverwenden. |

**Gewählt: B.** **[Entschieden]** Begründung: Nur so laufen nächtliche Pläne zuverlässig ohne den Admin, und die Daten bleiben trotzdem im Kundennetz.

## 7. Entwurf Teilprojekt 1

### 7.1 Bausteine

```
Admin-PC (Windows)                       Kundennetz
┌──────────────────────┐   HTTPS +      ┌─────────────────────────────┐
│ Steuer-App (PySide6) │──Fingerabdruck─▶│ Worker-VM (Linux)           │
│ Kundenprofile        │   über VPN      │  Plan-Ausführung, Zeitplan  │
│ Plan-Editor          │                 │  Zustand + Logs (ohne       │
│ Fortschritt, Berichte│                 │  Geheimnisse) auf Platte    │
│ Schlüsselspeicher    │                 │  Zugangsdaten nur im RAM    │
└──────────────────────┘                 └───┬───────────┬─────────┬───┘
                                             │PVE-API    │SMB/WinRM│Gast-Zugang
                                             ▼ (+SSH?)   ▼         ▼
                                       Proxmox-Cluster  ESXi /    Gast-VMs
                                                        Hyper-V
```

- **Steuer-App:** Python 3.12 + PySide6, Gestaltung „Leitstand“ mit Hell/Dunkel aus dem VM Creator. Sie hält **keinen** Ausführungszustand. Sie ist eine Ansicht auf den Worker und darf jederzeit geschlossen werden. **[Vorschlag]**
- **Worker:** Linux-VM auf dem Proxmox des Kunden. Er führt Pläne aus, startet sie nach Zeitplan und speichert den Zustand jedes Schritts dauerhaft, aber **ohne Geheimnisse**. Programmiert wird er in Python, damit Datenmodelle mit der App geteilt werden können. **[Vorschlag]**
- **Einrichtung des Workers:** Die App legt den Worker über die Proxmox-API selbst an (Assistent „Worker einrichten“). **[Vorschlag]** Image und Verteilweg entscheidet die Umsetzung (siehe 9).
- **Version und Zustand:** Beim Verbinden prüft die App die Worker-Version, zeigt veraltete Worker an und bietet ein Update an. Ein Update während eines laufenden Plans ist gesperrt. **[Vorschlag]**
- **Worker-Update = Ersetzen statt Patchen** **[Entschieden]**:
  - Der Worker hat zwei Festplatten: eine **System-Festplatte** (Debian + Programm) und eine **Daten-Festplatte** (Pläne, Zustand, Protokolle, Paketstände, Teams-Adresse).
  - Mit jeder neuen Tool-Version entsteht ein neues, in der Testumgebung geprüftes Worker-Image mit aktuellem Debian inkl. Sicherheitsupdates.
  - Beim Update tauscht die App über die Proxmox-API die System-Festplatte gegen die neue. Die Daten-Festplatte bleibt.
  - Der Worker braucht dafür kein Internet. Das Image kommt wie die Paketstände vom Ablageort der Firma über die App.
  - Nie während eines laufenden oder zeitgesteuert anstehenden Plans.
  - Das bisherige System-Image bleibt bis zum nächsten Update erhalten, damit man zurückgehen kann.
- **Mehrere Admins:** Pläne liegen auf dem Worker. Jeder Admin, der sich mit dem Worker eines Kunden verbindet, sieht dieselben Pläne und denselben Fortschritt. **[Vorschlag]**
  - **Jeder Admin hat eine eigene Identität am Worker** (eigener Schlüssel, kein geteilter Worker-Schlüssel). Ein neuer Admin wird von einem bereits berechtigten Admin freigeschaltet oder über einen Einmal-Code aus der Proxmox-Konsole des Workers. Den genauen Mechanismus wählt die Umsetzung. **[Vorschlag des Designers]**
  - Das Protokoll hält fest, **wer** einen Plan gestartet (und damit die Eingriffe an der Quellseite genehmigt) und wer Zugangsdaten eingegeben hat. **[Vorschlag des Designers]**
  - Zugangsdaten gehören zum **Plan**, nicht zum Admin: Wer sie eingibt, stellt sie diesem Plan zur Verfügung. Ein anderer Admin kann den Plan damit starten, sieht die Werte aber nie. **[Vorschlag des Designers]**
- **Offline-Pakete:** Das Worker-Image bringt feste, geprüfte Versionen von virtio-win (Treiber + Gastwerkzeuge), qemu-guest-agent (MSI und Linux-Pakete), `qemu-img` und ggf. `virt-v2v` mit, damit Teilprojekt 1 ohne Internet beim Kunden funktioniert. In den Gast kommen sie über den Gast-Zugang (Windows: SMB/WinRM; Linux: SCP über SSH). **[Vorschlag des Designers; Prüfen: Weitergabe-Lizenz von virtio-win]**
- **Paketstände (Updates der Offline-Pakete)** **[Entschieden]**:
  - Die Firma pflegt **zentral versionierte, signierte Paketstände**. Ein neuer Paketstand wird in der Testumgebung geprüft und dann freigegeben.
  - Er liegt auf einem Ablageort der Firma, den alle Admin-PCs erreichen (Dateifreigabe oder interner Webserver). Den konkreten Ort klärt die Umsetzung mit der Firma.
  - Die Steuer-App holt ihn dort ab und prüft die Signatur. Beim Verbinden mit einem Worker zeigt sie einen veralteten Paketstand an und spielt den neuen über die Fernzugriffsverbindung auf. Der Kunde braucht dafür kein Internet.
  - Nie während eines laufenden Plans.
  - **Jeder Plan merkt sich den Paketstand**, mit dem er angelegt wurde. Der Bericht nennt ihn.
  - Der vorige Paketstand bleibt auf dem Worker, damit man zurückgehen kann.
  - Der Zustands-Endpunkt für das Monitoring meldet den Paketstand.
  - Wer Paketstände freigibt und wie signiert wird (Schlüsselverwaltung), regelt die Umsetzung mit der Firma.

### 7.2 Kundenprofil
- Name, Proxmox-Cluster (Host, Fingerabdruck, ohne Token), Adresse und Fingerabdruck des Workers.
- Quell-Hosts (ESXi und/oder Hyper-V, nur Adressen, keine Logins).
- **Netzwerk-Zuordnung:** Tabelle „alte Portgruppe bzw. alter vSwitch (+VLAN)“ → „Proxmox-Bridge + VLAN-Tag“. Sie wird einmal pro Kunde gepflegt und gilt für alle Pläne. **[Vorschlag]**
- **Verhalten im Fehlerfall** (pro Kunde) **[Entschieden]**:
  - „Alte VM wieder starten und Plan anhalten“ oder
  - „Anhalten und warten“ (alte VM bleibt aus).
  - Mit der ersten Variante genehmigt der Admin diesen einen Eingriff an der alten VM im Voraus. Die KI bekommt dadurch keine zusätzlichen Rechte. **[Vorschlag]**
- Speicherort der Profile: wie die Cluster-Profile im VM Creator in einer gemeinsamen und/oder lokalen Datei, ohne Geheimnisse. **[Vorschlag]**

### 7.3 Umzugsplan
- Ein Plan gehört zu einem Kunden und enthält **Wellen**. Jede Welle enthält VMs. **[Entschieden]**
- Pro VM: Quelle, **Weg** (in Teilprojekt 1 nur A wählbar, B und C sind sichtbar, aber ausgegraut), Ziel-Node, Ziel-Storage, VM-ID, optionale Dienstprüfungen (z. B. TCP 445, 1433), Gast-Login-Zuordnung. **[Vorschlag]**
- **Ablauf:** Wellen laufen nacheinander. Die VMs einer Welle laufen parallel bis zu einer Obergrenze pro Plan, damit das Kundennetz nicht vollläuft (Standardwert: Entscheidung der Umsetzung). Die nächste Welle startet erst, wenn alle VMs der vorigen erfolgreich sind. **[Vorschlag]**
- **Start:** sofort oder zu einem festgelegten Zeitpunkt (Wartungsfenster). **[Vorschlag]**
- **Mit dem Planstart genehmigt der Admin** die im Plan enthaltenen Eingriffe an der Quellseite: Gastvorbereitung, Herunterfahren der alten VM und ggf. Wiederstart im Fehlerfall laut Kundenprofil. **[Vorschlag]**
- **Fehler in einer VM:** Das Verhalten laut Kundenprofil greift für diese VM. Der Plan hält vor der nächsten Welle an. Andere, bereits laufende VMs derselben Welle laufen zu Ende. **[Vorschlag]**

### 7.4 Pipeline pro VM (Weg A)

Jeder Schritt ist einzeln wiederholbar, hat ein strukturiertes Log und einen dauerhaft gespeicherten Zustand. Damit kann die Pipeline nach einem Neustart weiterlaufen, und Teilprojekt 5 kann später Schritte einzeln aufrufen. Die Schritte 1–3 und 6–8 sind für alle Wege gleich. Nur Schritt 4–5 („Daten übertragen“) unterscheidet A, B und C. **[Vorschlag]**

1. **Vorprüfung** (beim Anlegen und noch einmal direkt vor dem Start). Blocker und Warnungen, z. B.:
   - Snapshots auf der Quelle
   - verschlüsselte VM oder vTPM bzw. Shielded VM
   - RDM- oder Passthrough-Disks
   - **BitLocker im Gast** (neuer TPM bzw. neue Hardware → Wiederherstellungsschlüssel nötig)
   - zu wenig Platz auf dem Ziel-Storage
   - VM-ID belegt
   - Netz ohne Zuordnung
   - kein Gast-Login
   - BIOS/UEFI-Zuordnung (Hyper-V Gen 1/Gen 2, VMware Firmware)
2. **Gastvorbereitung** (VM läuft noch, über den Gast-Login):
   - Windows: VirtIO-Treiber und QEMU-Gastagent installieren (virtio-win-Gastwerkzeuge).
   - Linux: prüfen, ob die VirtIO-Module in der initramfs sind, ggf. neu erzeugen. Gastagent installieren, wenn möglich.
   - Beides: IP-Konfiguration aller Netzwerkkarten auslesen und im Plan speichern (IP, Maske, Gateway, DNS, MAC-Zuordnung).

   Das ist eine bewusste, vom Admin mit dem Plan genehmigte Änderung an der laufenden alten VM. Sie verbaut keinen Rückweg, weil die Treiber auf der alten Plattform einfach ungenutzt bleiben. **[Vorschlag]**
3. **Alte VM herunterfahren** (sauber über den Gast, nach Zeitlimit hart) und prüfen, dass sie aus ist.
4. **Daten übertragen (Weg A)**
   - **VMware:** über den eingebauten ESXi-Import von Proxmox, gesteuert über die PVE-API. **[Prüfen: genaue API-Aufrufe in der PVE-9-Doku]**
     - **Spannung zu 3.2:** Die ESXi-Speicheranbindung legt das ESXi-Passwort in der Storage-Konfiguration des Proxmox-Clusters ab. Der Worker legt diese Anbindung deshalb **erst beim Planstart an und entfernt sie am Planende** (auch bei Abbruch). Der Bericht vermerkt das. **[Vorschlag]**
   - **Hyper-V:** Der Worker liest die VM-Konfiguration über PowerShell-Fernzugriff, kopiert die VHDX-Dateien über SMB und wandelt sie mit `qemu-img` in das Zielformat des Storage. Wie die Daten auf das Proxmox-Storage gelangen, ist offen (siehe 7.5).
5. **Proxmox-VM anlegen bzw. ergänzen:** Hardware aus der Quelle übersetzen (CPU, RAM, Firmware, Maschinentyp, Disks als VirtIO SCSI, Netzwerkkarten als VirtIO auf die zugeordnete Bridge/VLAN, MAC übernehmen [Vorschlag], Gastagent an). Die Übersetzung steht als **Daten**-Tabelle in einer JSON-Datei, wie `os_presets.json` im VM Creator. **[Vorschlag]**
6. **Treiber-Fallback:** Hat Schritt 2 nicht geklappt (kein Gast-Login, Linux ohne Paketquelle o. ä.), werden die Treiber offline eingebaut. Vorgesehen ist `virt-v2v` bzw. `virt-v2v-in-place`. **[Prüfen: Paketverfügbarkeit auf Debian 13/PVE 9 ist nicht bestätigt; virtio-win-Quelle für Windows nötig]** Wo es läuft (Worker oder Node), siehe 7.5.
7. **Erster Start und Nacharbeit:** VM starten, auf den Gastagenten warten, IP-Konfiguration über den Gastagenten auf die neue VirtIO-Netzwerkkarte setzen (Windows hält sie für ein neues Gerät, die alte feste IP wäre sonst weg) und nicht mehr vorhandene alte Netzwerkgeräte entfernen. **[Vorschlag]**
   - **Mechanismus:** Der QEMU-Gastagent hat keinen eigenen Befehl zum Setzen von IPs. Der Worker führt über `guest-exec` ein Skript pro Betriebssystem-Familie aus (Windows: PowerShell `New-NetIPAddress`/`Set-DnsClientServerAddress`; Linux: je nach erkanntem Netzwerk-Stack, z. B. netplan, NetworkManager, ifupdown). Die Skripte stehen als Daten neben der Übersetzungstabelle und gelten nur für die unterstützten Gast-Systeme (Gast-Matrix, siehe 10). **[Vorschlag des Designers]**
   - **Ohne Gastagent** (Gastvorbereitung fehlgeschlagen, kein Gast-Login): Die IP wird nicht automatisch gesetzt. Die VM gilt als „umgezogen mit Nacharbeit“, und der Bericht nennt die ausgelesene IP-Konfiguration, damit der Admin sie von Hand setzen kann. **[Vorschlag des Designers]**
8. **Erfolgsprüfung:** Die VM läuft, der Gastagent antwortet, die alte IP ist erreichbar, und die optionalen Dienstprüfungen bestehen. Erst dann gilt die VM als umgezogen.
   - **Erreichbarkeit:** Der Assistent „Worker einrichten“ gibt dem Worker Netzwerkschnittstellen in allen VLANs aus der Netzwerk-Zuordnung (VLAN-fähige Bridge). Kann der Worker ein Netz trotzdem nicht erreichen (z. B. DMZ ohne Freigabe), prüft er stattdessen über den Gastagenten von innen, ob das Gateway erreichbar ist, und vermerkt das im Bericht. **[Vorschlag des Designers]**
   - **Bei Fehlschlag:** Verhalten laut Kundenprofil.
   - Vor einem Wiederstart der alten VM wird die neue VM **gestoppt und ihr Netz getrennt**, damit nie zwei VMs mit derselben IP laufen. **[Vorschlag]**
   - Die alte VM bleibt in jedem Fall ausgeschaltet stehen und wird nie gelöscht.

### 7.5 Datenweg zum Proxmox-Storage (offen, für die Umsetzung)
Ganz ohne Eingriff am Proxmox-Node geht es nicht. Der ESXi-Import läuft auf dem Node selbst. Für Hyper-V-Disks und für den Treiber-Fallback muss der Worker an die Disk der neuen VM kommen. Mögliche Wege:
- Disk über die API an den Worker hängen, bearbeiten und wieder umhängen.
- SSH zum Node und dort `qemu-img`/`virt-v2v` ausführen (dann muss auf dem Node Software installiert werden).
- Gemeinsamer Speicher (NFS/SMB-Storage in Proxmox).

Die Umsetzung entscheidet nach einem Test an einem echten Cluster. Dabei gilt: so wenig Software wie möglich auf dem Kunden-Node installieren, und was installiert wird, wird im Bericht vermerkt. **[Prüfen]**

### 7.6 Protokoll und Bericht
- **Protokoll:** Strukturiertes Log pro Schritt und VM auf dem Worker, in der App live sichtbar. Geheimnisse werden vor dem Schreiben herausgefiltert. Statusänderungen werden mit verstrichener Zeit geschrieben, nicht als Zeile jede Sekunde. Das ist eine Lehre aus dem offenen Befund im VM Creator. **[Vorschlag]**
- **Bericht pro Plan** (ohne KI in Teilprojekt 1) **[Vorschlag]**:
  - Pro VM: Quelle, Ziel, Dauer, Ausfallzeit, Ergebnis der Erfolgsprüfung, Warnungen.
  - Vorgenommene Eingriffe: Gastvorbereitung, temporäre ESXi-Anbindung, installierte Software auf dem Node.
  - Zwei Fassungen: eine **technische** für die Firma und eine **Zusammenfassung** für den Kunden.
  - Format entscheidet die Umsetzung (z. B. HTML/PDF).
  - Ab Teilprojekt 5 schreibt die KI daran mit.

### 7.7 Robustheit
- **App weg (geschlossen, VPN getrennt):** Der Plan läuft weiter. Beim Wiederverbinden zeigt die App den aktuellen Stand. **[Vorschlag]**
- **Zeitgesteuerte Pläne:** Die Zugangsdaten bleiben bis zum Start und während des Plans im RAM des Workers, auch über Stunden oder Tage. Das wird bewusst in Kauf genommen. Startet der Worker vor dem Startzeitpunkt neu, geht der Plan in „wartet auf Zugangsdaten“. Ist das Startfenster verstrichen, startet der Plan **nicht verspätet** (er würde sonst außerhalb des Wartungsfensters laufen), sondern wird als „Start verpasst“ markiert. **[Vorschlag des Designers]**
- **Worker-Neustart:** Zugangsdaten sind weg (nur im RAM).
  - Der Plan geht in den Zustand „wartet auf Zugangsdaten“.
  - Schritte, die gerade liefen, werden beim Fortsetzen geprüft und ggf. wiederholt.
  - Eine VM, die schon heruntergefahren, aber noch nicht umgezogen war, bleibt aus, bis der Admin entscheidet. Es greift **nicht** automatisch das Fehlerverhalten, weil ohne Zugangsdaten kein sicherer Wiederstart möglich ist.
  - Die App zeigt das deutlich an.
  - **[Vorschlag]**
- **Hängende Schritte:** Jeder Schritt hat ein Zeitlimit. Nach dem Zeitlimit greift das Fehlerverhalten (ab Teilprojekt 5 zuerst die KI). **[Vorschlag]**

### 7.8 Alarmierung **[Entschieden: Monitoring + Teams; Ausgestaltung Vorschlag des Designers]**
- **Monitoring:** Der Worker bietet einen Zustands-Endpunkt an, den das Monitoring der Firma abfragt. Er liefert, ob der Worker lebt, die Version, den Zustand jedes Plans (z. B. „läuft“, „wartet auf Zugangsdaten“, „angehalten nach Fehler“, „Start verpasst“) und den Zeitpunkt des letzten Fortschritts. Der Endpunkt gibt nichts über Zugangsdaten preis. Das Format passt die Umsetzung an das vorhandene Monitoring an. **[Prüfen: welches Monitoring-System]**
- **Teams:** Der Worker schickt Nachrichten an einen Teams-Kanal der Firma:
  - Plan gestartet und Plan fertig (mit Kurzbericht).
  - VM fehlgeschlagen.
  - Alte VM wieder gestartet (Rücksetzen laut Kundenprofil).
  - Plan angehalten.
  - Worker neu gestartet und wartet auf Zugangsdaten.
  - Start verpasst.
  - Schritt über Zeitlimit.

  Die Nachrichten enthalten Kunde, Plan, VM und Schritt, aber keine Zugangsdaten. **[Prüfen: Microsoft ersetzt die klassischen „Incoming Webhooks“ in Teams durch Webhooks über die Workflows-App; aktuellen Weg verwenden]**
- **Ausnahme bei der Speicherung:** Die Teams-Webhook-Adresse wird **auf der Platte des Workers** gespeichert, nicht nur im RAM. Sonst könnte der Worker gerade nach einem Neustart, wenn die Meldung am wichtigsten ist, niemanden alarmieren. Die Adresse erlaubt nur das Posten in einen Kanal. Sie wird geschützt abgelegt und nie angezeigt oder protokolliert. **[Vorschlag des Designers]**
- **Folge für Abschnitt 5:** Der Worker braucht schon in Teilprojekt 1 **ausgehendes HTTPS zu Teams**. Ist das bei einem Kunden gesperrt, bleibt nur das Monitoring.

### 7.9 Wiederverwendung aus dem VM Creator **[Vorschlag]**
Übernommen als Kopie in ein eigenes Projekt, nicht als gemeinsame Bibliothek:
- `api.py`: PVE-Client mit Token-Authentifizierung, Fingerabdruck-Prüfung, Task-Polling mit Wiederholungen und Maskierung von Geheimnissen.
- `secrets.py`: Schlüsselspeicher.
- `clusters.py` und `models.py`: Profil-Laden, gemeinsam und lokal.
- `inventory.py`: Nodes, Storages, Bridges und freie VM-IDs live lesen.
- `validation.py`
- `ui/theme.py`, `ui/page_base.py`, `ui/main_window.py`: Gestaltung „Leitstand“.
- Muster: Voreinstellungen als JSON-Daten, Zusammenfassung mit geplanten API-Aufrufen vor dem Start, Prüfung der Token-Rechte, zweite Bestätigung vor jeder Löschaktion.
- Die „Fallen“ aus der CLAUDE.md des VM Creator (Qt-Styling, Tests mit `qapp`/`themed`) gelten weiter.

## 8. Bekannte Risiken und Pflichtkorrekturen

- **Sicherheitsbefunde aus dem VM Creator, die mit dem Code übernommen würden. Vor Produktivbetrieb beheben:**
  - Das Host-Feld akzeptiert URL-Formen (`pve1:8006` wird als IPv6 gelesen, `pve1/` verbindet auf Port 443 und kann den Token ohne Fingerabdruck-Prüfung senden). Schema, `:port` und `/` ablehnen.
  - Ein gespeicherter Fingerabdruck lässt sich nicht entfernen. Erneuerte Zertifikate führen dann zu Dauerwarnungen.
- **Ungetestete Basis:** Der VM-Creator-Code lief nie gegen einen echten Cluster. Teilprojekt 1 wird in der vorhandenen Testumgebung der Firma geprüft (Proxmox VE 9, ESXi, Hyper-V, Windows- und Linux-Test-VMs aus der Gast-Matrix). **[Entschieden: Testumgebung vorhanden]**
- **BitLocker, vTPM und Lizenzaktivierung bei Windows** können nach dem Umzug Eingriffe erfordern (Wiederherstellungsschlüssel, Neuaktivierung). Die Vorprüfung warnt, das Tool löst es nicht automatisch.
- **Prüfen-Punkte:** ESXi-Import über die API (genaue Aufrufe), `virt-v2v` auf Debian 13/PVE 9, Datenweg (7.5), unterstützte Quellversionen, Weitergabe-Lizenz von virtio-win. Der Umsetzungsplan beginnt mit einer **Phase 0 (Spikes)** an einer echten Testumgebung, die diese Punkte klärt. Die Schritte, die davon abhängen (Hyper-V-Datenweg, Treiber-Fallback, Software auf dem Node), werden erst danach verbindlich geplant. **[Vorschlag des Designers]**

## 9. Der Umsetzung überlassen

- Bau des Worker-Images (z. B. auf Basis eines Debian-13-Cloud-Images) und technische Details des Festplattentauschs (Grundsatz „Ersetzen statt Patchen“ ist entschieden, siehe 7.1).
- Protokoll zwischen App und Worker (z. B. HTTPS-REST + Ereignis-Stream) und Authentifizierung der App am Worker. Sie muss stark sein, z. B. ein beim Einrichten erzeugter Schlüssel pro Worker; der Fingerabdruck wird in der App gespeichert.
- Datenbank bzw. Zustandsablage des Workers.
- Standardwert der Parallelität pro Welle, Zeitlimits pro Schritt.
- Berichtsformat.
- Datenweg zum Proxmox-Storage (7.5) nach Test.
- Ob der Gast-Zugang zu Windows über WinRM oder einen anderen Weg läuft, und zu Linux über SSH.
- Projektname, Repository-Struktur, Paketierung (der VM Creator nutzt PyInstaller für eine einzelne `.exe`).

## 10. Geklärte Fragen aus der Prüfung

1. **Alarmierung:** Die Firma hat ein Monitoring, und der Worker darf an Microsoft Teams senden. **[Entschieden]** Umsetzung siehe 7.8.
2. **Gast-Matrix für Teilprojekt 1** **[Entschieden: Windows Server 2016+, Debian/Ubuntu, RHEL-Familie]**:
   - Windows Server 2016, 2019, 2022, 2025.
   - Debian 11+, Ubuntu 20.04+, RHEL/Rocky/Alma 8+.

   Die genauen Untergrenzen der Linux-Versionen sind ein **[Vorschlag des Designers]**. Ältere Systeme werden umgezogen, aber die IP wird nicht automatisch gesetzt („umgezogen mit Nacharbeit“). Die Vorprüfung warnt.
3. **Testumgebung:** Vorhanden. **[Entschieden]** Phase 0 läuft dort.
   - Falls der Hyper-V-Datenweg in Phase 0 hakt, wird VMware zuerst geliefert und Hyper-V danach. **[Vorschlag des Designers; vom Auftraggeber nicht ausdrücklich beantwortet]**
