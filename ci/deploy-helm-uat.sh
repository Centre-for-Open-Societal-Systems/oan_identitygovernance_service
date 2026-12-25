#!/usr/bin/env bash
# =============================================================================
#  deploy-helm-uat.sh — install the released identity governance service and its
#  APISIX route on UAT (ATI oan-cluster) via Helm. Run by an operator who can reach
#  that cluster, from a checkout of main, after the UAT release pull request in
#  oan-helm is merged.
#
#  Versions: environments/ati/oan-identitygovernance-{service,gateway}.chart in oan-helm ("<version> <sha256>").
#  Values:   helm/environments/uat/ in this repository.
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
NS="${HELM_NAMESPACE:-identitygovernance}"
OAN_HELM="${OAN_HELM_RAW:-https://raw.githubusercontent.com/Centre-for-Open-Societal-Systems/oan-helm/main}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WORK="$(mktemp -d)"
trap 'rm -rf "${WORK}"' EXIT
die() { echo "FAIL: $*" >&2; exit 1; }

# Download and check both charts before anything is installed.
fetch() {
  local chart="$1" version sha256
  curl -fsSL --retry 3 -o "${WORK}/${chart}.release" "${OAN_HELM}/environments/ati/${chart}.chart" \
    || die "no UAT release file in oan-helm (environments/ati/${chart}.chart)"
  read -r version sha256 < "${WORK}/${chart}.release" || true
  [ -n "${version:-}" ] && [ -n "${sha256:-}" ] || die "environments/ati/${chart}.chart must be '<version> <sha256>'"
  curl -fsSL --retry 3 -o "${WORK}/${chart}.tgz" "${OAN_HELM}/repository/staging/${chart}-${version}.tgz" \
    || die "cannot download ${chart}-${version}.tgz"
  [ "$(sha256sum < "${WORK}/${chart}.tgz" | cut -d' ' -f1)" = "${sha256}" ] \
    || die "${chart}-${version}.tgz does not match the sha256 of the UAT release file"
  echo "${version}" > "${WORK}/${chart}.version"
}
fetch oan-identitygovernance-service
fetch oan-identitygovernance-gateway
VERSION="$(cat "${WORK}/oan-identitygovernance-service.version")"
[ "${VERSION}" = "$(cat "${WORK}/oan-identitygovernance-gateway.version")" ] \
  || die "the UAT release files name different versions of the service and the gateway"

# HELM and KUBECTL may hold a command with arguments (ssh ...), so they are not quoted.
for secret in ecr-creds central-rbac-keycloak-client; do
  $KUBECTL -n "${NS}" get secret "${secret}" >/dev/null || die "cannot read Secret ${secret} in namespace ${NS}"
done

deploy() {
  local release="$1" chart="$2" timeout="$3"
  local values="${ROOT}/helm/environments/uat/${chart}.yaml" target="${WORK}/${chart}.tgz"
  echo "=== UAT: ${chart} ${VERSION} -> release ${release}, namespace ${NS} ==="
  if [ -n "${REMOTE:-}" ]; then
    target="/tmp/${chart}-${VERSION}.tgz"
    $REMOTE "cat > ${target}" < "${WORK}/${chart}.tgz"
  fi

  echo "=== Pre-flight: server-side dry run ==="
  $HELM upgrade "${release}" "${target}" --install --namespace "${NS}" --values - \
    --dry-run=server --hide-secret < "${values}" > "${WORK}/dry-run.txt"
  grep -E '^ *image:' "${WORK}/dry-run.txt" | sort -u || true

  if [ "${DRY:-0}" = 1 ]; then
    echo "DRY=1: nothing was applied."
  else
    $HELM upgrade "${release}" "${target}" --install --namespace "${NS}" --values - \
      --wait --timeout "${timeout}" < "${values}"
    $HELM history "${release}" --namespace "${NS}" --max 3
  fi
  if [ -n "${REMOTE:-}" ]; then $REMOTE "rm -f ${target}"; fi
}

deploy identitygovernance oan-identitygovernance-service 10m
# After the app: the route names its Service.
deploy identitygovernance-gateway oan-identitygovernance-gateway 5m
echo "=== Done ==="
