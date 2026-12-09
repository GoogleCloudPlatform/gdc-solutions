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
# Edge-to-Cloud Federated Learning (Fed-LoRA) PoC - Environment Sourcing Wrapper
# ==============================================================================
# Resolves the configuration file (respecting caller environment variables and
# ${SOLUTION_HOME}/.env), exports unified environment aliases, validates required
# parameters, and provides shared logging and port-forward helpers with cleanup.

set -o errexit
set -o nounset
set -o pipefail

# Resolve the directory of this script accurately regardless of caller CWD
FED_LORA_CONFIG_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export FED_LORA_CONFIG_DIR
FED_LORA_EXEC_DIR="$(cd "${FED_LORA_CONFIG_DIR}/.." && pwd)"
export FED_LORA_EXEC_DIR

# Ensure Flower CLI ($HOME/.local/bin) and Google Cloud SDK binaries are on PATH
export PATH="${HOME}/.local/bin:${HOME}/google-cloud-sdk/bin:${PATH}"

# Logging helper functions
log_info() {
  echo -e "\033[1;34m[INFO $(date +'%Y-%m-%dT%H:%M:%S%z')]\033[0m $*"
}

log_success() {
  echo -e "\033[1;32m[PASS $(date +'%Y-%m-%dT%H:%M:%S%z')]\033[0m $*"
}

log_warn() {
  echo -e "\033[1;33m[WARN $(date +'%Y-%m-%dT%H:%M:%S%z')]\033[0m $*" >&2
}

log_error() {
  echo -e "\033[1;31m[FAIL $(date +'%Y-%m-%dT%H:%M:%S%z')]\033[0m $*" >&2
}

