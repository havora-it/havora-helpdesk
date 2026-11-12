#!/bin/sh
# VM-E2E havora-helpdesk auf pvebuild: VMID 9486 (Bereich 9486–9490), eine
# Test-VM über die gemeinsame Sperre, Pool ≤ 75 %, Abbruch bei 90 %
# (pve-run.sh aus dem tasks-E2E, VM wird immer gelöscht).
# Aufruf auf pvebuild: sh /root/helpdesk-e2e/start.sh [lauf]
set -u
cd /root/helpdesk-e2e || exit 1
lauf=${1:-helpdesk}
VMID=9486 IP=10.91.0.246 MAC=52:54:00:91:04:86 PORT=8486 IMAGES=override timeout 36000 sh pve-run.sh "$lauf"
echo "fertig $(date +%H:%M)" >"/root/helpdesk-e2e/$lauf-fertig.txt"
