#!/bin/sh
# Eingabe für tests/vm/run-e2e.sh zusammenstellen. Nur git, kein Bau: Der
# Laptop baut nichts (Vorgabe Thorsten 2026-11-11); das Paket baut
# tests/vm/bau.sh auf dem Testhost (pvebuild) aus src-havora-helpdesk.tar.
# Alle anderen Pakete kommen auf dem Testserver aus havora-testing (apt).
#
# Aufruf: eingabe.sh <arbeitsbereich> <ziel>
#   <arbeitsbereich>: Verzeichnis mit freehold-proxy, -identity, -crowdsec,
#     -mail und -vm (Git-Repos)
#   REF (Standard origin/main): Stand der Testdateien
set -eu
ws=$(cd "$1" && pwd)
mkdir -p "$2"
out=$(cd "$2" && pwd)
here=$(cd "$(dirname "$0")" && pwd)
repo=$(cd "$here/../.." && pwd)
ref=${REF:-origin/main}
rm -f "$out"/*.deb "$out/staende.txt" "$out/src-havora-helpdesk.tar"
git -C "$repo" archive --format=tar -o "$out/src-havora-helpdesk.tar" HEAD
echo "havora-helpdesk $(git -C "$repo" rev-parse --short HEAD) (Paket, gebaut mit bau.sh)" >>"$out/staende.txt"

# take <repo> <pfad im repo> [<zielname>]
take() {
	git -C "$ws/freehold-$1" show "$ref:$2" >"$out/${3:-$(basename "$2")}"
}
take proxy tests/vm/checks.sh proxy-checks.sh
take proxy tests/vm/backend.py
take identity tests/vm/identity-e2e.py
take identity tests/vm/smtp-sink.py
take crowdsec upstream/apt-source.sh crowdsec-apt-source.sh
take crowdsec share/keyrings/havora-thirdparty.asc
take mail tests/vm/mail-e2e.py
take mail tests/vm/e2e-extra.sh
take vm proxmox/sut-prepare.sh
take vm proxmox/bashclub-os-sut.sh
take vm proxmox/s1/crowdsec-checks.sh
take vm proxmox/minimal/checks.sh
take vm proxmox/full/quelle.sh
take vm proxmox/full/full-checks.sh
for r in proxy identity crowdsec mail vm; do
	echo "freehold-$r $(git -C "$ws/freehold-$r" rev-parse --short "$ref") (Testdateien)" >>"$out/staende.txt"
done
cp "$here/havora.yaml" "$here/helpdesk-e2e.py" "$here/images.sh" "$out/"
ls "$out"
cat "$out/staende.txt"