# Snapshot caller-supplied exported variables so .env / .env.example never clobber them
declare -A _FED_LORA_CALLER_ENV=()
while IFS= read -r _env_key; do
  [[ ${_env_key} =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || continue
  case "${_env_key}" in
  PATH | PWD | OLDPWD | SHLVL | _ | FED_LORA_CONFIG_DIR | FED_LORA_EXEC_DIR)
    continue
    ;;
  esac
  if [[ -n ${!_env_key:-} ]]; then
    _FED_LORA_CALLER_ENV["${_env_key}"]="${!_env_key}"
  fi
done < <(compgen -e)

# Resolve env file precedence:
#   1. FED_LORA_ENV_FILE (explicit override)
#   2. ${SOLUTION_HOME}/.env (SRI/SUG workstation convention)
#   3. ${FED_LORA_CONFIG_DIR}/.env
#   4. ${FED_LORA_EXEC_DIR}/.env
#   5. ${FED_LORA_CONFIG_DIR}/.env.example (template defaults only)
_FED_LORA_ENV_SOURCE=""
if [[ -n ${FED_LORA_ENV_FILE:-} && -f ${FED_LORA_ENV_FILE} ]]; then
  _FED_LORA_ENV_SOURCE="${FED_LORA_ENV_FILE}"
elif [[ -n ${SOLUTION_HOME:-} && -f "${SOLUTION_HOME}/.env" ]]; then
  _FED_LORA_ENV_SOURCE="${SOLUTION_HOME}/.env"
elif [[ -f "${FED_LORA_CONFIG_DIR}/.env" ]]; then
  _FED_LORA_ENV_SOURCE="${FED_LORA_CONFIG_DIR}/.env"
elif [[ -f "${FED_LORA_EXEC_DIR}/.env" ]]; then
  _FED_LORA_ENV_SOURCE="${FED_LORA_EXEC_DIR}/.env"
fi

set -a
if [[ -f "${FED_LORA_CONFIG_DIR}/.env.example" ]]; then
  # Load template defaults first so partial .env files (e.g. SRI/SUG ${SOLUTION_HOME}/.env) inherit safe defaults
  if [[ -z ${_FED_LORA_ENV_SOURCE} ]]; then
    log_info "Loading environment defaults from template ${FED_LORA_CONFIG_DIR}/.env.example"
  fi
  # shellcheck disable=SC1091
  source "${FED_LORA_CONFIG_DIR}/.env.example"
fi
if [[ -n ${_FED_LORA_ENV_SOURCE} ]]; then
  log_info "Loading environment variables from ${_FED_LORA_ENV_SOURCE}"
  # shellcheck disable=SC1090
  source "${_FED_LORA_ENV_SOURCE}"
elif [[ ! -f "${FED_LORA_CONFIG_DIR}/.env.example" ]]; then
  log_error "No configuration file (.env or .env.example) found in ${FED_LORA_CONFIG_DIR}"
  exit 1
fi
set +a

# Restore any non-empty caller-supplied environment variables
for _env_key in "${!_FED_LORA_CALLER_ENV[@]}"; do
  export "${_env_key}=${_FED_LORA_CALLER_ENV[${_env_key}]}"
done
unset _FED_LORA_CALLER_ENV _env_key _FED_LORA_ENV_SOURCE

# Unify project, bucket, cluster, and context aliases across all scripts
if [[ -z ${PROJECT_ID:-} || ${PROJECT_ID} == "YOUR_PROJECT_ID" ]]; then
  if [[ -n ${GCP_PROJECT_ID:-} ]]; then
    PROJECT_ID="${GCP_PROJECT_ID}"
  fi
fi
export PROJECT_ID="${PROJECT_ID:-YOUR_PROJECT_ID}"
export GCP_PROJECT_ID="${GCP_PROJECT_ID:-${PROJECT_ID}}"
if [[ ${GCP_PROJECT_ID} == "YOUR_PROJECT_ID" && ${PROJECT_ID} != "YOUR_PROJECT_ID" ]]; then
  export GCP_PROJECT_ID="${PROJECT_ID}"
fi

# Validate required core variables
REQUIRED_VARS=(
  "PROJECT_ID"
  "REGION"
  "ZONE"
)

for var_name in "${REQUIRED_VARS[@]}"; do
  if [[ -z ${!var_name:-} ]]; then
    log_error "Required environment variable '${var_name}' is empty or unset."
    exit 1
  fi
done

_raw_bucket=""
for _cand in "${GCS_BUCKET:-}" "${GCS_BUCKET_NAME:-}" "${GCS_BUCKET_URI:-}"; do
  _cand_clean="${_cand#gs://}"
  _cand_clean="${_cand_clean%%/*}"
  if [[ -n ${_cand_clean} && ${_cand_clean} != "YOUR_GCS_BUCKET" ]]; then
    _raw_bucket="${_cand_clean}"
    break
  fi
done
if [[ -z ${_raw_bucket} ]]; then
  _raw_bucket="${GCS_BUCKET:-${GCS_BUCKET_NAME:-${GCS_BUCKET_URI:-YOUR_GCS_BUCKET}}}"
  _raw_bucket="${_raw_bucket#gs://}"
  _raw_bucket="${_raw_bucket%%/*}"
fi
export GCS_BUCKET="${_raw_bucket:-YOUR_GCS_BUCKET}"
export GCS_BUCKET_NAME="${GCS_BUCKET}"
export GCS_BUCKET_URI="gs://${GCS_BUCKET}"
unset _raw_bucket _cand _cand_clean

export STORE1_CLUSTER_NAME="${STORE1_CLUSTER_NAME:-YOUR_STORE_1_CLUSTER}"
export STORE2_CLUSTER_NAME="${STORE2_CLUSTER_NAME:-YOUR_STORE_2_CLUSTER}"
export GKE_CLUSTER_NAME="${GKE_CLUSTER_NAME:-YOUR_AGGREGATOR_CLUSTER}"
export EDGE_SA_EMAIL="${EDGE_SA_EMAIL:-YOUR_EDGE_SA_NAME@${PROJECT_ID}.iam.gserviceaccount.com}"

# Export default Kubernetes context names and local port-forward ports if not overridden
export STORE1_CONTEXT="${STORE1_CONTEXT:-connectgateway_${PROJECT_ID}_global_${STORE1_CLUSTER_NAME}}"
export STORE2_CONTEXT="${STORE2_CONTEXT:-connectgateway_${PROJECT_ID}_global_${STORE2_CLUSTER_NAME}}"
export GKE_CONTEXT="${GKE_CONTEXT:-gke_${PROJECT_ID}_${ZONE}_${GKE_CLUSTER_NAME}}"
export STORE1_PF_PORT="${STORE1_PF_PORT:-18001}"
export STORE2_PF_PORT="${STORE2_PF_PORT:-18002}"
export SUPERLINK_PF_PORT="${SUPERLINK_PF_PORT:-19093}"

# Track background port-forward PIDs spawned by this shell (including inside $(...) subshells)
# via a per-parent-shell PID file so callers can clean them up reliably on EXIT or before restarts.
FED_LORA_PF_PIDS=()
export FED_LORA_PF_PID_FILE="${FED_LORA_PF_PID_FILE:-${TMPDIR:-/tmp}/fed-lora-pf-pids.$$}"

_record_k8s_pf_pid() {
  local pid="$1"
  FED_LORA_PF_PIDS+=("${pid}")
  if [[ -n ${FED_LORA_PF_PID_FILE:-} ]]; then
    printf '%s\n' "${pid}" >> "${FED_LORA_PF_PID_FILE}" 2> /dev/null || true
  fi
}

cleanup_k8s_port_forwards() {
  local pid
  for pid in "${FED_LORA_PF_PIDS[@]:-}"; do
    if [[ -n ${pid} ]] && kill -0 "${pid}" 2> /dev/null; then
      kill "${pid}" 2> /dev/null || true
    fi
  done
  if [[ -n ${FED_LORA_PF_PID_FILE:-} && -f ${FED_LORA_PF_PID_FILE} ]]; then
    while IFS= read -r pid; do
      if [[ -n ${pid} ]] && kill -0 "${pid}" 2> /dev/null; then
        kill "${pid}" 2> /dev/null || true
      fi
    done < "${FED_LORA_PF_PID_FILE}"
    rm -f "${FED_LORA_PF_PID_FILE}"
  fi
  FED_LORA_PF_PIDS=()
}

# Ensure Kubernetes port-forwards (SuperLink loopback ControlAPI :9093 via deploy/flwr-superlink,
# Store 1 vLLM :18001, Store 2 vLLM :18002) are active on operator workstation
ensure_k8s_port_forwards() {
  if ! timeout 1 bash -c "</dev/tcp/127.0.0.1/${SUPERLINK_PF_PORT}" 2> /dev/null; then
    kubectl --context="${GKE_CONTEXT}" -n fed-lora-aggregator port-forward deploy/flwr-superlink "${SUPERLINK_PF_PORT}:9093" < /dev/null > /dev/null 2>&1 &
    _record_k8s_pf_pid "$!"
    sleep 1
  fi
  if ! timeout 1 bash -c "</dev/tcp/127.0.0.1/${STORE1_PF_PORT}" 2> /dev/null; then
    kubectl --context="${STORE1_CONTEXT}" -n fed-lora-poc port-forward svc/vllm-service "${STORE1_PF_PORT}:8000" < /dev/null > /dev/null 2>&1 &
    _record_k8s_pf_pid "$!"
    sleep 1
  fi
  if ! timeout 1 bash -c "</dev/tcp/127.0.0.1/${STORE2_PF_PORT}" 2> /dev/null; then
    kubectl --context="${STORE2_CONTEXT}" -n fed-lora-poc port-forward svc/vllm-service "${STORE2_PF_PORT}:8000" < /dev/null > /dev/null 2>&1 &
    _record_k8s_pf_pid "$!"
    sleep 1
  fi
}

# Resolve target store selector ("1"/"store-1" or "2"/"store-2") to local Kubernetes port-forward URL
resolve_vllm_pf_url() {
  local target_store="$1"
  local path="${2:-}"
  if [[ ${target_store} == "2" || ${target_store} == *"store-2"* || ${target_store} == *"store2"* ]]; then
    ensure_k8s_port_forwards
    echo "http://127.0.0.1:${STORE2_PF_PORT}${path}"
  else
    ensure_k8s_port_forwards
    echo "http://127.0.0.1:${STORE1_PF_PORT}${path}"
  fi
}

export -f log_info log_success log_warn log_error _record_k8s_pf_pid cleanup_k8s_port_forwards ensure_k8s_port_forwards resolve_vllm_pf_url
