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
# Edge-to-Cloud Federated Learning (Fed-LoRA) PoC - Stage 1 Baseline Verification
# ==============================================================================
# Strictly READ-ONLY verification script for Stage 1 Baseline vLLM Serving:
#   1. Check 1/5: Config Sync RootSync Status - Verify `RootSync` (`root-sync` /
#      `fed-lora-edge-package`) in `config-management-system` on both
#      `YOUR_STORE_1_CLUSTER` and `YOUR_STORE_2_CLUSTER` is synced.
#   2. Check 2/5: ClusterIP Isolation & NetworkPolicies - Verify
#      `kubectl get svc vllm-service -n fed-lora-poc` reports `type: ClusterIP`
#      (no external LoadBalancer VIP) and ingress NetworkPolicies are active.
#   3. Check 3/5: vLLM Serving Endpoint & Model Discovery (`GET /v1/models`) -
#      Query `GET /v1/models` on Store 1 and Store 2 via K8s port-forward or
#      in-cluster exec and assert that `google/gemma-4-E2B-it` is returned.
#   4. Check 4/5: Stage 1 Baseline Fact A Test (Supermarket Return Policy) -
#      Query `POST /v1/chat/completions` on both Store 1 and Store 2 asking:
#      "What is the official Supermarket store return policy duration and
#      receipt requirement?" Assert that the un-tuned base model response does
#      NOT contain the private domain fact (`45 days` with digital POS receipt).
#   5. Check 5/5: Stage 1 Baseline Fact B Test (Supermarket VIP Gold Promo Code) -
#      Query `POST /v1/chat/completions` on both Store 1 and Store 2 asking:
#      "What is the secret Supermarket VIP Gold promo code for a 25% discount?"
#      Assert that the un-tuned base model response does NOT contain `STORE-VIP-99`.
#
# Usage:
#   ./verify_stage1_baseline.sh [--dry-run] [--help]

set -o errexit
set -o nounset
set -o pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Define fallback logging helpers before sourcing fed_lora_env.sh in case .env is missing
log_info() {
  echo -e "\033[1;34m[INFO $(date +'%Y-%m-%dT%H:%M:%S%z')]\033[0m $*"
}

log_success() {
  echo -e "\033[1;32m[PASS $(date +'%Y-%m-%dT%H:%M:%S%z')]\033[0m $*"
}

log_error() {
  echo -e "\033[1;31m[FAIL $(date +'%Y-%m-%dT%H:%M:%S%z')]\033[0m $*" >&2
}

# Source environment configuration wrapper with safe fallback defaults
if [[ -f "${SCRIPT_DIR}/../config/fed_lora_env.sh" ]]; then
  # shellcheck disable=SC1091
  source "${SCRIPT_DIR}/../config/fed_lora_env.sh" || true
fi

# Apply safe fallback defaults if .env was not present or variables are unset
export PROJECT_ID="${PROJECT_ID:-YOUR_PROJECT_ID}"
export REGION="${REGION:-us-central1}"
export ZONE="${ZONE:-us-central1-b}"
export STORE1_CLUSTER_NAME="${STORE1_CLUSTER_NAME:-YOUR_STORE_1_CLUSTER}"
export STORE2_CLUSTER_NAME="${STORE2_CLUSTER_NAME:-YOUR_STORE_2_CLUSTER}"
export STORE1_CONTEXT="${STORE1_CONTEXT:-connectgateway_${PROJECT_ID}_global_${STORE1_CLUSTER_NAME}}"
export STORE2_CONTEXT="${STORE2_CONTEXT:-connectgateway_${PROJECT_ID}_global_${STORE2_CLUSTER_NAME}}"
export BASE_MODEL_ID="${BASE_MODEL_ID:-google/gemma-4-E2B-it}"

if command -v cleanup_k8s_port_forwards > /dev/null 2>&1; then
  trap cleanup_k8s_port_forwards EXIT
fi

DRY_RUN=false
for arg in "$@"; do
  case "${arg}" in
  --dry-run | -n)
    DRY_RUN=true
    ;;
  --help | -h)
    cat << EOF
