#!/usr/bin/env bash
# Forward the cluster services to localhost. Safe to re-run; it replaces old forwards.
set -euo pipefail
pkill -f "kubectl -n dfs port-forward" 2>/dev/null || true
for pair in auth:8001:8000 metadata:8002:8000 registry:8003:8000 replication:8004:8000 \
            prometheus:9090:9090 grafana:3000:3000; do
  IFS=: read -r svc local remote <<<"$pair"
  kubectl -n dfs port-forward "svc/$svc" "$local:$remote" >/dev/null 2>&1 &
done
for i in 0 1 2; do
  kubectl -n dfs port-forward "pod/storage-$i" "801$i:8000" >/dev/null 2>&1 &
done
sleep 5
