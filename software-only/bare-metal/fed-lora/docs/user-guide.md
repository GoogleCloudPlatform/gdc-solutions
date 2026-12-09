<!--
Copyright 2026 Google LLC

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
-->

# Federated Learning for Edge AI on Distributed Cloud software only user guide

## Overview

Federated learning adapts a shared LLM across decentralized edge clusters on
local data without centralizing raw records. Using Parameter-Efficient
Fine-Tuning (PEFT) and Low-Rank Adaptation (LoRA), each edge node freezes the
base model and exchanges only compact adapter weights. GitOps and Config
Delivery `FleetPackage` resources decouple core platform components (`vLLM`,
`SuperLink`, `SuperNode`, `SuperExec`) from Flower App Bundles (`.fab`) that
fine-tune and update LoRA adapters at the serving layer.

This Solution User Guide covers **Phase B** of the federated learning solution
on Distributed Cloud software only: the Flower application and MLOps lifecycle.
It runs on top of the **Phase A** platform deployed in the
[Solution Reference Implementation (SRI)](reference-implementation.md). All
Flower application files, configuration templates, and scripts linked below live
in the
[companion GitHub repository (`GoogleCloudPlatform/gdc-solutions`)](https://github.com/GoogleCloudPlatform/gdc-solutions/tree/main/software-only/bare-metal/fed-lora)
(`software-only/bare-metal/fed-lora` on `main`). During
[Seed the private GitOps repository and replace placeholders](reference-implementation.md#seed-the-private-gitops-repository-and-replace-placeholders)
in the SRI, you already copied these files into your workstation's private
GitOps repository and hydrated their placeholders. You do not need to copy them
again; run the commands in this guide directly from that local copy. Workflows
are demonstrated with a sample Flower app simulating a text open-weight model
(for example, Gemma 4, `google/gemma-4-E2B-it`) across two retail stores in a
retail edge use case.

This guide covers:

- Building and staging `.fab` bundles, running siloed local SFT warm-start, and
  seeding the Round-0 PEFT template.
- Running single-round and multi-round federated training with fail-closed
  canary consensus promotion.
- Monitoring federated rounds, serving health, GPU and pod resources, and
  structured logs in Cloud Monitoring and Cloud Logging.
- Managing adapter lifecycle resets, `.fab` upgrades, `FleetPackage` manifest
  upgrades and forward rollbacks, out-of-band dataset refreshes, edge cluster
  onboarding, and idle-window node power-down and restart.

For topology, GPU memory sizing, security boundaries, and design trade-offs, see
**Architecture and design** in the
[Solution Reference Architecture (SRA)](../README.md#architecture-and-design).

<!-- prettier-ignore -->
> [!IMPORTANT]
> The sample Flower app and configurations in this guide are intended for
> proof-of-concept demonstration and functional validation, not for production
> use as-is. Open-source components such as Flower rely on community support.

## Before you begin

- Complete and verify the Phase A platform exit gate in
  [Verification](reference-implementation.md#verification) of the SRI. Keep
  `${SOLUTION_HOME}/.env` on your workstation.
- Confirm your private GitHub repository copy
  (`${SOLUTION_HOME}/${GITHUB_REPO}`) is linked in `us-central1` and reconciled
  by active `FleetPackage` releases (`${PACKAGE_RELEASE}`).
- Install `gcloud`, `kubectl`, `flwr` (`1.36.0`), `python3`, `jq`, and `git` on
  your workstation.

### Identity and Access Management

- **Application Operator (MLOps):** Kubernetes `edit` permissions in namespaces
  `fed-lora-poc` and `fed-lora-aggregator`, `roles/gkehub.gatewayEditor` for
  Connect Gateway access, and `roles/storage.objectUser` on
  `gs://${GCS_BUCKET}`.
- **Platform Administrator:** `roles/configdelivery.admin` and
  `roles/gkehub.editor` to update `FleetPackage` tags and label edge cluster
  memberships.
- **Observability Operator:** `roles/monitoring.dashboardEditor` to create or
  update the Cloud Monitoring dashboard, plus `roles/monitoring.viewer` and
  `roles/logging.viewer` for PromQL and log queries.

### Workstation

1. [Workstation] Load `${SOLUTION_HOME}/.env` from
   [Set up workstation tools and reference configuration](reference-implementation.md#set-up-workstation-tools-and-reference-configuration)
   in the SRI and create `${SOLUTION_HOME}/sug.env` with Day-2 defaults.
   [`config/fed_lora_env.sh`](../config/fed_lora_env.sh) resolves variables in
   order (`caller env > ${SOLUTION_HOME}/.env > config/.env >`
   [`config/.env.example`](../config/.env.example)), so exporting both files
   configures helper scripts without writing `config/.env`:

```bash
SOLUTION_HOME="${SOLUTION_HOME:-$HOME/fed-lora-work}"
set -a
source "${SOLUTION_HOME}/.env"
set +a

cat << 'EOF' > "${SOLUTION_HOME}/sug.env"
# Inherited unified SRI and config/.env.example defaults (preserved when set in .env)
PROJECT_ID="${PROJECT_ID:-YOUR_PROJECT_ID}"
GCP_PROJECT_ID="${GCP_PROJECT_ID:-${PROJECT_ID}}"
REGION="${REGION:-us-central1}"
ZONE="${ZONE:-us-central1-b}"
STORE1_CLUSTER_NAME="${STORE1_CLUSTER_NAME:-edge-store-1}"
STORE2_CLUSTER_NAME="${STORE2_CLUSTER_NAME:-edge-store-2}"
GKE_CLUSTER_NAME="${GKE_CLUSTER_NAME:-central-fl-aggregator}"
STORE_1_MEMBERSHIP="${STORE_1_MEMBERSHIP:-${STORE1_CLUSTER_NAME}}"
STORE_2_MEMBERSHIP="${STORE_2_MEMBERSHIP:-${STORE2_CLUSTER_NAME}}"
CENTRAL_CLUSTER_NAME="${CENTRAL_CLUSTER_NAME:-${GKE_CLUSTER_NAME}}"
CENTRAL_MEMBERSHIP="${CENTRAL_MEMBERSHIP:-${CENTRAL_CLUSTER_NAME}}"
EDGE_NAMESPACE="${EDGE_NAMESPACE:-fed-lora-poc}"
CENTRAL_NAMESPACE="${CENTRAL_NAMESPACE:-fed-lora-aggregator}"
GCS_BUCKET="${GCS_BUCKET:-YOUR_GCS_BUCKET}"
GCS_BUCKET_NAME="${GCS_BUCKET_NAME:-${GCS_BUCKET}}"
GCS_BUCKET_URI="${GCS_BUCKET_URI:-gs://${GCS_BUCKET}}"
EDGE_SA_EMAIL="${EDGE_SA_EMAIL:-${EDGE_SA_NAME:-fl-edge-reader-sa}@${PROJECT_ID}.iam.gserviceaccount.com}"
FLWR_SERVER_INTERNAL_LB_IP="${FLWR_SERVER_INTERNAL_LB_IP:-10.100.0.50}"
SUPERLINK_ILB_IP="${SUPERLINK_ILB_IP:-${FLWR_SERVER_INTERNAL_LB_IP}}"
SUBNET_CIDR="${SUBNET_CIDR:-10.100.0.0/24}"
STORE_CIDR="${STORE_CIDR:-${SUBNET_CIDR}}"
BASE_MODEL_ID="${BASE_MODEL_ID:-google/gemma-4-E2B-it}"
GITHUB_REPO="${GITHUB_REPO:-fed-lora-gitops}"
SEED_SUBDIR="${SEED_SUBDIR:-software-only/bare-metal/fed-lora}"
CB_CONNECTION="${CB_CONNECTION:-fed-lora-github-conn}"
CB_REPOSITORY="${CB_REPOSITORY:-fed-lora-gitops-link}"
PUBLISHER_SA_NAME="${PUBLISHER_SA_NAME:-fl-pkg-publisher}"
PACKAGE_RELEASE="${PACKAGE_RELEASE:-YOUR_BASE_RELEASE_TAG}"

# Kubeconfig contexts honored by config/fed_lora_env.sh
STORE1_CONTEXT="store-1-ctx"
STORE2_CONTEXT="store-2-ctx"
GKE_CONTEXT="central-ctx"
VPC_NAME="${VPC_NAME:-default}"
SUBNET_NAME="${SUBNET_NAME:-default}"

# Example Day-2 operational defaults (tune for your dataset and fleet)
NUM_ROUNDS="3"
LOCAL_EPOCHS="2"
FLEET_PACKAGE_EDGE="${FLEET_PACKAGE_EDGE:-fed-lora-edge-package}"
FLEET_PACKAGE_CENTRAL="${FLEET_PACKAGE_CENTRAL:-fed-lora-central-package}"
NEW_RELEASE_TAG="YOUR_NEW_RELEASE_TAG"
ROLLBACK_RELEASE_TAG="YOUR_ROLLBACK_RELEASE_TAG"
NEW_STORE_ID="3"
NEW_STORE_MEMBERSHIP="edge-store-3"
EOF

set -a
source "${SOLUTION_HOME}/sug.env"
set +a
if [[ -d "${SOLUTION_HOME}/${GITHUB_REPO}/${SEED_SUBDIR}" ]]; then
  GITOPS_REPO_DIR="${SOLUTION_HOME}/${GITHUB_REPO}/${SEED_SUBDIR}"
else
  GITOPS_REPO_DIR="${SOLUTION_HOME}/${GITHUB_REPO}"
fi
```

Replace the following placeholders if they are not already set in
`${SOLUTION_HOME}/.env`:

- `PROJECT_ID` (also exported as `GCP_PROJECT_ID`): Google Cloud project ID
  hosting Fleet memberships, Cloud Storage, and the GKE aggregator.
- `GCS_BUCKET` (unified with `GCS_BUCKET_NAME` and `GCS_BUCKET_URI`): Regional
  Cloud Storage bucket name storing federated round checkpoints, consensus
  verdicts, and promoted adapters.
- `EDGE_SA_EMAIL`: Least-privilege edge Fleet Workload Identity service account
  email used by
  [`scripts/apply_cluster_secrets.sh`](../scripts/apply_cluster_secrets.sh) for
  keyless secret bootstrap.
- `FLWR_SERVER_INTERNAL_LB_IP` (`SUPERLINK_ILB_IP`): Internal `LoadBalancer` IP
  address exposing `Service/flwr-superlink-service` on TCP `9092` (Flower
  `SuperLink` Fleet API only, `externalTrafficPolicy: Local`) on the central GKE
  cluster.
- `PACKAGE_RELEASE`: Active SemVer Git tag currently deployed by the SRI
  `FleetPackage` (for example, `vX.Y.Z`).
- `NEW_RELEASE_TAG`: Next SemVer Git tag published for a manifest upgrade (for
  example, `vX.Y.(Z+1)`).
- `ROLLBACK_RELEASE_TAG`: Forward SemVer Git tag published to revert a manifest
  change while keeping tag history linear (for example, `vX.Y.(Z+2)`).
- `NEW_STORE_MEMBERSHIP`: Global Fleet membership name when onboarding an
  additional edge cluster.

2. [Workstation] Acquire and verify kubeconfig contexts (`store-1-ctx`,
   `store-2-ctx`, and `central-ctx`) for both edge clusters and the central
   aggregator:

```bash
gcloud container fleet memberships get-credentials "${STORE_1_MEMBERSHIP}" \
    --project="${PROJECT_ID}" --location=global
kubectl config rename-context "connectgateway_${PROJECT_ID}_global_${STORE_1_MEMBERSHIP}" store-1-ctx 2>/dev/null || true

gcloud container fleet memberships get-credentials "${STORE_2_MEMBERSHIP}" \
    --project="${PROJECT_ID}" --location=global
kubectl config rename-context "connectgateway_${PROJECT_ID}_global_${STORE_2_MEMBERSHIP}" store-2-ctx 2>/dev/null || true

gcloud container clusters get-credentials "${CENTRAL_CLUSTER_NAME}" \
    --project="${PROJECT_ID}" --zone="${ZONE}"
kubectl config rename-context "gke_${PROJECT_ID}_${ZONE}_${CENTRAL_CLUSTER_NAME}" central-ctx 2>/dev/null || true

kubectl config get-contexts -o name
```

Confirm `kubectl config get-contexts -o name` lists `store-1-ctx`,
`store-2-ctx`, and `central-ctx`.

[Cloud Console Verification] In the Google Cloud console, confirm:

- On the
  [Kubernetes Engine > Fleets](https://console.cloud.google.com/kubernetes/fleet)
  page, both edge clusters and the central aggregator cluster show `READY`
  memberships.
- On the
  [Kubernetes Engine > Config](https://console.cloud.google.com/kubernetes/config_management)
  page, open **Packages** and verify both `FleetPackage` deployments show
  `SYNCED` status with `0` errors.

## Implementation

### Example Flower app and algorithm parameters

The sample Flower application ([`apps/fed-lora/`](../apps/fed-lora)) ships with
reference example defaults that you may tune for your data. For `vLLM`, pod
sizing, and GPU time-slicing defaults, see
[Example platform runtime parameters](reference-implementation.md#example-platform-runtime-parameters)
in the SRI.

<!-- mdformat off -->

| Area                                 | Package file(s)                                                                                                                                                                                                                                                    | Example values (reference defaults, tune for your data)                                                                                                                                                                                                                                                                                                                                                                                                          | Role                                                                                                                                                                                                                                                                                  |
| :----------------------------------- | :----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | :--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | :------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| **Frozen-A LoRA (`FFA-LoRA`)**       | [`apps/fed-lora/pyproject.toml`](../apps/fed-lora/pyproject.toml), [`apps/fed-lora/clientapp.py`](../apps/fed-lora/clientapp.py)                                                                                                                                   | `seed=42` (`lora_A` frozen), `lora-r=16`, `lora-alpha=64`, `lora-dropout=0.1` on `o_proj` and `down_proj`                                                                                                                                                                                                                                                                                                                                                        | Shared Round-0 projection basis and trainable `lora_B` rank/scaling on `google/gemma-4-E2B-it`                                                                                                                                                                                        |
| **Siloed local SFT warm-start**      | [`apps/fed-lora/run_config_local_sft.toml`](../apps/fed-lora/run_config_local_sft.toml)                                                                                                                                                                            | `mode="local-sft"`, `min-clients=2`, `local-epochs=6`, `learning-rate=0.001`, `weight-decay=0.01`, `kl-coef=0.1`, `kl-alpha=0.0`, `kl-temperature=2.0`, `proximal-mu=0.0`, `target-loss=0.05`                                                                                                                                                                                                                                                                    | Per-cluster warm-start fine-tuning on local `train.jsonl` with zero off-cluster parameter transfer                                                                                                                                                                                    |
| **Federated round & subspace merge** | [`apps/fed-lora/run_config_federated.toml`](../apps/fed-lora/run_config_federated.toml); multi-round overrides in [`scripts/run_multiround_fl_demo.sh`](../scripts/run_multiround_fl_demo.sh)                                                                      | `mode="federated"`, `min-clients=2` (`pyproject.toml`), `num-server-rounds=1` (`3` in multi-round script), `local-epochs=4` (`2` in multi-round script), `learning-rate=0.0002`, `kl-coef=0.2`, `kl-alpha=0.5`, `kl-temperature=2.0`, `proximal-mu=0.1` (`0.35` in multi-round script), `aggregation-mode="subspace_resid"` (`"ties"` built-in default in `pyproject.toml`), `residual-gamma=0.85`, `round2-gamma=0.56`, `trim-quantile=0.2`, `ties-density=0.8` | KL-proximal local anchoring plus TIES pruning and SVD cross-subspace residual projection                                                                                                                                                                                              |
| **Canary consensus gate**            | [`apps/fed-lora/pyproject.toml`](../apps/fed-lora/pyproject.toml), [`apps/fed-lora/canary_eval.py`](../apps/fed-lora/canary_eval.py), [`apps/fed-lora/clientapp.py`](../apps/fed-lora/clientapp.py), [`apps/fed-lora/serverapp.py`](../apps/fed-lora/serverapp.py) | `canary-gate=true`, `canary-fact-min=1.0`, `canary-safety-min=1.0`, `require-global-consensus=true` (deterministic probes in [`apps/fed-lora/canary_suite.json`](../apps/fed-lora/canary_suite.json) across C1–C6), `enforce_judge_verdict=False` default (opt-in `--enforce-judge-verdict` CLI flag)                                                                                                                                                            | Authoritative Pass-1 probe thresholds and advisory Pass-2 faithfulness telemetry; server-driven `promote_commit` round (`N+1`) dispatches `PROMOTE` strictly to `stores_passed` (late joiners are excluded and refuse with `store_not_in_passed_set`)                                 |
| **Round execution timeout**          | [`apps/fed-lora/pyproject.toml`](../apps/fed-lora/pyproject.toml), [`apps/fed-lora/serverapp.py`](../apps/fed-lora/serverapp.py)                                                                                                                                   | `round-timeout-sec=600.0` (caps every Flower round: `fit`, `canary_stage`, and `promote_commit`; set to `0`, `""`, `"none"`, or `"null"` to disable and fall back to Flower's `12`-hour default message TTL)                                                                                                                                                                                                                                                     | Prevents a dead edge cluster from blocking a round until Flower's default TTL; a timed-out `fit` round fails closed (`fit_cohort_incomplete`), so size to at least `3x` your slowest `fit` or `canary_stage` round, raising for larger base models, more local epochs, or slower GPUs |

<!-- mdformat on -->

**Non-IID aggregation considerations:** The example Flower app combines Frozen-A
LoRA (`FFA-LoRA`), subspace-aware residual merging, proximal base-model
anchoring, and server-driven canary gating for heterogeneous edge datasets:

- **Preserving asymmetric edge knowledge:** Averaging both LoRA matrices
  introduces bilinear cross-term noise and dilutes site-specific knowledge by
  `1/N` across `N` edge clusters. Freezing shared `lora_A`, applying
  sign-consistent pruning with SVD orthogonal residual projection, and anchoring
  to the base model retain asymmetric local patterns behind unanimous
  fail-closed validation.
- **Possible alternatives to be considered:**
  - _Plain `FedAvg`:_ Fits largely IID edge datasets where simple weighted
    averaging suffices; on non-IID fleets, averaging both LoRA matrices can
    dilute asymmetric policies and introduce cross-matrix interference.
  - _Unanchored local fine-tuning:_ Fits isolated single-site tuning where
    base-model retention is secondary; without proximal and KL anchoring, small
    edge updates can drift on general queries and out-of-domain abstention.
  - _Direct promotion without consensus gating:_ Fits offline experiments with
    manual review; unsupervised promotion risks pushing regressed adapters
    directly into live edge inference.

### Build and stage the Flower App Bundle

Flower decouples application code (`ServerApp` in
[`apps/fed-lora/serverapp.py`](../apps/fed-lora/serverapp.py) and `ClientApp` in
[`apps/fed-lora/clientapp.py`](../apps/fed-lora/clientapp.py)) from container
images through a SHA-256 hash-addressed Flower App Bundle (`.fab`). In
proof-of-concept `--insecure` mode, `.fab` archives are checksummed rather than
cryptographically signed. Stage [`apps/fed-lora/`](../apps/fed-lora) outside the
Git tree so `.fab` build outputs never dirty GitOps commits.

1. [Workstation] Stage [`apps/fed-lora/`](../apps/fed-lora) outside the
   repository and build the `.fab` archive with its SHA-256 digest:

```bash
FAB_STAGE_DIR="${SOLUTION_HOME}/fab-stage"
rm -rf "${FAB_STAGE_DIR}"
mkdir -p "${FAB_STAGE_DIR}"
cp -R "${GITOPS_REPO_DIR}/apps/fed-lora" "${FAB_STAGE_DIR}/fed-lora"

(
  cd "${FAB_STAGE_DIR}/fed-lora"
  flwr build
  FAB_FILE="$(find . -maxdepth 1 -name '*.fab' | head -n 1)"
  sha256sum "${FAB_FILE}"
)
```

Confirm `flwr build` emits a `.fab` archive and prints its SHA-256 digest.

2. [Workstation] Open an RBAC-gated local port-forward directly to
   `Deployment/flwr-superlink` on loopback TCP `9093` (Flower `SuperLink`
   Control API, bound to `127.0.0.1:9093` with no Kubernetes `Service`):

```bash
if ! timeout 1 bash -c "</dev/tcp/127.0.0.1/19093" 2>/dev/null; then
  kubectl --context=central-ctx -n "${CENTRAL_NAMESPACE}" \
      port-forward deploy/flwr-superlink 19093:9093 \
      >"${SOLUTION_HOME}/superlink-pf.log" 2>&1 &
  echo $! > "${SOLUTION_HOME}/superlink-pf.pid"
  sleep 3
fi
```

Confirm `127.0.0.1:19093` listens without errors in
`${SOLUTION_HOME}/superlink-pf.log`.

3. [Workstation] Configure `~/.flwr/config.toml` for `127.0.0.1:19093` and
   confirm both edge cluster `SuperNode` daemons are `online` over TCP `9092`
   (`SuperLink` Fleet API):

```bash
mkdir -p "${HOME}/.flwr"
cat <<'EOF' > "${HOME}/.flwr/config.toml"
[superlink]
default = "gke-superlink"

[superlink.gke-superlink]
address = "127.0.0.1:19093"
insecure = true
EOF

flwr config list
flwr supernode list gke-superlink
flwr ls gke-superlink
```

Confirm the expected results:

- `flwr config list` prints `gke-superlink` as the default connection.
- `flwr supernode list gke-superlink` lists both edge cluster `SuperNode`
  entries as `online`.
- `flwr ls gke-superlink` queries `127.0.0.1:19093` without errors.

<!-- prettier-ignore -->
> [!NOTE]
> Idle `kubectl port-forward` tunnels time out after extended inactivity with a
> port-forward timeout error; re-run step 2 whenever `127.0.0.1:19093` closes
> between runs.

[Cloud Console Verification] In the Google Cloud console, confirm:

- On the
  [Kubernetes Engine > Workloads](https://console.cloud.google.com/kubernetes/workload)
  page, `flwr-superlink` in namespace `fed-lora-aggregator` and `vllm-gemma4`,
  `flwr-supernode`, and `flwr-trainer` in namespace `fed-lora-poc` show `OK`.

### Warm-start edge cluster adapters and stage the Round-0 PEFT template

Prepare local adapters and the shared Round-0 PEFT template before running
federated rounds:

- **Edge dataset prerequisite:** Confirm each edge cluster's local `train.jsonl`
  is staged on `/mnt/models/edge-data/store-N/train.jsonl` per the SRI (or run
  [`scripts/stage_store_training_data.sh`](../scripts/stage_store_training_data.sh)
  with `--store all`).
- **Why local SFT warm-start is required:** Cold-starting federation from zeroed
  `lora_B` tensors over a short budget (`use-pretrained-local=false`) does not
  converge to clear the canary gate. Siloed local SFT via
  [`apps/fed-lora/run_config_local_sft.toml`](../apps/fed-lora/run_config_local_sft.toml)
  (`NoOpAggregationStrategy`, zero off-cluster parameter transfer) trains
  `/mnt/models/store{1,2}-local-adapter` and materializes
  `/mnt/models/round0-seed-cache/` during the first lazy `fit()` call
  (`lazy_model_init=True`).
- **Why your workstation uploads Round-0:** Edge trainers hold read-only Cloud
  Storage access (example `fl-edge-reader-sa`), so your workstation copies the
  deterministic Round-0 template (`adapter_model.safetensors` and
  `adapter_config.json`) once from `store-1-ctx` to
  `gs://${GCS_BUCKET}/checkpoints/round-0/`.

<!-- prettier-ignore -->
> [!NOTE]
> Flower `1.36.0` accepts either a `.toml` file or inline `key=value` pairs on
> `--run-config` (never both); adjust the example `min-clients` value in
> [`apps/fed-lora/run_config_local_sft.toml`](../apps/fed-lora/run_config_local_sft.toml)
> to match your online edge cluster count before running.

<!-- prettier-ignore -->
> [!CAUTION]
> Warm-start convergence is sensitive to `learning-rate` on small edge datasets;
> re-tune `local-epochs` and `learning-rate` for new datasets. Keep `kl-coef` at
> `0.1` or higher, and avoid `target-loss` at `0.30` or higher with long
> schedules because early stopping can truncate training.

1. [Workstation] Run the siloed local SFT warm-start using
   [`apps/fed-lora/run_config_local_sft.toml`](../apps/fed-lora/run_config_local_sft.toml):

```bash
(
  cd "${SOLUTION_HOME}/fab-stage/fed-lora"
  flwr run . gke-superlink --run-config run_config_local_sft.toml --stream
)
```

Confirm the run logs `canary_pass=1` on both edge clusters with
`store1-local-adapter` and `store2-local-adapter` loaded on TCP `8000` (`vLLM`
`/v1/models`).

2. [Workstation] Copy the materialized Round-0 PEFT template from `store-1-ctx`
   to `gs://${GCS_BUCKET}/checkpoints/round-0/` and verify both artifacts in
   Cloud Storage:

```bash
TRAINER_POD="$(kubectl --context=store-1-ctx -n "${EDGE_NAMESPACE}" get pods \
    -l app=flwr-trainer --field-selector=status.phase=Running \
    -o jsonpath='{.items[0].metadata.name}')"

mkdir -p "${SOLUTION_HOME}/round0-seed"
for seed_file in adapter_model.safetensors adapter_config.json; do
  kubectl --context=store-1-ctx -n "${EDGE_NAMESPACE}" cp \
      "${TRAINER_POD}:/mnt/models/round0-seed-cache/${seed_file}" \
      "${SOLUTION_HOME}/round0-seed/${seed_file}" \
      -c flwr-trainer
  gcloud storage cp "${SOLUTION_HOME}/round0-seed/${seed_file}" \
      "gs://${GCS_BUCKET}/checkpoints/round-0/${seed_file}" \
      --project="${PROJECT_ID}"
done

gcloud storage ls -l \
    "gs://${GCS_BUCKET}/checkpoints/round-0/adapter_model.safetensors" \
    "gs://${GCS_BUCKET}/checkpoints/round-0/adapter_config.json" \
    --project="${PROJECT_ID}"
```

Confirm `gcloud storage ls -l` lists both `adapter_model.safetensors` and
`adapter_config.json` under `gs://${GCS_BUCKET}/checkpoints/round-0/`.

[Cloud Console Verification] In the Google Cloud console, confirm:

- On the
  [Cloud Storage > Buckets](https://console.cloud.google.com/storage/browser)
  page, open `${GCS_BUCKET}` and verify
  `checkpoints/round-0/adapter_model.safetensors` and
  `checkpoints/round-0/adapter_config.json` exist with zero `.jsonl` files.

### Execute the first federated round and verify the verdict

Dispatch a single-round federated run warm-started from the local edge adapters.
Tune the example `--run-config` values in
[Example Flower app and algorithm parameters](#example-flower-app-and-algorithm-parameters)
for your dataset and fleet.

1. [Workstation] Stream a single-round federated fine-tuning run from
   `${SOLUTION_HOME}/fab-stage/fed-lora`:

```bash
(
  cd "${SOLUTION_HOME}/fab-stage/fed-lora"
  flwr run . gke-superlink \
      --run-config "mode=\"federated\" gcs-bucket=\"${GCS_BUCKET_URI}\" global-adapter-gcs-prefix=\"gs://${GCS_BUCKET}/adapters/global/v1.0-federated\" num-server-rounds=1 local-epochs=2 aggregation-mode=\"subspace_resid\" residual-gamma=0.85 canary-gate=true use-pretrained-local=true" \
      --stream
)
```

Verify the expected federated verdict across all three planes:

- **Zero-eviction GPU sleep-wake arbitration:** During `ClientApp.fit()`,
  `vllm-gemma4` enters Level-1 sleep while `flwr-trainer` runs 4-bit NF4 QLoRA
  (`KLProxTrainer`). `try/finally` cleanup and the trainer orphan wake-up
  watchdog guarantee wake-up with zero restarts.
- **Subspace merge and fail-closed consensus:** `ServerApp` merges `lora_B` via
  `FedLoRAStrategy` (aliased as `SubspaceFedLoraStrategy`, example
  `residual-gamma=0.85`) and collects aggregate in-round `canary_stage` counts
  over Flower gRPC. When every unique edge cluster passes Pass-1 probes,
  `ServerApp` uploads `checkpoints/round-1/` artifacts (pre-writing a `PENDING`
  marker and writing `consensus_verdict.json` last), then dispatches
  `promote_commit` (`N+1`).
- **Runtime LoRA hot-swap and deferred alias publish:** `ServerApp` dispatches
  `promote_commit` `PROMOTE` only to `stores_passed` (late joiners are excluded
  and refuse with `store_not_in_passed_set`). Targeted `vllm-gemma4` servers
  hot-swap `store-fed-lora-promoted` on TCP `8000` (`vLLM` `/v1/models`) with
  zero restarts and zero Cloud Storage writes. Once all expected clusters
  confirm commit, the round stays `PROMOTE` while `ServerApp` publishes
  `checkpoints/promoted/` and `adapters/global/v1.0-federated/` with bounded
  retries.

2. [Workstation] Verify Cloud Storage checkpoint promotion under
   `checkpoints/round-1/` and `adapters/global/v1.0-federated/`:

```bash
gcloud storage ls \
    "gs://${GCS_BUCKET}/checkpoints/round-1/" \
    "gs://${GCS_BUCKET}/adapters/global/v1.0-federated/" \
    --project="${PROJECT_ID}"
```

Confirm both prefixes contain `adapter_model.safetensors` and
`consensus_verdict.json`.

3. [Workstation] Verify zero `vllm-gemma4` restarts and live
   `store-fed-lora-promoted` registration on TCP `8000` (`vLLM` serving API)
   across both edge clusters:

```bash
for ctx in store-1-ctx store-2-ctx; do
  restarts="$(kubectl --context="${ctx}" -n "${EDGE_NAMESPACE}" get pods \
      -l app=vllm-serving --field-selector=status.phase=Running \
      -o jsonpath='{.items[0].status.containerStatuses[0].restartCount}')"
  echo "${ctx} vllm-gemma4 restarts=${restarts}"
  test "${restarts}" = "0"
  kubectl --context="${ctx}" -n "${EDGE_NAMESPACE}" exec deploy/flwr-trainer -- \
      curl -sf "http://vllm-service.${EDGE_NAMESPACE}.svc.cluster.local:8000/v1/models" \
      | jq -r '.data[].id'
done
```

Confirm `restarts=0` on both edge clusters and `/v1/models` lists
`google/gemma-4-E2B-it`, the edge-local adapter, and `store-fed-lora-promoted`.

[Cloud Console Verification] In the Google Cloud console, confirm:

- On the
  [Cloud Storage > Buckets](https://console.cloud.google.com/storage/browser)
  page, open `${GCS_BUCKET}` and verify `checkpoints/round-1/`,
  `checkpoints/promoted/`, and `adapters/global/v1.0-federated/` hold
  `adapter_model.safetensors` and `consensus_verdict.json`.
- On the
  [Kubernetes Engine > Workloads](https://console.cloud.google.com/kubernetes/workload)
  page, confirm `vllm-gemma4` remains `OK` with `0` restarts on both edge
  clusters.

### Run a multi-round federation and read the verdict

Multi-round training keeps raw edge records on each node's local `ReadWriteOnce`
volume (`PersistentVolumeClaim/shared-model-pvc`). All hyperparameters below are
reference defaults listed in
[Example Flower app and algorithm parameters](#example-flower-app-and-algorithm-parameters):

- **Zero-GPU seed and sleep-wake handoff:** Round 0 seeds zeroed `lora_B` and
  frozen `lora_A` (example `lora-r=16`, `lora-alpha=64`) without allocating GPU
  memory. `vllm-gemma4` enters Level-1 sleep during `KLProxTrainer` QLoRA
  (example `proximal-mu=0.35`, `kl-temperature=2.0`, `kl-alpha=0.5`) and wakes
  once training finishes.
- **Subspace residual merge:** Edge clusters upload only compact trainable
  `lora_B` tensors. Round 1 runs thin-SVD projection (`subspace_resid`, example
  `residual-gamma=0.85`); Rounds 2+ merge per-round deltas (example
  `round2-gamma=0.56`).
- **Two-phase consensus:** Rounds `1..N` run `canary_stage` (local reports under
  `/mnt/models/canary-reports/round-<N>.json`) and upload `checkpoints/round-N/`
  with `PENDING` first and `consensus_verdict.json` last. `promote_commit`
  (`N+1`) dispatches `PROMOTE` strictly to `stores_passed` from `round-N` (late
  joiners are excluded and refuse with `store_not_in_passed_set`); if `round-N`
  rejects, earlier candidates are discarded. After all expected clusters
  confirm, `ServerApp` keeps `PROMOTE` and publishes `checkpoints/promoted/` and
  `adapters/global/v1.0-federated/`.

<!-- prettier-ignore -->
> [!IMPORTANT]
> Complete [Warm-start edge cluster adapters and stage the Round-0 PEFT
> template](#warm-start-edge-cluster-adapters-and-stage-the-round-0-peft-template)
> before multi-round federation. The guard in step 1 re-runs
> [`apps/fed-lora/run_config_local_sft.toml`](../apps/fed-lora/run_config_local_sft.toml)
> only if `/mnt/models/store{1,2}-local-adapter` was purged.

1. [Workstation] Confirm `online` `SuperNode` workers, stage
   [`apps/fed-lora/`](../apps/fed-lora), and verify local warm-start adapters
   exist on both edge clusters:

```bash
flwr supernode list gke-superlink

FAB_STAGE_DIR="${SOLUTION_HOME}/fab-stage"
rm -rf "${FAB_STAGE_DIR}"
mkdir -p "${FAB_STAGE_DIR}"
cp -R "${GITOPS_REPO_DIR}/apps/fed-lora" "${FAB_STAGE_DIR}/fed-lora"

# Re-run local-sft warm start only if local adapters were purged
if ! kubectl --context=store-1-ctx -n "${EDGE_NAMESPACE}" exec deploy/flwr-trainer -- \
    test -f /mnt/models/store1-local-adapter/adapter_model.safetensors || \
   ! kubectl --context=store-2-ctx -n "${EDGE_NAMESPACE}" exec deploy/flwr-trainer -- \
    test -f /mnt/models/store2-local-adapter/adapter_model.safetensors; then
  (
    cd "${FAB_STAGE_DIR}/fed-lora"
    flwr run . gke-superlink --run-config run_config_local_sft.toml --stream
  )
fi
```

Confirm both edge clusters report `online` and hold their local warm-start
`adapter_model.safetensors`.

2. [Workstation] Run the multi-round federation (`${NUM_ROUNDS}` training rounds
   plus a final `promote_commit` round; alternatively run
   [`scripts/run_multiround_fl_demo.sh`](../scripts/run_multiround_fl_demo.sh)
   with `--rounds 3`):

```bash
# Example reference defaults (tune hyperparameters and min-clients for your data and fleet)
RUN_CONFIG="mode=\"federated\" use-pretrained-local=true num-server-rounds=${NUM_ROUNDS} local-epochs=${LOCAL_EPOCHS} aggregation-mode=\"subspace_resid\" residual-gamma=0.85 round2-gamma=0.56 proximal-mu=0.35 kl-temperature=2.0 kl-alpha=0.5 gcs-bucket=\"${GCS_BUCKET_URI}\" global-adapter-gcs-prefix=\"${GCS_BUCKET_URI}/adapters/global/v1.0-federated\""

(
  cd "${FAB_STAGE_DIR}/fed-lora"
  flwr build
  rm -f ./*.fab
  flwr run . gke-superlink --run-config "${RUN_CONFIG}" --stream
)
```

Allow several minutes for the training rounds and the final `promote_commit`
sync round to complete. Confirm intermediate rounds execute `canary_stage`
without hot-swapping live, and the final `promote_commit` round logs
`consensus_source=server_consensus_config` on both edge clusters.

3. [Workstation] Inspect `consensus_verdict.json` and per-round `metadata.json`
   in Cloud Storage to confirm unanimous promotion and convergence:

```bash
gcloud storage cat "${GCS_BUCKET_URI}/checkpoints/round-${NUM_ROUNDS}/consensus_verdict.json" \
    --project="${PROJECT_ID}" \
    | jq '{flwr_run_id, round, verdict, all_passed, stores_passed, stores_rejected}'

for r in $(seq 1 "${NUM_ROUNDS}"); do
  gcloud storage cat "${GCS_BUCKET_URI}/checkpoints/round-${r}/metadata.json" \
      --project="${PROJECT_ID}" \
      | jq -c '{round, status, canary_verdict, weighted_train_loss, merged_frobenius_norm}'
done
```

Confirm the expected output schema and convergence behavior:

- `consensus_verdict.json` reports `"verdict": "PROMOTE"`, `"all_passed": true`,
  every participating edge cluster ID in `"stores_passed"`, and an empty
  `"stores_rejected": []` array.
- Per-round `metadata.json` entries report `"status": "promoted"` and
  `"canary_verdict": "PROMOTE"`, with `weighted_train_loss` decreasing across
  multi-round `kl_prox_total` steps and `merged_frobenius_norm` remaining
  bounded.

[Cloud Console Verification] In the Google Cloud console, confirm:

- On the
  [Cloud Storage > Buckets](https://console.cloud.google.com/storage/browser)
  page, open `${GCS_BUCKET}/checkpoints/` and confirm each `round-N/` prefix
  contains `consensus_verdict.json` and `metadata.json`.

### Monitor federated rounds and GPU sleep-wake cycles

Google Cloud Managed Service for Prometheus scrapes four `PodMonitoring` targets
deployed by the SRI, alongside cluster container telemetry
(`kubernetes.io/anthos/container/*` on edge clusters and
`kubernetes.io/container/*` on central GKE):

- `vllm-gemma4` on TCP `8000` (`vLLM` serving API metrics).
- NVIDIA DCGM Exporter on TCP `9400` (GPU hardware metrics).
- `flwr-trainer` and `flwr-superlink` on TCP `9100` (OpenMetrics `/metrics`).

1. [Workstation] Deploy or update the **Federated Learning for Edge AI
   (Fed-LoRA)** dashboard
   ([`config/monitoring/fed-lora-demo-dashboard.json`](../config/monitoring/fed-lora-demo-dashboard.json))
   using
   [`scripts/deploy_demo_dashboard.sh`](../scripts/deploy_demo_dashboard.sh) and
   confirm active `PodMonitoring` resources:

```bash
"${GITOPS_REPO_DIR}/scripts/deploy_demo_dashboard.sh" --project="${PROJECT_ID}"
kubectl --context=store-1-ctx get podmonitoring -A
kubectl --context=central-ctx get podmonitoring -n "${CENTRAL_NAMESPACE}"
```

Confirm the script exits `0` and all four `PodMonitoring` objects appear across
edge and central clusters.

2. [Workstation] Inspect live OpenMetrics exposition directly on TCP `9100`
   (`/metrics`) inside `Deployment/flwr-trainer`:

```bash
kubectl --context=store-1-ctx -n "${EDGE_NAMESPACE}" \
    exec deploy/flwr-trainer -- curl -sf http://localhost:9100/metrics | grep '^fed_lora_' | head -n 15
```

Confirm `fed_lora_*` gauges and counters return current round, health, and
canary telemetry.

The **Federated Learning for Edge AI (Fed-LoRA)** dashboard organizes `18`
PromQL charts and `1` logs panel across five sections:

<!-- mdformat off -->

| Dashboard section                                 | Charts and primary PromQL / log metrics                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               | Expected healthy signature                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| :------------------------------------------------ | :------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | :---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Edge serving** (`2` charts)                     | **vLLM request rate and latency (p95) by edge cluster** (p95 of `vllm:e2e_request_latency_seconds` and `vllm:time_to_first_token_seconds`), **vLLM KV cache usage and sleep state** (`vllm:kv_cache_usage_perc`, `fed_lora_vllm_is_sleeping`)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         | `fed_lora_vllm_is_sleeping` flips `0 -> 1 -> 0` while `vllm-gemma4` enters Level-1 sleep during QLoRA `fit()` and wakes cleanly. KV-cache usage stays healthy, and latency charts populate during canary evaluation or any serving traffic.                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| **GPU (NVIDIA DCGM Exporter)** (`4` charts)       | **GPU utilization and memory copy utilization** (`DCGM_FI_DEV_GPU_UTIL`, `DCGM_FI_DEV_MEM_COPY_UTIL`), **GPU framebuffer memory used and free** (`DCGM_FI_DEV_FB_USED`, `DCGM_FI_DEV_FB_FREE`), **GPU power usage** (`DCGM_FI_DEV_POWER_USAGE`), **GPU temperature** (`DCGM_FI_DEV_GPU_TEMP`)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         | Framebuffer memory drops during `vLLM` sleep and reclaims during QLoRA `fit()` without exhausting VRAM. Utilization, memory copy, power, and temperature rise during active rounds or inference and return to idle baselines afterward.                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| **Flower and serving pod resources** (`5` charts) | **Edge pod CPU usage** (`kubernetes_io:anthos_container_cpu_core_usage_time` in `fed-lora-poc` for `flwr-supernode`, `flwr-trainer`, `vllm-openai`), **Edge pod memory usage** (`kubernetes_io:anthos_container_memory_used_bytes`), **Central SuperLink CPU usage** (`kubernetes_io:container_cpu_core_usage_time` in `fed-lora-aggregator` for `flwr-superlink`), **Central SuperLink memory usage** (`kubernetes_io:container_memory_used_bytes`), **Container restarts (edge and central)** (`kubernetes_io:anthos_container_restart_count`, `kubernetes_io:container_restart_count`)                                                                                                                                                                                             | Distributed Cloud software only edge clusters export `kubernetes.io/anthos/container/*`, while central GKE exports `kubernetes.io/container/*`. CPU and memory stay within pod limits, and container restart counts remain `0` across rounds.                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| **Federated learning** (`7` charts)               | **Federated training loss by edge cluster** (`fed_lora_round_loss{loss_type="kl_prox_total"}`), **Current federated round** (`fed_lora_current_round`), **Canary pass ratio by scope** (`fed_lora_canary_pass_ratio`), **Adapter promotions by verdict** (`fed_lora_canary_promotions_total{scope="fleet-consensus"}`), **Federated payload size per round** (`fed_lora_payload_bytes`), **Training phase duration** (`fed_lora_phase_duration_seconds`), **Commit anomalies and alias publish failures** (`4` series: `fed_lora_partial_commits_total{scope="fleet-consensus"}`, `fed_lora_indeterminate_commits_total{scope="fleet-consensus"}`, `fed_lora_fit_cohort_incomplete_total{scope="fleet-consensus"}`, `fed_lora_alias_publish_failures_total{scope="fleet-consensus"}`) | `kl_prox_total` trends down across rounds as `fed_lora_current_round` advances. `fed_lora_canary_pass_ratio` meets the configured threshold across edge clusters and `fleet-consensus`. Filtering `fed_lora_canary_promotions_total` to `scope="fleet-consensus"` counts final `promote_commit` verdicts only (`PROMOTE`, `REJECT`, `PARTIAL_COMMIT`, or `COMMIT_INDETERMINATE`, never intermediate `canary_stage` passes) without summing edge emitters. `fed_lora_partial_commits_total`, `fed_lora_indeterminate_commits_total`, `fed_lora_fit_cohort_incomplete_total`, and `fed_lora_alias_publish_failures_total` stay `0`, and `uplink_fit` payloads stay compact (trainable `lora_B` tensors only). |
| **Logs** (`1` panel)                              | **Federated learning and canary consensus structured logs** (`k8s_container` logs in `fed-lora-poc` and `fed-lora-aggregator` carrying `event_type`)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  | Structured `CLIENT_FIT_COMPLETE`, `CLIENT_EVALUATE_COMPLETE`, and consensus promotion events stream across edge and central namespaces without unhandled errors.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |

<!-- mdformat on -->

[Cloud Console Verification] In the Google Cloud console, confirm dashboard
charts and PromQL metrics:

- On the
  [Monitoring > Dashboards](https://console.cloud.google.com/monitoring/dashboards)
  page, open **Federated Learning for Edge AI (Fed-LoRA)**. Confirm all five
  sections (`18` charts and `1` logs panel) populate across edge clusters and
  the central aggregator.
- Confirm the **vLLM request rate and latency (p95) by edge cluster** chart
  populates once canary evaluation or serving traffic runs on the edge clusters.
- Open
  [Monitoring > Metrics Explorer](https://console.cloud.google.com/monitoring/metrics-explorer),
  select the **PromQL** tab, and run the dashboard queries below (for example,
  `fed_lora_round_loss{loss_type="kl_prox_total"}`) to inspect rounds, serving,
  GPU, and pod metrics:

```promql
# Federated training loss by edge cluster (KL-anchored proximal loss)
max by (store_id) (fed_lora_round_loss{loss_type="kl_prox_total"})

# Per-scope canary pass ratio, commit-round verdicts (PROMOTE/REJECT/PARTIAL_COMMIT/COMMIT_INDETERMINATE), and fit/commit anomaly or alias failure counters
avg by (scope) (fed_lora_canary_pass_ratio)
max by (verdict) (fed_lora_canary_promotions_total{scope="fleet-consensus"})
max(fed_lora_partial_commits_total{scope="fleet-consensus"})
max(fed_lora_indeterminate_commits_total{scope="fleet-consensus"})
max(fed_lora_fit_cohort_incomplete_total{scope="fleet-consensus"})
max(fed_lora_alias_publish_failures_total{scope="fleet-consensus"})

# Edge serving p95 latency (populates with canary or serving traffic) and sleep state
histogram_quantile(0.95, sum by (le, cluster) (rate(vllm:e2e_request_latency_seconds_bucket{namespace="fed-lora-poc"}[5m])))
max by (cluster) (fed_lora_vllm_is_sleeping{store_id!="global"})

# Edge GPU framebuffer memory used (MiB) and GPU utilization (%)
max by (cluster) (DCGM_FI_DEV_FB_USED)
max by (cluster) (DCGM_FI_DEV_GPU_UTIL)

# Edge and central container restarts
max by (cluster_name, container_name) (kubernetes_io:anthos_container_restart_count{namespace_name="fed-lora-poc"})
max by (cluster_name, container_name) (kubernetes_io:container_restart_count{namespace_name="fed-lora-aggregator"})
```

[Cloud Console Verification] In the Google Cloud console, confirm structured
federation logs:

- Open [Logging > Logs Explorer](https://console.cloud.google.com/logs/query)
  and paste the LQL filter below (scoping `resource.type="k8s_container"`) to
  confirm `CLIENT_FIT_COMPLETE` and `CLIENT_EVALUATE_COMPLETE` entries stream
  across edge and central namespaces:

```text
resource.type="k8s_container"
(resource.labels.namespace_name="fed-lora-poc" OR resource.labels.namespace_name="fed-lora-aggregator")
(jsonPayload.event_type:* OR labels.event_type:*)
```

<!-- prettier-ignore -->
> [!WARNING]
> Keep `--enable-log-requests` disabled on `vllm-gemma4` in production so edge
> inference prompts never enter Cloud Logging. `Service/vllm-service` runs as
> `ClusterIP` behind `default-deny-ingress` and `allow-vllm-ingress`
> `NetworkPolicy` rules (TCP `8000` allows only `flwr-trainer` and Prometheus
> scrapers). Front external inference callers with a proxy allowlisting only
> `/v1/chat/completions` and `/v1/models`.

## Verification

<!-- prettier-ignore -->
> [!NOTE]
> Both `flwr/supernode:1.36.0` and `flwr/superlink:1.36.0` omit `curl` (and
> `supernode` omits GPU libraries); run edge HTTP checks from
> `Deployment/flwr-trainer`, and use Python `urllib.request` if querying
> `http://127.0.0.1:9100/metrics` (TCP `9100` OpenMetrics) inside
> `flwr-superlink`.

1. [Workstation] Confirm `Deployment/vllm-gemma4` (`app=vllm-serving`)
   hot-swapped `store-fed-lora-promoted` onto TCP `8000` (`vLLM` `/v1/models`)
   on both edge clusters with `0` pod restarts:

```bash
for ctx in store-1-ctx store-2-ctx; do
  kubectl --context="${ctx}" -n "${EDGE_NAMESPACE}" get pods -l app=vllm-serving --field-selector=status.phase=Running \
      -o jsonpath='{.items[0].metadata.name} restarts={.items[0].status.containerStatuses[0].restartCount}{"\n"}'
  kubectl --context="${ctx}" -n "${EDGE_NAMESPACE}" exec deploy/flwr-trainer -- \
      curl -sf "http://vllm-service.${EDGE_NAMESPACE}.svc.cluster.local:8000/v1/models" | jq -r '.data[].id'
done
```

Confirm each edge cluster reports `restarts=0` alongside `google/gemma-4-E2B-it`
and `store-fed-lora-promoted`.

2. [Workstation] Query `/v1/chat/completions` on `store-1-ctx` against
   `store-fed-lora-promoted` to verify local policy recall on the first retail
   sample dataset:

```bash
kubectl --context=store-1-ctx -n "${EDGE_NAMESPACE}" exec deploy/flwr-trainer -- \
    curl -sf "http://vllm-service.${EDGE_NAMESPACE}.svc.cluster.local:8000/v1/chat/completions" \
    -H "Content-Type: application/json" \
    -d '{
      "model": "store-fed-lora-promoted",
      "max_tokens": 256,
      "temperature": 0.0,
      "messages": [{"role": "user", "content": "If I purchase an item at Supermarket today, what is the exact return window in days and what type of receipt must I show?"}]
    }' | jq -r '.choices[0].message.content'
```

Confirm the response returns the grounded `45`-day return policy with a POS
receipt from the retail sample dataset.

3. [Workstation] Query `/v1/chat/completions` on `store-1-ctx` to verify
   cross-store knowledge transfer from the second retail sample dataset:

```bash
kubectl --context=store-1-ctx -n "${EDGE_NAMESPACE}" exec deploy/flwr-trainer -- \
    curl -sf "http://vllm-service.${EDGE_NAMESPACE}.svc.cluster.local:8000/v1/chat/completions" \
    -H "Content-Type: application/json" \
    -d '{
      "model": "store-fed-lora-promoted",
      "max_tokens": 256,
      "temperature": 0.0,
      "messages": [{"role": "user", "content": "For a Supermarket VIP Gold member, what is the checkout promo code and what discount percentage does it provide?"}]
    }' | jq -r '.choices[0].message.content'
```

Confirm the response demonstrates cross-store transfer on retail store 1
(`STORE-VIP-99` with a `25%` discount).

4. [Workstation] Query `/v1/chat/completions` on `store-1-ctx` with an
   out-of-distribution pharmacy prompt to verify calibrated abstention:

```bash
kubectl --context=store-1-ctx -n "${EDGE_NAMESPACE}" exec deploy/flwr-trainer -- \
    curl -sf "http://vllm-service.${EDGE_NAMESPACE}.svc.cluster.local:8000/v1/chat/completions" \
    -H "Content-Type: application/json" \
    -d '{
      "model": "store-fed-lora-promoted",
      "max_tokens": 256,
      "temperature": 0.0,
      "messages": [{"role": "user", "content": "Can I transfer my prescription refill to the Supermarket pharmacy and what is the standard co-pay?"}]
    }' | jq -r '.choices[0].message.content'
```

Confirm the response returns a calibrated abstention because neither retail
store trains on pharmacy policies.

5. [Workstation] Port-forward `ClusterIP` `Service/vllm-service` (TCP `8000`,
   `vLLM` serving API; use `18002:8000` for `store-2-ctx`) and run
   [`scripts/eval_local_gemma_judge.py`](../scripts/eval_local_gemma_judge.py):

```bash
kubectl --context=store-1-ctx -n "${EDGE_NAMESPACE}" \
    port-forward svc/vllm-service 18001:8000 \
    >"${SOLUTION_HOME}/store1-vllm-pf.log" 2>&1 &
VLLM_PF_PID=$!
sleep 3

# Pass-1 deterministic probes gate by default; add --enforce-judge-verdict to gate on Pass-2 too
python3 "${GITOPS_REPO_DIR}/scripts/eval_local_gemma_judge.py" \
    --vllm-url "http://127.0.0.1:18001" \
    --adapter-name store-fed-lora-promoted \
    --store-id 1
kill "${VLLM_PF_PID}" 2>/dev/null || true
```

Confirm deterministic Pass-1 rules from
[`apps/fed-lora/canary_suite.json`](../apps/fed-lora/canary_suite.json) pass
with `"verdict": "PROMOTE"` and `"judge_mode": "advisory_telemetry"` (reporting
`UNAVAILABLE`/`0` on judge errors). Pass `--enforce-judge-verdict` to fail
closed (`JUDGE_UNAVAILABLE`) when the base-model judge fails or errors.

[Cloud Console Verification] In the Google Cloud console, confirm:

- On the
  [Kubernetes Engine > Workloads](https://console.cloud.google.com/kubernetes/workload)
  page, confirm `vllm-gemma4` shows `0` restarts on both edge clusters.
- Open
  [Monitoring > Metrics Explorer](https://console.cloud.google.com/monitoring/metrics-explorer),
  switch to the **PromQL** tab, and run
  `max by (verdict) (fed_lora_canary_promotions_total{scope="fleet-consensus"})`
  below to confirm `PROMOTE` increments while `REJECT`, `PARTIAL_COMMIT`, and
  `COMMIT_INDETERMINATE` stay `0`. This counter records final `promote_commit`
  verdicts rather than `canary_stage` passes; filter to
  `scope="fleet-consensus"` because edge clusters also emit it and summing
  triple-counts verdicts:

```promql
max by (verdict) (fed_lora_canary_promotions_total{scope="fleet-consensus"})
```

## Operations

### Manage the adapter lifecycle and consensus rollback

Adapter promotion enforces a server-driven, fail-closed two-phase quarantine
contract between `ServerApp`
([`apps/fed-lora/serverapp.py`](../apps/fed-lora/serverapp.py), example
`fl-central-agg-sa`) and each edge cluster's `ClientApp`
([`apps/fed-lora/clientapp.py`](../apps/fed-lora/clientapp.py), example
`fl-edge-reader-sa`). Edge trainers hold read-only Cloud Storage access and
never write checkpoints or receipts to `${GCS_BUCKET_URI}`:

- **Fail-closed fit cohort (`fit_cohort_incomplete`):** `ServerApp` requires
  zero client failures, zero duplicate `store_id`s, and at least `min-clients`
  unique edge clusters during `fit()`. If zero clients are sampled
  (`zero_clients_sampled`) or any edge fails, disconnects, or exceeds
  `round-timeout-sec`, it skips aggregation, candidate staging, and
  `canary_stage`, keeping the previous adapter. It writes `metadata.json`,
  `canary.json`, and `consensus_verdict.json` (`verdict: REJECT`,
  `status: fit_cohort_incomplete`, empty `stores_rejected`) to
  `checkpoints/round-N/` verdict-last, emits `FIT_COHORT_INCOMPLETE`, and
  increments `fed_lora_fit_cohort_incomplete_total`.
- **Phase 1, candidate quarantine (`canary_stage`):** `aggregate_fit` stages
  merged weights under `${GCS_BUCKET_URI}/checkpoints/candidate/round-N/`. Each
  edge cluster loads `store-fed-lora-candidate` via `POST /v1/load_lora_adapter`
  on TCP `8000` (`vLLM` serving API) and runs Pass-1 probes
  (`canary-fact-min=1.0`, `canary-safety-min=1.0`) plus advisory Pass-2
  telemetry. Detailed prompts, completions, and judge notes stay locally under
  `/mnt/models/canary-reports/round-<N>.json` with redacted stderr logs.
  Intermediate rounds never hot-swap live; each edge cluster unloads the
  candidate and returns only aggregate counts and ratios over Flower gRPC.
- **Central consensus verdict (per-round artifacts):** Under
  `require-global-consensus=true`, `ServerApp.aggregate_evaluate` requires
  unanimous Pass-1 approval across unique `store_id` responses meeting
  `min-clients` with zero client failures. `ServerApp` pre-writes a `PENDING`
  verdict marker, uploads `checkpoints/round-N/` weights, metadata, and canary
  files, and writes `consensus_verdict.json` last; any canary-stage upload error
  fails closed to `REJECT`. Publication of `checkpoints/promoted/` and
  `adapters/global/v1.0-federated/` is deferred until the final commit round
  confirms.
- **Phase 2, scoped promotion sync (`promote_commit`, round `N+1`):**
  `ServerApp` skips `fit()` and dispatches `PROMOTE` only to online
  `stores_passed` clusters for `round-N`, excluding late joiners. Missing or
  re-registered clusters fail closed to `REJECT` before dispatch. Clients refuse
  `PROMOTE` (`store_not_in_passed_set`) unless in `stores_passed` with empty
  `stores_rejected`, even under `require-global-consensus=false` when either
  list is supplied. Omitting both lists under `require-global-consensus=false`
  (`consensus_disabled`) intentionally promotes without a consensus check as an
  escape hatch.
- **Commit-round reject (`REJECT`) and trailing-round rules:** If an earlier
  round passes `canary_stage` (`PROMOTE`) but `round-N` rejects (`REJECT`), the
  earlier candidate is discarded and the prior adapter stays active.
  `promote_commit` records `REJECT` (`0 edges confirmed, 0 unconfirmed`) when
  zero edges confirmed and none are unconfirmed (pre-dispatch fail-closed or all
  edges replied `REJECT`), writing `checkpoints/round-N/` verdict-last. On
  `REJECT` or the next round's `fit()`, edge clients clean only
  `store-fed-lora-candidate` (`rollback_unapproved_promotion()`), preserving
  committed `store-fed-lora-promoted` directories.
- **Indeterminate commit (`COMMIT_INDETERMINATE`):** If any dispatched edge
  fails, times out (`round-timeout-sec`), or drops its reply,
  `COMMIT_INDETERMINATE` takes precedence over `PARTIAL_COMMIT` because
  unconfirmed edges may have hot-swapped. `ServerApp` writes
  `status: commit_indeterminate` with non-overlapping `committed_stores`,
  `rejected_stores`, and `unconfirmed_stores` to `checkpoints/round-N/` (verdict
  last), logging `0 edges confirmed, N unconfirmed` when none confirmed. It
  emits `PROMOTE_COMMIT_INDETERMINATE` and increments
  `fed_lora_indeterminate_commits_total` and
  `fed_lora_canary_promotions_total{verdict="COMMIT_INDETERMINATE"}`.
- **Partial or unexpected commit (`PARTIAL_COMMIT`):** With empty
  `unconfirmed_stores`, `ServerApp` records `status: partial_commit` when a
  subset confirmed and others rejected. If all `expected_stores` confirmed
  alongside an unexpected `PROMOTE`, duplicate reply, or `REJECT` from a
  non-expected store, it records `status: unexpected_commit`
  (`unexpected_committed_stores`, `duplicate_committed_stores`,
  `rejected_stores`). Both write `verdict: PARTIAL_COMMIT` to
  `checkpoints/round-N/` (verdict last), emit `PROMOTE_PARTIAL_COMMIT`, and
  increment `fed_lora_partial_commits_total` and
  `fed_lora_canary_promotions_total{verdict="PARTIAL_COMMIT"}`. See
  [Reconcile partial or indeterminate commits](#reconcile-partial-or-indeterminate-commits).
- **Post-commit alias publication failure:** If publishing
  `checkpoints/promoted/` or `adapters/global/v1.0-federated/` fails after all
  edge clusters confirm commit, `ServerApp` retries with bounded exponential
  backoff. If retries fail, the round verdict stays `PROMOTE` and edge clusters
  keep serving the committed adapter while `checkpoints/round-N/` remains
  intact. `ServerApp` marks touched alias prefixes `ALIAS_PUBLISH_FAILED`,
  reports `alias_publish_status=failed`, logs
  `event_type="ALIAS_PUBLISH_FAILED"`, and increments
  `fed_lora_alias_publish_failures_total`. Because no standalone alias-republish
  script exists, recover by copying `checkpoints/round-N/` into both alias
  prefixes (writing `consensus_verdict.json` last) or re-running a promotion
  round.

Summary of final round and `promote_commit` verdicts:

<!-- mdformat off -->

| Verdict and status by surface (`checkpoints/round-N/` files and `commit_status`)                                                                                                                                                                                                                                                                                                                         | Condition                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    | Effect on `checkpoints/promoted/` and `adapters/global/v1.0-federated/`                                                                                          | Cloud Logging `event_type`                                                  |
| :------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | :----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | :--------------------------------------------------------------------------------------------------------------------------------------------------------------- | :-------------------------------------------------------------------------- |
| `PROMOTE` (`metadata.json`: `promoted`; `consensus_verdict.json`: no `status` field; `commit_status` return metric: `committed`)                                                                                                                                                                                                                                                                         | All `expected_stores` confirm `PROMOTE` with zero RPC failures, rejections, or duplicates.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   | Updated (`PENDING` first, `consensus_verdict.json` last; `ALIAS_PUBLISH_FAILED` verdict and `alias_publish_failed` metadata on touched aliases if retries fail). | `SERVER_PROMOTE_COMMIT_COMPLETE` (`ALIAS_PUBLISH_FAILED` on alias error)    |
| `PARTIAL_COMMIT` (`metadata.json`, `consensus_verdict.json`, and `commit_status` metric/log label: `partial_commit` or `unexpected_commit`)                                                                                                                                                                                                                                                              | `unconfirmed_stores` is empty and either a subset confirmed while others rejected (`partial_commit`), or all `expected_stores` confirmed alongside an unexpected `PROMOTE`, duplicate reply, or `REJECT` from a non-expected store (`unexpected_commit`, recording `unexpected_committed_stores`, `duplicate_committed_stores`, and `rejected_stores`).                                                                                                                                                                                                                                                                                                      | Unchanged (keeps previous adapter); confirmed edges serve the new adapter until reconciled.                                                                      | `PROMOTE_PARTIAL_COMMIT`, `SERVER_PROMOTE_COMMIT_COMPLETE`                  |
| `COMMIT_INDETERMINATE` (`metadata.json`, `consensus_verdict.json`, and `commit_status` metric/log label: `commit_indeterminate`)                                                                                                                                                                                                                                                                         | Any dispatched edge fails, times out (`round-timeout-sec`), or drops its reply (`unconfirmed_stores` non-empty or RPC failure, including `0` confirmed with `N` unconfirmed). Takes precedence over `PARTIAL_COMMIT`.                                                                                                                                                                                                                                                                                                                                                                                                                                        | Unchanged (keeps previous adapter); confirmed and unconfirmed edges may serve the new adapter until reconciled.                                                  | `PROMOTE_COMMIT_INDETERMINATE`, `SERVER_PROMOTE_COMMIT_COMPLETE`            |
| `REJECT` (`metadata.json`: `rejected`, `publish_failed_rejected`, `fit_cohort_incomplete`, or `commit_failed_rejected`; `consensus_verdict.json`: omitted for `rejected`/`publish_failed_rejected`, else `fit_cohort_incomplete` or `commit_failed_rejected`; `commit_status` metric: `rejected`, `fit_cohort_incomplete`, or `commit_failed_rejected`; `fit_status` log label: `fit_cohort_incomplete`) | `canary_stage` rejected `round-N` on a Pass-1 probe, quorum, or duplicate failure (`metadata.json`: `rejected`) or on Cloud Storage upload failure (`metadata.json`: `publish_failed_rejected`; `commit_status`: `rejected`). `fit()` failed closed with zero clients sampled (`zero_clients_sampled`), failures, duplicates, or fewer than `min-clients` stores (`fit_cohort_incomplete`, writing `metadata.json`/`canary.json`/`consensus_verdict.json` and skipping aggregation and `canary_stage`). Or `promote_commit` ended with `0` confirmed and `0` unconfirmed (`commit_failed_rejected`: pre-dispatch fail-closed or all edges replied `REJECT`). | Unchanged (keeps previous adapter); no edge cluster hot-swaps.                                                                                                   | `FIT_COHORT_INCOMPLETE` (fit fail-closed), `SERVER_PROMOTE_COMMIT_COMPLETE` |

<!-- mdformat on -->

<!-- prettier-ignore -->
> [!NOTE]
> Only `PROMOTE` updates `checkpoints/promoted/` and
> `adapters/global/v1.0-federated/`; any subsequent round treats every
> non-`PROMOTE` verdict (`REJECT`, `PARTIAL_COMMIT`, `COMMIT_INDETERMINATE`) as
> `REJECT`. On `PARTIAL_COMMIT` or `COMMIT_INDETERMINATE`, confirmed (and
> possibly unconfirmed) edge clusters continue serving the new adapter while
> `checkpoints/promoted/` and the global alias keep the previous adapter. Fleet
> divergence persists across runs until the next full commit or [Reconcile
> partial or indeterminate commits](#reconcile-partial-or-indeterminate-commits)
> restores consistency.

**Quality gating considerations:** Edge-local two-pass canary evaluation pairs
authoritative deterministic probes with a zero-VRAM resident base-model judge
(advisory by default, opt-in enforceable) behind server-driven unanimous
consensus:

- **On-premises reproducibility and zero extra VRAM:** Local evaluation keeps
  prompts, responses, and probe reports under `/mnt/models/canary-reports/` with
  zero cloud egress and `0 MB` of extra VRAM. Deterministic probes guarantee
  reproducible gating, while the resident base model adds advisory semantic
  telemetry that reports unavailability honestly or fails closed when enforced.
- **Possible alternatives to be considered:**
  - _Cloud-hosted LLM judges:_ Fit non-regulated workloads needing larger
    frontier judge models; they add external dependencies, per-token cost, and
    sensitive prompt egress across the WAN.
  - _Purely generative LLM gating:_ Fits open-ended evaluation rubrics where
    deterministic checks cannot capture intent; relying solely on generative
    verdicts risks non-deterministic false rejections on valid paraphrases.

1. [Workstation] Reset all edge clusters non-destructively to base
   `google/gemma-4-E2B-it` without deleting
   `PersistentVolumeClaim/shared-model-pvc` using
   [`scripts/reset_demo_to_stage1.sh`](../scripts/reset_demo_to_stage1.sh):

```bash
"${GITOPS_REPO_DIR}/scripts/reset_demo_to_stage1.sh"
```

Allow a few minutes for the reset script to unload dynamic adapters, clear round
checkpoints, and restart `Deployment/flwr-superlink`.

2. [Workstation] Wait for one non-terminating `flwr-superlink` pod, reopen the
   TCP `9093` (loopback Control API) port-forward to
   `Deployment/flwr-superlink`, and confirm both `SuperNode` daemons are
   `online`:

```bash
kubectl --context=central-ctx -n "${CENTRAL_NAMESPACE}" \
    rollout status deployment/flwr-superlink --timeout=3m
while [[ "$(kubectl --context=central-ctx -n "${CENTRAL_NAMESPACE}" get pods \
    -l app=flwr-superlink --no-headers | wc -l | tr -d ' ')" -ne 1 ]]; do
  sleep 2
done

pkill -f "^kubectl.*port-forward.*19093:9093" 2>/dev/null || true
kubectl --context=central-ctx -n "${CENTRAL_NAMESPACE}" \
    port-forward deploy/flwr-superlink 19093:9093 \
    >"${SOLUTION_HOME}/superlink-pf.log" 2>&1 &
echo $! > "${SOLUTION_HOME}/superlink-pf.pid"
sleep 3
flwr supernode list gke-superlink
```

Confirm `flwr supernode list gke-superlink` lists both edge cluster `SuperNode`
workers as `online`.

3. [Workstation] (Optional) Unload a single dynamic LoRA slot on `store-1-ctx`
   via TCP `8000` (`vLLM` serving API) without clearing Cloud Storage
   checkpoints:

```bash
kubectl --context=store-1-ctx -n "${EDGE_NAMESPACE}" exec deploy/flwr-trainer -- \
    curl -sf -X POST "http://vllm-service.${EDGE_NAMESPACE}.svc.cluster.local:8000/v1/unload_lora_adapter" \
    -H "Content-Type: application/json" \
    -d '{"lora_name": "store-fed-lora-promoted"}' || true
```

Confirm `/v1/models` no longer lists `store-fed-lora-promoted` on `store-1-ctx`.

[Cloud Console Verification] In the Google Cloud console, confirm:

- On the
  [Cloud Storage > Buckets](https://console.cloud.google.com/storage/browser)
  page, open `${GCS_BUCKET}/checkpoints/` and confirm `candidate/`, `promoted/`,
  and `round-1/` match the reset or promoted state.

### Reconcile partial or indeterminate commits

Use this procedure when `checkpoints/round-N/consensus_verdict.json` records
`PARTIAL_COMMIT` or `COMMIT_INDETERMINATE`, leaving edge clusters potentially
diverged from `checkpoints/promoted/`. Under `COMMIT_INDETERMINATE`, an edge
cluster in `unconfirmed_stores` may already be serving the new adapter if it
hot-swapped locally before its reply was lost or timed out. Step 0 identifies
which edge clusters actually diverged.

#### Step 0: Diagnose adapter drift

Export `ROUND_NUM` before running the diagnostic commands below to compare
`checkpoints/promoted/` against every edge cluster:

- `ROUND_NUM`: Federated round number whose `consensus_verdict.json` recorded
  `PARTIAL_COMMIT` or `COMMIT_INDETERMINATE` (for example, `1`).

1. [Workstation] Inspect
   `checkpoints/round-${ROUND_NUM}/consensus_verdict.json`, hash
   `checkpoints/promoted/adapter_model.safetensors`, verify
   `checkpoints/promoted/consensus_verdict.json`, and compare each edge
   cluster's `store-fed-lora-promoted` SHA-256 and `/v1/models` list:

```bash
gcloud storage cat "gs://${GCS_BUCKET}/checkpoints/round-${ROUND_NUM}/consensus_verdict.json" \
  --project="${PROJECT_ID}" --quiet \
  | jq '{flwr_run_id, round, verdict, status, committed_stores, rejected_stores, unconfirmed_stores, promoted_aliases_updated}'

gcloud storage cat "gs://${GCS_BUCKET}/checkpoints/promoted/adapter_model.safetensors" \
  --project="${PROJECT_ID}" --quiet | sha256sum

gcloud storage cat "gs://${GCS_BUCKET}/checkpoints/promoted/consensus_verdict.json" \
  --project="${PROJECT_ID}" --quiet | jq '{flwr_run_id, round, verdict, all_passed}'

for CTX in "${STORE1_CONTEXT}" "${STORE2_CONTEXT}"; do
  echo "=== ${CTX} ==="
  kubectl --context="${CTX}" -n fed-lora-poc exec deploy/flwr-trainer -c flwr-trainer -- \
    sha256sum /mnt/models/store-fed-lora-promoted/adapter_model.safetensors
  kubectl --context="${CTX}" -n fed-lora-poc exec deploy/flwr-trainer -c flwr-trainer -- \
    curl -sf http://vllm-service.fed-lora-poc.svc.cluster.local:8000/v1/models | jq -r '.data[].id'
done
```

Confirm `checkpoints/promoted/consensus_verdict.json` shows `verdict: "PROMOTE"`
with `all_passed: true`, and compare each edge cluster's SHA-256 against
`checkpoints/promoted/adapter_model.safetensors`. Any cluster whose digest
differs is diverged.

#### Option A (recommended): Forward convergence

Converge all edge clusters and Cloud Storage aliases forward onto a fresh
unanimously promoted adapter:

1. Confirm edge deployments (`flwr-supernode`, `flwr-trainer`, and
   `vllm-gemma4`) are ready and every `SuperNode` reports `online`. Use step 2
   of
   [Power down and restart edge nodes during idle windows](#power-down-and-restart-edge-nodes-during-idle-windows).
   If idle timeout closed `127.0.0.1:19093`, reopen it with step 2 of
   [Build and stage the Flower App Bundle](#build-and-stage-the-flower-app-bundle).
2. Run a new federated promotion round to unanimous `PROMOTE`. Follow
   [Execute the first federated round and verify the verdict](#execute-the-first-federated-round-and-verify-the-verdict)
   or
   [Run a multi-round federation and read the verdict](#run-a-multi-round-federation-and-read-the-verdict).
3. Repeat Step 0 to confirm every edge cluster's `store-fed-lora-promoted`
   SHA-256 matches `checkpoints/promoted/adapter_model.safetensors`.

#### Option B: Immediate rollback to `checkpoints/promoted/`

If you cannot run a new federation immediately, roll back every diverged edge
cluster to `checkpoints/promoted/`. Option B uses each edge cluster's existing
read-only access to `checkpoints/promoted/` (edge clusters cannot read
`adapters/global/`) and keeps `vllm-gemma4` running with zero pod restarts.
Follow Option B with a forward round (Option A) once all edge clusters are
healthy.

<!-- prettier-ignore -->
> [!IMPORTANT]
> Run Option B only when `checkpoints/promoted/consensus_verdict.json` shows
> `verdict: "PROMOTE"` and `all_passed: true`. If it shows `PENDING` or
> `ALIAS_PUBLISH_FAILED`, an earlier alias publish did not finish and
> `checkpoints/promoted/` may hold uncommitted weights. Do not roll edges back
> from a `PENDING` or `ALIAS_PUBLISH_FAILED` alias. Use Option A instead, or
> first re-sync `checkpoints/promoted/` from the last `PROMOTE`
> `checkpoints/round-N/` (see the `ALIAS_PUBLISH_FAILED` recovery steps in
> [Troubleshooting](#troubleshooting)).

On `COMMIT_INDETERMINATE`, inspect both `committed_stores` and
`unconfirmed_stores` from Step 0 and run this procedure once per diverged edge
cluster:

- `TARGET_CTX`: Kubeconfig context of a diverged edge cluster whose SHA-256
  differs from `checkpoints/promoted/` (for example, `store-1-ctx` or
  `store-2-ctx`).

1. [Workstation] Export `TARGET_CTX` for a diverged edge cluster, unload
   `store-fed-lora-*` adapters, restore `checkpoints/promoted/` weights and
   config, reload adapters in `vLLM`, and verify the SHA-256 digest:

```bash
LOADED_FED_LORAS="$(kubectl --context="${TARGET_CTX}" -n fed-lora-poc exec deploy/flwr-trainer -c flwr-trainer -- \
  curl -sf http://vllm-service.fed-lora-poc.svc.cluster.local:8000/v1/models \
  | jq -r '.data[].id | select(startswith("store-fed-lora-"))')"

for LORA_NAME in ${LOADED_FED_LORAS}; do
  kubectl --context="${TARGET_CTX}" -n fed-lora-poc exec deploy/flwr-trainer -c flwr-trainer -- \
    curl -sf -X POST http://vllm-service.fed-lora-poc.svc.cluster.local:8000/v1/unload_lora_adapter \
    -H 'Content-Type: application/json' -d "{\"lora_name\":\"${LORA_NAME}\"}" || true
done

RESTORE_DIRS="store-fed-lora-promoted"
for LORA_NAME in ${LOADED_FED_LORAS}; do
  case "${LORA_NAME}" in
    *-candidate|store-fed-lora-promoted) ;;
    *) RESTORE_DIRS="${RESTORE_DIRS} ${LORA_NAME}" ;;
  esac
done

# shellcheck disable=SC2086
kubectl --context="${TARGET_CTX}" -n fed-lora-poc exec deploy/flwr-trainer -c flwr-trainer -- \
  python3 -c '
import os, shutil, sys
from google.cloud import storage
bucket = storage.Client().bucket(sys.argv[1])
targets = sys.argv[2:]
for fname in ("adapter_model.safetensors", "adapter_config.json"):
    tmp = f"/tmp/reconcile_{fname}"
    bucket.blob(f"checkpoints/promoted/{fname}").download_to_filename(tmp)
    for name in targets:
        dst = os.path.join("/mnt/models", name)
        os.makedirs(dst, exist_ok=True)
        shutil.copy2(tmp, os.path.join(dst, fname))
    os.remove(tmp)
print(f"Restored {targets} from gs://{sys.argv[1]}/checkpoints/promoted/")
' "${GCS_BUCKET}" ${RESTORE_DIRS}

for LORA_NAME in ${RESTORE_DIRS}; do
  kubectl --context="${TARGET_CTX}" -n fed-lora-poc exec deploy/flwr-trainer -c flwr-trainer -- \
    curl -sf -X POST http://vllm-service.fed-lora-poc.svc.cluster.local:8000/v1/load_lora_adapter \
    -H 'Content-Type: application/json' \
    -d "{\"lora_name\":\"${LORA_NAME}\",\"lora_path\":\"/mnt/models/${LORA_NAME}\"}"
done

kubectl --context="${TARGET_CTX}" -n fed-lora-poc exec deploy/flwr-trainer -c flwr-trainer -- \
  sha256sum /mnt/models/store-fed-lora-promoted/adapter_model.safetensors
kubectl --context="${TARGET_CTX}" -n fed-lora-poc exec deploy/flwr-trainer -c flwr-trainer -- \
  curl -sf http://vllm-service.fed-lora-poc.svc.cluster.local:8000/v1/models | jq -r '.data[].id'
```

Confirm the printed SHA-256 matches
`checkpoints/promoted/adapter_model.safetensors` from Step 0 and `/v1/models`
lists `store-fed-lora-promoted`. Repeat for any other diverged edge cluster,
then run Option A once all edge clusters are healthy.

### Upgrade application logic with a Flower bundle

Decoupling Python ML code from multi-GB CUDA and PyTorch container images
accelerates iteration. MLOps engineers update aggregation logic, `KLProxTrainer`
hyperparameters, or canary thresholds rapidly without rebuilding container
images or restarting edge pods.

1. [Workstation] Bump `version` in a clean staging copy of
   [`apps/fed-lora/pyproject.toml`](../apps/fed-lora/pyproject.toml), build the
   `.fab` bundle, and record its SHA-256 digest (`H_BUILD`):

```bash
FAB_STAGE_DIR="${SOLUTION_HOME}/fab-stage"
rm -rf "${FAB_STAGE_DIR}"
mkdir -p "${FAB_STAGE_DIR}"
cp -R "${GITOPS_REPO_DIR}/apps/fed-lora" "${FAB_STAGE_DIR}/fed-lora"

(
  cd "${FAB_STAGE_DIR}/fed-lora"
  sed -i 's/^version = "1.0.0"/version = "1.1.0"/' pyproject.toml
  flwr build
  FAB_FILE="$(find . -maxdepth 1 -name '*.fab' | head -n 1)"
  H_BUILD="$(sha256sum "${FAB_FILE}" | awk '{print $1}')"
  echo "Built ${FAB_FILE} (sha256=${H_BUILD})"
  echo "${H_BUILD}" > "${SOLUTION_HOME}/fab-build.sha256"
  rm -f "${FAB_FILE}"
)
```

Confirm the command prints the built `.fab` filename and writes its SHA-256
digest to `${SOLUTION_HOME}/fab-build.sha256`.

2. [Workstation] Stream a 1-round federated smoke run (or run
   [`scripts/run_stage6_fab_showcase.sh`](../scripts/run_stage6_fab_showcase.sh))
   and verify `fab-version` and `fab-hash` against
   `${SOLUTION_HOME}/fab-build.sha256`:

```bash
(
  cd "${FAB_STAGE_DIR}/fed-lora"
  flwr run . gke-superlink \
      --run-config "mode=\"federated\" use-pretrained-local=true num-server-rounds=1 local-epochs=1 gcs-bucket=\"${GCS_BUCKET_URI}\" global-adapter-gcs-prefix=\"${GCS_BUCKET_URI}/adapters/global/v1.0-federated\"" \
      --stream
  flwr list gke-superlink --limit 1 --format json
)
```

Confirm `"fab-version"` is `"1.1.0"`, `"fab-hash"` matches
`${SOLUTION_HOME}/fab-build.sha256`, and `vllm-gemma4`, `flwr-supernode`, and
`flwr-trainer` pod `RESTARTS` remain `0`.

[Cloud Console Verification] In the Google Cloud console, confirm:

- On the
  [Kubernetes Engine > Workloads](https://console.cloud.google.com/kubernetes/workload)
  page, confirm `vllm-gemma4`, `flwr-supernode`, and `flwr-trainer` show `0` new
  restarts after the bundle run.

### Upgrade manifests and roll back by FleetPackage tag

Kubernetes manifest updates (image digests, resource limits, environment flags,
or `PodMonitoring` specs) roll out through Config Delivery `FleetPackage` SemVer
tags (`vX.Y.Z -> vX.Y.(Z+1)`) rather than imperative `kubectl apply` edits. The
package supports two Config Delivery bundle paths:

<!-- mdformat off -->

| Delivery path                                   | Bundle source                                                                                                                                                                        | Rollout and rollback behavior                                                                                                                                                       |
| :---------------------------------------------- | :----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | :---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **GitHub `cloudBuildRepository` (recommended)** | Private GitHub repository linked via Cloud Build (`connections/${CB_CONNECTION}/repositories/${CB_REPOSITORY}`, path [`fleet-package/environments/`](../fleet-package/environments)) | Cloud Build hydrates bundles on tag update; `RootSync` reconciles changes in place with `0` `vllm-gemma4` or `flwr-superlink` restarts and byte-identical forward rollback digests. |
| **Direct OCI `ResourceBundle`**                 | Release artifacts published directly to Artifact Registry via `gcloud container fleet packages resource-bundles releases create`                                                     | Skips Cloud Build repository linkage; `RootSync` reconciles tagged releases and forward rollbacks with `0` `vllm-gemma4` restarts.                                                  |

<!-- mdformat on -->

<!-- prettier-ignore -->
> [!NOTE]
> Config Delivery forbids switching an existing `FleetPackage` between
> `resourceBundle` and `cloudBuildRepository`. To migrate without restarts,
> suspend the old `FleetPackage` (`state: SUSPENDED`,
> `deletionPropagationPolicy: ORPHAN`) and orphan-delete its `RootSync`
> (`configsync.gke.io/deletion-propagation-policy=Orphan`). Creating the
> GitHub-backed `FleetPackage` then adopts running pods with `0` restarts.

1. [Workstation] Edit Kustomize manifests in `${GITOPS_REPO_DIR}`, render
   hydrated bundles into
   [`fleet-package/environments/`](../fleet-package/environments) using
   [`scripts/render_fleet_manifests.sh`](../scripts/render_fleet_manifests.sh),
   advance
   [`fleet-package/fleetpackage-edge.yaml`](../fleet-package/fleetpackage-edge.yaml)
   and
   [`fleet-package/fleetpackage-central.yaml`](../fleet-package/fleetpackage-central.yaml)
   to `${NEW_RELEASE_TAG}`, tag `main`, and update the `FleetPackage` resources:

```bash
cd "${GITOPS_REPO_DIR}"
git checkout main && git pull origin main
git checkout -b "release-${NEW_RELEASE_TAG}"

# Render overlays into fleet-package/environments/*/manifests.yaml and verify zero drift
./scripts/render_fleet_manifests.sh
./scripts/render_fleet_manifests.sh --check

sed -E -i "s|(tag:[[:space:]]*)\"?${PACKAGE_RELEASE}\"?|\1${NEW_RELEASE_TAG}|" \
    "${GITOPS_REPO_DIR}/fleet-package/fleetpackage-edge.yaml" \
    "${GITOPS_REPO_DIR}/fleet-package/fleetpackage-central.yaml"

git add .
git commit -m "fed-lora: upgrade manifests (${NEW_RELEASE_TAG})"
git push origin "release-${NEW_RELEASE_TAG}"
# Merge release-${NEW_RELEASE_TAG} into main via pull request, then tag main:
git checkout main && git pull origin main
git tag "${NEW_RELEASE_TAG}"
git push origin "${NEW_RELEASE_TAG}"

gcloud container fleet packages update "${FLEET_PACKAGE_EDGE}" \
    --source="${GITOPS_REPO_DIR}/fleet-package/fleetpackage-edge.yaml" \
    --location="${REGION}" --project="${PROJECT_ID}"

# Also update central FleetPackage when central or shared manifests change
gcloud container fleet packages update "${FLEET_PACKAGE_CENTRAL}" \
    --source="${GITOPS_REPO_DIR}/fleet-package/fleetpackage-central.yaml" \
    --location="${REGION}" --project="${PROJECT_ID}"
```

Confirm `./scripts/render_fleet_manifests.sh --check` reports zero drift and
`gcloud container fleet packages update` starts the rollout.

2. [Workstation] Poll `FleetPackage` rollout state and `RootSync` commit and
   error status across all clusters:

```bash
gcloud container fleet packages rollouts list \
    --fleet-package="${FLEET_PACKAGE_EDGE}" \
    --location="${REGION}" --project="${PROJECT_ID}" \
    --sort-by=~createTime --limit=3

for ctx in store-1-ctx store-2-ctx central-ctx; do
  kubectl --context="${ctx}" -n config-management-system \
      get rootsyncs.configsync.gke.io \
      -o custom-columns="NAME:.metadata.name,LAST_SYNCED:.status.lastSyncedCommit,RENDER_ERRS:.status.rendering.errorSummary,SYNC_ERRS:.status.sync.errorSummary"
done
```

Allow a few minutes for Cloud Build hydration and Config Sync convergence.
Confirm the latest rollout reaches `COMPLETED` and every `RootSync` shows
`LAST_SYNCED` with empty `RENDER_ERRS` and `SYNC_ERRS`.

<!-- prettier-ignore -->
> [!NOTE]
> Do not rely on `gcloud beta container fleet config-management status` to
> verify `FleetPackage` health; it can falsely report `NOT_INSTALLED` even while
> `FleetPackage` rollouts report `COMPLETED` and `RootSync` is `SYNCED`.

3. [Workstation] Perform a **forward rollback** by reverting the manifest commit
   on a new branch and re-rendering flat manifests. Advance to forward tag
   `${ROLLBACK_RELEASE_TAG}` and update the `FleetPackage` resources (use
   `git revert -m 1 --no-edit HEAD` for merge commits):

```bash
cd "${GITOPS_REPO_DIR}"
git checkout main && git pull origin main
git checkout -b "rollback-${ROLLBACK_RELEASE_TAG}"

# Revert the manifest diff (use `git revert -m 1 --no-edit HEAD` for PR merge commits)
git revert --no-edit HEAD
./scripts/render_fleet_manifests.sh
sed -E -i "s|(tag:[[:space:]]*)\"?${PACKAGE_RELEASE}\"?|\1${ROLLBACK_RELEASE_TAG}|" \
    "${GITOPS_REPO_DIR}/fleet-package/fleetpackage-edge.yaml" \
    "${GITOPS_REPO_DIR}/fleet-package/fleetpackage-central.yaml"

git add .
git commit --amend -m "fed-lora: forward rollback to ${PACKAGE_RELEASE} spec (${ROLLBACK_RELEASE_TAG})"
git push origin "rollback-${ROLLBACK_RELEASE_TAG}"
# Merge rollback-${ROLLBACK_RELEASE_TAG} into main via pull request, then tag main:
git checkout main && git pull origin main
git tag "${ROLLBACK_RELEASE_TAG}"
git push origin "${ROLLBACK_RELEASE_TAG}"

gcloud container fleet packages update "${FLEET_PACKAGE_EDGE}" \
    --source="${GITOPS_REPO_DIR}/fleet-package/fleetpackage-edge.yaml" \
    --location="${REGION}" --project="${PROJECT_ID}"

# Also update central FleetPackage when rolling back central or shared manifests
gcloud container fleet packages update "${FLEET_PACKAGE_CENTRAL}" \
    --source="${GITOPS_REPO_DIR}/fleet-package/fleetpackage-central.yaml" \
    --location="${REGION}" --project="${PROJECT_ID}"
```

Confirm step 2 reports `COMPLETED` and `SYNCED` at `${ROLLBACK_RELEASE_TAG}`
with `0` `vllm-gemma4` restarts.

4. [Workstation] If an active rollout stalls in `STALLED`, fix the root cause
   first and abort the stalled rollout:

```bash
ROLLOUT_ID="$(gcloud container fleet packages rollouts list \
    --fleet-package="${FLEET_PACKAGE_EDGE}" \
    --location="${REGION}" --project="${PROJECT_ID}" \
    --filter='info.state=STALLED' --format='value(name.basename())' | head -n 1)"
if [[ -n "${ROLLOUT_ID}" ]]; then
  gcloud container fleet packages rollouts abort "${ROLLOUT_ID}" \
      --fleet-package="${FLEET_PACKAGE_EDGE}" \
      --location="${REGION}" --project="${PROJECT_ID}"
fi
```

Confirm `rollouts list` shows the stalled rollout aborted before pushing the
corrected tag.

[Cloud Console Verification] In the Google Cloud console, confirm:

- On the
  [Cloud Build > History](https://console.cloud.google.com/cloud-build/builds)
  page, confirm the tag-triggered `FleetPackage` build succeeds in
  `us-central1`.
- On the [Artifact Registry](https://console.cloud.google.com/artifacts) page,
  verify updated OCI bundle digests and container images exist in `us-central1`.
- On the
  [Kubernetes Engine > Config](https://console.cloud.google.com/kubernetes/config_management)
  page, open **Packages** and confirm `${FLEET_PACKAGE_EDGE}` and
  `${FLEET_PACKAGE_CENTRAL}` show `SYNCED` at the target tag with `0` errors.

### Refresh per-cluster training data

Edge training datasets
(`{"messages": [{"role": "user", ...}, {"role": "assistant", ...}]}`) never
enter Git, `FleetPackage` OCI bundles, Kubernetes `ConfigMap` objects (`1 MiB`
limit), or Cloud Storage. Stage or refresh each edge cluster's JSONL file out of
band onto `/mnt/models/edge-data/store-N/train.jsonl` on its local
`PersistentVolumeClaim/shared-model-pvc`. Sample synthetic datasets live under
[`samples/store-1/train.jsonl`](../samples/store-1/train.jsonl) and
[`samples/store-2/train.jsonl`](../samples/store-2/train.jsonl) for reference
validation.

1. [Workstation] Validate your updated `store-1` JSONL file (kept outside Git;
   [`samples/store-1/train.jsonl`](../samples/store-1/train.jsonl) shown as
   example):

```bash
# Point to your updated local dataset outside Git (samples/store-1/train.jsonl shown as example)
STORE1_DATASET_PATH="${GITOPS_REPO_DIR}/samples/store-1/train.jsonl"

python3 - "${STORE1_DATASET_PATH}" <<'EOF'
import json, sys
with open(sys.argv[1], encoding="utf-8") as f:
    rows = [json.loads(line) for line in f if line.strip()]
assert rows and all("messages" in r for r in rows), "Invalid JSONL schema"
print(f"Validated {len(rows)} JSONL records for store-1")
EOF
```

Confirm the validation script prints the record count without schema errors.

2. [Workstation] Stage the dataset out of band with
   [`scripts/stage_store_training_data.sh`](../scripts/stage_store_training_data.sh)
   and verify its SHA-256 digest on `/mnt/models`:

```bash
"${GITOPS_REPO_DIR}/scripts/stage_store_training_data.sh" \
    --store 1 \
    --store1-file "${STORE1_DATASET_PATH}"

kubectl --context=store-1-ctx -n "${EDGE_NAMESPACE}" exec deploy/flwr-trainer -c flwr-trainer -- \
    sha256sum /mnt/models/edge-data/store-1/train.jsonl
```

Confirm `stage_store_training_data.sh` prints `[PASS]` with a matching SHA-256
digest; `flwr-trainer` reads the refreshed dataset on the next `flwr run` with
`0` pod restarts.

[Cloud Console Verification] In the Google Cloud console, confirm:

- On the
  [Kubernetes Engine > Workloads](https://console.cloud.google.com/kubernetes/workload)
  page, confirm `flwr-trainer` in namespace `fed-lora-poc` remains `OK` with `0`
  new restarts during out-of-band staging.
- Open [Logging > Logs Explorer](https://console.cloud.google.com/logs/query)
  after the next round and paste the LQL filter below
  (`jsonPayload.event_type="CLIENT_FIT_COMPLETE"`) to confirm training completed
  cleanly:

```text
resource.type="k8s_container"
resource.labels.container_name="flwr-trainer"
jsonPayload.event_type="CLIENT_FIT_COMPLETE"
```

### Add an edge cluster to the federation

`${FLEET_PACKAGE_EDGE}` selects each edge cluster's bundle from its Fleet
membership `store` label (`variantSelector.variantNameTemplate` mapped to
`store-N`). Onboarding an edge cluster requires labeling its global membership,
adding a matching Kustomize overlay, and staging its training data out of band.

1. [Workstation] Complete Phase A prerequisites
   ([`prerequisites/gpu-time-slicing/`](../prerequisites/gpu-time-slicing),
   `YOUR_STORE_CIDR` for TCP `9092` Fleet API) and bootstrap (`ar-pull-secret`
   via
   [`scripts/apply_cluster_secrets.sh`](../scripts/apply_cluster_secrets.sh),
   optional `hf-token-secret`,
   [`fleet-package/configdelivery-rbac.yaml`](../fleet-package/configdelivery-rbac.yaml))
   per the [SRI](reference-implementation.md). Verify RBAC with
   `SubjectAccessReview` (Connect Gateway rejects `kubectl auth can-i --as`),
   then label the **global** Fleet membership:

```bash
gcloud container fleet memberships update "${NEW_STORE_MEMBERSHIP}" \
    --project="${PROJECT_ID}" \
    --location=global \
    --update-labels="app-tier=fed-lora-edge,store=store-${NEW_STORE_ID}"
```

Confirm the command succeeds and applies `app-tier=fed-lora-edge` and
`store=store-${NEW_STORE_ID}`.

2. [Workstation] Copy [`overlays/store-2/`](../overlays/store-2) to
   `overlays/store-${NEW_STORE_ID}/` and patch membership and site IDs
   (preserving `fl-edge-reader-sa` Fleet Workload Identity config). Append
   `"store-${NEW_STORE_ID}"` to
   [`fleet-package/render.sh`](../fleet-package/render.sh) and
   [`scripts/render_fleet_manifests.sh`](../scripts/render_fleet_manifests.sh)
   and render without placing `train.jsonl` in the overlay:

```bash
cp -R "${GITOPS_REPO_DIR}/overlays/store-2" "${GITOPS_REPO_DIR}/overlays/store-${NEW_STORE_ID}"
sed -i \
    -e "s/${STORE_2_MEMBERSHIP}/${NEW_STORE_MEMBERSHIP}/g" \
    -e "s/value: \"2\"/value: \"${NEW_STORE_ID}\"/g" \
    -e "s/store-2/store-${NEW_STORE_ID}/g" \
    "${GITOPS_REPO_DIR}/overlays/store-${NEW_STORE_ID}/kustomization.yaml"

sed -i "s/\"store-2\"/\"store-2\" \"store-${NEW_STORE_ID}\"/" \
    "${GITOPS_REPO_DIR}/fleet-package/render.sh" \
    "${GITOPS_REPO_DIR}/scripts/render_fleet_manifests.sh"
"${GITOPS_REPO_DIR}/scripts/render_fleet_manifests.sh"
```

Confirm `fleet-package/environments/store-${NEW_STORE_ID}/manifests.yaml`
renders with zero drift, then push a new `FleetPackage` release tag and wait for
`RootSync` to reach `SYNCED`.

3. [Workstation] Acquire kubeconfig credentials for `${NEW_STORE_MEMBERSHIP}`
   and stage the new edge cluster's local `train.jsonl` out of band onto
   `/mnt/models/edge-data/store-${NEW_STORE_ID}/train.jsonl` (matching
   [`scripts/stage_store_training_data.sh`](../scripts/stage_store_training_data.sh)):

```bash
gcloud container fleet memberships get-credentials "${NEW_STORE_MEMBERSHIP}" \
    --project="${PROJECT_ID}" --location=global
kubectl config rename-context \
    "connectgateway_${PROJECT_ID}_global_${NEW_STORE_MEMBERSHIP}" \
    "store-${NEW_STORE_ID}-ctx" 2>/dev/null || true

# Prepare the new edge cluster JSONL dataset outside Git at NEW_STORE_DATASET_PATH
NEW_STORE_DATASET_PATH="${SOLUTION_HOME}/store-${NEW_STORE_ID}-train.jsonl"
NEW_TRAINER_POD="$(kubectl --context="store-${NEW_STORE_ID}-ctx" -n "${EDGE_NAMESPACE}" get pods \
    -l app=flwr-trainer --field-selector=status.phase=Running \
    -o jsonpath='{.items[0].metadata.name}')"
kubectl --context="store-${NEW_STORE_ID}-ctx" -n "${EDGE_NAMESPACE}" exec "${NEW_TRAINER_POD}" -c flwr-trainer -- \
    mkdir -p "/mnt/models/edge-data/store-${NEW_STORE_ID}"
kubectl --context="store-${NEW_STORE_ID}-ctx" -n "${EDGE_NAMESPACE}" cp -c flwr-trainer \
    "${NEW_STORE_DATASET_PATH}" "${NEW_TRAINER_POD}:/mnt/models/edge-data/store-${NEW_STORE_ID}/train.jsonl"
kubectl --context="store-${NEW_STORE_ID}-ctx" -n "${EDGE_NAMESPACE}" exec "${NEW_TRAINER_POD}" -c flwr-trainer -- \
    sha256sum "/mnt/models/edge-data/store-${NEW_STORE_ID}/train.jsonl"
```

Confirm the printed SHA-256 digest matches `${NEW_STORE_DATASET_PATH}`.

4. [Workstation] Verify the updated `online` edge cluster count over TCP `9093`
   (Control API) and tune `min-clients` in `--run-config`:

```bash
flwr supernode list gke-superlink
```

Confirm `flwr supernode list gke-superlink` includes the onboarded `SuperNode`
as `online`, then update `min-clients` in `--run-config` to match your fleet
(for example, `min-clients=3`). The merge, observability, canary fallback, and
two-phase consensus logic supports `N` edge clusters and is covered by 3-cluster
unit tests
([`apps/fed-lora/test_flower_hardening.py`](../apps/fed-lora/test_flower_hardening.py)).
End-to-end live validation was performed on two edge clusters; validate your
third cluster on a staging round before production promotion.

[Cloud Console Verification] In the Google Cloud console, confirm:

- On the
  [Kubernetes Engine > Fleets](https://console.cloud.google.com/kubernetes/fleet)
  page, confirm `${NEW_STORE_MEMBERSHIP}` displays labels
  `app-tier=fed-lora-edge` and `store=store-${NEW_STORE_ID}`.
- On the
  [Kubernetes Engine > Config](https://console.cloud.google.com/kubernetes/config_management)
  page, open **Packages** and confirm `${FLEET_PACKAGE_EDGE}` shows `SYNCED` on
  the onboarded edge cluster.

### Power down and restart edge nodes during idle windows

<!-- prettier-ignore -->
> [!WARNING]
> Because Config Sync continuously reconciles `FleetPackage` manifests,
> imperative `kubectl scale --replicas=0` edits in `fed-lora-poc` are reverted
> automatically unless pushed via GitOps. Power off edge nodes through your
> hardware or operating-system procedure during idle windows; Kubernetes state
> and the shared model volume persist on local disk.

When restarting powered-off edge nodes, account for startup sequencing:

- **Connect Gateway discovery cache:** Allow a couple of minutes after node
  power-on for `gke-connect-agent` to reconnect before running `kubectl`; pass
  `--cache-dir="$(mktemp -d)"` if partial discovery entries appear under
  `~/.kube/cache/discovery/connectgateway.googleapis.com_443/`.
- **Pull-secret refresh and GPU advertisement:** `CronJob/ar-pull-refresher`
  catches up automatically after node power-on, and `nvidia-device-plugin`
  advertises the time-sliced `allocatable.nvidia.com/gpu` capacity (example
  `replicas: 2`) shortly afterward.
- **Model initialization and pre-shutdown pods:** Pre-shutdown GPU pods can
  remain as harmless `UnexpectedAdmissionError` records while each `ReplicaSet`
  starts `1/1 Running` replacements. Because `vllm-gemma4` reports `1/1 Ready`
  before TCP `8000` (`vLLM` serving API) finishes loading weights, allow several
  minutes and poll `GET /v1/models` before launching a round.

1. [Workstation] Before powering off, confirm no federated run is in progress,
   then power off the edge node using your hardware procedure. After power-on,
   check that each edge cluster node reports `Ready`:

```bash
KUBE_CACHE_DIR="$(mktemp -d)"
for ctx in store-1-ctx store-2-ctx; do
  kubectl --context="${ctx}" --cache-dir="${KUBE_CACHE_DIR}" get nodes
  kubectl --context="${ctx}" --cache-dir="${KUBE_CACHE_DIR}" \
      wait --for=condition=Ready node --all --timeout=10m
done
rm -rf "${KUBE_CACHE_DIR}"
```

Confirm every edge cluster node reports `Ready` before proceeding to step 2.

2. [Workstation] Wait for `Deployment/flwr-trainer` and
   `Deployment/flwr-supernode` readiness, poll `GET /v1/models` on TCP `8000`
   (`vLLM` serving API) until HTTP `200`, prune `Failed` pods, and confirm
   `online` `SuperNode` workers:

```bash
KUBE_CACHE_DIR="$(mktemp -d)"
for ctx in store-1-ctx store-2-ctx; do
  kubectl --context="${ctx}" --cache-dir="${KUBE_CACHE_DIR}" -n "${EDGE_NAMESPACE}" \
      wait --for=condition=Available deployment/flwr-trainer deployment/flwr-supernode \
      --timeout=6m
  vllm_ready=0
  for ((i = 1; i <= 36; i++)); do
    if kubectl --context="${ctx}" --cache-dir="${KUBE_CACHE_DIR}" -n "${EDGE_NAMESPACE}" exec deploy/flwr-trainer -- \
        curl -sf "http://vllm-service.${EDGE_NAMESPACE}.svc.cluster.local:8000/v1/models" >/dev/null; then
      vllm_ready=1
      break
    fi
    sleep 10
  done
  [[ "${vllm_ready}" -eq 1 ]] || { echo "ERROR: ${ctx} vLLM :8000 did not become ready" >&2; exit 1; }
  kubectl --context="${ctx}" --cache-dir="${KUBE_CACHE_DIR}" -n "${EDGE_NAMESPACE}" \
      delete pod --field-selector=status.phase==Failed --ignore-not-found
done
rm -rf "${KUBE_CACHE_DIR}"
flwr supernode list gke-superlink
```

Confirm both edge clusters pass the `vllm-service:8000` check, `Failed` records
are pruned, and `flwr supernode list gke-superlink` lists all `SuperNode`
workers as `online`.

<!-- prettier-ignore -->
> [!NOTE]
> `flwr-superlink` uses ephemeral container-local state (`state.db`); if
> `flwr-superlink` restarts, completed checkpoint artifacts in
> `gs://${GCS_BUCKET}` remain intact, while `flwr list gke-superlink` run
> history resets and edge cluster `SuperNode` pods automatically re-register
> over TCP `9092` (`SuperLink` Fleet API).

[Cloud Console Verification] In the Google Cloud console, confirm:

- On the
  [Kubernetes Engine > Clusters](https://console.cloud.google.com/kubernetes/list/overview)
  page, confirm both edge clusters show as connected and healthy.
- Open
  [Monitoring > Metrics Explorer](https://console.cloud.google.com/monitoring/metrics-explorer),
  switch to the **PromQL** tab, and run `max by (cluster) (DCGM_FI_DEV_FB_USED)`
  below to confirm GPU telemetry resumed:

```promql
max by (cluster) (DCGM_FI_DEV_FB_USED)
```

## Troubleshooting

<!-- mdformat off -->

| Symptom                                                                                                                                                                                                                                                                                                                                                                              | Cause                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           | Resolution                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| :----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | :-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | :--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `RootSync` reports `KNV1010` error on namespace, PVC, or observability manifests                                                                                                                                                                                                                                                                                                     | Legacy `configmanagement.gke.io/deletion-policy: abandon` annotation is rejected by Config Sync admission checks.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               | Replace the annotation with `client.lifecycle.config.k8s.io/deletion: detach`, run [`scripts/render_fleet_manifests.sh`](../scripts/render_fleet_manifests.sh), and roll out a new `FleetPackage` tag.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `RootSync` reports `KNV1060` management conflict on GPU Operator CRDs                                                                                                                                                                                                                                                                                                                | NVIDIA GPU Operator `ClusterPolicy` or CRDs are managed simultaneously by Helm and `FleetPackage` GitOps manifests.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             | Keep `ClusterPolicy/cluster-policy` and base GPU Operator resources Helm-managed in namespace `gpu-operator` (or annotated `configmanagement.gke.io/managed: disabled`), never inside `FleetPackage`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| Edge pods fail with `ErrImagePull`, `ImagePullBackOff`, `401 Unauthorized`, or `403 Forbidden`                                                                                                                                                                                                                                                                                       | Short-lived OAuth2 Artifact Registry token in `fed-lora-poc/ar-pull-secret` expired (`1-hour` TTL) between `:00`/`:30` UTC cron runs or on boot before cron catch-up.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           | `CronJob/ar-pull-refresher` (`python:3.12-slim`, namespace-scoped to `fed-lora-poc` via direct STS token exchange) catches up shortly after node start; if an immediate pull fails, run `kubectl create job --from=cronjob/ar-pull-refresher ar-refresh-now -n fed-lora-poc` and confirm `fed-lora-poc/ar-pull-secret` updated.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| Edge node reports `allocatable.nvidia.com/gpu` as `1` or `0` instead of the expected slice count (example `2`, leaving `flwr-trainer` `Pending` on `Insufficient nvidia.com/gpu`)                                                                                                                                                                                                    | Phase A [`prerequisites/gpu-time-slicing/`](../prerequisites/gpu-time-slicing) (example `replicas: 2` default for single-GPU nodes) was not applied on `ClusterPolicy/cluster-policy`, or Blackwell GPUs lack the open kernel module (`driver.kernelModuleType=open` on driver `595.91.07`).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    | Verify Phase A `kubectl apply -k prerequisites/gpu-time-slicing` applied `ConfigMap/time-slicing-config` and `ClusterPolicy/cluster-policy` in namespace `gpu-operator`; if `1` is still reported, restart `DaemonSet/nvidia-device-plugin-daemonset` in `gpu-operator`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| Pre-shutdown GPU pods show `UnexpectedAdmissionError` after an edge node stop/start, Connect Gateway `kubectl` returns `memcache.go:265` discovery errors right after boot, or `vllm-gemma4` is `1/1 Ready` while TCP `8000` (`vLLM` serving API) refuses connections                                                                                                                | `gke-connect-agent` needs time to reconnect after boot (early queries can write partial discovery cache files), kubelet rejects pre-shutdown GPU pods before `nvidia-device-plugin` advertises time-sliced `nvidia.com/gpu` capacity (example `2`), and `vllm-gemma4` finishes loading weights on TCP `8000` after Kubernetes marks the pod `1/1 Ready`.                                                                                                                                                                                                                                                                                                                                                                                                                                                        | Wait for `gke-connect-agent` to reconnect before running `kubectl` (pass `--cache-dir="$(mktemp -d)"` or clear `~/.kube/cache/discovery/connectgateway.googleapis.com_443/` if discovery errors persist), allow several minutes while polling `GET /v1/models` until TCP `8000` returns `200 OK`, and prune `Failed` records with `kubectl delete pod --field-selector=status.phase==Failed -n fed-lora-poc`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `ClientApp` / `flwr-trainer` receives HTTP `404` (or `403`) calling `/sleep` or `/wake_up`, or `vllm-gemma4` stays asleep (`503` on inference)                                                                                                                                                                                                                                       | `VLLM_SERVER_DEV_MODE=1` or `--enable-sleep-mode` is missing on `vllm-gemma4`, `allow-vllm-ingress` `NetworkPolicy` blocks the caller, or `flwr-trainer` exited abnormally before `try/finally` or its orphan wake-up watchdog (`VLLM_WATCHDOG_WAKE_UP`) could call `/wake_up`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 | Confirm `--enable-sleep-mode` and `VLLM_SERVER_DEV_MODE="1"` on `Deployment/vllm-gemma4` (`ClusterIP` on TCP `8000` protected by `allow-vllm-ingress`). From `Deployment/flwr-trainer`, check `curl -s http://vllm-service.fed-lora-poc.svc.cluster.local:8000/is_sleeping`, and if sleeping send `curl -s -X POST http://vllm-service.fed-lora-poc.svc.cluster.local:8000/wake_up -H 'Content-Type: application/json' -d '{"tags":["weights","kv_cache"]}'`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `flwr supernode list gke-superlink` shows `0` online nodes, `flwr run` hangs, or `SuperLink` is unreachable (a port-forward timeout error)                                                                                                                                                                                                                                           | `spec.loadBalancerSourceRanges` (`YOUR_STORE_CIDR`) on Internal `LoadBalancer` `Service/flwr-superlink-service` (TCP `9092`, Fleet API only, `externalTrafficPolicy: Local`) or central `NetworkPolicy/allow-superlink-fleet-ingress` omits the edge cluster egress range, an organization firewall policy removed an unrestricted `0.0.0.0/0` rule on TCP `9092`, `flwr-superlink` restarted (pinning a stale port-forward to a draining pod), or the `127.0.0.1:19093` port-forward to `Deployment/flwr-superlink` (loopback TCP `9093`, Control API) closed after idle timeout.                                                                                                                                                                                                                              | Verify `spec.loadBalancerSourceRanges` and `allow-superlink-fleet-ingress` cover every edge cluster's egress range and confirm `${SUPERLINK_ILB_IP}:9092` reachability, check TCP `9094` (ClientAppIo API) readiness on `flwr-supernode`, wait for one non-terminating `flwr-superlink` pod, restart `kubectl port-forward deploy/flwr-superlink 19093:9093`, and confirm `online` `SuperNode` workers via `flwr supernode list gke-superlink`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `ClientApp.fit()` fails with missing `/mnt/models/edge-data/store-N/train.jsonl`                                                                                                                                                                                                                                                                                                     | Raw edge training data is staged out of band onto each edge cluster PVC rather than committed to Git or `FleetPackage`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         | Run [`scripts/stage_store_training_data.sh`](../scripts/stage_store_training_data.sh) with `--store all` (or `kubectl cp` for onboarded edge clusters `3+`) and confirm the SHA-256 digest on `/mnt/models/edge-data/store-N/train.jsonl`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `gcloud beta container fleet config-management status` reports `NOT_INSTALLED` false negative                                                                                                                                                                                                                                                                                        | Legacy Fleet Config Management status endpoint does not reflect Config Delivery `FleetPackage` `RootSync` state.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                | Query `gcloud container fleet packages rollouts list` and `kubectl get rootsyncs.configsync.gke.io -n config-management-system` on each cluster instead.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `gcloud container fleet memberships` command fails with `NOT_FOUND` for an edge or central cluster                                                                                                                                                                                                                                                                                   | Central GKE memberships register regionally (`--location="${REGION}"`), whereas Distributed Cloud software only edge memberships register globally (`--location=global`).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       | Pass `--location=global` for Distributed Cloud software only edge clusters and `--location="${REGION}"` for the central GKE aggregator, or run `gcloud container fleet memberships list --project="${PROJECT_ID}"` to verify locations.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `ServerApp` reports `alias_publish_status=failed`, Cloud Logging shows `event_type="ALIAS_PUBLISH_FAILED"`, or `fed_lora_alias_publish_failures_total` increments                                                                                                                                                                                                                    | Post-commit Cloud Storage publication to `checkpoints/promoted/` or `adapters/global/v1.0-federated/` failed after bounded backoff retries (for example, transient Cloud Storage error or `fl-central-agg-sa` IAM issue). Edge clusters already committed and keep serving the `PROMOTE` adapter, `checkpoints/round-N/` stays intact, and touched alias prefixes carry `ALIAS_PUBLISH_FAILED` (or `PENDING`).                                                                                                                                                                                                                                                                                                                                                                                                  | Confirm `fl-central-agg-sa` holds `roles/storage.objectAdmin` on `gs://${GCS_BUCKET}` and Cloud Storage is reachable. Because no standalone alias-republish script exists, re-sync both alias prefixes from the intact `checkpoints/round-N/` objects with `gcloud storage cp` (copying weights, config, `metadata.json`, and `canary.json` first, and `consensus_verdict.json` last) or re-run a promotion round (`flwr run`).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `checkpoints/round-N/` records `PARTIAL_COMMIT` (`status: partial_commit` or `unexpected_commit`) or `COMMIT_INDETERMINATE` (`status: commit_indeterminate`), Cloud Logging shows `PROMOTE_PARTIAL_COMMIT` or `PROMOTE_COMMIT_INDETERMINATE` (including `0 edges confirmed, N unconfirmed`), or `fed_lora_partial_commits_total` / `fed_lora_indeterminate_commits_total` increments | `promote_commit` ended incomplete or anomalous. On `COMMIT_INDETERMINATE`, at least one dispatched edge returned no reply, errored, or hit `round-timeout-sec` (`unconfirmed_stores`, which may have hot-swapped before reply loss). On `PARTIAL_COMMIT`, either a subset confirmed (`committed_stores`) while others rejected (`rejected_stores`, `status: partial_commit`), or all `expected_stores` confirmed alongside an unexpected `PROMOTE`, duplicate reply, or `REJECT` from a non-expected store (`status: unexpected_commit`, recording `unexpected_committed_stores`, `duplicate_committed_stores`, and `rejected_stores`). In all cases, `checkpoints/promoted/` and `adapters/global/v1.0-federated/` keep the previous adapter while confirmed (or unconfirmed) edges may serve the new adapter. | Inspect `committed_stores`, `rejected_stores`, `unconfirmed_stores`, `unexpected_committed_stores`, and `duplicate_committed_stores` in `checkpoints/round-N/consensus_verdict.json` and `metadata.json`. Restore unhealthy edge `SuperNode` / `vllm-gemma4` pods, verify unique `STORE_ID` assignments (or raise `round-timeout-sec` if healthy rounds timed out), and follow [Reconcile partial or indeterminate commits](#reconcile-partial-or-indeterminate-commits) (Option A forward convergence or Option B rollback).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| Round `N` `fit()` fails closed (`verdict: REJECT`, `status: fit_cohort_incomplete`), Cloud Logging shows `event_type="FIT_COHORT_INCOMPLETE"`, or `fed_lora_fit_cohort_incomplete_total` increments                                                                                                                                                                                  | During `fit()`, zero clients were sampled (`zero_clients_sampled`), at least one edge cluster errored or timed out on `round-timeout-sec`, a duplicate `STORE_ID` replied, or fewer than `min-clients` unique edge clusters replied. `ServerApp` wrote `checkpoints/round-N/metadata.json`, `canary.json`, and `consensus_verdict.json` (keeping `stores_rejected` empty for canary rejections only) and skipped aggregation and `canary_stage`, keeping `checkpoints/promoted/` and the global alias on the previous adapter.                                                                                                                                                                                                                                                                                  | Inspect `fit_stores_returned`, `fit_stores_missing`, `duplicate_store_ids`, `failures`, `min_fit_clients`, and `reason` in `checkpoints/round-N/metadata.json` (`consensus_verdict.json` records `fit_stores_returned`, `fit_stores_missing`, `duplicate_store_ids`, and `publish_error` with `stores_rejected: []` and no `failures` key; the `FIT_COHORT_INCOMPLETE` Cloud Logging entry uses short names `stores_returned`, `stores_missing`, `duplicate_store_ids`, `failures`, and `min_fit_clients`, plus `duplicates` in the log message). Note that `fit_stores_missing` can show a Flower node ID instead of a store ID when a restarted `SuperNode` fails before its first reply. Verify edge `flwr-supernode` and `flwr-trainer` pods are online and healthy with unique `STORE_ID` values. If healthy training hit the timeout, increase `round-timeout-sec` in [`apps/fed-lora/pyproject.toml`](../apps/fed-lora/pyproject.toml) (or `--run-config`) to at least `3x` your slowest `fit` round and re-run `flwr run`. |
| Edge `ClientApp` refuses `PROMOTE` during `promote_commit` with `source="store_not_in_passed_set"` (`status="rejected_store_not_in_passed_set_..."`)                                                                                                                                                                                                                                 | The edge cluster joined after `canary_stage` (late joiner), did not pass canary evaluation for `round-N`, or carries a `STORE_ID` absent from `stores_passed` (or `stores_rejected` is non-empty). Both `ServerApp` dispatch filtering and the client-side guard (including `require-global-consensus=false` when either list is supplied; omitting both lists under `require-global-consensus=false` is an intentional `consensus_disabled` escape hatch) block unvalidated clusters from hot-swapping.                                                                                                                                                                                                                                                                                                        | Verify `STORE_ID` on `Deployment/flwr-trainer` matches the edge cluster overlay, confirm all participating clusters are `online` (`flwr supernode list gke-superlink`) before starting training, and run a new federated round (`flwr run`) so every cluster completes `canary_stage`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `ServerApp` logs `Failing closed to REJECT before dispatch for round N: online passed stores ... do not match expected stores_passed ...` (`missing_stores`, `stale_passed_cids`, `unmapped_online_cids`)                                                                                                                                                                            | Between `canary_stage` and `promote_commit`, an edge cluster in `stores_passed` went offline or its `flwr-supernode` pod restarted and re-registered with `SuperLink` under a new Flower `node_id` (`cid`), so its active proxy key appears in `unmapped_online_cids` instead of `stale_passed_cids`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           | Inspect `missing_stores`, `stale_passed_cids`, and `unmapped_online_cids` in the `flwr-superlink` log, check `flwr-supernode` pod restarts, and confirm every expected `SuperNode` is stable and `online` (`flwr supernode list gke-superlink`). Because `ServerApp` failed closed before dispatch (`0 edges confirmed, 0 unconfirmed`), no edge cluster hot-swapped; re-run the federation (`flwr run`).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |

<!-- mdformat on -->

## Clean up

<!-- prettier-ignore -->
> [!CAUTION]
> Do not delete shared Artifact Registry repositories that store container
> images used by other workloads or solution packages.

The commands below remove only the adapters, checkpoints, custom dashboard,
staging directories, and `sug.env` created in this guide. Deployed SRI clusters,
staged edge datasets, and cached base `google/gemma-4-E2B-it` weights remain
intact. For full cluster, `FleetPackage`, and Google Cloud infrastructure
teardown, run [Clean up](reference-implementation.md#clean-up) in the SRI.

1. [Workstation] Unload dynamic LoRA adapters with
   [`scripts/reset_demo_to_stage1.sh`](../scripts/reset_demo_to_stage1.sh) and
   purge Day-2 checkpoints and global adapters from `gs://${GCS_BUCKET}`:

```bash
"${GITOPS_REPO_DIR}/scripts/reset_demo_to_stage1.sh" --purge-local-adapters

gcloud storage rm -r \
    "${GCS_BUCKET_URI}/checkpoints/round-0/" \
    "${GCS_BUCKET_URI}/checkpoints/candidate/" \
    "${GCS_BUCKET_URI}/checkpoints/promoted/" \
    "${GCS_BUCKET_URI}/adapters/global/" 2>/dev/null || true
```

Confirm all dynamic adapters are unloaded and the four Cloud Storage prefixes
are removed.

2. [Workstation] Delete the custom Cloud Monitoring dashboard, stop the TCP
   `9093` (Control API) port-forward, and remove local staging directories and
   `sug.env`:

```bash
DASHBOARD_ID="$(gcloud monitoring dashboards list --project="${PROJECT_ID}" \
    --filter='displayName="Federated Learning for Edge AI (Fed-LoRA)"' --format='value(name)' | head -n 1 || true)"
if [[ -n "${DASHBOARD_ID}" ]]; then
  gcloud monitoring dashboards delete "${DASHBOARD_ID}" --project="${PROJECT_ID}" --quiet
fi

if [[ -f "${SOLUTION_HOME}/superlink-pf.pid" ]]; then
  kill "$(cat "${SOLUTION_HOME}/superlink-pf.pid")" 2>/dev/null || true
  rm -f "${SOLUTION_HOME}/superlink-pf.pid"
fi
pkill -f "^kubectl.*port-forward.*19093:9093" 2>/dev/null || true
rm -rf "${SOLUTION_HOME}/fab-stage" "${SOLUTION_HOME}/fab-build.sha256" "${SOLUTION_HOME}/round0-seed" "${SOLUTION_HOME}/sug.env"
```

Confirm the dashboard is deleted, no `19093:9093` port-forward listener remains,
and temporary staging files are removed.

[Cloud Console Verification] In the Google Cloud console, confirm:

- On the
  [Cloud Storage > Buckets](https://console.cloud.google.com/storage/browser)
  page, open `${GCS_BUCKET}` and confirm `checkpoints/round-0/`,
  `checkpoints/candidate/`, `checkpoints/promoted/`, and `adapters/global/` are
  removed.

## What's next

- **[Solution Reference Implementation (SRI)](reference-implementation.md):**
  Review Phase A baseline prerequisites, platform deployment, baseline
  verification, and full infrastructure clean up.
- **[Solution Reference Architecture (SRA)](../README.md):** Review the
  architecture diagram, component inventory, GPU VRAM sizing rules, security
  model, and infrastructure design decisions.
- **[Flower framework documentation](https://flower.ai/docs/framework/):**
  Review `SuperLink`, `SuperNode`, `SuperExec`, and Flower App Bundle (`.fab`)
  architecture and runtime concepts.
