# Nays Discord-Bot — Teil 1: Kern-Bot (Design)

## Kontext

Discord-Bot für die Grand-RP-Fam "Nays". Gesamtprojekt umfasst vier Teilsysteme,
von denen dieses Dokument nur **Teil 1** spezifiziert:

1. **Kern-Bot** (dieses Dokument): Mitgliederregistrierung, Rollen-Sync, Event-Vorlagen,
   automatische Ankündigungen, Anmeldung, Nachweis-Threads
2. Auszahlungs-System (Teilnahme-Tracking, Aggregation, Export) — spätere Spec
3. Killscreen-KI-Auswertung (automatische Bildauswertung) — spätere Spec
4. Blacklists & Audit-Log — spätere Spec

Teil 1 legt die Datengrundlage (Mitglieder, Events, Nachweise), auf der Teil 2–4 aufbauen.

## Ziel

Mitglieder mit Discord-Rang 2–10 sollen automatisch erfasst werden, wiederkehrende
Events sollen ohne manuellen Aufwand angekündigt werden, Mitglieder sollen sich per
Button anmelden können, und Nachweisbilder für Auszahlungen sollen pro Event
gesammelt werden können.

## Architektur

Ein durchgehend laufender Python-Prozess (discord.py) auf einem bestehenden
Ubuntu-22.04-Server des Nutzers (kein Docker vorhanden, läuft nativ via systemd).

Organisiert in zwei Cogs (discord.py-Erweiterungsmodule):

- `registration.py` — überwacht Rollenänderungen in Echtzeit, hält die
  `members`-Tabelle synchron
- `events.py` — Event-Vorlagen-Verwaltung (Admin-Befehle), Scheduler-Loop,
  Anmelde-Button-Handler, Nachweis-Thread-Erstellung und Bild-Erkennung

Persistenz: SQLite-Datei auf dem Server. Kein separater DB-Server nötig für
die erwartete Community-Größe.

Betrieb: systemd-Unit mit `Restart=on-failure`, damit der Bot bei Absturz oder
Server-Neustart automatisch wieder hochkommt.

## Datenmodell (SQLite)

```
members
  discord_id      TEXT PRIMARY KEY
  registered_at   TEXT (ISO-Timestamp)

event_templates
  id              INTEGER PRIMARY KEY
  name            TEXT
  weekday         INTEGER (0=Montag..6=Sonntag)
  time            TEXT ("HH:MM")
  channel_id      TEXT
  active          BOOLEAN

event_occurrences
  id              INTEGER PRIMARY KEY
  template_id     INTEGER REFERENCES event_templates(id)
  scheduled_at    TEXT (ISO-Timestamp)
  message_id      TEXT   -- Ankündigungsnachricht
  thread_id       TEXT   -- zugehöriger Nachweis-Thread
  created_at      TEXT

signups
  occurrence_id   INTEGER REFERENCES event_occurrences(id)
  discord_id      TEXT REFERENCES members(discord_id)
  signed_up_at    TEXT
  PRIMARY KEY (occurrence_id, discord_id)

event_proofs
  id              INTEGER PRIMARY KEY
  occurrence_id   INTEGER REFERENCES event_occurrences(id)
  discord_id      TEXT
  attachment_url  TEXT
  message_id      TEXT
  submitted_at    TEXT
```

`members`-Zeilen werden bei Rangverlust/Serveraustritt vollständig gelöscht
(inkl. `ON DELETE CASCADE` auf `signups`, damit keine verwaisten Einträge
zurückbleiben). `event_proofs` bleibt unabhängig vom Mitgliedsstatus erhalten,
da Nachweise auch nach einer späteren Löschung des Mitglieds für die
Auszahlungshistorie relevant bleiben können (Teil 2).

## Ablauf

### 1. Registrierung / Rollen-Sync

