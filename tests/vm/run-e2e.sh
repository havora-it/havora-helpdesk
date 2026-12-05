#!/bin/sh
# Befehle für die Gegenseite werden bewusst lokal zusammengesetzt
# shellcheck disable=SC2029,SC2086
# E2E havora-helpdesk auf dem Proxmox der Sandbox (als root dort): frische VM
# mit bashclub OS aus der ISO, Minimalausstattung plus postgres, valkey und
# mail; Pakete aus havora-testing (apt über den apt-Cache), dazu die
# gebauten aus <eingabe>. Geprüft: Grundausstattung in einem apply, dann
# „havora module enable helpdesk“, healthy, Socket statt Port, keine
# Verbindung nach außen (nft-Zähler für hv-helpdesk), Settings, Agenten-
# und Admin-Rolle aus AD-Gruppen (LDAP-Import gegen Samba), Anmeldung per
# SSO mit TOTP, Nicht-Mitglied abgewiesen, kein AD-Passwort-Login, Ticket
# per API und per Mail, Antwort per Mail, Zeiteintrag und Auswertung,
# intern 200/extern 403, Status, Idempotenz, Speicher. Danach VM löschen.
#
# Aufruf: run-e2e.sh <eingabe> [--keep]
#   VMID, IP, MAC, PORT: Test-VM und Port des Antwortdatei-Servers
#   IMAGES=override: Images aus registry.havora-it.de/helpdesk-e2e/…
set -u
input=$(cd "$1" && pwd)
keep=${2:-}
vmid=${VMID:?}
ip=${IP:?}
mac=${MAC:?}
infra=10.91.0.20
domain=e2e.example.org
havora_apt=${HAVORA_APT:-http://192.168.221.6:8080/pulp/content/havora/testing}
apt_proxy=${APT_PROXY:-http://10.91.0.20:3142}
packages="havora-host havora-firewall havora-crowdsec havora-identity havora-proxy havora-vault havora-antivirus havora-postgres havora-valkey havora-mail"
failed=0
out=/tmp/e2e-helpdesk-$vmid
: >"$out-messung.txt"
ssh_opts="-o BatchMode=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR -o ConnectTimeout=5"
sut() { timeout 900 ssh $ssh_opts "root@$ip" "cd /; $*"; }
sut_long() { timeout 3600 ssh $ssh_opts "root@$ip" "cd /; $*"; }
infra() { timeout 300 ssh $ssh_opts "debian@$infra" "$@"; }
check() {
	name=$1
	shift
	if "$@" >"$out-check.txt" 2>&1; then
		echo "OK     $name"
		grep '^OK ' "$out-check.txt" | sed 's/^OK /       /'
	else
		echo "FEHLER $name"
		sed 's/^/       /' "$out-check.txt" | tail -15
		failed=$((failed + 1))
	fi
	grep '^MESSUNG ' "$out-check.txt" | sed 's/^MESSUNG //' >>"$out-messung.txt"
}
wait_sut() {
	sleep 15
	for _ in $(seq 60); do sut true 2>/dev/null && return 0; sleep 5; done
	return 1
}
mc() { sut "E2E_DOMAIN=$domain bash /root/e2e/checks.sh $*"; }
pc() { sut "E2E_DOMAIN=$domain bash /root/e2e/proxy-checks.sh $*"; }
fc() { sut "bash /root/e2e/full-checks.sh $*"; }
id_e2e() { sut "python3 /root/identity-e2e.py $*"; }
mail_loc() { sut "MAIL_ADDR=127.0.0.1 python3 /root/mail-e2e.py $*"; }
hd_loc() { sut "HELPDESK_ADDR=127.0.0.1 python3 /root/helpdesk-e2e.py $*"; }
hd_lan() { sut "ip netns exec lan env HELPDESK_ADDR=172.31.99.1 python3 /root/helpdesk-e2e.py $*"; }
hd_ext() { sut "ip netns exec extern env HELPDESK_ADDR=192.0.2.1 python3 /root/helpdesk-e2e.py $*"; }
idempotent() { sut "havora apply -n | grep -qx 'Keine Änderungen.'"; }
now() { sut "date +%s"; }
if [ "${IMAGES:-}" = override ]; then
	status_ok() { fc status "'Havora Wiederherstellung'" "'Havora Signaturprüfung'" "'Havora Mail DNS'" "$@"; }
else
	status_ok() { fc status "'Havora Wiederherstellung'" "'Havora Mail DNS'" "$@"; }
fi
memory() { fc memory "'$1'"; }
user_unit() { echo "systemctl --user -M hv-helpdesk@ $*"; }

echo "== VM $vmid ($ip) mit bashclub OS aus der ISO (${MEMORY:-16384} MiB RAM)"
MEMORY=${MEMORY:-16384} DISK=${DISK:-16} PORT=${PORT:?} sh "$input/bashclub-os-sut.sh" "$vmid" "$ip" "$mac" ||
	{ echo "Installation gescheitert"; exit 1; }
wait_sut || { echo "Testserver nicht erreichbar"; exit 1; }

thp=$(infra "sudo tang-show-keys" | head -1)
disk=$(sut "ls /dev/disk/by-id/ | grep -m1 'drive-scsi1$'")
sut "mkdir -p /root/e2e"
scp $ssh_opts -q "$input"/* "root@$ip:/root/e2e/"
sut "cd /root/e2e && cp crowdsec-apt-source.sh havora-thirdparty.asc identity-e2e.py smtp-sink.py mail-e2e.py helpdesk-e2e.py /root/"
sut "cat /root/e2e/staende.txt" | sed 's/^/       Stand: /'
check "Installer-Ersatz (rpool/hv, Tang, Test-Registry)" sut "sh /root/e2e/sut-prepare.sh /dev/disk/by-id/$disk http://$infra $thp $infra"
check "Paketquellen: havora-testing ($havora_apt), apt.bashclub.org testing" sut "APT_PROXY=$apt_proxy sh /root/e2e/quelle.sh $havora_apt"
check "Testnetz: Pebble, Knot, Namespaces extern und lan" mc testnetz
check "Testnetz: DNSSEC für $domain (Knot)" sut "E2E_DOMAIN=$domain bash /root/e2e/e2e-extra.sh testnetz2"
sut "sed 's/__TANG_THP__/$thp/' /root/e2e/havora.yaml >/root/havora.yaml"
check "Antwortdatei mit Wurzel der ACME-CA" mc antwortdatei
debs=$(cd "$input" && for f in ./*.deb; do basename "$f" _all.deb; done | xargs)
check "Pakete aus havora-testing und gebaute ($debs)" \
	sut_long "DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=300 install -qq -y $packages /root/e2e/*.deb"
sut "dpkg-query -W 'havora-*' podman" | sed 's/^/       Stand: /'
check "Test-Images havora-helpdesk/* (${IMAGES:-veröffentlicht})" sut "sh /root/e2e/images.sh ${IMAGES:-}"
[ "$failed" -eq 0 ] || { echo "== Abbruch: Aufbau gescheitert ($failed Fehler)"; exit 1; }

echo "== Grundausstattung in einem apply"
check "havora apply (ohne helpdesk)" sut_long "havora apply >/root/apply.txt 2>&1; rc=\$?; grep -v '^  ' /root/apply.txt | tail -6; test \$rc = 0"
check "Alle Container healthy (≤ 10 min)" fc wait-healthy "$(now)" 600
check "Zertifikat *.$domain von der ACME-CA" pc zertifikat
check "Wurzel der Test-CA im Host, Dienste neu gestartet, certsync" sut "cp /root/e2e-acme-root.pem /usr/local/share/ca-certificates/e2e-acme.crt && update-ca-certificates >/dev/null && systemctl --user -M hv-identity@ restart havora-identity-authelia.service && havora-mail certsync && test ! -e /srv/hv/mail/tls/placeholder"
check "Alle Container healthy nach dem Neustart" fc wait-healthy "$(now)" 600
mc smtp >/dev/null 2>&1
check "Mail: Soll-Records per RFC 2136 in Knot (Testaufbau)" mail_loc dns-publish "$domain"
check "Speicher vor dem Helpdesk" memory "vor helpdesk"

echo "== Mitschnitt neuer Verbindungen nach außen (mit UID im Log)"
# hv-helpdesk gibt es erst mit enable: alle Nicht-root-Prozesse loggen (UID
# im Log), ausgewertet wird am Ende nur die UID von hv-helpdesk. Nicht nach
# außen: Loopback, Sandbox (Registry, apt-Cache), WireGuard, Testnetze
check "nft-Tabelle e2e_egress (Log mit UID)" sut "nft -f - <<'NFT'
table inet e2e_egress {
	chain output {
		type filter hook output priority 0; policy accept;
		meta skuid != 0 ip daddr != { 127.0.0.0/8, 10.91.0.0/24, 10.77.0.0/24, 172.31.99.0/24, 192.0.2.0/24, 169.254.0.0/16 } ct state new log prefix \"e2e-out \" flags skuid
		meta skuid != 0 ip6 daddr != { ::1, 2001:db8:e2e::/64, fe80::/10 } ct state new log prefix \"e2e-out6 \" flags skuid
	}
}
NFT
nft list table inet e2e_egress | grep -c 'log prefix' | grep -qx 2"

echo "== havora module enable helpdesk"
t0=$(date +%s)
check "havora module enable helpdesk (ein Lauf mit apply)" sut_long "havora module enable helpdesk >/root/enable.txt 2>&1; rc=\$?; grep -v '^  ' /root/enable.txt | tail -8; test \$rc = 0"
echo "MESSUNG Dauer von module enable helpdesk (mit Image ~1 GB): $(($(date +%s) - t0)) s" >>"$out-messung.txt"
check "Alle Container healthy (≤ 15 min)" fc wait-healthy "$(now)" 900
# Diagnose (kein Prüfschritt): Zustand und Journal der Helpdesk-Units
sut "for u in pod valkey memcached init config rails scheduler; do n=havora-helpdesk-\$u.service; [ \$u = pod ] && n=havora-helpdesk-pod.service; printf '%s %s\\n' \$n \"\$(systemctl --user -M hv-helpdesk@ is-active \$n)\"; done; journalctl -q --no-pager _UID=\$(id -u hv-helpdesk) -u havora-helpdesk-scheduler.service --user-unit havora-helpdesk-scheduler.service -n 40 | cut -c1-220; journalctl -q --no-pager -t helpdesk-scheduler -n 30 | cut -c1-220" 2>&1 | sed 's/^/       Diagnose: /'
check "Init und Seed: setup-result ohne Abrufe nach außen" sut "python3 -c 'import json; r=json.load(open(\"/srv/hv/helpdesk/state/setup-result.json\")); assert not any(r[\"outbound\"].values()), r; print(\"OK\", r[\"outbound\"])'"
check "Datasets helpdesk, helpdesk/storage (1M); Dateien 0600 hv-helpdesk" sut "zfs get -H -o value recordsize rpool/hv/helpdesk/storage | grep -qx 1M && for f in zammad.env setup.json valkey.conf; do test \"\$(stat -c '%a %U' /srv/hv/helpdesk/\$f)\" = '600 hv-helpdesk' || exit 1; done"
check "Socket /run/havora-proxy/helpdesk/zammad.sock (0750 hv-helpdesk:hv-proxy, Socket 666), kein Port 3000/6042/6379/11211" sut "test \"\$(stat -c '%a %U %G' /run/havora-proxy/helpdesk)\" = '750 hv-helpdesk hv-proxy' && test -S /run/havora-proxy/helpdesk/zammad.sock && test \"\$(stat -c '%a' /run/havora-proxy/helpdesk/zammad.sock)\" = 666 && ! ss -Htln | awk '{print \$4}' | grep -qE ':(3000|6042|11211)\$'"
check "Socket: nobody abgewiesen, Caddy (hv-proxy) erreicht Zammad" sut "p='import socket,sys; s=socket.socket(socket.AF_UNIX); s.connect(sys.argv[1])'; ! runuser -u nobody -- python3 -c \"\$p\" /run/havora-proxy/helpdesk/zammad.sock 2>/dev/null && runuser -u hv-proxy -- python3 -c \"\$p\" /run/havora-proxy/helpdesk/zammad.sock"
check "Valkey und Memcached nur im Laufzeitverzeichnis von hv-helpdesk (0700)" sut "d=/run/user/\$(id -u hv-helpdesk)/havora-helpdesk; test -S \$d/valkey.sock && test -S \$d/memcached.sock && test \"\$(stat -c '%a' /run/user/\$(id -u hv-helpdesk))\" = 700"
check "OIDC-Client helpdesk in Authelia: öffentlich mit PKCE, nur die Helpdesk-Gruppen" sut "python3 -c 'import yaml,sys; c=yaml.safe_load(open(sys.argv[1]))[\"identity_providers\"][\"oidc\"][\"clients\"]; t=[x for x in c if x[\"client_id\"]==\"helpdesk\"][0]; assert t[\"public\"] and t.get(\"require_pkce\", True) and t.get(\"pkce_challenge_method\", \"S256\") == \"S256\", t; print(\"OK\", t[\"authorization_policy\"])' /srv/hv/identity/authelia/configuration.yml"
check "Scheduler-Healthcheck (Alter des letzten Job-Laufs)" sut "u=\$(id -u hv-helpdesk); $(user_unit is-active havora-helpdesk-scheduler.service) && runuser -u hv-helpdesk -- env XDG_RUNTIME_DIR=/run/user/\$u DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/\$u/bus podman inspect -f '{{.State.Health.Status}}' havora-helpdesk-scheduler | tee /dev/stderr | grep -qx healthy && echo 'OK Scheduler healthy (lib/health-scheduler)'"
check "Abgleich: AD-Gruppen, Dienstkonto havora-support, Geräte-Passwort, LDAP-Import" sut "systemctl start havora-helpdesk-sync.service; journalctl -q -u havora-helpdesk-sync.service -n 3 --no-pager | tail -2; samba-tool group show havora-helpdesk-agents >/dev/null && samba-tool group show havora-helpdesk-admins >/dev/null && samba-tool user show havora-support | grep -q 'mail: support@$domain' && test \"\$(stat -c '%a %U' /var/lib/havora/secrets/helpdesk_mailbox.json)\" = '600 root' && python3 -c 'import json; s=json.load(open(\"/var/lib/havora-helpdesk/state.json\")); assert not s.get(\"error\") and s[\"ldap_import\"] and not s[\"ldap_import\"].get(\"error\"), s; print(\"OK\", s[\"ldap_import\"])'"
check "API-Token für den Prüf-Admin (Rails-Runner)" hd_loc token
check "Settings (Abrufe aus, SSO, kein Passwort-/LDAP-Login, Zeiterfassung)" hd_loc settings

echo "== Rollen aus AD-Gruppen und Anmeldung per SSO"
check "AD-Nutzer e2e-anna, e2e-bert, mit Mailadresse" id_e2e users
# Authelia startet nach dem neuen OIDC-Client neu (Socket kurz weg): erst warten
check "Alle Container healthy vor den SSO-Schritten" fc wait-healthy "$(now)" 600
check "TOTP für e2e-anna (Code per Mail an den Test-SMTP)" sh -c "ssh $ssh_opts root@$ip 'python3 /root/identity-e2e.py totp' || { sleep 30; ssh $ssh_opts root@$ip 'python3 /root/identity-e2e.py totp'; }"
check "TOTP für e2e-bert" sh -c "ssh $ssh_opts root@$ip 'python3 /root/identity-e2e.py totp-bert' || { sleep 30; ssh $ssh_opts root@$ip 'python3 /root/identity-e2e.py totp-bert'; }"
check "e2e-anna in havora-helpdesk-agents, Abgleich mit LDAP-Import" sut "samba-tool group addmembers havora-helpdesk-agents e2e-anna && systemctl start havora-helpdesk-sync.service; HAVORA_CORE_LIB=/usr/share/havora-core /usr/share/havora/modules/helpdesk/bin/sync --force | tail -1"
check "e2e-anna: Rolle Agent aus der AD-Gruppe" hd_loc role e2e-anna Agent
check "admin.test (Admin der Antwortdatei): Admin und Agent" hd_loc role admin.test Admin,Agent
check "e2e-bert (keine Gruppe): kein Konto in Zammad" hd_loc role e2e-bert -
check "e2e-anna: Anmeldung per SSO (PKCE), Konto aus dem AD" hd_loc sso e2e-anna Agent
check "e2e-bert: abgewiesen" hd_loc denied e2e-bert
check "Kein Login mit AD-Passwort (Basic, Sitzung)" hd_loc password-login e2e-anna

echo "== Tickets, Mail und Zeiterfassung"
check "Ticket per API, Zeiteintrag, Auswertung JSON und XLSX" hd_loc ticket-api
check "Kundenportal (Standard an, intern): Kundin mit Passwort, eigenes Ticket, nur eigene sichtbar" hd_loc portal
check "Ticket per Mail an support@ (Abruf per IMAP)" hd_loc mail "Rueckruf$(date +%s)"
sut "journalctl -q --no-pager -t helpdesk-scheduler -n 400 | grep -iE 'imap|fetch|mail|error|unable' | grep -v 'no message' | tail -15 | cut -c1-220; journalctl -q --no-pager -t stalwart -n 300 | grep -iE 'support@|deliver|reject|spam' | tail -8 | cut -c1-220" 2>&1 | sed 's/^/       Diagnose: /'
word="Antwort$(date +%s)"
check "Antwort per Mail aus dem Dienstpostfach" sut "HELPDESK_ADDR=127.0.0.1 python3 /root/helpdesk-e2e.py mail $word >/dev/null && HELPDESK_ADDR=127.0.0.1 python3 /root/helpdesk-e2e.py reply $word"

echo "== Erreichbarkeit (exposure helpdesk.web, Standard intern)"
sut "ip netns exec lan curl -sk -m 10 -o /dev/null -w 'lan sso %{http_code}\\n' --resolve sso.$domain:443:172.31.99.1 https://sso.$domain/; ip netns exec lan curl -sk -m 10 -o /dev/null -w 'lan helpdesk %{http_code}\\n' --resolve helpdesk.$domain:443:172.31.99.1 https://helpdesk.$domain/" 2>&1 | sed 's/^/       Diagnose: /'
sut "ip netns exec lan ip -4 -br addr; ip netns exec lan ip -4 route; nft list ruleset | grep -c '172.31.99'" 2>&1 | sed 's/^/       Diagnose: /'
# Kein Prüfschritt aus dem Namespace lan: e2e-extra.sh testnetz2 (havora-mail)
# setzt ihn auf 192.168.77.0/24 um (Diagnose oben); intern gilt der Server
# selbst (Prüfung unten), extern der Namespace extern
check "Vom Server selbst: HTTP 200" hd_loc reach 200
check "Oberfläche: Assets aus der Startseite (200), /cable (101)" hd_loc assets
check "Von außen (192.0.2.0/24): HTTP 403" hd_ext reach 403

echo "== Keine Verbindungen nach außen, Status, Idempotenz, Speicher"
check "Keine neue Verbindung von hv-helpdesk nach außen (Log mit UID)" sut "u=\$(id -u hv-helpdesk); journalctl -k -q --no-pager -g 'e2e-out' >/root/egress.txt; echo \"Zeilen gesamt: \$(wc -l </root/egress.txt), andere UIDs: \$(grep -v \"UID=\$u \" /root/egress.txt | grep -o 'UID=[0-9]*' | sort | uniq -c | tr '\\n' ' ')\"; grep \"UID=\$u \" /root/egress.txt | tail -5; ! grep -q \"UID=\$u \" /root/egress.txt && echo 'OK keine Verbindung von hv-helpdesk außer zu Loopback, Sandbox-Registry und Testnetzen'"
check "Status: Havora Helpdesk OK" sut "/usr/lib/check_mk_agent/local/havora | grep '\"Havora Helpdesk\"' | tee /dev/stderr | grep -q '^0 '"
check "Status ohne WARN/CRIT (außer Wiederherstellung${IMAGES:+, Signaturprüfung bei override})" status_ok
check "Idempotenz: apply -n leer" idempotent
check "Idempotenz: config erneut, setup ohne Änderung" sut "$(user_unit restart havora-helpdesk-config.service) && python3 -c 'import json; r=json.load(open(\"/srv/hv/helpdesk/state/setup-result.json\")); assert r[\"changed\"] == [], r[\"changed\"]; print(\"OK setup.rb ohne Änderung\")'"
check "Speicher nach den Prüfungen" memory "nach helpdesk"
sut "for u in valkey memcached rails scheduler init config; do printf '%s ' \$u; $(user_unit show -P MemoryPeak havora-helpdesk-\$u.service); done" | sed 's/^/       MemoryPeak: /'

sut "cat /root/speicher.tsv" >"$out-speicher.tsv" 2>/dev/null
if [ "$keep" != --keep ]; then
	qm stop "$vmid" >/dev/null 2>&1
	qm destroy "$vmid" --purge >/dev/null
	echo "== VM $vmid gelöscht"
fi
echo "== Messwerte"
sed 's/^/       /' "$out-messung.txt"
grep -E 'helpdesk|gesamt|vor|nach' "$out-speicher.tsv" 2>/dev/null | sed 's/^/       Speicher: /'
echo "== Ergebnis: $failed Fehler"
[ "$failed" -eq 0 ]
