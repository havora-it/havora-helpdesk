# havora-helpdesk

Helpdesk und Ticketsystem für Havora Workspace auf Basis von
[Zammad](https://zammad.org) (AGPL-3.0). **Testmodul, nur havora-testing**
(Paketfeld `Havora-Channel: testing`, nicht im Metapaket).

Einrichten: `havora module enable helpdesk` (Abschnitt `helpdesk` in der
Antwortdatei, siehe `module/schema.json`).

## Aufbau

Pod `havora-helpdesk` des Dienstnutzers `hv-helpdesk` (rootless, read-only):

| Container | Aufgabe |
|---|---|
| `havora-helpdesk-init` (einmalig) | `db:migrate`, beim ersten Mal Seed ohne Abrufe nach außen, danach `lib/setup.rb` (alle Einstellungen) |
| `havora-helpdesk-config` (einmalig) | `lib/setup.rb --no-seed` nach Änderungen von `setup.json` (apply) bzw. `sync.json` (Abgleich) |
| `havora-helpdesk-rails` | Puma nur auf `/run/havora-proxy/helpdesk/zammad.sock` (ADR 0037) |
| `havora-helpdesk-scheduler` | Hintergrundjobs; Healthcheck über das Alter des letzten Job-Laufs |
| `havora-helpdesk-valkey`, `-memcached` | eigene Instanzen, nur Unix-Sockets in `%t/havora-helpdesk` |

- **Kein Websocket-Server:** Die Oberfläche nutzt AJAX-Long-Polling über Puma
  (`websocket_backend: ajax`, spart ~430 MB).
- **Ohne Elasticsearch:** Suche per SQL (Titel, Nummer, Artikel), keine
  Anhangsuche und keine Berichte; Zeitauswertung geht ohne.
- **Datenbank:** gemeinsames PostgreSQL (Rolle ohne Superuser) über
  169.254.1.3, bis havora-postgres einen Socket anbietet.
- **Anhänge** im Dataset `helpdesk/storage` (`storage_provider: File`).

## Anmeldung und Rollen

- Agenten und Admins melden sich über Authelia an (öffentlicher OIDC-Client
  mit PKCE; Zammad kann kein Client-Secret).
- Konten und Rollen kommen aus dem AD: Der LDAP-Import (Lesekonto
  `havora-ldap-helpdesk`, LDAPS) nimmt nur aktive Mitglieder von
  `helpdesk.access.agent_groups` (Rolle Agent) und `admin_groups` (Admin und
  Agent). Gesperrte AD-Konten deaktiviert der nächste Import (stündlich).
- Die Gruppen stehen unter `directory` in `module.yaml` (ab 0.2.0, ADR
  0052): havora-identity legt fehlende leer in `OU=Groups,OU=Havora` an und
  nimmt die Admins der Antwortdatei einmalig in die erste Admin-Gruppe auf.
  Der Abgleich (`bin/sync`) liest nur ihre DNs; fehlt eine noch, scheitert
  er und versucht es mit dem Timer erneut. Bis 0.1 legte er sie selbst an.
- Das Dienstpostfach `havora-<adresse>` legt der Abgleich gleich in der OU
  der Dienstkonten an (`OU=Service Accounts,OU=System,OU=Havora`, vor dem
  Umzug `OU=Havora-System`).
- Kein Login mit dem AD-Passwort an Authelia vorbei (`auth_ldap` leer), kein
  Anlegen von Konten über OIDC.
- Passwort-Login nur für Kundenkonten des Kundenportals
  (`helpdesk.portal.enabled`, Standard an); Agenten haben kein lokales
  Passwort.

## Mail, Formular, Portal

- Mit havora-mail legt der Abgleich (`bin/sync`) das Dienstpostfach
  `support@<domain>` an (AD-Konto `havora-support`, Geräte-Passwort). Zammad
  holt per IMAP ab und antwortet per Submission aus diesem Postfach.
- Benachrichtigungen an Agenten gehen über `smtp()` (Konto
  `havora-smtp-helpdesk`).
- Kundenportal (Standard an): Kunden mit eigenem Konto sehen und
  erstellen ihre Tickets; Selbstregistrierung nur mit
  `helpdesk.portal.signup`.
- Erreichbarkeit (ADR 0042): `helpdesk.web` (Oberfläche und Portal unter
  demselben Namen) und `helpdesk.form` (nur die Formularpfade) sind beide
  Standard intern, öffentlich per `havora exposure set`.

## Keine Abrufe nach außen

Zammad fragt ohne Gegenmaßnahme `images.zammad.com` (jede neue Mailadresse),
`geo.zammad.com` und Nominatim an. `lib/setup.rb` schaltet die Adapter schon
während des Seeds ab und setzt die Settings leer, bevor der Scheduler
startet. Zusätzlich zeigen diese Namen im Pod auf 127.0.0.1.

## Zeiterfassung

Ist eingeschaltet. Erfasst wird je Ticket/Antwort mit Tätigkeit (Typen aus
`helpdesk.time_accounting.types`).

- API: `POST /api/v1/tickets/<id>/time_accountings`.
- Monatsauswertung: `GET /api/v1/time_accounting/log/by_{ticket,customer,organization,activity}/<jahr>/<monat>`,
  mit `?download=true` als XLSX.

## Tests

`tests/run-in-container.sh` führt Lint, Unit-Tests, Paketbau und
Installationstest aus. `tests/vm/` enthält den VM-E2E auf pvebuild.

## Zielgruppe und bestimmungsgemäße Verwendung

Havora Workspace ist eine Software für Unternehmen, Selbstständige und Organisationen (Unternehmer im Sinne von § 14 BGB). Sie ist dafür bestimmt, von fachkundigem Personal oder einem IT-Dienstleister auf einem eigenen Server installiert und betrieben zu werden, und ausschließlich für berufliche Zwecke gedacht. Ein Angebot an Verbraucher besteht nicht.

Der Quellcode in diesem Repository wird unentgeltlich unter der AGPL-3.0-or-later veröffentlicht, ohne Gewährleistung im Rahmen dieser Lizenz. Wer die Software aus diesem Repository selbst installiert und betreibt, tut das in eigener Verantwortung; Support, Updates und Betrieb sind nur Gegenstand eines gesonderten Vertrags mit Spille IT Solutions oder einem anderen Dienstleister.

Eine Haftung ist ausgeschlossen, soweit dies gesetzlich zulässig ist; die zwingende gesetzliche Haftung, insbesondere nach dem Produkthaftungsgesetz, bleibt unberührt.

### Sicherheitsregeln

Der Betrieb setzt voraus, dass der Betreiber diese Regeln einhält:

- Betrieb nur mit eingerichteter und regelmäßig geprüfter Datensicherung.
- Automatische Updates und Snapshots nicht abschalten.
- Dienste nur bewusst nach außen freigeben.

Einzelheiten stehen im Handbuch für Administratoren unter „Sicherheitskonzept“ (freehold-docs: `handbuch/admin/sicherheitskonzept.md`).

### Sicherheitslücken melden

Vermutete Sicherheitslücken bitte vertraulich an security@havora-it.de melden, nicht als öffentliches Ticket. Ablauf und unterstützte Versionen stehen in [SECURITY.md](SECURITY.md).

### Intended use

Havora Workspace is intended for businesses, self-employed professionals and organisations, for professional use only, installed and operated by qualified staff or an IT service provider. It is not offered to consumers. The source code is published free of charge under AGPL-3.0-or-later without warranty as set out in that licence; self-installation from this repository is at your own responsibility. Liability is excluded to the extent permitted by law; mandatory statutory liability, in particular under product liability law, remains unaffected.

Security rules for operators: run the server only with a configured and regularly tested backup; do not disable automatic updates and snapshots; expose services to the internet only deliberately. Details: administrator handbook, “Security concept” (freehold-docs: `handbuch/admin/sicherheitskonzept.md`).

Please report suspected vulnerabilities privately to security@havora-it.de, not as a public issue; see [SECURITY.md](SECURITY.md).
