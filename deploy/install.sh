#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
: "${MANAGEMENT_NODE:?Set MANAGEMENT_NODE to the K3s server node name}"
: "${CONTROL_IMAGE:?Set CONTROL_IMAGE to a pullable image reference}"
: "${CPU_WORKER_IMAGE:?Set CPU_WORKER_IMAGE to a pullable image reference}"
: "${GPU_WORKER_IMAGE:=}"

case "$CONTROL_IMAGE" in
  *[!a-zA-Z0-9._/:@-]*) printf '%s\n' "Invalid CONTROL_IMAGE"; exit 1 ;;
esac
kubectl get node "$MANAGEMENT_NODE" >/dev/null
management=$(kubectl get nodes -l ngds/role=management -o jsonpath='{range .items[*]}{.metadata.name}{" "}{end}')
if [[ -n "$management" && "$management" != "$MANAGEMENT_NODE " ]]; then
  printf '%s\n' "The cluster already has a different or additional management node."
  exit 1
fi
kubectl label node "$MANAGEMENT_NODE" ngds/role=management --overwrite
kubectl create namespace ngds --dry-run=client -o yaml | kubectl apply -f -

helm upgrade --install kubeflow-trainer oci://ghcr.io/kubeflow/charts/kubeflow-trainer \
  --version 2.4.0 --namespace kubeflow-system --create-namespace --wait --timeout 8m \
  --set-string 'manager.nodeSelector.ngds/role=management' \
  --set-string 'jobset.controller.nodeSelector.ngds/role=management' \
  --set-string 'runtimes.installer.nodeSelector.ngds/role=management' \
  --set runtimes.torchDistributed.enabled=true
kubectl get clustertrainingruntime torch-distributed >/dev/null

helm upgrade --install ngds-nfs nfs-server-provisioner \
  --repo https://kubernetes-sigs.github.io/nfs-ganesha-server-and-external-provisioner/ \
  --version 1.8.0 --namespace ngds --values deploy/k3s/nfs-values.yaml --wait --timeout 5m

if ! kubectl -n ngds get secret grafana-admin >/dev/null 2>&1; then
  : "${GRAFANA_ADMIN_PASSWORD:?Set GRAFANA_ADMIN_PASSWORD for the initial install}"
  printf '%s' "$GRAFANA_ADMIN_PASSWORD" |
    kubectl -n ngds create secret generic grafana-admin --from-file=password=/dev/stdin
fi

kubectl -n ngds create configmap platform-settings --dry-run=client -o yaml \
  --from-literal=CONTROL_IMAGE="$CONTROL_IMAGE" \
  --from-literal=CPU_WORKER_IMAGE="$CPU_WORKER_IMAGE" \
  --from-literal=GPU_WORKER_IMAGE="$GPU_WORKER_IMAGE" \
  --from-literal=PROMETHEUS_URL=http://prometheus:9090 | kubectl apply -f -
kubectl -n ngds create configmap prometheus-config --dry-run=client -o yaml \
  --from-file=deploy/k3s/prometheus.yaml | kubectl apply -f -
kubectl -n ngds create configmap grafana-plugin --dry-run=client -o yaml \
  --from-file=deploy/grafana/module.js --from-file=deploy/grafana/plugin.json \
  --from-file=deploy/grafana/icon.svg | kubectl apply -f -
kubectl -n ngds create configmap grafana-provisioning --dry-run=client -o yaml \
  --from-file=deploy/grafana/datasource.yaml --from-file=deploy/grafana/dashboards.yaml \
  --from-file=deploy/grafana/apps.yaml | kubectl apply -f -
kubectl -n ngds create configmap grafana-dashboard --dry-run=client -o yaml \
  --from-file=deploy/grafana/dashboard.json | kubectl apply -f -

kubectl -n ngds apply -f deploy/k3s/access.yaml -f deploy/k3s/storage.yaml -f deploy/k3s/monitoring.yaml
sed "s|ngds-control:install|$CONTROL_IMAGE|" deploy/k3s/platform.yaml | kubectl -n ngds apply -f -
if [ -n "$GPU_WORKER_IMAGE" ]; then
  sed "s|ngds-gpu-exporter:install|$GPU_WORKER_IMAGE|" deploy/k3s/gpu-exporter.yaml | kubectl -n ngds apply -f -
fi
kubectl -n ngds rollout restart deployment/operations deployment/grafana deployment/prometheus
for deployment in operations grafana prometheus; do
  kubectl -n ngds rollout status "deployment/$deployment" --timeout=5m
done