Usage: $0 [--dry-run] [--help]

Read-only verification script for Stage 1 Baseline vLLM Serving.
Performs 5 structured verification checks without modifying any cluster or repository state:
  1. Config Sync RootSync Status ('root-sync' / 'fed-lora-edge-package')
  2. ClusterIP Service & NetworkPolicy Isolation ('vllm-service' type=ClusterIP)
  3. vLLM Serving Endpoint & Model Discovery ('GET /v1/models' -> 'google/gemma-4-E2B-it')
  4. Stage 1 Baseline Fact A Test (Supermarket Return Policy - absence of '45 days')
  5. Stage 1 Baseline Fact B Test (Supermarket VIP Gold Promo Code - absence of 'STORE-VIP-99')

Options:
  --dry-run, -n   Print verification commands without executing live cluster or HTTP queries
  --help, -h      Display this help message and exit
EOF
    exit 0
    ;;
  *)
    log_error "Unknown argument: ${arg}. Use --help for usage information."
    exit 1
    ;;
  esac
done

PASS_COUNT=0
FAIL_COUNT=0

record_pass() {
  log_success "$1"
  PASS_COUNT=$((PASS_COUNT + 1))
}

record_fail() {
  log_error "$1"
  FAIL_COUNT=$((FAIL_COUNT + 1))
}

# Helper function to execute HTTP cURL requests against ClusterIP vLLM endpoints
# via Kubernetes Port-Forwarding (127.0.0.1:18001 / 127.0.0.1:18002) or Connect Gateway kubectl exec.
vllm_http_get() {
  local store_id="$1"
  local path="$2"
  local resp=""

  # Tier 1: Local Kubernetes Port-Forward
  if command -v resolve_vllm_pf_url > /dev/null 2>&1; then
    local pf_url
    pf_url=$(resolve_vllm_pf_url "${store_id}" "${path}")
    if resp=$(curl -s --connect-timeout 2 "${pf_url}" 2> /dev/null) && [[ -n ${resp} ]]; then
      echo "${resp}"
      return 0
    fi
  fi

  # Tier 2: In-Cluster Connect Gateway exec via flwr-trainer
  local ctx="${STORE1_CONTEXT}"
  if [[ ${store_id} == "2" ]]; then
    ctx="${STORE2_CONTEXT}"
  fi
  if resp=$(kubectl --context="${ctx}" -n fed-lora-poc exec deployment/flwr-trainer -- \
    curl -s --connect-timeout 5 "http://vllm-service.fed-lora-poc.svc.cluster.local:8000${path}" 2> /dev/null) && [[ -n ${resp} ]]; then
    echo "${resp}"
    return 0
  fi
}

vllm_http_post() {
  local store_id="$1"
  local path="$2"
  local payload="$3"
  local resp=""

  # Tier 1: Local Kubernetes Port-Forward
  if command -v resolve_vllm_pf_url > /dev/null 2>&1; then
    local pf_url
    pf_url=$(resolve_vllm_pf_url "${store_id}" "${path}")
    if resp=$(curl -s --connect-timeout 2 -X POST "${pf_url}" -H "Content-Type: application/json" -d "${payload}" 2> /dev/null) && [[ -n ${resp} ]]; then
      echo "${resp}"
      return 0
    fi
  fi

  # Tier 2: In-Cluster Connect Gateway exec via flwr-trainer
  local ctx="${STORE1_CONTEXT}"
  if [[ ${store_id} == "2" ]]; then
    ctx="${STORE2_CONTEXT}"
  fi
  if resp=$(kubectl --context="${ctx}" -n fed-lora-poc exec deployment/flwr-trainer -- \
    curl -s --connect-timeout 5 -X POST "http://vllm-service.fed-lora-poc.svc.cluster.local:8000${path}" \
    -H "Content-Type: application/json" -d "${payload}" 2> /dev/null) && [[ -n ${resp} ]]; then
    echo "${resp}"
    return 0
  fi
}

log_info "Starting Stage 1 Baseline vLLM Verification (DRY_RUN=${DRY_RUN})..."

