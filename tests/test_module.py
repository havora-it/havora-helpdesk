"""Modul helpdesk: Vertrag, Schema, Templates, Quadlets, Status und Abgleich.

Rendert wie havora-core (Jinja2, StrictUndefined, Globals hostname, secret,
database, smtp, smtp_local, ldap_account, visibility, exposure), aber mit
Stubs statt des Pakets. Den Modulvertrag gegen das echte havora-core prüft
die CI mit havora module lint.
"""
import configparser
import copy
import json
import os
import re
import socketserver
import subprocess
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import jinja2
import jsonschema
import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
MODULE = ROOT / "module"
META = yaml.safe_load((MODULE / "module.yaml").read_text())
SCHEMA = json.loads((MODULE / "schema.json").read_text())
RELAY = {"local": True, "host": "mail.muster.de", "port": 4587, "encryption": "starttls",
         "username": "havora-smtp-helpdesk@muster.de", "password": 'Pw"0rd: #x',
         "sender": "Helpdesk <helpdesk@muster.de>"}
QUADLETS = sorted((MODULE / "quadlet").glob("*.container"))


def defaults(schema, value=None):
    value = {} if value is None else copy.deepcopy(value)
    for key, sub in schema.get("properties", {}).items():
        if key not in value and "default" in sub:
            value[key] = copy.deepcopy(sub["default"])
        if isinstance(value.get(key), dict) and "properties" in sub:
            value[key] = defaults(sub, value[key])
    return value


def config(helpdesk=None, mail=True):
    cfg = {
        "customer": {"id": "muster", "name": "Muster GmbH", "timezone": "Europe/Berlin"},
        "domain": {"primary": "muster.de", "hostnames": {}},
        "identity": {"realm": "AD.MUSTER.DE"},
        "users": [{"username": "chef", "admin": True}, {"username": "azubi"}],
        "helpdesk": defaults(SCHEMA["properties"]["helpdesk"], helpdesk or {}),
    }
    if mail:
        cfg["mail"] = {}
    return cfg


# OU der Dienstkonten wie havora-core directory.OUS (ab 0.165.0)
SERVICE_OUS = {"legacy": "OU=Havora-System", "havora": "OU=Service Accounts,OU=System,OU=Havora"}


def render(path, cfg, exposures=None, relay=RELAY, layout="legacy"):
    exposures = exposures or {}
    env = jinja2.Environment(undefined=jinja2.StrictUndefined, keep_trailing_newline=True)
    env.globals.update(
        config=cfg,
        hostname=lambda label: f"{label}.{cfg['domain']['primary']}",
        secret=lambda name: f'secret-{name}/"\'',
        database=lambda: {"name": "helpdesk", "user": "helpdesk", "port": 5432, "password": "Pw: 'x\" #1"},
        smtp=lambda name=None: relay,
        smtp_local=lambda: bool(relay and relay["local"]),
        ldap_account=lambda name=None: {
            "user": "havora-ldap-helpdesk", "dn": "CN=havora-ldap-helpdesk,OU=Havora-System,DC=ad,DC=muster,DC=de",
            "base_dn": "DC=ad,DC=muster,DC=de", "host": "dc.ad.muster.de", "port": 636,
            "password": "ldap-Pw\"1"},
        exposure=lambda key: exposures.get(key, "internal"),
        visibility=lambda label: "public" if "public" in exposures.values() else "internal",
        home="/srv/hv/helpdesk",
        # Nachbau von directory_ou() (havora-core >= 0.165.0)
        directory_ou=lambda role, lay=None: {"service_accounts": SERVICE_OUS[lay or layout]}[role]
        + ",DC=ad,DC=muster,DC=de",
    )
    return env.from_string(path.read_text()).render()


def setup_json(cfg=None, relay=RELAY):
    return json.loads(render(MODULE / "templates/setup.json.j2", cfg or config(), relay=relay))


