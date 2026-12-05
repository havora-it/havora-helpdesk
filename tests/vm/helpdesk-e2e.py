"""E2E-Prüfungen für havora-helpdesk auf dem Testserver (als root).

Spricht Zammad und Authelia über havora-proxy (HTTPS) an wie ein Browser:
HELPDESK_ADDR ist die Adresse, mit der verbunden wird (192.0.2.1 aus dem
Namespace "extern", 172.31.99.1 aus "lan", 127.0.0.1 vom Server selbst),
Name und SNI bleiben helpdesk.<domain> bzw. sso.<domain>. TOTP-Secrets und
AD-Passwörter in /root/identity-e2e.json (identity-e2e.py aus
freehold-identity). Ein API-Token für den technischen Prüf-Admin legt
„token“ per Rails-Runner an (/root/helpdesk-e2e-token, 0600).

Aufruf: helpdesk-e2e.py <schritt> [optionen], Schritte siehe main().
Ausgaben ohne Passwörter und Tokens.
"""
import base64
import datetime
import email.message
import email.utils
import http.client
import imaplib
import importlib.util
import json
import os
import re
import secrets
import smtplib
import socket
import ssl
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

ROOT_PEM = "/root/e2e-acme-root.pem"
ADDR = os.environ.get("HELPDESK_ADDR", "127.0.0.1")
TOKEN_FILE = Path("/root/helpdesk-e2e-token")
USER = "hv-helpdesk"

spec = importlib.util.spec_from_file_location("identity_e2e", "/root/identity-e2e.py")
identity = importlib.util.module_from_spec(spec)
spec.loader.exec_module(identity)


def host(name):
    return f"{name}.{identity.domain()}"


def fail(text):
    print(f"FEHLER {text}")
    sys.exit(1)


