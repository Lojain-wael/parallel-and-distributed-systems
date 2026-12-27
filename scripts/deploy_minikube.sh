#!/usr/bin/env bash
# Build the images locally, load them into Minikube and deploy everything.
set -euo pipefail
cd "$(dirname "$0")/.."
REG=ghcr.io/lojain-wael/parallel-and-distributed-systems
TAG=${TAG:-local}
minikube status >/dev/null 2>&1 || minikube start --cpus=4 --memory=6g
for s in auth metadata storage registry replication; do
  docker build -t "$REG/$s:$TAG" -f "services/$s/Dockerfile" .
  minikube image load "$REG/$s:$TAG"
done
kubectl kustomize k8s | sed -E "s#(image: $REG/[a-z]+):latest#\1:$TAG#" | kubectl apply -f -
for d in auth metadata registry replication; do kubectl -n dfs rollout status "deploy/$d" --timeout=300s; done
kubectl -n dfs rollout status statefulset/storage --timeout=300s
echo "Deployed. Run scripts/port_forward.sh, then python scripts/smoke_test.py"
