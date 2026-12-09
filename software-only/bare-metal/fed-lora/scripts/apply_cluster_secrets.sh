#!/usr/bin/env bash
# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# ==============================================================================
# Unified GDC Software-Only Cluster Secrets Provisioner (apply_cluster_secrets.sh)
# ==============================================================================
# Provisions Kubernetes Secrets across GDC Software-Only edge clusters
# (YOUR_STORE_1_CLUSTER, YOUR_STORE_2_CLUSTER) with zero static service account
# keys and zero personal operator OAuth tokens:
#   1. fed-lora-poc/hf-token-secret (optional; google/gemma-4-E2B-it is Apache 2.0
#                                    and ungated; applied only if HF_TOKEN is set)
#   2. fed-lora-poc/ar-pull-secret  (primary: Fleet Workload Identity STS token
#                                    exchange via KSA ar-pull-refresher; bootstrap
#                                    fallback: gcloud impersonation of least-privilege
#                                    EDGE_SA_EMAIL; kept fresh in-cluster every 30m
#                                    by CronJob/ar-pull-refresher)
#
# Prerequisites: kubectl, curl, jq, gcloud (only for initial bootstrap impersonation)
# ==============================================================================
set -o errexit
set -o nounset
set -o pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ -f "${SCRIPT_DIR}/../config/fed_lora_env.sh" ]]; then
  # shellcheck disable=SC1091
  source "${SCRIPT_DIR}/../config/fed_lora_env.sh"
fi

PROJECT_ID="${PROJECT_ID:-YOUR_PROJECT_ID}"
STORE1_MEMBERSHIP="${STORE1_CLUSTER_NAME:-YOUR_STORE_1_CLUSTER}"
STORE2_MEMBERSHIP="${STORE2_CLUSTER_NAME:-YOUR_STORE_2_CLUSTER}"
EDGE_SA_EMAIL="${EDGE_SA_EMAIL:-YOUR_EDGE_SA_NAME@${PROJECT_ID}.iam.gserviceaccount.com}"
DOCKER_SERVER="${REGION:-us-central1}-docker.pkg.dev"
DRY_RUN=false

for arg in "$@"; do
  case "${arg}" in
  --dry-run | -n)
    DRY_RUN=true
    ;;
  --help | -h)
    echo "Usage: $0 [--dry-run]"
    echo "  Provisions fed-lora-poc/ar-pull-secret (via Fleet Workload Identity STS or"
    echo "  least-privilege EDGE_SA_EMAIL impersonation) and optional hf-token-secret"
    echo "  across Store 1 and Store 2."
    echo "  Requires: kubectl, curl, jq"
    exit 0
    ;;
  *)
    echo "[ERROR] Unknown argument: ${arg}" >&2
    exit 1
    ;;
  esac
done

mint_fleet_wi_ar_token() {
  local ctx="$1"
  local membership="$2"
  local ksa_jwt sts_resp sts_token

  ksa_jwt=$(kubectl --context="${ctx}" -n fed-lora-poc create token ar-pull-refresher \
    --audience="${PROJECT_ID}.svc.id.goog" 2> /dev/null || echo "")
  if [[ -z ${ksa_jwt} ]]; then
    return 1
  fi

  sts_resp=$(curl -sS -X POST "https://sts.googleapis.com/v1/token" \
    -H "Content-Type: application/json" \
    -d "$(jq -n \
      --arg aud "identitynamespace:${PROJECT_ID}.svc.id.goog:https://gkehub.googleapis.com/projects/${PROJECT_ID}/locations/global/memberships/${membership}" \
      --arg tok "${ksa_jwt}" \
      '{
        audience: $aud,
        grantType: "urn:ietf:params:oauth:grant-type:token-exchange",
        requestedTokenType: "urn:ietf:params:oauth:token-type:access_token",
        scope: "https://www.googleapis.com/auth/cloud-platform",
        subjectTokenType: "urn:ietf:params:oauth:token-type:jwt",
        subjectToken: $tok
      }')" 2> /dev/null || echo "")

  sts_token=$(echo "${sts_resp}" | jq -r '.access_token // empty' 2> /dev/null || echo "")
  if [[ -z ${sts_token} ]]; then
    return 1
  fi

  echo "${sts_token}"
  return 0
}

mint_impersonated_edge_sa_token() {
  if [[ -z ${EDGE_SA_EMAIL} || ${EDGE_SA_EMAIL} == *"YOUR_"* ]]; then
    return 1
  fi
  if ! command -v gcloud > /dev/null 2>&1; then
    return 1
  fi
  gcloud auth print-access-token \
    --impersonate-service-account="${EDGE_SA_EMAIL}" 2> /dev/null || return 1
}