class Connection(http.client.HTTPSConnection):
    """HTTPS zu ADDR mit SNI und Zertifikatsprüfung für den Namen (Wurzel der Test-CA)."""

    def connect(self):
        sock = socket.create_connection((ADDR, 443), timeout=self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class Browser:
    def __init__(self):
        self.cookies = {}
        self.context = ssl.create_default_context(cafile=ROOT_PEM)

    def request(self, method, url, body=None, headers=None):
        u = urllib.parse.urlsplit(url)
        conn = Connection(u.hostname, 443, timeout=90, context=self.context)
        h = {"Accept": "application/json, text/html", "User-Agent": "havora-e2e"}
        if self.cookies:
            h["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        if body is not None and not isinstance(body, (bytes, str)):
            body = json.dumps(body)
            h["Content-Type"] = "application/json"
        h.update(headers or {})
        conn.request(method, u.path + (("?" + u.query) if u.query else ""), body=body, headers=h)
        response = conn.getresponse()
        data = response.read()
        for name, value in response.getheaders():
            if name.lower() == "set-cookie":
                key, _, rest = value.partition("=")
                self.cookies[key] = rest.split(";", 1)[0]
        return response.status, {k.lower(): v for k, v in response.getheaders()}, data

    def json(self, method, url, body=None, expect=200, headers=None):
        status, _, data = self.request(method, url, body, headers)
        if status != expect:
            fail(f"{method} {url.split('?')[0]}: HTTP {status} {data[:300]!r}")
        return json.loads(data or b"{}")


def url(path):
    return f"https://{host('helpdesk')}{path}"


def as_user(*cmd, stdin=None):
    uid = subprocess.run(["id", "-u", USER], capture_output=True, text=True, check=True).stdout.strip()
    return subprocess.run(["runuser", "-u", USER, "--", "env", f"XDG_RUNTIME_DIR=/run/user/{uid}",
                           f"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{uid}/bus", *cmd],
                          input=stdin, capture_output=True, text=True, timeout=600, cwd="/")


def rails(code):
    """Ruby im laufenden Rails-Container (rails r, ~15 s); letzte Zeile der Ausgabe."""
    done = as_user("podman", "exec", "-i", "havora-helpdesk-rails", "bundle", "exec", "rails", "r", "-", stdin=code)
    lines = [line for line in done.stdout.splitlines() if line.strip()]
    if done.returncode != 0 or not lines:
        fail(f"rails r: {(done.stderr or done.stdout)[-400:]}")
    return lines[-1]


def api_headers():
    return {"Authorization": f"Token token={TOKEN_FILE.read_text().strip()}"}


def api(method, path, body=None, expect=200):
    return Browser().json(method, url(path), body, expect, api_headers())


# --- Schritte ------------------------------------------------------------------

def step_token():
    """Prüf-Admin e2e-api (Admin, Agent) mit API-Token; nur für den Test."""
    token = rails("""
u = User.find_by(login: 'e2e-api') || User.create!(login: 'e2e-api', firstname: 'E2E', lastname: 'API',
  email: 'e2e-api@example.org', active: true, roles: Role.where(name: %w[Admin Agent]),
  updated_by_id: 1, created_by_id: 1)
t = Token.find_by(user_id: u.id, name: 'e2e') || Token.create!(action: 'api', persistent: true, user_id: u.id,
  name: 'e2e', preferences: { permission: %w[admin ticket.agent] })
puts t.token
""")
    TOKEN_FILE.write_text(token + "\n")
    TOKEN_FILE.chmod(0o600)
    me = api("GET", "/api/v1/users/me")
    print(f"OK API-Token für {me['login']} angelegt (über Caddy, {ADDR})")


def step_settings():
    """Abrufe nach außen aus, SSO an, kein Passwort-Login, Zeiterfassung an."""
    out = json.loads(rails("""
puts JSON.generate(%w[image_backend geo_ip_backend geo_location_backend geo_calendar_backend auth_openid_connect
  user_show_password_login auth_ldap time_accounting websocket_backend ldap_integration es_url
  auth_third_party_no_create_user].to_h { |n| [n, Setting.get(n)] })
"""))
    bad = {k: v for k, v in out.items() if k.endswith("_backend") and k != "websocket_backend" and v}
    if bad:
        fail(f"Abrufe nach außen an: {bad}")
    # Passwort-Login nur für Kundenkonten des Portals (Standard an)
    want = {"auth_openid_connect": True, "user_show_password_login": True, "auth_ldap": {},
            "time_accounting": True, "websocket_backend": "ajax", "es_url": "",
            "auth_third_party_no_create_user": True, "ldap_integration": True}
    wrong = {k: (out.get(k), v) for k, v in want.items() if out.get(k) != v}
    if wrong:
        fail(f"Settings falsch (ist, soll): {wrong}")
    print("OK Settings: Abrufe nach außen leer, OIDC an, kein LDAP-Login, Passwort nur fürs Portal, Zeiterfassung an, "
          "ohne Elasticsearch, AJAX statt Websocket")


def user_roles(login):
    found = api("GET", f"/api/v1/users/search?query={urllib.parse.quote(login)}&expand=true")
    for u in found:
        if u.get("login") == login:
            return u
    return None


def step_role(login, roles):
    """Konto aus dem LDAP-Import mit genau diesen Rollen (Komma-Liste, „-“ = nicht vorhanden)."""
    want = set() if roles == "-" else set(roles.split(","))
    for _ in range(24):
        u = user_roles(login)
        have = set(u.get("roles") or []) if u else set()
        if u and u.get("active") and have == want:
            src = u.get("source")
            print(f"OK {login}: Rollen {sorted(have)} (Quelle {src})")
            return
        if not want and (u is None or not u.get("active")):
            print(f"OK {login} nicht (aktiv) in Zammad")
            return
        time.sleep(5)
    fail(f"{login}: erwartet {sorted(want)}, ist {u and sorted(u.get('roles') or [])} aktiv={u and u.get('active')}")


def authelia_login(browser, user):
    sso = f"https://{host('sso')}"
    password = identity.state()["users"][user]
    answer = browser.json("POST", f"{sso}/api/firstfactor",
                          {"username": user, "password": password, "keepMeLoggedIn": False})
    if answer.get("status") != "OK":
        fail(f"Authelia, erster Faktor: {answer}")
    answer = browser.json("POST", f"{sso}/api/secondfactor/totp",
                          {"token": identity.fresh_totp(identity.state()[f"totp_{user}"])})
    if answer.get("status") != "OK":
        fail(f"Authelia, TOTP: {answer}")


def oidc(user):
    """Wie der Browser: CSRF holen, POST /auth/openid_connect, Authelia, Rückleitung an Zammad."""
    browser = Browser()
    status, headers, _ = browser.request("GET", url("/api/v1/signshow"))
    csrf = headers.get("csrf-token")
    if not csrf:
        fail(f"kein CSRF-Token von Zammad (HTTP {status})")
    status, headers, data = browser.request(
        "POST", url("/auth/openid_connect"), urllib.parse.urlencode({"authenticity_token": csrf}),
        {"Content-Type": "application/x-www-form-urlencoded"})
    location = headers.get("location", "")
    if status not in (302, 303) or "code_challenge=" not in location:
        fail(f"Zammad leitet nicht mit PKCE an Authelia weiter: HTTP {status} {location[:200]} {data[:200]!r}")
    authelia_login(browser, user)
    sso = f"https://{host('sso')}"
    for _ in range(10):
        if not location.startswith(sso):
            break
        u = urllib.parse.urlsplit(location)
        if "/consent" in u.path:
            flow = urllib.parse.parse_qs(u.query)["flow_id"][0]
            browser.json("GET", f"{sso}/api/oidc/consent?flow_id={flow}")
            answer = browser.json("POST", f"{sso}/api/oidc/consent",
                                  {"flow_id": flow, "client_id": "helpdesk", "consent": True, "pre_configure": True})
            location = answer["data"]["redirect_uri"]
            continue
        status, headers, data = browser.request("GET", location)
        if status not in (302, 303):
            fail(f"Authelia {u.path}: HTTP {status} {data[:200]!r}")
        location = headers["location"]
        if location.startswith("/"):
            location = sso + location
    callback = url("/auth/openid_connect/callback")
    if not location.startswith(callback):
        fail(f"keine Rückleitung an Zammad: {location[:200]}")
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(location).query)
    if "error" in query:
        return browser, query
    status, headers, data = browser.request("GET", location)
    if status not in (302, 303):
        fail(f"Callback bei Zammad: HTTP {status} {data[:300]!r}")
    return browser, query


def step_sso(user, role):
    """Anmeldung per SSO mit TOTP; Zammad kennt das Konto aus dem LDAP-Import, Rolle passt."""
    t0 = time.time()
    browser, query = oidc(user)
    if "error" in query:
        fail(f"Authelia lehnt ab: {query}")
    # Sitzung der Oberfläche: signshow mit fingerprint (users/me verlangt ihn)
    status, _, data = browser.request("GET", url("/api/v1/signshow?fingerprint=e2e-sso"))
    me = (json.loads(data or b"{}").get("session") or {}) if status == 200 else {}
    if not me.get("id"):
        fail(f"nach dem Callback nicht angemeldet: HTTP {status} {data[:200]!r}")
    roles = api("GET", f"/api/v1/users/{me['id']}?expand=true").get("roles") or []
    if me.get("login") != user or role not in roles:
        fail(f"angemeldet als {me.get('login')!r} mit Rollen {roles}, erwartet {user} mit {role}")
    print(f"OK {user} per SSO angemeldet ({ADDR}), Rollen {roles}, {time.time() - t0:.1f} s")


def step_denied(user):
    """Nicht in den Gruppen: Authelia lehnt ab, Zammad legt kein Konto an."""
    _, query = oidc(user)
    if query.get("error") != ["access_denied"]:
        fail(f"{user} nicht abgewiesen: {query}")
    print(f"OK {user} abgewiesen (access_denied von Authelia)")


def step_password_login(user):
    """Kein Login mit dem AD-Passwort an Authelia vorbei (Basic-Auth an der API, Sitzung)."""
    password = identity.state()["users"][user]
    browser = Browser()
    basic = base64.b64encode(f"{user}:{password}".encode()).decode()
    status, _, _ = browser.request("GET", url("/api/v1/users/me"), headers={"Authorization": f"Basic {basic}"})
    status2, headers, _ = browser.request("GET", url("/api/v1/signshow"))
    status3, _, data = browser.request("POST", url("/api/v1/signin"),
                                       {"username": user, "password": password, "fingerprint": "e2e"},
                                       {"X-CSRF-Token": headers.get("csrf-token", "")})
    if status == 200 or status3 in (200, 201):
        fail(f"Login mit AD-Passwort möglich (Basic {status}, Sitzung {status3} {data[:200]!r})")
    print(f"OK AD-Passwort abgewiesen (API Basic HTTP {status}, Sitzung HTTP {status3})")


def step_ticket_api():
    """Ticket per API (Kunde neu per Mailadresse), Zeiteintrag, Auswertung als JSON und XLSX."""
    ticket = api("POST", "/api/v1/tickets", {
        "title": "E2E Drucker", "group": "Support", "customer_id": "guess:kunde@e2e-extern.example.net",
        "article": {"subject": "E2E Drucker", "body": "Papierstau im 2. OG", "type": "note", "internal": False}},
        expect=201)
    print(f"OK Ticket {ticket['number']} per API angelegt (id {ticket['id']})")
    types = api("GET", "/api/v1/time_accounting/types")
    remote = next((t for t in types if t["name"] == "Fernwartung"), None)
    if not remote:
        fail(f"Tätigkeit Fernwartung fehlt: {[t['name'] for t in types]}")
    entry = api("POST", f"/api/v1/tickets/{ticket['id']}/time_accountings",
                {"time_unit": "25", "type_id": remote["id"]}, expect=201)
    print(f"OK Zeiteintrag {entry['id']}: {entry['time_unit']} min Fernwartung")
    now = datetime.datetime.now()
    rows = api("GET", f"/api/v1/time_accounting/log/by_ticket/{now.year}/{now.month}")
    hit = [r for r in rows if (r.get("ticket") or {}).get("id") == ticket["id"]]
    if not hit or float(hit[0].get("time_unit", 0)) != 25.0:
        fail(f"Auswertung by_ticket ohne den Eintrag: {str(rows)[:300]}")
    rows = api("GET", f"/api/v1/time_accounting/log/by_customer/{now.year}/{now.month}")
    if not any("kunde@e2e-extern.example.net" in json.dumps(r) for r in rows):
        fail(f"Auswertung by_customer ohne den Kunden: {str(rows)[:300]}")
    status, headers, data = Browser().request(
        "GET", url(f"/api/v1/time_accounting/log/by_customer/{now.year}/{now.month}?download=true"),
        headers=api_headers())
    if status != 200 or not data.startswith(b"PK") or "spreadsheet" not in headers.get("content-type", ""):
        fail(f"XLSX-Export: HTTP {status} {headers.get('content-type')} {data[:20]!r}")
    print(f"OK Auswertung je Ticket und Kunde (JSON) und XLSX-Export ({len(data)} Bytes)")


def step_portal():
    """Kundenportal: Kundenkonto mit Passwort (vom Agenten angelegt), Anmeldung, eigenes Ticket, fremde nicht sichtbar."""
    email_addr = f"portal-{secrets.token_hex(4)}@e2e-extern.example.net"
    password = "Portal-" + secrets.token_urlsafe(12)
    api("POST", "/api/v1/users", {"firstname": "Portal", "lastname": "Kundin", "email": email_addr,
                                  "login": email_addr, "password": password, "roles": ["Customer"]}, expect=201)
    browser = Browser()
    _, headers, _ = browser.request("GET", url("/api/v1/signshow"))
    status, _, data = browser.request("POST", url("/api/v1/signin"),
                                      {"username": email_addr, "password": password, "fingerprint": "e2e-portal"},
                                      {"X-CSRF-Token": headers.get("csrf-token", "")})
    if status not in (200, 201):
        fail(f"Anmeldung im Kundenportal: HTTP {status} {data[:200]!r}")
    _, headers, _ = browser.request("GET", url("/api/v1/signshow"))
    csrf = {"X-CSRF-Token": headers.get("csrf-token", "")}
    ticket = browser.json("POST", url("/api/v1/tickets"), {
        "title": "Portal-Anfrage", "group": "Support",
        "article": {"subject": "Portal-Anfrage", "body": "Bitte melden", "type": "web", "internal": False}},
        expect=201, headers=csrf)
    status, _, data = browser.request("GET", url("/api/v1/tickets?expand=true"), headers=csrf)
    tickets = json.loads(data) if status == 200 else []
    titles = {t.get("title") for t in tickets}
    if "Portal-Anfrage" not in titles or "E2E Drucker" in titles:
        fail(f"Portal sieht falsche Tickets: {sorted(titles)}")
    print(f"OK Kundenportal ({ADDR}): Kundin angemeldet, Ticket {ticket['number']} angelegt, sieht nur eigene Tickets")


def imap_box(box, password):
    class Imap(imaplib.IMAP4_SSL):
        def _create_socket(self, timeout):
            return self.ssl_context.wrap_socket(imaplib.IMAP4._create_socket(self, timeout),
                                                server_hostname=box["imap_host"])
    conn = Imap("127.0.0.1", box["imap_port"], ssl_context=ssl.create_default_context(cafile=ROOT_PEM))
    conn.login(box["address"], password)
    return conn


def find_ticket(word):
    """Ticket mit word im Titel unter den neuesten 50 (ohne Suchindex; die Suche
    fand das Mail-Ticket im E2E nicht, obwohl Zammad es angelegt hatte)."""
    tickets = api("GET", "/api/v1/tickets?per_page=50&page=1&sort_by=id&order_by=desc")
    return next((t for t in tickets if word in (t.get("title") or "")), None)


def step_mail(word):
    """Mail von außen (Port 25) an das Dienstpostfach; Zammad holt sie per IMAP und legt ein Ticket an."""
    box = json.loads(Path("/etc/havora/helpdesk-sync.json").read_text())["mailbox"]
    if not box:
        fail("kein Dienstpostfach in /etc/havora/helpdesk-sync.json")
    password = json.loads(Path("/var/lib/havora/secrets/helpdesk_mailbox.json").read_text())["password"]
    m = email.message.EmailMessage()
    m["From"] = "Kundin <kundin@e2e-extern.example.net>"
    m["To"] = box["address"]
    m["Subject"] = f"Anfrage {word}"
    m["Message-ID"] = f"<{secrets.token_hex(8)}@e2e-extern.example.net>"
    m["Date"] = email.utils.formatdate(localtime=True)
    m.set_content(f"Bitte um Rückruf wegen {word}.\n")
    # Wie der dms-E2E: Port 25 vom Server selbst (Stalwart nimmt die Mail für support@ an)
    s = smtplib.SMTP(os.environ.get("MAIL_ADDR", "127.0.0.1"), 25, local_hostname="mx.e2e-extern.example.net",
                     timeout=60)
    s._host = host("mail")
    s.starttls(context=ssl.create_default_context(cafile=ROOT_PEM))
    s.send_message(m)
    s.quit()
    print(f"OK Mail an {box['address']} eingeliefert (Port 25)")
    t0 = time.time()
    moved = False
    while time.time() - t0 < 300:
        ticket = find_ticket(word)
        if ticket:
            articles = api("GET", f"/api/v1/ticket_articles/by_ticket/{ticket['id']}")
            sender = articles[0].get("from", "") if articles else ""
            print(f"OK Ticket {ticket['number']} aus der Mail ({sender}), Gruppe {ticket.get('group_id')}"
                  f"{', aus dem Spamordner verschoben' if moved else ''}")
            print(f"MESSUNG Mail bis Ticket: {time.time() - t0:.0f} s")
            return
        # Im Testnetz stuft Stalwart fremde Absender oft als Spam ein; Zammad
        # holt nur den Posteingang. Wie ein Agent in den Posteingang schieben
        conn = imap_box(box, password)
        try:
            typ, _ = conn.select('"Junk Mail"')
            if typ == "OK":
                typ, data = conn.search(None, "SUBJECT", f'"{word}"')
                ids = data[0].split() if typ == "OK" and data and data[0] else []
                for i in ids:
                    conn.copy(i, "INBOX")
                    conn.store(i, "+FLAGS", "\\Deleted")
                    moved = True
                if ids:
                    conn.expunge()
        finally:
            conn.logout()
        time.sleep(10)
    conn = imap_box(box, password)
    try:
        typ, folders = conn.list()
        seen = []
        for f in folders or []:
            name = f.decode().rsplit(' "/" ', 1)[-1].strip('"')
            typ, data = conn.select(f'"{name}"', readonly=True)
            seen.append(f"{name}: {data[0].decode() if typ == 'OK' else typ}")
    finally:
        conn.logout()
    channel = rails("""
c = Channel.where(area: 'Email::Account').first
puts [c&.status_in, c&.last_log_in.to_s[0, 200]].inspect
""")
    fail(f"kein Ticket zur Mail {word!r} nach 300 s; Ordner: {'; '.join(seen)}; Kanal: {channel}")


def step_reply(word):
    """Antwort des Agenten an die Kundin geht über das Dienstpostfach raus (Artikel ohne Fehler)."""
    ticket = find_ticket(word)
    if not ticket:
        fail(f"Ticket {word!r} fehlt")
    article = api("POST", "/api/v1/ticket_articles", {
        "ticket_id": ticket["id"], "to": "kundin@e2e-extern.example.net", "subject": f"Re: Anfrage {word}",
        "body": "Wir rufen zurück.", "type": "email", "internal": False, "sender": "Agent"}, expect=201)
    for _ in range(30):
        a = api("GET", f"/api/v1/ticket_articles/{article['id']}")
        state = (a.get("preferences") or {}).get("delivery_status")
        if state == "success":
            print(f"OK Antwort per Mail verschickt (von {a.get('from')})")
            return
        if state == "fail":
            fail(f"Versand gescheitert: {(a.get('preferences') or {}).get('delivery_status_message')}")
        time.sleep(5)
    fail("Versandstatus der Antwort nach 150 s unbekannt")


def step_assets():
    """Startseite wie ein Browser: alle /assets/-Dateien daraus mit 200, /cable mit 101 (Upgrade über Caddy)."""
    browser = Browser()
    status, _, data = browser.request("GET", url("/"), headers={"Accept": "text/html"})
    if status != 200:
        fail(f"Startseite: HTTP {status}")
    paths = sorted(set(re.findall(r"""["'](/assets/[^"'?#]+)""", data.decode(errors="replace"))))
    if not any(p.endswith(".js") for p in paths) or not any(p.endswith(".css") for p in paths):
        fail(f"Startseite ohne JS/CSS unter /assets/: {paths}")
    for path in paths:
        status, headers, body = browser.request("GET", url(path), headers={"Accept": "*/*"})
        if status != 200 or not body:
            fail(f"GET {path}: HTTP {status} ({len(body)} Bytes), Oberfläche bliebe bei „Loading…“")
    print(f"OK {len(paths)} Dateien aus der Startseite unter /assets/ mit HTTP 200")
    # ActionCable (GraphQL-Subscriptions) über Caddy; /ws gibt es nicht
    # (websocket_backend ajax, Long-Polling über /api/v1/message_*)
    conn = Connection(host("helpdesk"), 443, timeout=30, context=browser.context)
    conn.request("GET", "/cable", headers={
        "Connection": "Upgrade", "Upgrade": "websocket", "Sec-WebSocket-Version": "13",
        "Sec-WebSocket-Key": base64.b64encode(secrets.token_bytes(16)).decode(),
        "Origin": f"https://{host('helpdesk')}"})
    status = conn.getresponse().status
    conn.close()
    if status != 101:
        fail(f"GET /cable (WebSocket-Upgrade): HTTP {status}, erwartet 101")
    print("OK /cable: WebSocket-Upgrade über havora-proxy (101)")


def step_reach(expect):
    status, _, _ = Browser().request("GET", url("/"))
    if str(status) != expect:
        fail(f"https://{host('helpdesk')}/ von {ADDR}: HTTP {status}, erwartet {expect}")
    print(f"OK https://{host('helpdesk')}/ von {ADDR}: HTTP {status}")


def main():
    steps = {
        "token": step_token,
        "settings": step_settings,
        "role": step_role,
        "sso": step_sso,
        "denied": step_denied,
        "password-login": step_password_login,
        "ticket-api": step_ticket_api,
        "portal": step_portal,
        "mail": step_mail,
        "reply": step_reply,
        "reach": step_reach,
        "assets": step_assets,
    }
    if len(sys.argv) < 2 or sys.argv[1] not in steps:
        fail(f"Schritt fehlt: {', '.join(steps)}")
    steps[sys.argv[1]](*sys.argv[2:])


if __name__ == "__main__":
    main()