- Auf `on_member_update`: prüft, ob die Person eine Rolle aus der konfigurierten
  Menge "Rang 2".."Rang 10" hat.
  - Hat sie eine dieser Rollen und ist noch nicht in `members` → einfügen.
  - Hat sie keine dieser Rollen mehr (z. B. zurückgestuft auf Rang 1) und ist
    in `members` → Zeile vollständig löschen (inkl. zugehöriger `signups` via Cascade).
- Auf `on_member_remove` (verlässt den Server): Zeile in `members` vollständig löschen.
- Beim Bot-Start: voller Abgleich aller Server-Mitglieder gegen ihre aktuellen
  Rollen, um Änderungen nachzuholen, die während einer Bot-Downtime passiert sind.
- Wird eine Person später wieder auf Rang 2+ befördert, wird sie als komplett
  neuer Datensatz angelegt (keine Wiederherstellung alter Historie).

### 2. Event-Vorlagen

Admin-only Slash-Commands zum Verwalten von Vorlagen, z. B.:

- `/event-template create name:<Name> weekday:<Wochentag> time:<HH:MM> channel:<#kanal>`
- `/event-template list`
- `/event-template delete id:<id>`

Mehrere Vorlagen können gleichzeitig aktiv sein.

### 3. Scheduler

Ein Hintergrund-Task (discord.ext.tasks, Intervall: 1 Minute) prüft für jede
aktive Vorlage, ob der nächste geplante Zeitpunkt erreicht ist. Falls ja:

1. Ankündigungs-Embed im konfigurierten Kanal posten (Name, Uhrzeit, Anmelde-Button)
2. Discord-Thread unter der Ankündigung erstellen ("Nachweise: `<Event-Name>` `<Datum>`")
3. Neue Zeile in `event_occurrences` mit `message_id` und `thread_id` anlegen

### 4. Anmeldung

Klick auf den "Teilnehmen"-Button unter der Ankündigung:

- Prüft, ob die klickende Person in `members` registriert ist (nur Rang 2–10
  können teilnehmen)
- Fügt Zeile in `signups` ein (bei erneutem Klick: Abmeldung / Toggle)
- Antwortet mit ephemeraler Bestätigung, aktualisiert sichtbaren Teilnehmerzähler
  im Embed

### 5. Nachweis-Einreichung

- Jede Nachricht mit Bildanhang im zu einem Event gehörenden Thread wird erkannt
  (`on_message`, gefiltert auf `thread_id` aus `event_occurrences`)
- Für jeden Bildanhang wird eine Zeile in `event_proofs` angelegt
  (Event, Einreicher, Bild-URL, Nachrichten-ID, Zeitstempel)
- Die inhaltliche Auswertung der Bilder (Beträge auslesen etc.) ist **nicht**
  Teil dieser Spec, sondern Teil 3 (Killscreen-KI-Auswertung)

## Fehlerbehandlung

- Discord-Verbindungsabbrüche: automatisches Reconnect/Resume durch discord.py
- DB-Fehler: try/except um alle Schreiboperationen, Logging in Datei
  (kein stiller Datenverlust)
- Prozessabsturz: systemd `Restart=on-failure` startet den Bot automatisch neu
- Verpasste Rollenänderungen während Downtime: Start-Abgleich (siehe oben) holt
  diese nach

## Tests

- Automatisiert testbar (ohne echte Discord-Verbindung):
  - DB-Layer (SQLite-Operationen) gegen eine In-Memory-Testdatenbank
  - Scheduler-Logik: gegeben eine Vorlage + aktuelle Zeit, korrekte Berechnung,
    ob ein Event fällig ist
- Manuell auf einem Test-Discord-Server zu prüfen:
  - Rollenänderung → korrekte Registrierung/Löschung
  - Automatisches Posten der Ankündigung zur richtigen Zeit
  - Anmelde-Button-Verhalten
  - Bild-Erkennung im Nachweis-Thread

## Out of Scope (spätere Teile)

- Zusammenrechnen von Teilnahmen und Anzeige von Auszahlungen (Teil 2)
- Automatische KI-Auswertung der Nachweisbilder (Teil 3)
- Blacklists und Audit-Log (Teil 4)