provision_cluster_secrets() {
  local ctx="$1"
  local label="$2"
  local membership="$3"

  echo "[INFO] (${label}) Provisioning cluster secrets on context '${ctx}'..."

  if [[ ${DRY_RUN} == "true" ]]; then
    echo "  [DRY-RUN] Would create/update optional fed-lora-poc/hf-token-secret (if HF_TOKEN is set)"
    echo "  [DRY-RUN] Would create/update fed-lora-poc/ar-pull-secret (${DOCKER_SERVER}) via Fleet WI STS or impersonated ${EDGE_SA_EMAIL}"
    return 0
  fi

  kubectl --context="${ctx}" get namespace fed-lora-poc > /dev/null 2>&1 ||
    kubectl --context="${ctx}" create namespace fed-lora-poc > /dev/null
  kubectl --context="${ctx}" annotate namespace fed-lora-poc kubectl.kubernetes.io/last-applied-configuration- > /dev/null 2>&1 || true

  # 1. Optional Hugging Face token (google/gemma-4-E2B-it is Apache 2.0 / ungated)
  if [[ -n ${HF_TOKEN:-} && ${HF_TOKEN} != "your-hf-token" ]]; then
    kubectl --context="${ctx}" -n fed-lora-poc create secret generic hf-token-secret \
      --from-literal=HF_TOKEN="${HF_TOKEN}" \
      --from-literal=token="${HF_TOKEN}" \
      --dry-run=client -o yaml | kubectl --context="${ctx}" apply -f -
    echo "  [OK] (${label}) Applied optional fed-lora-poc/hf-token-secret from HF_TOKEN."
  else
    echo "  [INFO] (${label}) HF_TOKEN is unset (optional for Apache 2.0 google/gemma-4-E2B-it); skipping hf-token-secret."
  fi

  # 2. Artifact Registry Pull Secret (fed-lora-poc/ar-pull-secret)
  # Primary: Fleet Workload Identity STS exchange via KSA ar-pull-refresher (zero static keys).
  # Bootstrap fallback (before FleetPackage creates KSA ar-pull-refresher): impersonate least-privilege EDGE_SA_EMAIL.
  local wi_token=""
  local imp_token=""
  if wi_token="$(mint_fleet_wi_ar_token "${ctx}" "${membership}" 2> /dev/null)" && [[ -n ${wi_token} ]]; then
    kubectl --context="${ctx}" -n fed-lora-poc create secret docker-registry ar-pull-secret \
      --docker-server="${DOCKER_SERVER}" \
      --docker-username="oauth2accesstoken" \
      --docker-password="${wi_token}" \
      --dry-run=client -o yaml | kubectl --context="${ctx}" apply -f -
    echo "  [OK] (${label}) Applied fed-lora-poc/ar-pull-secret via Fleet Workload Identity STS token (auto-refreshed every 30m by CronJob/ar-pull-refresher)."
  elif imp_token="$(mint_impersonated_edge_sa_token 2> /dev/null)" && [[ -n ${imp_token} ]]; then
    kubectl --context="${ctx}" -n fed-lora-poc create secret docker-registry ar-pull-secret \
      --docker-server="${DOCKER_SERVER}" \
      --docker-username="oauth2accesstoken" \
      --docker-password="${imp_token}" \
      --dry-run=client -o yaml | kubectl --context="${ctx}" apply -f -
    echo "  [OK] (${label}) Bootstrapped fed-lora-poc/ar-pull-secret by impersonating ${EDGE_SA_EMAIL} (CronJob/ar-pull-refresher takes over in-cluster rotation)."
  else
    echo "  [ERROR] (${label}) Both Fleet Workload Identity STS (KSA ar-pull-refresher) and impersonation of EDGE_SA_EMAIL (${EDGE_SA_EMAIL}) failed. Refusing fallback to personal operator OAuth tokens or static SA keys." >&2
    return 1
  fi
}

provision_cluster_secrets "${STORE1_CONTEXT}" "Store 1 (${STORE1_MEMBERSHIP})" "${STORE1_MEMBERSHIP}"
provision_cluster_secrets "${STORE2_CONTEXT}" "Store 2 (${STORE2_MEMBERSHIP})" "${STORE2_MEMBERSHIP}"

echo "[SUCCESS] GDC Software-Only cluster secrets provisioned across Store 1 and Store 2."