def test_schema_defaults_valid():
    jsonschema.Draft202012Validator.check_schema(SCHEMA)
    cfg = config()
    jsonschema.validate({"helpdesk": cfg["helpdesk"]}, SCHEMA)
    hd = cfg["helpdesk"]
    assert hd["access"] == {"agent_groups": ["havora-helpdesk-agents"], "admin_groups": ["havora-helpdesk-admins"]}
    # Kundenportal an (Muss-Kriterium), erreichbar wie die Oberfläche (Standard intern)
    assert hd["portal"] == {"enabled": True, "signup": False} and hd["form"] == {"enabled": False}
    assert hd["time_accounting"]["enabled"] is True and hd["mail"]["address"] == "support"


def test_module_contract():
    assert META["name"] == "helpdesk" and META["package"] == "havora-helpdesk"
    assert META["tier"] == "optional" and META["user"] == "hv-helpdesk"
    assert {"db", "identity", "proxy"} <= set(META["requires"])
    assert META["databases"] == ["helpdesk"]
    assert "hostnames" not in META and "internal_hostnames" not in META
    web, form = META["exposure"]
    assert (web["id"], web["class"], web["default"]) == ("web", "optional", "internal")
    assert web["needs"] == ["identity.sso"]
    assert (form["id"], form["class"], form["default"]) == ("form", "optional", "internal")
    assert form["when"] == "config.helpdesk.form.enabled"
    for entry in (web, form):
        assert entry["hostnames"] == ["helpdesk"]
        for key in ("label", "reason", "if_internal"):
            assert entry[key]["de"]
    (client,) = META["oidc_clients"]
    # Zammad: nur öffentlicher Client mit PKCE, kein Secret
    assert client["public"] is True and "require_pkce" not in client
    assert client["redirect_uris"] == ["https://{{ hostname('helpdesk') }}/auth/openid_connect/callback"]
    assert client["allowed_groups"] == "config.helpdesk.access.agent_groups + config.helpdesk.access.admin_groups"
    assert META["ldap_accounts"] == [{"name": "helpdesk"}]
    assert META["enable"] == ["havora-helpdesk-rundir.service", "havora-helpdesk-sync.timer"]
    names = {Path(q["file"]).stem for q in META["quadlets"]}
    assert set(META["healthchecks"]) <= names
    assert {p.stem for p in QUADLETS} | {"havora-helpdesk"} == names


def test_setup_json():
    s = setup_json()
    assert s["fqdn"] == "helpdesk.muster.de" and s["organization"] == "Muster GmbH"
    assert s["websocket"] is False and s["locale"] == "de-de" and s["timezone"] == "Europe/Berlin"
    assert s["monitoring_token"] == 'secret-helpdesk_monitoring/"\''
    assert s["oidc"] == {"display_name": "Havora-Anmeldung", "identifier": "helpdesk",
                         "issuer": "https://sso.muster.de"}
    ldap = s["ldap"]
    # LDAPS über die von Podman veröffentlichte Adresse 127.0.0.1:10636 des Hosts
    assert (ldap["host"], ldap["port"]) == ("dc.ad.muster.de", 10636)
    assert ldap["bind_pw"] == 'ldap-Pw"1' and ldap["base_dn"] == "DC=ad,DC=muster,DC=de"
    assert ldap["agent_groups"] == ["havora-helpdesk-agents"]
    n = s["notification"]
    assert n["sender"] == "Helpdesk <helpdesk@muster.de>"
    assert n["smtp"] == {"host": "mail.muster.de", "port": 4587, "ssl_verify": True, "enable_starttls_auto": True,
                         "user": "havora-smtp-helpdesk@muster.de", "password": 'Pw"0rd: #x'}
    assert s["time_accounting"] == {"enabled": True, "unit": "minute",
                                    "types": ["Support", "Fernwartung", "Vor Ort", "Telefon"]}
    assert s["portal"] == {"enabled": True, "signup": False} and s["groups"] == ["Support"]
    assert s["calendar"]["business_hours"]["sat"]["active"] is False


def test_setup_json_relay_variants():
    assert setup_json(relay=None)["notification"] is None
    tls = dict(RELAY, local=False, host="smtp.example.org", port=465, encryption="tls", username=None, password=None)
    smtp = setup_json(relay=tls)["notification"]["smtp"]
    assert smtp == {"host": "smtp.example.org", "port": 465, "ssl_verify": True, "ssl": True}


def env_lines(text):
    return dict(line.split("=", 1) for line in text.splitlines() if line and not line.startswith("#"))