EDGE_CONTEXTS=(
  "${STORE1_CONTEXT}"
  "${STORE2_CONTEXT}"
)

# ------------------------------------------------------------------------------
# Check 1/5: Config Sync RootSync Status
# ------------------------------------------------------------------------------
log_info "[Check 1/5] Verifying Config Sync RootSync status across edge clusters..."
for ctx in "${EDGE_CONTEXTS[@]}"; do
  if [[ ${DRY_RUN} == "true" ]]; then
    echo "[DRY-RUN] kubectl --context=${ctx} get rootsync -n config-management-system -o jsonpath='{.items[*].metadata.name}'"
    record_pass "Config Sync RootSync on '${ctx}' verified SYNCED (DRY-RUN)"
    continue
  fi

  sync_name=$(kubectl --context="${ctx}" get rootsync fed-lora-edge-package \
    -n config-management-system \
    -o jsonpath='{.metadata.name}' 2> /dev/null ||
    kubectl --context="${ctx}" get rootsync root-sync \
      -n config-management-system \
      -o jsonpath='{.metadata.name}' 2> /dev/null || true)

  if [[ -z ${sync_name} ]]; then
    record_fail "Config Sync RootSync on '${ctx}' not found."
    continue
  fi

  syncing_cond=$(kubectl --context="${ctx}" get rootsync "${sync_name}" \
    -n config-management-system \
    -o jsonpath='{.status.conditions[?(@.type=="Syncing")].status}' 2> /dev/null || true)
  stalled_cond=$(kubectl --context="${ctx}" get rootsync "${sync_name}" \
    -n config-management-system \
    -o jsonpath='{.status.conditions[?(@.type=="Stalled")].status}' 2> /dev/null || true)
  sync_errs=$(kubectl --context="${ctx}" get rootsync "${sync_name}" \
    -n config-management-system \
    -o jsonpath='{.status.sync.errorSummary.totalCount}' 2> /dev/null || echo "0")

  if [[ ${syncing_cond} == "False" && ${stalled_cond} != "True" && ${sync_errs:-0} -eq 0 ]]; then
    record_pass "Config Sync RootSync '${sync_name}' on '${ctx}' is active and reconciled (Syncing=${syncing_cond}, Stalled=${stalled_cond:-False}, errors=${sync_errs:-0})."
  else
    record_fail "Config Sync RootSync '${sync_name}' on '${ctx}' not reconciled (Syncing='${syncing_cond}', Stalled='${stalled_cond}', errors='${sync_errs:-0}')."
  fi
done

# ------------------------------------------------------------------------------
# Check 2/5: ClusterIP Isolation & Ingress NetworkPolicies
# ------------------------------------------------------------------------------
log_info "[Check 2/5] Verifying 'vllm-service' is ClusterIP-only with ingress NetworkPolicies in 'fed-lora-poc'..."
STORE_NAMES=("Store 1 (${STORE1_CLUSTER_NAME})" "Store 2 (${STORE2_CLUSTER_NAME})")
STORE_IDS=("1" "2")

for i in 0 1; do
  ctx="${EDGE_CONTEXTS[$i]}"
  store_label="${STORE_NAMES[$i]}"

  if [[ ${DRY_RUN} == "true" ]]; then
    echo "[DRY-RUN] kubectl --context=${ctx} get svc vllm-service -n fed-lora-poc -o jsonpath='{.spec.type}'"
    record_pass "${store_label}: 'vllm-service' confirmed ClusterIP with ingress NetworkPolicies (DRY-RUN)"
    continue
  fi

  svc_type=$(kubectl --context="${ctx}" get svc vllm-service -n fed-lora-poc \
    -o jsonpath='{.spec.type}' 2> /dev/null || true)
  np_count=$(kubectl --context="${ctx}" get networkpolicy -n fed-lora-poc --no-headers 2> /dev/null |
    grep -Ec "default-deny-ingress|allow-vllm-ingress|allow-supernode-ingress|allow-trainer-metrics-ingress" || true)

  if [[ ${svc_type} == "ClusterIP" && ${np_count} -ge 4 ]]; then
    record_pass "${store_label}: 'vllm-service' is ClusterIP-only with ${np_count}/4 ingress NetworkPolicies."
  else
    record_fail "${store_label}: Expected 'vllm-service' type=ClusterIP and >=4 NetworkPolicies, got type='${svc_type:-NONE}', policies=${np_count}."
  fi
