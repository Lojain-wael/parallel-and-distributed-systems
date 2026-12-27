#!/usr/bin/env bash
# Guided final demonstration against Minikube. Press Enter between steps.
set -euo pipefail
cd "$(dirname "$0")/.."
K="kubectl -n dfs"
TOKEN_HDR="X-Internal-Token: demo-internal-token-change-me"
AUTH=http://localhost:8001 META=http://localhost:8002 REG=http://localhost:8003
step() { echo; echo "=== $* ==="; read -r -p "[Enter] "; }
json() { python3 -m json.tool; }
field() { python3 -c "import sys,json; print(json.load(sys.stdin)['data']['$1'])"; }

bash scripts/port_forward.sh
step "Cluster: 2 replicas per service, 3 storage pods with a PVC each"
$K get pods,pvc

step "Register and upload a 5 MB file"
TOKEN=$(curl -s -X POST $AUTH/auth/register -H 'Content-Type: application/json' \
  -d "{\"name\":\"Demo\",\"email\":\"demo$RANDOM@mail.com\",\"password\":\"Strong123\"}" | field token)
AH="Authorization: Bearer $TOKEN"
head -c 5242880 /dev/urandom > /tmp/demo.bin
ID=$(curl -s -X POST $META/files -H "$AH" -F file=@/tmp/demo.bin | tee /dev/stderr | field file_id)

step "Chunk distribution across the 3 nodes"
curl -s $META/files/$ID -H "$AH" | json

step "Node failure: remove storage-2"
# Deleting the pod alone is not enough: the StatefulSet recreates it before the 15 s timeout.
$K scale statefulset storage --replicas=2
sleep 25
curl -s $REG/nodes | json

step "Auto re-replication: every chunk is back on 2 healthy nodes"
curl -s http://localhost:8004/replication/tasks -H "$TOKEN_HDR" | json
curl -s $META/files/$ID -H "$AH" | json
curl -s $META/files/$ID/download -H "$AH" -o /tmp/demo.out && cmp /tmp/demo.bin /tmp/demo.out && echo "download OK"

step "Restore storage-2"
$K scale statefulset storage --replicas=3
$K rollout status statefulset/storage
bash scripts/port_forward.sh

load() {
  for _ in $(seq 1 "$1"); do
    curl -s -o /dev/null -w "%{http_code} %{time_total}s\n" $META/files/$ID/download -H "$AH"
  done
}

step "Metrics spike: open Grafana http://localhost:3000 (dashboard 'Distributed File Storage')"
load 100

step "Chaos: 2 s latency on storage-0"
curl -s -X POST http://localhost:8010/chaos/latency -H "$TOKEN_HDR" -H 'Content-Type: application/json' -d '{"latency_ms":2000}' | json
load 15

step "Chaos: 50% error rate on storage-0 (downloads fall back to the other replica)"
curl -s -X POST http://localhost:8010/chaos/error-rate -H "$TOKEN_HDR" -H 'Content-Type: application/json' -d '{"error_rate":0.5}' | json
load 30

step "Clear chaos"
for p in 8010 8011 8012; do curl -s -X DELETE http://localhost:$p/chaos -H "$TOKEN_HDR"; echo; done

step "Auto restart: kill the process inside one auth pod"
POD=$($K get pod -l app=auth -o name | head -1)
$K exec "$POD" -- python -c "import os, signal; os.kill(1, signal.SIGTERM)"
sleep 10; $K get pods -l app=auth

step "Readiness blocks traffic: stop the auth database"
$K scale deploy auth-db --replicas=0
sleep 20; $K get pods -l app=auth; $K get endpoints auth
$K scale deploy auth-db --replicas=1
$K rollout status deploy/auth-db; sleep 15; $K get endpoints auth

step "Horizontal scaling: metadata 2 -> 4 -> 2"
$K scale deploy metadata --replicas=4
$K rollout status deploy/metadata; $K get pods -l app=metadata
$K scale deploy metadata --replicas=2
echo "Demo complete. Show the CI run in the GitHub Actions tab."