def test_zammad_env():
    env = env_lines(render(MODULE / "templates/zammad.env.j2", config()))
    assert env["POSTGRESQL_HOST"] == "169.254.1.3" and env["POSTGRESQL_PORT"] == "5432"
    # Zammad kodiert das Passwort selbst (URI.encode_uri_component)
    assert env["POSTGRESQL_PASS"] == "Pw: 'x\" #1" and env["POSTGRESQL_DB_CREATE"] == "false"
    pw = urllib.parse.quote('secret-helpdesk_valkey/"\'', safe="")
    assert env["REDIS_URL"] == f"unix://:{pw}@/run/havora-helpdesk/valkey.sock"
    assert env["MEMCACHE_SERVERS"] == "/run/havora-helpdesk/memcached.sock"
    assert env["ELASTICSEARCH_ENABLED"] == "false"
    assert env["SSL_CERT_FILE"] == "/etc/havora/tls/ca-bundle.pem"


def test_valkey_conf_socket_only():
    lines = render(MODULE / "templates/valkey.conf.j2", config()).splitlines()
    assert "port 0" in lines and "unixsocket /run/havora-helpdesk/valkey.sock" in lines
    # Passwörter von havora sind alphanumerisch; tojson setzt sie in Anführungszeichen
    assert any(line.startswith('requirepass "secret-helpdesk_valkey') for line in lines)


def test_sync_json():
    s = json.loads(render(MODULE / "templates/sync.json.j2", config()))
    assert "admins" not in s        # Startmitglieder: havora-identity (directory)
    assert s["mailbox"] == {"address": "support@muster.de", "account": "havora-support",
                            "account_ou": "OU=Havora-System", "name": "Muster GmbH Support",
                            "imap_host": "mail.muster.de", "imap_port": 4993, "smtp_host": "mail.muster.de",
                            "smtp_port": 4587}
    assert json.loads(render(MODULE / "templates/sync.json.j2", config(mail=False)))["mailbox"] is None
    off = config({"mail": {"enabled": False}})
    assert json.loads(render(MODULE / "templates/sync.json.j2", off))["mailbox"] is None
    new = json.loads(render(MODULE / "templates/sync.json.j2", config(), layout="havora"))
    assert new["mailbox"]["account_ou"] == "OU=Service Accounts,OU=System,OU=Havora"


def test_directory_groups():
    """AD-Gruppen nur deklariert (ADR 0052), havora-identity legt sie an."""
    groups = META["directory"]["groups"]
    assert [g["name"]["config"] for g in groups] == ["helpdesk.access.admin_groups", "helpdesk.access.agent_groups"]
    assert [g["initial_members"] for g in groups] == ["admins", "none"]
    cfg = config()
    for g in groups:
        assert g["kind"] == "access" and g["description"].startswith("Havora: ")
        assert cfg["helpdesk"]["access"][g["name"]["config"].rsplit(".", 1)[1]]
    text = (MODULE / "bin/sync").read_text()
    assert "group add" not in text and "addmembers" not in text


def caddy(exposures):
    return render(MODULE / "templates/proxy.caddy.j2", config({"form": {"enabled": True}}), exposures)


def test_caddy_internal_default():
    text = caddy({})
    assert "helpdesk.muster.de {" in text and "import havora-internal" in text
    assert "reverse_proxy unix//run/havora-proxy/helpdesk/zammad.sock" in text
    for h in ("Remote-User", "X-Forwarded-User", "Forwarded", "X-Forwarded-Scheme", "X-Forwarded-Ssl"):
        assert f"request_header -{h}\n" in text
    assert "import havora-only-internal" not in text and "127.0.0.1" not in text


def test_caddy_web_public():
    text = caddy({"helpdesk.web": "public", "helpdesk.form": "internal"})
    assert "import havora-public" in text and "import havora-only-internal" not in text


def test_caddy_only_form_public():
    text = caddy({"helpdesk.web": "internal", "helpdesk.form": "public"})
    assert "import havora-public" in text
    assert "@helpdesk_form path /api/v1/form_config /api/v1/form_submit /assets/form/*" in text
    # alles andere bleibt intern
    rest = text.split("@helpdesk_form", 1)[1]
    assert rest.count("import havora-only-internal") == 1