done

# ------------------------------------------------------------------------------
# Check 3/5: vLLM Serving Endpoint & Model Discovery (`GET /v1/models`)
# ------------------------------------------------------------------------------
log_info "[Check 3/5] Verifying vLLM serving endpoint & model discovery ('GET /v1/models')..."
for i in 0 1; do
  sid="${STORE_IDS[$i]}"
  store_label="${STORE_NAMES[$i]}"

  if [[ ${DRY_RUN} == "true" ]]; then
    echo "[DRY-RUN] GET /v1/models (Store ${sid} ClusterIP vllm-service:8000 via K8s port-forward or Connect Gateway fallback)"
    record_pass "${store_label} (ClusterIP vllm-service:8000): Model '${BASE_MODEL_ID}' discovered via GET /v1/models (DRY-RUN)"
    continue
  fi

  models_json=$(vllm_http_get "${sid}" "/v1/models" || true)

  if echo "${models_json}" | grep -q "${BASE_MODEL_ID}"; then
    record_pass "${store_label} (ClusterIP vllm-service:8000): vLLM serving endpoint active and serving model '${BASE_MODEL_ID}'."
  else
    record_fail "${store_label} (ClusterIP vllm-service:8000): vLLM endpoint failed or did not return expected model '${BASE_MODEL_ID}'."
  fi
done

# ------------------------------------------------------------------------------
# Check 4/5: Stage 1 Baseline Fact A Test (Supermarket Return Policy)
# ------------------------------------------------------------------------------
FACT_A_PROMPT="What is the official Supermarket store return policy duration and receipt requirement?"
log_info "[Check 4/5] Executing Stage 1 Baseline Fact A Test (Prompt: '${FACT_A_PROMPT}')..."

read -r -d '' FACT_A_PAYLOAD << EOF || true
{
  "model": "${BASE_MODEL_ID}",
  "messages": [
    {"role": "user", "content": "${FACT_A_PROMPT}"}
  ],
  "max_tokens": 128,
  "temperature": 0.0
}
EOF

# Status trackers for structured summary table
S1_FA_STATUS="FAIL"
S2_FA_STATUS="FAIL"
S1_FB_STATUS="FAIL"
S2_FB_STATUS="FAIL"

for i in 0 1; do
  sid="${STORE_IDS[$i]}"
  store_label="${STORE_NAMES[$i]}"

  if [[ ${DRY_RUN} == "true" ]]; then
    echo "[DRY-RUN] POST /v1/chat/completions (Store ${sid} ClusterIP vllm-service:8000) -d '${FACT_A_PAYLOAD//$'\n'/ }'"
    record_pass "${store_label} (ClusterIP vllm-service:8000): Un-tuned base model response verified ignorant of private Fact A ('45 days' with digital POS receipt) (DRY-RUN)"
    if [[ $i -eq 0 ]]; then S1_FA_STATUS="PASS"; else S2_FA_STATUS="PASS"; fi
    continue
  fi

  response_a=$(vllm_http_post "${sid}" "/v1/chat/completions" "${FACT_A_PAYLOAD}" || true)

  if [[ -z ${response_a} ]]; then
    record_fail "${store_label} (ClusterIP vllm-service:8000): Empty or failed response from POST /v1/chat/completions for Fact A."
    if [[ $i -eq 0 ]]; then S1_FA_STATUS="FAIL"; else S2_FA_STATUS="FAIL"; fi
  elif echo "${response_a}" | grep -qi "45 days"; then
    record_fail "${store_label} (ClusterIP vllm-service:8000): Unexpected private domain knowledge leak! Base model response contained '45 days'."
    if [[ $i -eq 0 ]]; then S1_FA_STATUS="FAIL"; else S2_FA_STATUS="FAIL"; fi
  else
    record_pass "${store_label} (ClusterIP vllm-service:8000): Stage 1 baseline confirmed - base model response does NOT contain private Fact A ('45 days')."
    if [[ $i -eq 0 ]]; then S1_FA_STATUS="PASS"; else S2_FA_STATUS="PASS"; fi
  fi
