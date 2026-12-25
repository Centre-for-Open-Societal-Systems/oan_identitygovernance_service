#!/usr/bin/env bash
# =============================================================================
#  deploy-helm-uat.sh — install the released identity governance service on UAT (ATI
#  oan-cluster) via Helm. Run by an operator who can reach that cluster, from a
#  checkout of main, after the UAT release pull request in oan-helm is merged.
#
#  Version: environments/ati/oan-identitygovernance-service.chart in oan-helm ("<version> <sha256>").
#  Values:  helm/environments/uat/oan-identitygovernance-service.yaml in this repository.
#
#  Helm on this machine:  KUBECONFIG=<oan-cluster kubeconfig> bash ci/deploy-helm-uat.sh
#  Helm on a control-plane node (REMOTE runs a command there):
#    REMOTE="ssh <cp-node>" \
#    HELM="ssh <cp-node> sudo helm --kubeconfig /etc/rancher/rke2/rke2.yaml" \
#    KUBECTL="ssh <cp-node> sudo /var/lib/rancher/rke2/bin/kubectl --kubeconfig /etc/rancher/rke2/rke2.yaml" \
#      bash ci/deploy-helm-uat.sh
#  DRY=1: server-side dry run, nothing is applied.
# =============================================================================
set -euo pipefail

HELM="${HELM:-helm}"
KUBECTL="${KUBECTL:-kubectl}"
HELM_RELEASE="${HELM_RELEASE:-identitygovernance}"
HELM_NAMESPACE="${HELM_NAMESPACE:-identitygovernance}"
CHART=oan-identitygovernance-service
OAN_HELM="${OAN_HELM_RAW:-https://raw.githubusercontent.com/Centre-for-Open-Societal-Systems/oan-helm/main}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
VALUES_FILE="${ROOT}/helm/environments/uat/oan-identitygovernance-service.yaml"
WORK="$(mktemp -d)"
trap 'rm -rf "${WORK}"' EXIT
die() { echo "FAIL: $*" >&2; exit 1; }

curl -fsSL --retry 3 -o "${WORK}/release" "${OAN_HELM}/environments/ati/${CHART}.chart" \
  || die "no UAT release file in oan-helm (environments/ati/${CHART}.chart)"
read -r VERSION SHA256 < "${WORK}/release" || true
[ -n "${VERSION:-}" ] && [ -n "${SHA256:-}" ] || die "the UAT release file must be '<version> <sha256>'"
CHART_TGZ="${WORK}/${CHART}-${VERSION}.tgz"
curl -fsSL --retry 3 -o "${CHART_TGZ}" "${OAN_HELM}/repository/staging/${CHART}-${VERSION}.tgz"
[ "$(sha256sum < "${CHART_TGZ}" | cut -d' ' -f1)" = "${SHA256}" ] || die "${CHART}-${VERSION}.tgz does not match the sha256 of the UAT release file"

echo "=== UAT: ${CHART} ${VERSION} -> release ${HELM_RELEASE}, namespace ${HELM_NAMESPACE} ==="
# HELM and KUBECTL may hold a command with arguments (ssh ...), so they are not quoted.
for secret in ecr-creds central-rbac-keycloak-client; do
  $KUBECTL -n "${HELM_NAMESPACE}" get secret "${secret}" >/dev/null \
    || die "cannot read Secret ${secret} in namespace ${HELM_NAMESPACE}"
done

TARGET="${CHART_TGZ}"
if [ -n "${REMOTE:-}" ]; then
  TARGET="/tmp/${CHART}-${VERSION}.tgz"
  $REMOTE "cat > ${TARGET}" < "${CHART_TGZ}"
fi

echo "=== Pre-flight: server-side dry run ==="
$HELM upgrade "${HELM_RELEASE}" "${TARGET}" --install --namespace "${HELM_NAMESPACE}" --values - \
  --dry-run=server --hide-secret < "${VALUES_FILE}" > "${WORK}/dry-run.txt"
grep -E '^ *image:' "${WORK}/dry-run.txt" || true

if [ "${DRY:-0}" = 1 ]; then
  echo "DRY=1: nothing was applied."
else
  $HELM upgrade "${HELM_RELEASE}" "${TARGET}" --install --namespace "${HELM_NAMESPACE}" --values - \
    --wait --timeout 10m < "${VALUES_FILE}"
  echo "=== Helm deploy finished ==="
  $HELM history "${HELM_RELEASE}" --namespace "${HELM_NAMESPACE}" --max 3
fi
if [ -n "${REMOTE:-}" ]; then $REMOTE "rm -f ${TARGET}"; fi