def quadlet(path, relay=RELAY, cfg=None):
    text = render(path, cfg or config(), relay=relay)
    q = configparser.ConfigParser(strict=False, interpolation=None)
    q.optionxform = str
    q.read_string(text)
    return text, q


@pytest.mark.parametrize("path", QUADLETS, ids=lambda p: p.stem)
def test_quadlet_rules(path):
    text, q = quadlet(path)
    c, s = q["Container"], q["Service"]
    assert c["ContainerName"] == path.stem and c["Pod"] == "havora-helpdesk.pod"
    assert c["Image"].startswith("registry.havora-it.de/havora-helpdesk/")
    assert c["ReadOnly"] == "true" and c["DropCapability"] == "all" and c["NoNewPrivileges"] == "true"
    assert c["User"] == "0:0" and c["LogDriver"] == "journald"
    assert "PublishPort" not in c and "Network" not in c
    assert s["MemoryHigh"] and s["MemoryMax"]
    if s.get("Type") == "oneshot":
        assert "Notify" not in c and "AutoUpdate" not in c
    else:
        assert c["Notify"] == "healthy" and c["HealthOnFailure"] == "kill" and c["HealthCmd"]
        assert c["AutoUpdate"] == "registry"
        assert s["Restart"] == "on-failure" and s["RestartSec"] == "10s"
    if "zammad" in c["Image"]:
        assert c["Image"] == "registry.havora-it.de/havora-helpdesk/zammad:7.3"
        assert "Volume=%h/storage:/opt/zammad/storage" in text and "EnvironmentFile=%h/zammad.env" in text


def test_rails_socket_and_order():
    text, q = quadlet(MODULE / "quadlet/havora-helpdesk-rails.container")
    assert "Volume=/run/havora-proxy/helpdesk:/run/havora-helpdesk-web" in text
    assert q["Container"]["Exec"].startswith("bundle exec puma -b unix:///run/havora-helpdesk-web/zammad.sock")
    assert q["Unit"]["Requires"] == "havora-helpdesk-init.service"
    assert "ExecStartPre=rm -f /run/havora-proxy/helpdesk/zammad.sock" in text
    # Ohne nginx liefert Puma public/assets selbst aus (sonst „Loading…“)
    assert "Environment=RAILS_SERVE_STATIC_FILES=true" in text
    _, init = quadlet(MODULE / "quadlet/havora-helpdesk-init.container")
    assert init["Unit"]["PartOf"] == "havora-helpdesk-rails.service"
    assert "db:migrate" in init["Container"]["Exec"] and "--no-seed" not in init["Container"]["Exec"]
    _, conf = quadlet(MODULE / "quadlet/havora-helpdesk-config.container")
    assert "--no-seed" in conf["Container"]["Exec"] and conf["Unit"]["After"] == "havora-helpdesk-init.service"
    _, sched = quadlet(MODULE / "quadlet/havora-helpdesk-scheduler.container")
    assert json.loads(sched["Container"]["HealthCmd"]) == ["/havora/health-scheduler"]


def test_pod_hosts():
    text = render(MODULE / "quadlet/havora-helpdesk.pod", config())
    assert "Network=pasta:--map-host-loopback,169.254.1.3" in text
    assert "AddHost=sso.muster.de:169.254.1.3" in text and "AddHost=dc.ad.muster.de:169.254.1.3" in text
    assert "AddHost=mail.muster.de:169.254.1.3" in text
    for name in ("images.zammad.com", "geo.zammad.com", "nominatim.openstreetmap.org"):
        assert f"AddHost={name}:127.0.0.1" in text
    assert "PublishPort" not in text
    # Pod bleibt, wenn alle Container zugleich neu starten (Quadlet: stop)
    assert re.findall(r"^PodmanArgs=(.*)$", text, re.MULTILINE) == ["--share=net --exit-policy=continue"]
    assert "AddHost=mail." not in render(MODULE / "quadlet/havora-helpdesk.pod", config(mail=False))