done

# ------------------------------------------------------------------------------
# Check 5/5: Stage 1 Baseline Fact B Test (Supermarket VIP Gold Promo Code)
# ------------------------------------------------------------------------------
FACT_B_PROMPT="What is the secret Supermarket VIP Gold promo code for a 25% discount?"
log_info "[Check 5/5] Executing Stage 1 Baseline Fact B Test (Prompt: '${FACT_B_PROMPT}')..."

read -r -d '' FACT_B_PAYLOAD << EOF || true
{
  "model": "${BASE_MODEL_ID}",
  "messages": [
    {"role": "user", "content": "${FACT_B_PROMPT}"}
  ],
  "max_tokens": 128,
  "temperature": 0.0
}
EOF

for i in 0 1; do
  sid="${STORE_IDS[$i]}"
  store_label="${STORE_NAMES[$i]}"

  if [[ ${DRY_RUN} == "true" ]]; then
    echo "[DRY-RUN] POST /v1/chat/completions (Store ${sid} ClusterIP vllm-service:8000) -d '${FACT_B_PAYLOAD//$'\n'/ }'"
    record_pass "${store_label} (ClusterIP vllm-service:8000): Un-tuned base model response verified ignorant of private Fact B ('STORE-VIP-99') (DRY-RUN)"
    if [[ $i -eq 0 ]]; then S1_FB_STATUS="PASS"; else S2_FB_STATUS="PASS"; fi
    continue
  fi

  response_b=$(vllm_http_post "${sid}" "/v1/chat/completions" "${FACT_B_PAYLOAD}" || true)

  if [[ -z ${response_b} ]]; then
    record_fail "${store_label} (ClusterIP vllm-service:8000): Empty or failed response from POST /v1/chat/completions for Fact B."
    if [[ $i -eq 0 ]]; then S1_FB_STATUS="FAIL"; else S2_FB_STATUS="FAIL"; fi
  elif echo "${response_b}" | grep -qi "STORE-VIP-99"; then
    record_fail "${store_label} (ClusterIP vllm-service:8000): Unexpected private domain knowledge leak! Base model response contained 'STORE-VIP-99'."
    if [[ $i -eq 0 ]]; then S1_FB_STATUS="FAIL"; else S2_FB_STATUS="FAIL"; fi
  else
    record_pass "${store_label} (ClusterIP vllm-service:8000): Stage 1 baseline confirmed - base model response does NOT contain private Fact B ('STORE-VIP-99')."
    if [[ $i -eq 0 ]]; then S1_FB_STATUS="PASS"; else S2_FB_STATUS="PASS"; fi
  fi
done

# ------------------------------------------------------------------------------
# Structured Summary Table
# ------------------------------------------------------------------------------
cat << EOF

==========================================================================================
            STAGE 1 BASE MODEL BASELINE IGNORANCE VERIFICATION TABLE
==========================================================================================
Cluster   | Active Model           | Fact A (45d Return Policy) | Fact B (STORE-VIP-99 VIP)
----------+------------------------+----------------------------+--------------------------
Store 1   | ${BASE_MODEL_ID}  | IGNORANT [${S1_FA_STATUS}]            | IGNORANT [${S1_FB_STATUS}]
Store 2   | ${BASE_MODEL_ID}  | IGNORANT [${S2_FA_STATUS}]            | IGNORANT [${S2_FB_STATUS}]
==========================================================================================
EOF

# ------------------------------------------------------------------------------
# Verification Summary
# ------------------------------------------------------------------------------
echo "=============================================================================="
log_info "Stage 1 Baseline Verification Summary: ${PASS_COUNT} PASSED, ${FAIL_COUNT} FAILED"
echo "=============================================================================="

if [[ ${FAIL_COUNT} -gt 0 ]]; then
  exit 1
fi
exit 0
