#!/bin/sh
# Auf dem Testhost (pvebuild, root): havora-helpdesk aus
# <eingabe>/src-havora-helpdesk.tar in debian:trixie bauen und das Paket
# nach <eingabe> legen; dazu die Images aus images.yaml-Digests unsigniert
# in die Test-Registry (IMAGES=override in run-e2e.sh). Begrenzt mit
# timeout; der Bau-Container wird entfernt.
#
# Aufruf: bau.sh <eingabe> [registry]   (registry Standard 10.91.0.20)
set -eu
in=$(cd "$1" && pwd)
registry=${2:-10.91.0.20}
work=$(mktemp -d)
trap 'rm -rf "${work:?}"' EXIT
mkdir -p "$work/src" "$work/out"
tar -x -C "$work/src" -f "$in/src-havora-helpdesk.tar"
timeout 1200 podman run --rm --name helpdesk-bau --memory 2g --pids-limit 500 --security-opt label=disable \
	-v "$work/src:/src:ro" -v "$work/out:/out" docker.io/library/debian:trixie sh -c '
	set -e
	apt-get update -qq >/dev/null
	DEBIAN_FRONTEND=noninteractive apt-get install -qq -y --no-install-recommends build-essential debhelper fakeroot >/dev/null
	cp -a /src /b && cd /b && dpkg-buildpackage -us -uc -b >/tmp/bau.log 2>&1 || { tail -20 /tmp/bau.log; exit 1; }; cp ../*.deb /out/'
cp "$work/out"/*.deb "$in/"
# Images: unverändert per Digest (wie freehold-images), Ziel helpdesk-e2e/…
copy() {
	timeout 1800 skopeo copy -q --all --dest-tls-verify=false "docker://$1" "docker://$registry/helpdesk-e2e/$2"
	echo "$2 <- $1"
}
copy ghcr.io/zammad/zammad@sha256:c3e5395961cbefbd626f852711078a351cd5adb27f57669e8a5fa0e7c7859f95 havora-helpdesk/zammad:7.2
copy docker.io/valkey/valkey@sha256:3add1a336a920ea54770a001ab6feb3da5fceea96a40373a3a2cd469b815f0b7 havora-helpdesk/valkey:9.1
copy docker.io/library/memcached@sha256:a395a1bcf5e0e2b0fa4a0142e12b4e24a2320ba4b7c6ffa8655a1a86e8f29dee havora-helpdesk/memcached:1.6
ls "$in"/*.deb
