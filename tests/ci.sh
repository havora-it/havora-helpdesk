#!/bin/sh
# Lint, Tests, Paketbau und Installationstest in Debian (als root, verändert
# das System: nur in einem Wegwerf-Container). Aufruf aus
# tests/run-in-container.sh (podman) oder direkt im CI-Container.
# $1: Quellverzeichnis (Standard: dieses Repo)
set -eu
src=$(cd "${1:-$(dirname "$0")/..}" && pwd)
apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -qq -y --no-install-recommends \
	build-essential shellcheck pyflakes3 gitleaks python3-pytest python3-jinja2 python3-jsonschema \
	python3-yaml debhelper devscripts lintian fakeroot ruby perl git ca-certificates >/dev/null
cp -a "$src" /build && cd /build
# havora.safefs aus havora-core für bin/sync (Tests); ohne Klon aus HAVORA_CORE_SRC
if [ -z "${HAVORA_CORE_SRC:-}" ] && [ -n "${TOKEN:-}" ]; then
	auth=$(printf 'ci:%s' "$TOKEN" | base64 -w0)
	git -c http.extraHeader="Authorization: Basic $auth" clone -q --depth 1 -b main \
		https://code.bashclub.org/freehold-office/freehold-core.git /tmp/freehold-core
	HAVORA_CORE_SRC=/tmp/freehold-core
fi
export HAVORA_CORE_SRC
sh tests/lint.sh
# Ruby- und Perl-Dateien nur auf Syntax (Rails läuft erst im Image)
ruby -c module/lib/setup.rb
perl -c module/lib/health-memcached
python3 -m pytest -q -p no:cacheprovider tests
dpkg-buildpackage -us -uc -b >/dev/null
lintian --fail-on error,warning ../havora-helpdesk_*.deb
# Nur havora-testing: das Feld muss im Binärpaket stehen (freehold-ci publish)
test "$(dpkg-deb -f ../havora-helpdesk_*.deb Havora-Channel)" = testing
# Platzhalter für die Abhängigkeiten (eigene Repos) und podman (der
# Installationstest startet keinen Container); Version aus debian/control
for p in havora-core havora-identity havora-host havora-postgres havora-proxy podman; do
	v=$(sed -n "s/.*$p (>= \([^)]*\)).*/\1/p" debian/control | head -n1)
	mkdir -p /tmp/$p/DEBIAN
	printf "Package: %s\nVersion: %s\nArchitecture: all\nMaintainer: Test <test@example.org>\nDescription: Platzhalter\n" $p "${v:-0.0.0}" > /tmp/$p/DEBIAN/control
	dpkg-deb -b /tmp/$p /tmp/$p.deb >/dev/null
done
DEBIAN_FRONTEND=noninteractive apt-get install -qq -y /tmp/havora-core.deb /tmp/havora-identity.deb /tmp/havora-host.deb \
	/tmp/havora-postgres.deb /tmp/havora-proxy.deb /tmp/podman.deb >/dev/null
DEBIAN_FRONTEND=noninteractive apt-get install -qq -y ../havora-helpdesk_*.deb >/dev/null
for f in module.yaml schema.json quadlet/havora-helpdesk.pod quadlet/havora-helpdesk-rails.container \
	quadlet/havora-helpdesk-scheduler.container quadlet/havora-helpdesk-init.container \
	quadlet/havora-helpdesk-config.container quadlet/havora-helpdesk-valkey.container \
	quadlet/havora-helpdesk-memcached.container templates/setup.json.j2 templates/zammad.env.j2 \
	templates/valkey.conf.j2 templates/sync.json.j2 templates/proxy.caddy.j2 lib/setup.rb; do
	test -f "/usr/share/havora/modules/helpdesk/$f"
done
for f in bin/status bin/sync lib/prepare lib/health-scheduler lib/health-memcached; do
	test -x "/usr/share/havora/modules/helpdesk/$f"
done
test -f /usr/lib/tmpfiles.d/havora-helpdesk.conf
test -f /usr/lib/systemd/system/havora-helpdesk-rundir.service
test -f /usr/lib/systemd/system/havora-helpdesk-sync.timer
echo "Installationstest OK"