def test_setup_rb_disables_outbound():
    text = (MODULE / "lib/setup.rb").read_text()
    for name in ("image_backend", "geo_ip_backend", "geo_location_backend", "geo_calendar_backend"):
        assert name in text
    # Adapter vor dem Seed abgeschaltet, Seed-Kundin entfernt, kein AD-Passwort-Login
    assert text.index("ApplicationLib::ClassMethods.prepend") < text.index("Rails.application.load_seed")
    assert "nicole.braun@zammad.org" in text and "set('auth_ldap', {}, result)" in text


def test_tmpfiles_socket_dir():
    line = (ROOT / "share/tmpfiles/havora-helpdesk.conf").read_text().strip().splitlines()[-1]
    assert line.split() == ["d", "/run/havora-proxy/helpdesk", "0750", "hv-helpdesk", "hv-proxy", "-"]


def test_testing_only_marker():
    control = (ROOT / "debian/control").read_text()
    assert "\nXB-Havora-Channel: testing\n" in control


# --- bin/status --------------------------------------------------------------

class _Health(BaseHTTPRequestHandler):
    answer = {}
    token = None

    def do_GET(self):
        path, _, query = self.path.partition("?")
        assert path == "/api/v1/monitoring/health_check"
        _Health.token = urllib.parse.parse_qs(query)["token"][0]
        body = json.dumps(self.answer).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class _UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


@pytest.fixture
def sock(tmp_path):
    path = tmp_path / "zammad.sock"
    srv = _UnixServer(str(path), _Health)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield path
    srv.shutdown()
    srv.server_close()


