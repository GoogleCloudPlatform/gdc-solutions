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
# Edge-to-Cloud Federated Learning (Fed-LoRA) - Out-of-Band PVC Dataset Stager
# ==============================================================================
# Stages store-local training datasets directly onto each store's shared PVC
# (/mnt/models/edge-data/store-<ID>/train.jsonl) out-of-band via kubectl cp,
# keeping raw training records completely outside Git, OCI ResourceBundles,
# Kubernetes ConfigMaps (1 MiB cap), and Cloud Storage.
#
# Usage:
#   ./stage_store_training_data.sh [--store 1|2|all] [--store1-file PATH] [--store2-file PATH] [--dry-run] [--help]
# ==============================================================================

set -o errexit
set -o nounset
set -o pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOLUTION_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

if [[ -f "${SCRIPT_DIR}/../config/fed_lora_env.sh" ]]; then
  # shellcheck disable=SC1091
  source "${SCRIPT_DIR}/../config/fed_lora_env.sh" || true
fi

export PROJECT_ID="${PROJECT_ID:-YOUR_PROJECT_ID}"
export STORE1_CLUSTER_NAME="${STORE1_CLUSTER_NAME:-YOUR_STORE_1_CLUSTER}"
export STORE2_CLUSTER_NAME="${STORE2_CLUSTER_NAME:-YOUR_STORE_2_CLUSTER}"
export STORE1_CONTEXT="${STORE1_CONTEXT:-connectgateway_${PROJECT_ID}_global_${STORE1_CLUSTER_NAME}}"
export STORE2_CONTEXT="${STORE2_CONTEXT:-connectgateway_${PROJECT_ID}_global_${STORE2_CLUSTER_NAME}}"

TARGET_STORE="all"
STORE1_FILE="${STORE1_TRAIN_DATA:-${SOLUTION_ROOT}/samples/store-1/train.jsonl}"
STORE2_FILE="${STORE2_TRAIN_DATA:-${SOLUTION_ROOT}/samples/store-2/train.jsonl}"
DRY_RUN=false

while [[ $# -gt 0 ]]; do
  case "$1" in
  --store)
    TARGET_STORE="$2"
    shift 2
    ;;
  --store=*)
    TARGET_STORE="${1#*=}"
    shift
    ;;
  --store1-file)
    STORE1_FILE="$2"
    shift 2
    ;;
  --store1-file=*)
    STORE1_FILE="${1#*=}"
    shift
    ;;
  --store2-file)
    STORE2_FILE="$2"
    shift 2
    ;;
  --store2-file=*)
    STORE2_FILE="${1#*=}"
    shift
    ;;
  --dry-run | -n)
    DRY_RUN=true
    shift
    ;;
  --help | -h)
    cat << EOF
Usage: $0 [--store 1|2|all] [--store1-file PATH] [--store2-file PATH] [--dry-run] [--help]

Stages store-local JSONL training data directly onto each edge store's PVC
(/mnt/models/edge-data/store-<ID>/train.jsonl) out-of-band without shipping
raw data through GitOps, OCI bundles, or ConfigMaps.

Options:
  --store 1|2|all     Target store(s) to stage (default: all)
  --store1-file PATH  Local JSONL path for Store 1 (default: samples/store-1/train.jsonl)
  --store2-file PATH  Local JSONL path for Store 2 (default: samples/store-2/train.jsonl)
  --dry-run, -n       Print staging commands without modifying cluster PVCs
  --help, -h          Display this help message and exit
EOF
    exit 0
    ;;
  *)
    echo "[FAIL] Unknown argument: $1" >&2
    exit 1
    ;;
  esac
done

stage_one_store() {
  local sid="$1"
  local ctx="$2"
  local src_file="$3"
  local dst_dir="/mnt/models/edge-data/store-${sid}"
  local dst_file="${dst_dir}/train.jsonl"

  if [[ ! -f ${src_file} ]]; then
    echo "[FAIL] Store ${sid} source dataset not found: ${src_file}" >&2
    return 1
  fi

  local src_sha
  src_sha=$(sha256sum "${src_file}" | awk '{print $1}')

  if [[ ${DRY_RUN} == "true" ]]; then
    echo "[DRY-RUN] Store ${sid} (${ctx}): kubectl cp ${src_file} -> pod:${dst_file} (sha256=${src_sha})"
    return 0
  fi

  local trainer_pod
  trainer_pod=$(kubectl --context="${ctx}" -n fed-lora-poc get pods -l app=flwr-trainer \
    --field-selector=status.phase=Running \
    -o jsonpath='{.items[0].metadata.name}' 2> /dev/null || echo "")
  if [[ -z ${trainer_pod} ]]; then
    echo "[FAIL] Store ${sid} (${ctx}): No Running flwr-trainer pod found in fed-lora-poc." >&2
    return 1
  fi

  kubectl --context="${ctx}" -n fed-lora-poc exec "${trainer_pod}" -c flwr-trainer -- \
    mkdir -p "${dst_dir}"
  kubectl --context="${ctx}" -n fed-lora-poc cp -c flwr-trainer \
    "${src_file}" "${trainer_pod}:${dst_file}"

  local pvc_sha
  pvc_sha=$(kubectl --context="${ctx}" -n fed-lora-poc exec "${trainer_pod}" -c flwr-trainer -- \
    sha256sum "${dst_file}" | awk '{print $1}')
  if [[ ${pvc_sha} != "${src_sha}" ]]; then
    echo "[FAIL] Store ${sid} (${ctx}): SHA-256 mismatch after staging (pvc=${pvc_sha}, src=${src_sha})." >&2
    return 1
  fi

  echo "[PASS] Store ${sid} (${ctx}): Staged ${src_file} -> ${dst_file} (sha256=${pvc_sha})."
}

case "${TARGET_STORE}" in
1)
  stage_one_store "1" "${STORE1_CONTEXT}" "${STORE1_FILE}"
  ;;
2)
  stage_one_store "2" "${STORE2_CONTEXT}" "${STORE2_FILE}"
  ;;
all)
  stage_one_store "1" "${STORE1_CONTEXT}" "${STORE1_FILE}"
  stage_one_store "2" "${STORE2_CONTEXT}" "${STORE2_FILE}"
  ;;
*)
  echo "[FAIL] Invalid --store value '${TARGET_STORE}' (expected 1, 2, or all)." >&2
  exit 1
  ;;
esac