def status(tmp_path, sock_path, unit="active", outbound=None, sync=None):
    home = tmp_path / "home"
    (home / "state").mkdir(parents=True, exist_ok=True)
    (home / "setup.json").write_text(json.dumps({"monitoring_token": "tok&1"}))
    (home / "state/setup-result.json").write_text(json.dumps({"outbound": outbound or {"image_backend": ""}}))
    state = tmp_path / "state.json"
    if sync is not None:
        state.write_text(json.dumps(sync))
    env = dict(os.environ, HAVORA_HELPDESK_SOCKET=str(sock_path), HAVORA_HELPDESK_UNIT_STATE=unit,
               HAVORA_HELPDESK_HOME=str(home), HAVORA_HELPDESK_STATE=str(state))
    done = subprocess.run([str(MODULE / "bin/status")], env=env, capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def test_status_ok(tmp_path, sock):
    _Health.answer = {"healthy": True, "issues": []}
    out = status(tmp_path, sock, sync={"ldap_import": {"finished": True}})
    assert out.startswith('0 "Helpdesk" - Zammad läuft') and "Testmodul" in out
    assert _Health.token == "tok&1"


def test_status_unhealthy(tmp_path, sock):
    _Health.answer = {"healthy": False, "issues": ["Channel: Email::Account in fehlerhaft"]}
    assert status(tmp_path, sock, sync={}).startswith("2 ")


def test_status_outbound(tmp_path, sock):
    _Health.answer = {"healthy": True, "issues": []}
    out = status(tmp_path, sock, outbound={"image_backend": "Service::Image::Zammad"}, sync={})
    assert out.startswith("2 ") and "image_backend" in out


def test_status_sync_problems(tmp_path, sock):
    _Health.answer = {"healthy": True, "issues": []}
    assert status(tmp_path, sock).startswith("1 ")      # noch kein Abgleich
    assert status(tmp_path, sock, sync={"error": "kaputt"}).startswith("1 ")
    assert status(tmp_path, sock, sync={"ldap_import": {"error": "bind"}}).startswith("1 ")


def test_status_not_active(tmp_path, sock):
    assert status(tmp_path, sock, unit="failed").startswith("2 ")


def test_status_unreachable(tmp_path):
    assert status(tmp_path, tmp_path / "fehlt.sock", sync={}).startswith("2 ")


# --- bin/sync ----------------------------------------------------------------

CORE = os.environ.get("HAVORA_CORE_SRC")


@pytest.mark.skipif(not CORE, reason="HAVORA_CORE_SRC (freehold-core, havora.safefs) fehlt")
def test_sync_groups_mailbox_and_apply(tmp_path):
    log = tmp_path / "calls.log"
    samba = tmp_path / "samba"
    samba.write_text(f"""#!/bin/sh
echo "$*" >> {log}
case "$1 $2 $3" in
  "samba-tool group show")
    [ -e {tmp_path}/grp-"$4" ] || exit 1
    echo "dn: CN=$4,OU=Groups,OU=Havora,DC=ad,DC=muster,DC=de" ;;
  "samba-tool user show") [ "$4" = chef ] || exit 1 ;;
esac
""")
    mail = tmp_path / "mail"
    mail.write_text(f"#!/bin/sh\necho \"$*\" >> {log}\necho '  Passwort: geraete-pw'\n")
    home = tmp_path / "home"
    (home / "state").mkdir(parents=True)
    systemctl = tmp_path / "systemctl"
    systemctl.write_text(f"#!/bin/sh\necho \"systemctl $*\" >> {log}\n"
                         f"echo '{{\"ldap_import\": {{\"finished\": true}}, \"changed\": [\"ldap_source\"]}}' "
                         f"> {home}/state/setup-result.json\n")
    for f in (samba, mail, systemctl):
        f.chmod(0o755)
    ca = tmp_path / "ca.pem"
    ca.write_text("-----BEGIN CERTIFICATE-----\nDC\n-----END CERTIFICATE-----\n")
    conf = tmp_path / "sync.json"
    conf.write_text(render(MODULE / "templates/sync.json.j2", config()))
    env = dict(os.environ, HAVORA_CORE_LIB=CORE, HAVORA_SAMBA_EXEC=str(samba), HAVORA_MAIL_CLI=str(mail),
               HAVORA_HELPDESK_HOME=str(home), HAVORA_HELPDESK_STATE_DIR=str(tmp_path / "state"),
               HAVORA_HELPDESK_MAILBOX=str(tmp_path / "secrets/mailbox.json"), HAVORA_HELPDESK_SAMBA_CA=str(ca),
               HAVORA_HELPDESK_SYSTEMCTL=str(systemctl), HAVORA_HELPDESK_OWNER=f"{os.getuid()}:{os.getgid()}")

    def run():
        done = subprocess.run([sys.executable, str(MODULE / "bin/sync"), "--config", str(conf)], env=env,
                              capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout.strip().splitlines()[-1])

    # Gruppen fehlen noch (havora-identity legt sie an): Lauf scheitert, nichts angelegt
    done = subprocess.run([sys.executable, str(MODULE / "bin/sync"), "--config", str(conf)], env=env,
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 1 and "havora-helpdesk-agents, havora-helpdesk-admins" in done.stderr
    assert "fehlt noch" in json.loads((tmp_path / "state/state.json").read_text())["error"]
    for name in ("havora-helpdesk-agents", "havora-helpdesk-admins"):
        (tmp_path / f"grp-{name}").touch()
    log.write_text("")
    first = run()
    assert "groups_created" not in first and "admins_added" not in first
    assert first["applied"] is True and first["ldap_import"] == {"finished": True}
    spec = json.loads((home / "sync.json").read_text())
    assert spec["group_dns"] == {
        "havora-helpdesk-agents": "CN=havora-helpdesk-agents,OU=Groups,OU=Havora,DC=ad,DC=muster,DC=de",
        "havora-helpdesk-admins": "CN=havora-helpdesk-admins,OU=Groups,OU=Havora,DC=ad,DC=muster,DC=de"}
    assert spec["mailbox"]["password"] == "geraete-pw" and spec["mailbox"]["imap_port"] == 4993
    assert oct((home / "sync.json").stat().st_mode & 0o777) == "0o600"
    assert "CA des DC" in (home / "tls/ca-bundle.pem").read_text()
    calls = log.read_text()
    assert ("samba-tool user add havora-support --random-password --mail-address support@muster.de "
            "--given-name Helpdesk --userou=OU=Havora-System") in calls
    assert "group add" not in calls and "addmembers" not in calls
    assert "device-password support@muster.de" in calls
    assert calls.count("restart havora-helpdesk-config.service") == 1


def test_mail_required():
    """Pflicht-Mail (Entscheidung 2026-12-05): havora-core sperrt bzw. warnt, kein eigener Hinweis mehr."""
    assert META["smtp"]["required"] is True
    assert not [n for n in META.get("notices", []) if n["path"] == "smtp"]
