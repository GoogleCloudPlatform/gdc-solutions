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

# Federated Learning for Edge AI on Distributed Cloud software only reference implementation

## Overview

Federated learning adapts a shared LLM across decentralized edge nodes on local
data without centralizing raw records. Pairing it with Parameter-Efficient
Fine-Tuning (PEFT) via Low-Rank Adaptation (LoRA) freezes the base model and
exchanges lightweight adapter updates. GitOps and Config Delivery `FleetPackage`
resources decouple platform components (`vLLM`, `SuperLink`, `SuperNode`,
`SuperExec`) from Flower App Bundles (`.fab`) that fine-tune and update serving
adapters.

This Solution Reference Implementation (SRI) covers Day-0 and Day-1 deployment
of Flower across Distributed Cloud software only edge clusters and a central
Google Kubernetes Engine (GKE) cluster, as introduced in the
[Solution Reference Architecture (SRA)](../README.md). This prepares the
deployment of a sample Fed-LoRA Flower app, which demonstrates the federated
learning workflow with a text-based open-weight model (for example Gemma 4,
`google/gemma-4-E2B-it`) in a retail edge use case with two retail store edge
clusters. The Flower app itself is deployed and operated in the
[Solution User Guide (SUG)](user-guide.md). For topology, GPU sizing, and
trade-offs, see **Architecture and design** in the
[SRA](../README.md#architecture-and-design).

This solution includes a companion GitHub repository,
[Federated Learning for Edge AI on Distributed Cloud software only (`GoogleCloudPlatform/gdc-solutions`)](https://github.com/GoogleCloudPlatform/gdc-solutions/tree/main/software-only/bare-metal/fed-lora)
(directory `software-only/bare-metal/fed-lora` on `main`), containing all
solution artifacts:

- [`fleet-package/`](../fleet-package): Config Delivery `FleetPackage`
  specifications, RBAC manifests, and rendered environment bundles.
- [`prerequisites/`](../prerequisites): one-time NVIDIA GPU Operator
  time-slicing manifests for single-GPU edge nodes.
- [`base/`](../base) and [`overlays/`](../overlays): Kustomize manifests for
  `vLLM`, `SuperLink`, `SuperNode`, `SuperExec`, `NetworkPolicy`,
  `PodMonitoring`, and keyless pull-secret rotation.
- [`docker/`](../docker): Cloud Build image pipeline and Dockerfiles for
  `flwr-trainer` and `flwr-superlink`.
- [`apps/fed-lora/`](../apps/fed-lora): sample Fed-LoRA Flower application
  packaged and run in the [SUG](user-guide.md).
- [`samples/`](../samples), [`scripts/`](../scripts), and
  [`config/`](../config): out-of-band sample datasets, automation helpers,
  environment template, and Cloud Monitoring dashboard definition.

All code samples and repository paths linked below point to this companion
repository.

This guide covers **Phase A (baseline prerequisites and platform deployment)**
of the federated learning solution deployment on Distributed Cloud software
only:

- **Baseline prerequisites:** Verify pre-deployed edge clusters, the CPU-only
  GKE aggregator, NVIDIA GPU Operator time-slicing (`replicas: 2`), Fleet
  Workload Identity, and Google Cloud Managed Service for Prometheus (GMP). Also
  verify outbound edge-to-aggregator gRPC connectivity on TCP `9092` (Flower
  `SuperLink` Fleet API), Cloud Build repository links, Artifact Registry, Cloud
  Storage, and optional Hugging Face token access.
- **Platform deployment:** Hydrate placeholders, build runtime container images
  with Cloud Build, roll out `FleetPackage` workloads, and stage edge-local
  datasets out of band. Deploy the Cloud Monitoring dashboard and verify
  `SuperLink`/`SuperNode` connectivity, `vLLM` base-model serving, network and
  RBAC isolation, data sovereignty, and telemetry.

**Phase B (Flower application and MLOps lifecycle)** lives in the
[Solution User Guide (SUG)](user-guide.md), covering `.fab` bundles, federated
learning rounds, and Day-2 operations.

<!-- prettier-ignore -->
> [!WARNING]
> This reference implementation, sample Flower app, and configurations are a
> proof of concept for demonstration and functional validation, not for
> production deployment as-is. Open-source components such as Flower rely on
> community support. While edge and central `NetworkPolicy` isolation,
> loopback-only Control API binding, and least-privilege Workload Identity are
> enforced, production deployments require mTLS on Flower gRPC channels,
> `SecAgg+`, and persistent `SuperLink` state; see
> [Considerations](../README.md#considerations) in the [SRA](../README.md).

<!-- prettier-ignore -->
> [!NOTE]
> [`google/gemma-4-E2B-it`](https://huggingface.co/google/gemma-4-E2B-it) is
> published under the [Apache License
> 2.0](https://www.apache.org/licenses/LICENSE-2.0) and is ungated on Hugging
> Face. Setting `HF_TOKEN` is optional and only needed for higher Hugging Face
> Hub rate limits, private model mirrors, or custom gated weights.

<!-- prettier-ignore -->
> [!WARNING]
> Reference implementation disclaimer. This guide and its Apache 2.0 sample
> manifests are provided for architectural evaluation and reference purposes
> only, without official product support or service-level agreement (SLA)
> warranty. Validate all sizing, security, and operational controls against your
> production requirements before deployment.

## Objectives

Complete Phase A prerequisite verification and platform deployment to achieve
these Day-1 outcomes:

- Clone the companion repository and configure a reusable workstation `.env`
  file.
- Verify baseline cluster sizing, Fleet registrations, GPU time-slicing
  (`nvidia.com/gpu: 2`), Workload Identity pools, GMP custom resources, network
  reachability, and cloud registries.
- Seed a private GitHub GitOps repository from the companion package, replace
  all fourteen `YOUR_*` placeholders, and render deterministic edge and central
  manifests.
- Build and push pre-baked `flwr-trainer` and `flwr-superlink` container images
  to Artifact Registry with Cloud Build.
- Reconcile central and edge workloads, edge `NetworkPolicy` isolation, and
  `PodMonitoring` through Config Delivery `FleetPackage` resources, stage
  edge-local datasets out of band, and deploy the Cloud Monitoring dashboard.
- Pass the app-agnostic platform exit gate across Flower Control API and online
  `SuperNode` registration, `vLLM` base-model serving, edge data sovereignty,
  network and RBAC isolation, OpenMetrics health, and Cloud Monitoring.

## Before you begin

Phase A treats clusters and foundational add-ons as pre-deployed prerequisites.
Run the `[Workstation]` and `[Cloud Console Verification]` checks in each
subsection before deploying the platform layer; if any prerequisite is absent,
create it using the linked official documentation. Deploying this reference
implementation incurs billable charges for Google Kubernetes Engine, Cloud
Build, Artifact Registry, Cloud Storage, and Cloud Monitoring; estimate costs
with the
[Google Cloud Pricing Calculator](https://cloud.google.com/products/calculator).

### Set up workstation tools and reference configuration

Install the following CLI tools on an operator workstation that reaches Google
Cloud APIs and Connect Gateway:

- `gcloud` (Google Cloud CLI `490.0.0` or later) and `kubectl` (`1.35` or later,
  bundling Kustomize `v5+`).
- `python3` (`3.10`–`3.12`) with Flower installed in a virtual environment
  (`pip install "flwr==1.36.0"`).
- `git`, `curl`, and `jq` for repository setup, endpoint probes, and JSON
  inspection.

1. [Workstation] Create the working directory and sparse-clone
   `software-only/bare-metal/fed-lora` from the
   [companion repository](https://github.com/GoogleCloudPlatform/gdc-solutions/tree/main/software-only/bare-metal/fed-lora)
   on `main`:

```bash
export SOLUTION_HOME="${HOME}/fed-lora-work"
mkdir -p "${SOLUTION_HOME}"
git clone --depth 1 --filter=blob:none --sparse --branch main \
  https://github.com/GoogleCloudPlatform/gdc-solutions.git \
  "${SOLUTION_HOME}/gdc-solutions"
git -C "${SOLUTION_HOME}/gdc-solutions" sparse-checkout set \
  software-only/bare-metal/fed-lora
```

Verify that `${SOLUTION_HOME}/gdc-solutions/software-only/bare-metal/fed-lora/`
contains `base/`, `overlays/`, `fleet-package/`, `prerequisites/`, `docker/`,
`samples/`, `scripts/`, and `config/`.

2. [Workstation] Review the placeholder table below (aligned with
   [`config/.env.example`](../config/.env.example)) and create
   `${SOLUTION_HOME}/.env` with your environment values. Companion scripts
   source [`config/fed_lora_env.sh`](../config/fed_lora_env.sh) automatically
   using precedence: caller environment variables > `${SOLUTION_HOME}/.env` >
   `config/.env` > `config/.env.example`, and derive unified aliases
   (`GCS_BUCKET`, `GCS_BUCKET_NAME`, `GCS_BUCKET_URI`, `GCP_PROJECT_ID`,
   `EDGE_SA_EMAIL`, `STORE1_CONTEXT`, `STORE2_CONTEXT`, and `GKE_CONTEXT`):

<!-- mdformat off -->

| Placeholder                | Variable                         | Description                                                                                                                                                                     | Example value                |
| :------------------------- | :------------------------------- | :------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | :--------------------------- |
| `YOUR_PROJECT_ID`          | `PROJECT_ID`                     | Google Cloud fleet host project ID                                                                                                                                              | `retail-edge-fl-prod`        |
| `YOUR_PROJECT_NUMBER`      | `PROJECT_NUMBER`                 | Numeric Google Cloud fleet host project number (for Config Delivery RBAC)                                                                                                       | `123456789012`               |
| `YOUR_GCP_ZONE`            | `ZONE`                           | Compute zone of the central GKE aggregator node pool                                                                                                                            | `us-central1-b`              |
| `YOUR_VPC_NAME`            | `VPC_NAME`                       | Custom VPC network hosting edge and aggregator subnets                                                                                                                          | `edge-fl-vpc`                |
| `YOUR_SUBNET_NAME`         | `SUBNET_NAME`                    | Subnet hosting edge nodes and the aggregator Internal LoadBalancer                                                                                                              | `edge-fl-subnet`             |
| `YOUR_STORE_CIDR`          | `SUBNET_CIDR`                    | Source IPv4 CIDR of edge clusters allowed on the `SuperLink` Internal LoadBalancer (TCP `9092`, Fleet API)                                                                      | `10.100.0.0/24`              |
| `YOUR_STORE_1_CLUSTER`     | `STORE1_CLUSTER_NAME`            | Global Fleet membership name of Distributed Cloud software only edge cluster 1                                                                                                  | `edge-store-1`               |
| `YOUR_STORE_2_CLUSTER`     | `STORE2_CLUSTER_NAME`            | Global Fleet membership name of Distributed Cloud software only edge cluster 2                                                                                                  | `edge-store-2`               |
| `YOUR_AGGREGATOR_CLUSTER`  | `GKE_CLUSTER_NAME`               | Name and regional Fleet membership of the central GKE aggregator cluster                                                                                                        | `central-fl-aggregator`      |
| `YOUR_SUPERLINK_ILB_IP`    | `FLWR_SERVER_INTERNAL_LB_IP`     | Static RFC 1918 IP reserved on `SUBNET_NAME` for `Service/flwr-superlink-service`                                                                                               | `10.100.0.50`                |
| `YOUR_GCS_BUCKET`          | `GCS_BUCKET` / `GCS_BUCKET_URI`  | Regional Cloud Storage bucket storing the round-0 template and federated LoRA adapters                                                                                          | `retail-edge-fl-checkpoints` |
| `YOUR_AR_REPO`             | `AR_REPO`                        | Regional Artifact Registry Docker repository in `us-central1` for `flwr-trainer` and `flwr-superlink`                                                                           | `fl-containers`              |
| `YOUR_CONNECTION`          | `CB_CONNECTION`                  | 2nd-generation Cloud Build GitHub repository connection name in `us-central1`                                                                                                   | `fed-lora-github-conn`       |
| `YOUR_REPOSITORY`          | `CB_REPOSITORY`                  | Linked repository resource name inside `YOUR_CONNECTION`                                                                                                                        | `fed-lora-gitops-link`       |
| `YOUR_PUBLISHER_SA_NAME`   | `PUBLISHER_SA_NAME`              | Service account name used by Config Delivery and Cloud Build to package bundles                                                                                                 | `fl-pkg-publisher`           |
| `YOUR_EDGE_SA_NAME`        | `EDGE_SA_NAME` / `EDGE_SA_EMAIL` | Edge workload service account granted read-only conditioned Cloud Storage checkpoint access and Artifact Registry reader for Day-1 secret bootstrap                             | `fl-edge-reader-sa`          |
| `YOUR_CENTRAL_SA_NAME`     | `CENTRAL_SA_NAME`                | Central aggregator service account granted Cloud Storage object admin on `gs://YOUR_GCS_BUCKET`                                                                                 | `fl-central-agg-sa`          |
| `YOUR_HF_TOKEN` (optional) | `HF_TOKEN`                       | Optional read-scoped Hugging Face token (needed only for higher rate limits, private model mirrors, or custom gated weights; `google/gemma-4-E2B-it` is Apache 2.0 and ungated) | `""`                         |
| `YOUR_GITHUB_ORG`          | `GITHUB_ORG`                     | GitHub organization or user owning your private GitOps repository copy                                                                                                          | `example-retail-org`         |

<!-- mdformat on -->

```bash
export SOLUTION_HOME="${HOME}/fed-lora-work"
cat <<'EOF' > "${SOLUTION_HOME}/.env"
# --- Workstation & Companion Repository Paths ---
SOLUTION_HOME="${HOME}/fed-lora-work"
SEED_REPO_URL="https://github.com/GoogleCloudPlatform/gdc-solutions.git"
SEED_REF="main"
SEED_SUBDIR="software-only/bare-metal/fed-lora"
COMPANION_DIR="${SOLUTION_HOME}/gdc-solutions/software-only/bare-metal/fed-lora"

# --- GCP Project & Regional Control Plane ---
PROJECT_ID="YOUR_PROJECT_ID"
PROJECT_NUMBER="YOUR_PROJECT_NUMBER"
REGION="us-central1"
ZONE="YOUR_GCP_ZONE"

# --- Custom VPC & Subnet Configuration ---
VPC_NAME="YOUR_VPC_NAME"
SUBNET_NAME="YOUR_SUBNET_NAME"
SUBNET_CIDR="YOUR_STORE_CIDR"
ADMIN_WS_SUBNET="YOUR_ADMIN_SUBNET_NAME"
ADMIN_WS_CIDR="10.101.0.0/24"

# --- Distributed Cloud software only Release & Admin Workstation ---
BMCTL_VERSION="1.36.0-gke.532"
ADMIN_VM_NAME="YOUR_ADMIN_VM_NAME"
ADMIN_VM_IP="10.101.0.2"

# --- Sample Edge Clusters (Retail Store 1 & Store 2 Identifiers) ---
STORE1_CLUSTER_NAME="YOUR_STORE_1_CLUSTER"
STORE1_VM_NAME="YOUR_STORE_1_NODE"
STORE1_VM_IP="10.100.0.11"
STORE1_ALIAS_RANGES="10.100.0.128/28"
STORE1_CP_VIP="10.100.0.129"
STORE1_INGRESS_VIP="10.100.0.130"
STORE1_LB_POOL="10.100.0.131-10.100.0.142"

STORE2_CLUSTER_NAME="YOUR_STORE_2_CLUSTER"
STORE2_VM_NAME="YOUR_STORE_2_NODE"
STORE2_VM_IP="10.100.0.12"
STORE2_ALIAS_RANGES="10.100.0.160/28"
STORE2_CP_VIP="10.100.0.161"
STORE2_INGRESS_VIP="10.100.0.162"
STORE2_LB_POOL="10.100.0.163-10.100.0.174"

# --- Central GKE Aggregator Cluster ---
GKE_CLUSTER_NAME="YOUR_AGGREGATOR_CLUSTER"
FLWR_SERVER_INTERNAL_LB_IP="YOUR_SUPERLINK_ILB_IP"

# --- Cloud Storage & Artifact Registry ---
GCS_BUCKET="YOUR_GCS_BUCKET"
GCS_BUCKET_URI="gs://YOUR_GCS_BUCKET"
AR_REPO="YOUR_AR_REPO"
IMAGE_TAG="v1.0.0"

# --- GitOps Config Delivery & Workload Identity ---
GITHUB_ORG="YOUR_GITHUB_ORG"
GITHUB_REPO="fed-lora-gitops"
REPO_DIR="${SOLUTION_HOME}/${GITHUB_REPO}"
PKG_DIR="${REPO_DIR}/${SEED_SUBDIR}"
CB_CONNECTION="YOUR_CONNECTION"
CB_REPOSITORY="YOUR_REPOSITORY"
PUBLISHER_SA_NAME="YOUR_PUBLISHER_SA_NAME"
EDGE_SA_NAME="YOUR_EDGE_SA_NAME"
CENTRAL_SA_NAME="YOUR_CENTRAL_SA_NAME"
PACKAGE_RELEASE="v1.0.0"
EDGE_NAMESPACE="fed-lora-poc"
CENTRAL_NAMESPACE="fed-lora-aggregator"
BASE_MODEL_ID="google/gemma-4-E2B-it"

# --- Service Accounts & Optional Authentication ---
EDGE_SA_EMAIL="${EDGE_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
HF_TOKEN=""
EOF
chmod 600 "${SOLUTION_HOME}/.env"
```

3. [Workstation] Load `${SOLUTION_HOME}/.env` in every new shell and resolve
   `PROJECT_NUMBER` if needed:

```bash
export SOLUTION_HOME="${HOME}/fed-lora-work"
set -a; source "${SOLUTION_HOME}/.env"; set +a
PROJECT_NUMBER="$(gcloud projects describe "${PROJECT_ID}" --format='value(projectNumber)')"
export PROJECT_NUMBER
echo "PROJECT_ID=${PROJECT_ID} PROJECT_NUMBER=${PROJECT_NUMBER}"
```

<!-- prettier-ignore -->
> [!IMPORTANT]
> Keep `REGION="us-central1"` for Config Delivery `FleetPackage` control-plane
> resources and its linked 2nd-generation Cloud Build connection, which is the
> supported Config Delivery control-plane region.

### Verify edge and aggregator clusters

Ensure your environment provides pre-deployed clusters sized to the requirements
below:

- **Edge clusters:** Two or more single-node or three-node
  [Distributed Cloud software only for bare metal](https://docs.cloud.google.com/kubernetes-engine/distributed-cloud/bare-metal/docs/clusters/create-clusters-overview)
  clusters (`1.36.0` or later), each
  [registered to the project Fleet](https://docs.cloud.google.com/kubernetes-engine/distributed-cloud/bare-metal/docs/clusters/register-clusters)
  in `locations/global`.
- **Aggregator cluster:** One VPC-native, CPU-only
  [GKE Standard cluster](https://docs.cloud.google.com/kubernetes-engine/docs/how-to/creating-a-regional-cluster)
  (`1.35` or later)
  [registered to the same Fleet](https://docs.cloud.google.com/kubernetes-engine/docs/fleets/register-clusters)
  in `locations/${REGION}`.

<!-- mdformat off -->

| Requirement                           | Minimum                                                                                                                                                                                                                                                                                                                                                            | Reference validation                                             |
| :------------------------------------ | :----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | :--------------------------------------------------------------- |
| **Edge node CPU**                     | `4` x86-64-v3 cores default profile (`2` cores standalone edge profile) per [Node machine prerequisites](https://docs.cloud.google.com/kubernetes-engine/distributed-cloud/bare-metal/docs/installing/node-machine-prerequisites), plus `vLLM` and `flwr-trainer` workload CPU                                                                                     | `48` vCPU (`g4-standard-48`, single-node edge clusters)          |
| **Edge node RAM**                     | `16 GiB` default profile (`5–6 GiB` standalone edge profile) per [Node machine prerequisites](https://docs.cloud.google.com/kubernetes-engine/distributed-cloud/bare-metal/docs/installing/node-machine-prerequisites), plus host RAM for `vLLM` Level-1 sleep offload and `flwr-trainer` (size per SRA [Hardware constraints](../README.md#hardware-constraints)) | `180 GiB` RAM (`g4-standard-48`)                                 |
| **Edge node GPU**                     | `1×` NVIDIA GPU sized for served model weights, KV cache, and QLoRA peak per SRA [Hardware constraints](../README.md#hardware-constraints) (GPU-agnostic)                                                                                                                                                                                                          | `1×` NVIDIA RTX PRO 6000 Blackwell (`96 GB` VRAM)                |
| **Edge node disk**                    | `128 GiB` platform storage per [Node machine prerequisites](https://docs.cloud.google.com/kubernetes-engine/distributed-cloud/bare-metal/docs/installing/node-machine-prerequisites), plus space for base model weights, LoRA adapters, edge datasets (`50 GiB` `shared-model-pvc`), and container images                                                          | `200 GB` balanced persistent disk                                |
| **Central GKE aggregator (CPU-only)** | CPU-only GKE Standard cluster (`1.35` or later, `0` GPUs) with capacity for `flwr-superlink` (`1–2` vCPU, `2–4 GiB` RAM) and system pods                                                                                                                                                                                                                           | Default node pool, `2 × e2-standard-4` nodes, `100 GB` boot disk |

<!-- mdformat on -->

- **Edge network connectivity:** Edge clusters need outbound HTTPS (TCP `443`)
  to Google APIs (`*.googleapis.com`), Artifact Registry, and Cloud Storage.
  They also need private routing on TCP `9092` (Flower `SuperLink` Fleet API) to
  `${FLWR_SERVER_INTERNAL_LB_IP}`. Outbound access can traverse internet/NAT, an
  HTTP(S) proxy
  ([Install behind a proxy](https://docs.cloud.google.com/kubernetes-engine/distributed-cloud/bare-metal/docs/installing/proxy)),
  or private connectivity (Cloud Interconnect or Cloud VPN with Private Service
  Connect) per
  [Network requirements](https://docs.cloud.google.com/kubernetes-engine/distributed-cloud/bare-metal/docs/concepts/network-reqs).
  Allow IP-in-IP (`ipip`, protocol `4`) across multi-node Cilium clusters.

<!-- prettier-ignore -->
> [!NOTE]
> Distributed Cloud software only registers fleet memberships in
> `locations/global`, whereas Google Kubernetes Engine registers memberships in
> `locations/${REGION}`; passing the wrong `--location` flag returns
> `NOT_FOUND`.

1. [Workstation] Verify Fleet membership status (`READY`) for both edge clusters
   (`locations/global`) and the central GKE aggregator (`locations/${REGION}`):

```bash
set -a; source "${SOLUTION_HOME}/.env"; set +a

for membership in "${STORE1_CLUSTER_NAME}" "${STORE2_CLUSTER_NAME}"; do
  gcloud container fleet memberships describe "${membership}" \
    --project="${PROJECT_ID}" \
    --location=global \
    --format="value(name,state.code)"
done

gcloud container fleet memberships describe "${GKE_CLUSTER_NAME}" \
  --project="${PROJECT_ID}" \
  --location="${REGION}" \
  --format="value(name,state.code)"
```

Confirm every `memberships describe` call returns `READY`.

2. [Workstation] Fetch Connect Gateway and GKE kubeconfig credentials, then
   rename the contexts to `store-1-ctx`, `store-2-ctx`, and `central-ctx`:

```bash
set -a; source "${SOLUTION_HOME}/.env"; set +a

gcloud container fleet memberships get-credentials "${STORE1_CLUSTER_NAME}" \
  --project="${PROJECT_ID}" --location=global
kubectl config rename-context "connectgateway_${PROJECT_ID}_global_${STORE1_CLUSTER_NAME}" store-1-ctx

gcloud container fleet memberships get-credentials "${STORE2_CLUSTER_NAME}" \
  --project="${PROJECT_ID}" --location=global
kubectl config rename-context "connectgateway_${PROJECT_ID}_global_${STORE2_CLUSTER_NAME}" store-2-ctx

gcloud container clusters get-credentials "${GKE_CLUSTER_NAME}" \
  --project="${PROJECT_ID}" --zone="${ZONE}"
kubectl config rename-context "gke_${PROJECT_ID}_${ZONE}_${GKE_CLUSTER_NAME}" central-ctx
```

3. [Workstation] Verify node readiness across all three cluster contexts:

```bash
for ctx in store-1-ctx store-2-ctx central-ctx; do
  echo "=== ${ctx} ==="
  kubectl --context="${ctx}" get nodes -o wide
done
```

Confirm every cluster lists `Ready` nodes.

[Cloud Console Verification] In the Google Cloud console, confirm:

- On the
  [Kubernetes Engine > Clusters](https://console.cloud.google.com/kubernetes/list/overview)
  page, both edge clusters and the central GKE aggregator appear with `OK`
  status.
- On the
  [Kubernetes Engine > Fleets](https://console.cloud.google.com/kubernetes/fleet)
  page, all three clusters appear as registered members in the project Fleet.

### Verify GPU Operator and time-slicing

Each GPU edge cluster requires
[NVIDIA GPU Operator](https://docs.nvidia.com/datacenter/cloud-native/gpu-operator/latest/gpu-sharing.html)
`v26.7.0` (driver `595.91.07` on Linux 6.8+ Blackwell hosts). Install it in
namespace `gpu-operator` with
`helm install ... -n gpu-operator --create-namespace` per
[Use NVIDIA GPUs on bare metal](https://docs.cloud.google.com/kubernetes-engine/distributed-cloud/bare-metal/docs/how-to/gpu-manual-use).
On single-GPU edge nodes,
[`prerequisites/gpu-time-slicing/`](../prerequisites/gpu-time-slicing)
configures `ConfigMap/time-slicing-config` (`replicas: 2`, `migStrategy: none`)
and `ClusterPolicy/cluster-policy` so `vllm-gemma4` and `flwr-trainer` share one
card while `vLLM` Level-1 sleep arbitrates VRAM. Skip time-slicing on multi-GPU
nodes where serving and training use separate physical GPUs.

1. [Workstation] Verify NVIDIA GPU Operator runs solely in namespace
   `gpu-operator` and no orphaned `gpu-operator` `Deployment` runs in `default`
   or another namespace:

```bash
for ctx in store-1-ctx store-2-ctx; do
  kubectl --context="${ctx}" get deploy -A -l app.kubernetes.io/component=gpu-operator
  gpu_op_ns="$(kubectl --context="${ctx}" get deploy -A \
    -l app.kubernetes.io/component=gpu-operator \
    -o jsonpath='{.items[*].metadata.namespace}')"
  echo "${ctx}: gpu-operator namespaces=${gpu_op_ns}"
  test "${gpu_op_ns}" = "gpu-operator"
  ! kubectl --context="${ctx}" -n default get deploy gpu-operator >/dev/null 2>&1
done
```

Confirm each edge context prints `gpu-operator namespaces=gpu-operator` and
exits `0`.

2. [Workstation] Verify `RuntimeClass/nvidia` exists on every edge cluster:

```bash
for ctx in store-1-ctx store-2-ctx; do
  kubectl --context="${ctx}" get runtimeclass nvidia -o name
done
```

Confirm both contexts print `runtimeclass.node.k8s.io/nvidia`.

<!-- prettier-ignore -->
> [!CAUTION]
> [`prerequisites/gpu-time-slicing/`](../prerequisites/gpu-time-slicing)
> (`ConfigMap/time-slicing-config` and `ClusterPolicy/cluster-policy`) is
> excluded from `FleetPackage/fed-lora-edge-package` so GitOps rollouts or
> deletions never prune cluster GPU policies. If you are upgrading a cluster
> where an earlier `FleetPackage` owned those objects, complete step 3 before
> rolling out the new release; skip step 3 on fresh clusters.

3. [Workstation] (Upgrade migration only) Annotate existing
   `ConfigMap/time-slicing-config` and `ClusterPolicy/cluster-policy` resources
   with `client.lifecycle.config.k8s.io/deletion=detach` so Config Sync detaches
   rather than deletes them:

```bash
for ctx in store-1-ctx store-2-ctx; do
  kubectl --context="${ctx}" annotate configmap time-slicing-config -n gpu-operator \
    client.lifecycle.config.k8s.io/deletion=detach --overwrite
  kubectl --context="${ctx}" annotate clusterpolicy cluster-policy \
    client.lifecycle.config.k8s.io/deletion=detach --overwrite
done
```

4. [Workstation] On single-GPU edge nodes, apply
   [`prerequisites/gpu-time-slicing/`](../prerequisites/gpu-time-slicing) from
   your cloned companion repository:

```bash
set -a; source "${SOLUTION_HOME}/.env"; set +a

for ctx in store-1-ctx store-2-ctx; do
  kubectl --context="${ctx}" apply -k "${COMPANION_DIR}/prerequisites/gpu-time-slicing"
done
```

5. [Workstation] Verify `ClusterPolicy/cluster-policy` reaches `ready` and node
   `allocatable["nvidia.com/gpu"]` reports `2` on every single-GPU edge cluster:

```bash
for ctx in store-1-ctx store-2-ctx; do
  for attempt in {1..18}; do
    cp_state="$(kubectl --context="${ctx}" get clusterpolicies.nvidia.com cluster-policy \
      -o jsonpath='{.status.state}')"
    gpu_slices="$(kubectl --context="${ctx}" get nodes \
      -o jsonpath='{.items[0].status.allocatable.nvidia\.com/gpu}')"
    if [[ "${cp_state}" == "ready" && "${gpu_slices}" == "2" ]]; then
      echo "${ctx}: cluster-policy=${cp_state}, allocatable nvidia.com/gpu=${gpu_slices}"
      break
    fi
    test "${attempt}" -lt 18
    sleep 10
  done
done
```

Confirm both edge contexts print
`cluster-policy=ready, allocatable nvidia.com/gpu=2`.

[Cloud Console Verification] In the Google Cloud console, confirm:

- On the
  [Kubernetes Engine > Workloads](https://console.cloud.google.com/kubernetes/workload)
  page, filter by namespace `gpu-operator` and verify `gpu-operator` workloads
  are `OK` on both edge clusters.

### Verify Fleet Workload Identity, GMP observability, and network routing

Verify the platform integration and port prerequisites across your pre-deployed
clusters:

- **Workload Identity:** Enable
  [Fleet Workload Identity](https://docs.cloud.google.com/kubernetes-engine/fleet-management/docs/use-workload-identity)
  (`${PROJECT_ID}.svc.id.goog`) on edge clusters and
  [Workload Identity Federation for GKE](https://docs.cloud.google.com/kubernetes-engine/docs/how-to/workload-identity)
  on the aggregator so pods authenticate without static service account keys.
- **GMP and Cloud Logging:** Enable
  [application metrics and logs](https://docs.cloud.google.com/kubernetes-engine/distributed-cloud/bare-metal/docs/operate/logging-monitoring)
  (`enableGMPForApplications: true`, `enableCloudLoggingForApplications: true`)
  on edge clusters. Enable
  [Managed Service for Prometheus](https://docs.cloud.google.com/monitoring/kubernetes-engine/prometheus)
  on GKE so `PodMonitoring` scrapes `vLLM` (TCP `8000`), Fed-LoRA OpenMetrics
  (TCP `9100`), and DCGM Exporter (TCP `9400`).
- **Flower and serving port roles:**
  - **TCP `9092` (Flower `SuperLink` Fleet API):** Outbound gRPC endpoint on the
    GKE
    [Internal passthrough Network Load Balancer](https://docs.cloud.google.com/kubernetes-engine/docs/how-to/internal-load-balancing)
    (`Service/flwr-superlink-service` at `${FLWR_SERVER_INTERNAL_LB_IP}`, with
    `externalTrafficPolicy: Local` to preserve edge client source IPs).
    Restricted to `loadBalancerSourceRanges: ["${SUBNET_CIDR}"]` and central
    `NetworkPolicy` ingress rules (`base/flwr-server/network-policies.yaml`), it
    lets edge `SuperNode` pods connect outbound with zero inbound Flower rules.
  - **TCP `9093` (Flower `SuperLink` Control API):** Bound strictly to container
    loopback (`127.0.0.1:9093`) inside `Deployment/flwr-superlink` with no
    Kubernetes `Service` (never exposed on the cluster network or the internal
    load balancer); operators reach it exclusively via RBAC-gated
    `kubectl port-forward deploy/flwr-superlink`.
  - **TCP `9094` (Flower `SuperNode` ClientAppIo API):** Cluster-internal gRPC
    endpoint on `ClusterIP` `Service/flwr-supernode-service` in `fed-lora-poc`
    used by local `SuperExec` (`flwr-trainer`) workers.
  - **TCP `8000` (`vLLM` OpenAI-compatible HTTP API and Prometheus metrics):**
    Cluster-internal endpoint on `ClusterIP` `Service/vllm-service` in
    `fed-lora-poc`, guarded by `NetworkPolicy` rules so `VLLM_SERVER_DEV_MODE=1`
    sleep endpoints stay cluster-internal.
  - **TCP `9100` (Fed-LoRA OpenMetrics) and TCP `9400` (NVIDIA DCGM Exporter):**
    Cluster-internal HTTP `/metrics` endpoints scraped by GMP `PodMonitoring`
    resources.

1. [Workstation] Verify the Fleet Workload Identity pool equals
   `${PROJECT_ID}.svc.id.goog`:

```bash
set -a; source "${SOLUTION_HOME}/.env"; set +a

gcloud container fleet memberships describe "${STORE1_CLUSTER_NAME}" \
  --project="${PROJECT_ID}" --location=global \
  --format="value(authority.workloadIdentityPool)"
```

Confirm the command prints `${PROJECT_ID}.svc.id.goog`.

2. [Workstation] Verify the `PodMonitoring` CRD exists on all three clusters and
   application GMP and Cloud Logging are enabled on both edge clusters:

```bash
for ctx in store-1-ctx store-2-ctx central-ctx; do
  kubectl --context="${ctx}" get crd podmonitorings.monitoring.googleapis.com -o name
done

for ctx in store-1-ctx store-2-ctx; do
  kubectl --context="${ctx}" -n kube-system get stackdriver stackdriver \
    -o jsonpath='{.spec.enableGMPForApplications}{" "}{.spec.enableCloudLoggingForApplications}{"\n"}'
done
```

Confirm
`customresourcedefinition.apiextensions.k8s.io/podmonitorings.monitoring.googleapis.com`
prints for all three contexts and both edge contexts print `true true`.

[Cloud Console Verification] In the Google Cloud console, confirm:

- On the
  [Kubernetes Engine > Clusters](https://console.cloud.google.com/kubernetes/list/overview)
  page, open each cluster's **Details** tab to verify Workload Identity and
  Managed Service for Prometheus are enabled.

### Verify Cloud Build repository connection, registries, and Gemma access

Ensure the cloud-side services and credentials exist before deploying the
platform layer:

- **Private GitHub repository and Cloud Build connection:** Create a **private**
  GitHub repository (`${GITHUB_ORG}/${GITHUB_REPO}`, never a public fork) with
  workstation `git` push access configured. Link it in `us-central1` through a
  [2nd-generation Cloud Build GitHub connection](https://docs.cloud.google.com/build/docs/automating-builds/github/connect-repo-github)
  (`${CB_CONNECTION}` / `${CB_REPOSITORY}`) for
  [Config Delivery](https://docs.cloud.google.com/kubernetes-engine/fleet-management/docs/config-delivery/set-up),
  authorizing the repository in the Cloud Build GitHub App (no token in `.env`).
- **Artifact Registry and Cloud Storage:** Create one regional Docker
  [Artifact Registry repository](https://docs.cloud.google.com/artifact-registry/docs/repositories/create-repos)
  (`${AR_REPO}`) in `${REGION}` and one regional
  [Cloud Storage bucket](https://docs.cloud.google.com/storage/docs/creating-buckets)
  (`gs://${GCS_BUCKET}`) with uniform bucket-level access; raw edge training
  data never enters `gs://${GCS_BUCKET}`.
- **Hugging Face model access (optional token):**
  [`google/gemma-4-E2B-it`](https://huggingface.co/google/gemma-4-E2B-it) is
  published under the
  [Apache License 2.0](https://www.apache.org/licenses/LICENSE-2.0) and is
  ungated on Hugging Face. Leave `HF_TOKEN=""` in `${SOLUTION_HOME}/.env` unless
  you need higher Hugging Face Hub rate limits, a private model mirror, or
  custom gated weights (when non-empty, `scripts/apply_cluster_secrets.sh`
  creates `Secret/hf-token-secret`).

1. [Workstation] Verify the nine required Google Cloud APIs are enabled in
   `${PROJECT_ID}`:

```bash
set -a; source "${SOLUTION_HOME}/.env"; set +a

for api in gkehub.googleapis.com configdelivery.googleapis.com \
  cloudbuild.googleapis.com artifactregistry.googleapis.com \
  storage.googleapis.com sts.googleapis.com iamcredentials.googleapis.com \
  monitoring.googleapis.com logging.googleapis.com; do
  gcloud services list --enabled --project="${PROJECT_ID}" \
    --filter="config.name=${api}" --format="value(config.name)"
done
```

Confirm all nine API names print without omission.

2. [Workstation] Verify the 2nd-generation Cloud Build connection, linked GitHub
   repository, Artifact Registry Docker repository, and Cloud Storage bucket
   uniform bucket-level access:

```bash
set -a; source "${SOLUTION_HOME}/.env"; set +a

gcloud builds connections describe "${CB_CONNECTION}" \
  --region="${REGION}" --project="${PROJECT_ID}" \
  --format="value(installationState.stage)"

gcloud builds repositories describe "${CB_REPOSITORY}" \
  --connection="${CB_CONNECTION}" --region="${REGION}" --project="${PROJECT_ID}" \
  --format="value(name,remoteUri)"

gcloud artifacts repositories describe "${AR_REPO}" \
  --location="${REGION}" --project="${PROJECT_ID}" --format="value(format)"

gcloud storage buckets describe "gs://${GCS_BUCKET}" \
  --project="${PROJECT_ID}" --format="value(uniform_bucket_level_access)"
```

Confirm the expected values:

- `installationState.stage` equals `COMPLETE`.
- `name` equals
  `projects/${PROJECT_ID}/locations/${REGION}/connections/${CB_CONNECTION}/repositories/${CB_REPOSITORY}`
  and `remoteUri` matches `https://github.com/${GITHUB_ORG}/${GITHUB_REPO}.git`.
- `${AR_REPO}` format equals `DOCKER`.
- `uniform_bucket_level_access` equals `True`.

[Cloud Console Verification] In the Google Cloud console, confirm:

- On the
  [Cloud Build > Repositories (2nd gen)](https://console.cloud.google.com/cloud-build/repositories/2nd-gen)
  page in `us-central1`, `${CB_CONNECTION}` is active and links
  `${CB_REPOSITORY}` to `https://github.com/${GITHUB_ORG}/${GITHUB_REPO}.git`.
- On the
  [Artifact Registry > Repositories](https://console.cloud.google.com/artifacts)
  page, `${AR_REPO}` appears in `${REGION}` with format `Docker`.
- On the
  [Cloud Storage > Buckets](https://console.cloud.google.com/storage/browser)
  page, `${GCS_BUCKET}` appears in `${REGION}` with uniform bucket-level access
  enabled.

### Identity and Access Management roles

Ensure the following Google Cloud IAM bindings and Kubernetes RBAC roles are in
place across the project and clusters:

<!-- mdformat off -->

| Principal                                                                                                                                                                      | Scope                                                                                                      | Role or Kubernetes RBAC                                                                                                                                                                                                                                                       | Purpose                                                                                                                                                                                                                                                      |
| :----------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | :--------------------------------------------------------------------------------------------------------- | :---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | :----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Operator identity                                                                                                                                                              | Project `${PROJECT_ID}` + `${EDGE_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com`                          | `roles/gkehub.admin`, `roles/configdelivery.admin`, `roles/cloudbuild.builds.editor`, `roles/artifactregistry.admin`, `roles/storage.admin`, `roles/iam.serviceAccountAdmin`, `roles/monitoring.dashboardEditor`; `roles/iam.serviceAccountTokenCreator` on `${EDGE_SA_NAME}` | Manage fleet labels, `FleetPackage` resources, Cloud Build jobs, registries, Workload Identity bindings, dashboards, and Day-1 impersonation bootstrap of `ar-pull-secret`                                                                                   |
| `${PUBLISHER_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com`                                                                                                                   | Project `${PROJECT_ID}`                                                                                    | `roles/configdelivery.resourceBundlePublisher`, `roles/logging.logWriter`, `roles/artifactregistry.writer`                                                                                                                                                                    | Publish OCI resource bundles from tagged GitHub releases into Config Delivery's auto-created `fleet-packages` repository (`us-central1`) per [Deploy fleet packages](https://docs.cloud.google.com/kubernetes-engine/config-sync/docs/how-to/fleet-packages) |
| `service-${PROJECT_NUMBER}@gcp-sa-configdelivery.iam.gserviceaccount.com`                                                                                                      | Namespace `config-management-system` (all clusters)                                                        | Kubernetes `Role` + `RoleBinding` `configdelivery-rootsync-manager` (`create`, `delete`, `get`, `patch` on `rootsyncs.configsync.gke.io`)                                                                                                                                     | Allow Config Delivery to create, reconcile, and delete `RootSync` objects on target clusters                                                                                                                                                                 |
| `ServiceAccount/connect-agent-sa` (namespace `gke-connect`)                                                                                                                    | Cluster-wide (all target clusters)                                                                         | Kubernetes `ClusterRole` + `ClusterRoleBinding` `fleet-packages-impersonator` (`impersonate` on `users` for `service-${PROJECT_NUMBER}@gcp-sa-configdelivery.iam.gserviceaccount.com`)                                                                                        | Allow Connect Gateway to impersonate only the project Config Delivery service agent                                                                                                                                                                          |
| `principal://iam.googleapis.com/projects/${PROJECT_NUMBER}/locations/global/workloadIdentityPools/${PROJECT_ID}.svc.id.goog/subject/ns/${EDGE_NAMESPACE}/sa/ar-pull-refresher` | Artifact Registry `${AR_REPO}` and namespace `${EDGE_NAMESPACE}`                                           | `roles/artifactregistry.reader`; namespace-scoped `Role` + `RoleBinding` `ar-pull-refresher` (`get`, `patch`, `update` on `ar-pull-secret`; `create` on `secrets`)                                                                                                            | Direct Fleet Workload Identity STS token exchange for `CronJob/ar-pull-refresher` with zero Cloud Storage or `gmp-system` access                                                                                                                             |
| `${EDGE_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com`                                                                                                                        | Bucket `gs://${GCS_BUCKET}` (read-only prefixes) + Artifact Registry `${AR_REPO}` + Workload Identity pool | Conditioned `roles/storage.objectViewer` on `checkpoints/round-*` and `checkpoints/promoted/`; `roles/artifactregistry.reader` on `${AR_REPO}`; `roles/iam.workloadIdentityUser` granted only to `${PROJECT_ID}.svc.id.goog[${EDGE_NAMESPACE}/fl-trainer]`                    | Allow edge `flwr-trainer` pods to download Round-0 templates and consensus verdicts (zero write access) and allow Day-1 `ar-pull-secret` bootstrap impersonation                                                                                             |
| `${CENTRAL_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com`                                                                                                                     | Bucket `gs://${GCS_BUCKET}` + Workload Identity pool                                                       | `roles/storage.objectAdmin` on `gs://${GCS_BUCKET}`; `roles/iam.workloadIdentityUser` granted only to `${PROJECT_ID}.svc.id.goog[${CENTRAL_NAMESPACE}/fl-superlink]`                                                                                                          | Allow central `flwr-superlink` to publish global LoRA checkpoints, candidate adapters, and consensus verdicts without static keys                                                                                                                            |

<!-- mdformat on -->

## Companion repository layout and configuration

The
[`software-only/bare-metal/fed-lora/`](https://github.com/GoogleCloudPlatform/gdc-solutions/tree/main/software-only/bare-metal/fed-lora)
package contains the Flower application, Kustomize manifests, container
definitions, Config Delivery `FleetPackage` specifications, and scripts
referenced by this guide and the [Solution User Guide (SUG)](user-guide.md).

### Repository layout

```text
fed-lora/
├── README.md
├── docs/
│   ├── images/
│   │   └── fed-lora-architecture.png
│   ├── reference-implementation.md
│   └── user-guide.md
├── apps/
│   └── fed-lora/
│       ├── canary_eval.py
│       ├── canary_suite.json
│       ├── clientapp.py
│       ├── fed_lora/
│       │   ├── __init__.py
│       │   └── observability.py
│       ├── observability.py
│       ├── pyproject.toml
│       ├── run_config_federated.toml
│       ├── run_config_local_sft.toml
│       ├── serverapp.py
│       └── test_flower_hardening.py
├── base/
│   ├── credentials/
│   │   ├── ar-pull-refresher.yaml
│   │   └── kustomization.yaml
│   ├── flwr-client/
│   │   ├── flwr-supernode-deployment.yaml
│   │   ├── flwr-trainer-deployment.yaml
│   │   ├── kustomization.yaml
│   │   └── observability.py
│   ├── flwr-server/
│   │   ├── central-pod-monitoring.yaml
│   │   ├── gke-flwr-superlink-deployment.yaml
│   │   ├── gke-flwr-superlink-ilb-service.yaml
│   │   ├── kustomization.yaml
│   │   ├── network-policies.yaml
│   │   └── observability.py
│   ├── monitoring/
│   │   ├── central-pod-monitoring.yaml
│   │   ├── dcgm-pod-monitoring.yaml
│   │   ├── edge-pod-monitoring.yaml
│   │   ├── edge-stackdriver-config.yaml
│   │   └── kustomization.yaml
│   └── vllm-serving/
│       ├── kustomization.yaml
│       ├── namespace.yaml
│       ├── network-policies.yaml
│       ├── shared-model-pvc.yaml
│       └── vllm-gemma4-deployment.yaml
├── config/
│   ├── .env.example
│   ├── fed_lora_env.sh
│   └── monitoring/
│       └── fed-lora-demo-dashboard.json
├── docker/
│   ├── Dockerfile.superlink
│   ├── Dockerfile.trainer
│   └── cloudbuild-images.yaml
├── fleet-package/
│   ├── configdelivery-rbac.yaml
│   ├── environments/
│   │   ├── central-aggregator/
│   │   │   └── manifests.yaml
│   │   ├── store-1/
│   │   │   └── manifests.yaml
│   │   └── store-2/
│   │       └── manifests.yaml
│   ├── fleetpackage-central.yaml
│   ├── fleetpackage-edge.yaml
│   └── render.sh
├── overlays/
│   ├── central-aggregator/
│   │   └── kustomization.yaml
│   ├── store-1/
│   │   └── kustomization.yaml
│   └── store-2/
│       └── kustomization.yaml
├── prerequisites/
│   └── gpu-time-slicing/
│       ├── README.md
│       ├── gpu-clusterpolicy-timeslicing.yaml
│       ├── gpu-time-slicing-configmap.yaml
│       └── kustomization.yaml
├── samples/
│   ├── store-1/
│   │   └── train.jsonl
│   └── store-2/
│       └── train.jsonl
└── scripts/
    ├── apply_cluster_secrets.sh
    ├── build_and_stage_fab.sh
    ├── demo_runner.sh
    ├── deploy_demo_dashboard.sh
    ├── eval_local_gemma_judge.py
    ├── render_fleet_manifests.sh
    ├── reset_demo_to_stage1.sh
    ├── run_full_5stage_demo.sh
    ├── run_multiround_fl_demo.sh
    ├── run_stage2_local_sft.sh
    ├── run_stage4_fedavg.sh
    ├── run_stage6_fab_showcase.sh
    ├── stage_gcs_data.sh
    ├── stage_store_training_data.sh
    ├── verify_demo_setup.sh
    ├── verify_stage1_baseline.sh
    ├── verify_stage3_hallucination_control.sh
    ├── verify_stage3_siloed_qa.sh
    ├── verify_stage5_federated_qa.sh
    └── verify_stage5_hallucination_control.sh
```

- [`apps/fed-lora/`](../apps/fed-lora) contains the Flower application package
  (`pyproject.toml`, `serverapp.py`, `clientapp.py`, `canary_eval.py`,
  `canary_suite.json`, `run_config_local_sft.toml`, `run_config_federated.toml`,
  and offline unit tests in `test_flower_hardening.py`).
- [`base/`](../base) and [`overlays/`](../overlays) contain canonical Kustomize
  bases and per-cluster overlays for `central-aggregator`, `store-1`, and
  `store-2`. Directory `base/flwr-client/` holds the edge `SuperNode`
  (`flwr-supernode`) and `SuperExec` (`flwr-trainer`) manifests, while
  `base/flwr-server/` holds the central `SuperLink` (`flwr-superlink`)
  deployment, Internal LoadBalancer Service, and central ingress `NetworkPolicy`
  manifests (`base/flwr-server/network-policies.yaml`). The bases also include
  edge ingress `NetworkPolicy` isolation
  (`base/vllm-serving/network-policies.yaml`), dedicated Workload Identity
  service accounts and credential rotation (`base/credentials/`), and Managed
  Service for Prometheus monitoring (`base/monitoring/`).
- [`config/`](../config) contains the placeholder environment template
  (`config/.env.example`), unified shell loader (`config/fed_lora_env.sh`,
  resolving caller env > `${SOLUTION_HOME}/.env` > `config/.env` >
  `config/.env.example`), and the five-section Cloud Monitoring dashboard
  definition (`config/monitoring/fed-lora-demo-dashboard.json`).
- [`docker/`](../docker) contains `Dockerfile.trainer`, `Dockerfile.superlink`,
  and `cloudbuild-images.yaml` to build pre-baked images into your regional
  Artifact Registry repository.
- [`fleet-package/`](../fleet-package) contains the two Config Delivery
  specifications (`fleetpackage-central.yaml` and `fleetpackage-edge.yaml`),
  least-privilege Config Delivery RBAC (`configdelivery-rbac.yaml`, including
  Connect Gateway impersonation and namespace-scoped `RootSync` permissions),
  the deterministic renderer (`render.sh`), and rendered variant bundles under
  `environments/`.
- [`prerequisites/gpu-time-slicing/`](../prerequisites/gpu-time-slicing/README.md)
  contains the one-time Phase A NVIDIA GPU time-slicing manifests
  (`replicas: 2`) kept outside `FleetPackage` overlays so GitOps rollouts never
  prune cluster-wide GPU policies.
- [`samples/`](../samples) contains synthetic per-store sample datasets
  (`samples/store-{1,2}/train.jsonl`) kept outside `overlays/` and
  `FleetPackage` bundles and staged out of band onto store PVCs via
  `scripts/stage_store_training_data.sh`.
- [`scripts/`](../scripts) contains operational helpers
  (`render_fleet_manifests.sh`, `apply_cluster_secrets.sh`,
  `stage_store_training_data.sh`, `stage_gcs_data.sh`, `build_and_stage_fab.sh`,
  `deploy_demo_dashboard.sh`, `verify_demo_setup.sh`) and optional staged
  demonstration runners (`demo_runner.sh`, `run_full_5stage_demo.sh`,
  `run_stage2_local_sft.sh`, `run_stage4_fedavg.sh`,
  `run_multiround_fl_demo.sh`, `reset_demo_to_stage1.sh`).

### Configuration placeholders and Flower run-config

Before running `fleet-package/render.sh`, substitute the fourteen repository
placeholders in your private GitOps repository copy. See the full mapping table
in
[Set up workstation tools and reference configuration](#set-up-workstation-tools-and-reference-configuration):
`YOUR_PROJECT_ID`, `YOUR_PROJECT_NUMBER`, `YOUR_CONNECTION`, `YOUR_REPOSITORY`,
`YOUR_PUBLISHER_SA_NAME`, `YOUR_EDGE_SA_NAME`, `YOUR_CENTRAL_SA_NAME`,
`YOUR_GCS_BUCKET`, `YOUR_AR_REPO`, `YOUR_STORE_1_CLUSTER`,
`YOUR_STORE_2_CLUSTER`, `YOUR_AGGREGATOR_CLUSTER`, `YOUR_STORE_CIDR`, and
`YOUR_SUPERLINK_ILB_IP`.

`apps/fed-lora/pyproject.toml` defaults to
`gcs-bucket = "gs://YOUR_GCS_BUCKET"`. Override that value in your private copy
or pass `--run-config 'gcs-bucket="gs://YOUR_GCS_BUCKET"'` at runtime so
`serverapp.py` and `clientapp.py` resolve the canonical `round-0` PEFT template
and round checkpoint prefixes.

## Configure placeholders and render FleetPackage manifests

Platform deployment starts by seeding your private GitHub repository from your
cloned
[companion repository](https://github.com/GoogleCloudPlatform/gdc-solutions/tree/main/software-only/bare-metal/fed-lora),
substituting environment placeholders, and hydrating Kustomize overlays into
rendered environment manifests.

<!-- prettier-ignore -->
> [!CAUTION]
> Never use a public GitHub fork for rendered manifests because hydrated files
> embed your project ID, fleet membership names, and internal RFC 1918 IP
> addresses.

### Seed the private GitOps repository and replace placeholders

1. [Workstation] Copy `software-only/bare-metal/fed-lora` from
   `${COMPANION_DIR}` into a clean private GitOps repository directory
   (`${REPO_DIR}`), preserving the `software-only/bare-metal/fed-lora/` layout.
   If your private repository already has commit history, clone it into
   `${REPO_DIR}` instead of running `git init`:

```bash
set -a; source "${SOLUTION_HOME}/.env"; set +a

rm -rf "${REPO_DIR}"
mkdir -p "${PKG_DIR}"
cp -R "${COMPANION_DIR}/." "${PKG_DIR}/"
cd "${REPO_DIR}"
git init -b main
```

2. [Workstation] Substitute all fourteen `YOUR_*` placeholders and release tags
   across [`base/`](../base), [`overlays/`](../overlays),
   [`fleet-package/`](../fleet-package), [`docker/`](../docker),
   [`config/monitoring/`](../config/monitoring),
   [`config/fed_lora_env.sh`](../config/fed_lora_env.sh), [`apps/`](../apps),
   and [`scripts/`](../scripts). Reference datasets under
   [`samples/`](../samples) remain outside GitOps overlays:

```bash
set -a; source "${SOLUTION_HOME}/.env"; set +a
PROJECT_NUMBER="$(gcloud projects describe "${PROJECT_ID}" --format='value(projectNumber)')"
export PROJECT_NUMBER

cd "${PKG_DIR}"
while IFS= read -r file; do
  sed -i \
    -e "s|YOUR_PROJECT_ID|${PROJECT_ID}|g" \
    -e "s|YOUR_PROJECT_NUMBER|${PROJECT_NUMBER}|g" \
    -e "s|YOUR_CONNECTION|${CB_CONNECTION}|g" \
    -e "s|YOUR_REPOSITORY|${CB_REPOSITORY}|g" \
    -e "s|YOUR_PUBLISHER_SA_NAME|${PUBLISHER_SA_NAME}|g" \
    -e "s|YOUR_EDGE_SA_NAME|${EDGE_SA_NAME}|g" \
    -e "s|YOUR_CENTRAL_SA_NAME|${CENTRAL_SA_NAME}|g" \
    -e "s|YOUR_GCS_BUCKET|${GCS_BUCKET}|g" \
    -e "s|YOUR_AR_REPO|${AR_REPO}|g" \
    -e "s|YOUR_STORE_1_CLUSTER|${STORE1_CLUSTER_NAME}|g" \
    -e "s|YOUR_STORE_2_CLUSTER|${STORE2_CLUSTER_NAME}|g" \
    -e "s|YOUR_AGGREGATOR_CLUSTER|${GKE_CLUSTER_NAME}|g" \
    -e "s|YOUR_STORE_CIDR|${SUBNET_CIDR}|g" \
    -e "s|YOUR_SUPERLINK_ILB_IP|${FLWR_SERVER_INTERNAL_LB_IP}|g" \
    -e "s|tag: v1.0.0|tag: ${PACKAGE_RELEASE}|g" \
    -e "s|:v2.1.6|:${IMAGE_TAG}|g" \
    -e "s|_IMAGE_TAG: v2.1.6|_IMAGE_TAG: ${IMAGE_TAG}|g" \
    "${file}"
done < <(find base overlays fleet-package docker config/monitoring config/fed_lora_env.sh apps scripts -type f \( -name "*.yaml" -o -name "*.json" -o -name "*.py" -o -name "*.toml" -o -name "*.sh" \))
```

3. [Workstation] Inspect
   [`base/flwr-server/gke-flwr-superlink-ilb-service.yaml`](../base/flwr-server/gke-flwr-superlink-ilb-service.yaml)
   and
   [`base/flwr-server/network-policies.yaml`](../base/flwr-server/network-policies.yaml)
   to confirm `Service/flwr-superlink-service` uses
   `externalTrafficPolicy: Local` and exposes only the Fleet API (TCP `9092`)
   restricted to `YOUR_STORE_CIDR`. The Control API binds strictly to container
   loopback (`127.0.0.1:9093`) inside `Deployment/flwr-superlink` with no
   Kubernetes `Service` (accessed only via RBAC-gated
   `kubectl port-forward deploy/flwr-superlink`), central `NetworkPolicy`
   objects enforce `default-deny-ingress` with explicit allows for TCP `9092`
   (from `YOUR_STORE_CIDR` plus Google Cloud load balancer health-check ranges
   `35.191.0.0/16` and `130.211.0.0/22`) and TCP `9100` (from GMP collectors),
   and edge `Service/vllm-service` (TCP `8000`) stays `ClusterIP`-only behind
   [`base/vllm-serving/network-policies.yaml`](../base/vllm-serving/network-policies.yaml):

```yaml
apiVersion: v1
kind: Service
metadata:
  annotations:
    networking.gke.io/internal-load-balancer-allow-global-access: "true"
    networking.gke.io/load-balancer-type: Internal
  labels:
    app: flwr-superlink
    app.kubernetes.io/component: aggregator
    app.kubernetes.io/part-of: fed-lora-poc
  name: flwr-superlink-service
  namespace: fed-lora-aggregator
spec:
  externalTrafficPolicy: Local
  loadBalancerIP: YOUR_SUPERLINK_ILB_IP
  loadBalancerSourceRanges:
    - YOUR_STORE_CIDR
  ports:
    - name: fleet-api
      port: 9092
      protocol: TCP
      targetPort: 9092
  selector:
    app: flwr-superlink
  type: LoadBalancer
```

### Example platform runtime parameters

The Kubernetes manifests ship with these example platform defaults (reference
validation defaults; tune for your hardware and model before rendering):

<!-- mdformat off -->

| Area                               | Package file(s)                                                                                                                                                        | Example values (tune for your hardware)                                                                                                                                 | Role                                                                                                            |
| :--------------------------------- | :--------------------------------------------------------------------------------------------------------------------------------------------------------------------- | :---------------------------------------------------------------------------------------------------------------------------------------------------------------------- | :-------------------------------------------------------------------------------------------------------------- |
| **`vLLM` serving & sleep handoff** | [`base/vllm-serving/vllm-gemma4-deployment.yaml`](../base/vllm-serving/vllm-gemma4-deployment.yaml)                                                                    | `--gpu-memory-utilization 0.85`, `--max-lora-rank 16`, `--enable-lora`, `--enable-sleep-mode`, `32Gi`/`64Gi` memory request/limit, `16Gi` `/dev/shm`                    | Daytime KV-cache fraction, adapter rank ceiling, shared memory, and host RAM headroom for Level-1 sleep offload |
| **Edge pods & shared volume**      | [`base/flwr-client/`](../base/flwr-client) (`flwr-supernode`, `flwr-trainer`), [`base/vllm-serving/shared-model-pvc.yaml`](../base/vllm-serving/shared-model-pvc.yaml) | `flwr-supernode --isolation process`, `flwr-trainer` `12Gi`/`16Gi` memory request/limit and `8Gi` `/dev/shm`, `50Gi` `shared-model-pvc`, `replicas: 2` GPU time-slicing | Subprocess-isolated QLoRA worker memory, shared memory, and node-local model/dataset storage                    |

<!-- mdformat on -->

For Flower application, local warm-start, federated aggregation, and canary gate
settings, see
[Example Flower app and algorithm parameters](user-guide.md#example-flower-app-and-algorithm-parameters)
in the [SUG](user-guide.md).

### Render environment manifests and push a tagged release

Config Sync rejects unrendered `Kustomization` files in Config Delivery bundles
with error `KNV2010`.

1. [Workstation] Verify zero unreplaced `YOUR_*` tokens remain, then run
   [`scripts/render_fleet_manifests.sh`](../scripts/render_fleet_manifests.sh)
   to compile edge and aggregator overlays into flat
   [`fleet-package/environments/`](../fleet-package/environments)
   `manifests.yaml` files and check zero drift:

```bash
set -a; source "${SOLUTION_HOME}/.env"; set +a
cd "${PKG_DIR}"

! grep -rnE "YOUR_[A-Z0-9_]+" base/ overlays/ fleet-package/ docker/ config/monitoring/ config/fed_lora_env.sh apps/ scripts/

./scripts/render_fleet_manifests.sh
./scripts/render_fleet_manifests.sh --check
```

Confirm `./scripts/render_fleet_manifests.sh --check` exits `0` with zero
manifest drift across all three environments.

2. [Workstation] Commit the rendered manifests and push branch `main` plus
   release tag `${PACKAGE_RELEASE}` to your private GitHub repository:

```bash
set -a; source "${SOLUTION_HOME}/.env"; set +a
cd "${REPO_DIR}"

git config user.name "Fed-LoRA Operator"
git config user.email "operator@example.com"
git add -A
git commit -m "Render Fed-LoRA fleet manifests for ${PACKAGE_RELEASE}"

git remote add origin "https://github.com/${GITHUB_ORG}/${GITHUB_REPO}.git"
git push -u origin main
git tag "${PACKAGE_RELEASE}"
git push origin "${PACKAGE_RELEASE}"
```

Confirm `git ls-remote --tags origin "${PACKAGE_RELEASE}"` lists the pushed tag.

## Build container images with Cloud Build

Build and push the two pre-baked runtime images into
`${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}` using
[`docker/cloudbuild-images.yaml`](../docker/cloudbuild-images.yaml) so edge and
central pods start deterministically without runtime `pip install` calls:

- **`flwr-trainer:${IMAGE_TAG}`
  ([`docker/Dockerfile.trainer`](../docker/Dockerfile.trainer)):** Extends
  Vertex AI Model Garden
  `us-docker.pkg.dev/vertex-ai/vertex-vision-model-garden-dockers/pytorch-vllm-serve:gemma4`
  with `flwr==1.36.0`, `peft`, `bitsandbytes`, `datasets`,
  `google-cloud-storage`, and `safetensors`, running as non-root
  `uid=1000:gid=2000`.
- **`flwr-superlink:${IMAGE_TAG}`
  ([`docker/Dockerfile.superlink`](../docker/Dockerfile.superlink)):** Extends
  `flwr/superlink:1.36.0` with the OpenMetrics exporter (TCP `9100`, `/metrics`)
  and `--disable-runtime-dependency-installation`.

1. [Workstation] Submit the Cloud Build image pipeline:

```bash
set -a; source "${SOLUTION_HOME}/.env"; set +a

gcloud builds submit "${PKG_DIR}" \
  --project="${PROJECT_ID}" \
  --region="${REGION}" \
  --config="${PKG_DIR}/docker/cloudbuild-images.yaml" \
  --substitutions="_AR_LOCATION=${REGION},_AR_REPOSITORY=${AR_REPO},_IMAGE_TAG=${IMAGE_TAG}"
```

Allow several minutes for Cloud Build to build and push both container images.

2. [Workstation] Verify both images exist in Artifact Registry with tag
   `${IMAGE_TAG}`:

```bash
set -a; source "${SOLUTION_HOME}/.env"; set +a

gcloud artifacts docker images list \
  "${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}" \
  --project="${PROJECT_ID}" \
  --include-tags --format="table(package,tags)"
```

Confirm the output lists both `flwr-trainer` and `flwr-superlink` tagged with
`${IMAGE_TAG}`.

[Cloud Console Verification] In the Google Cloud console, confirm:

- On the
  [Cloud Build > History](https://console.cloud.google.com/cloud-build/builds)
  page in `${REGION}`, the `cloudbuild-images.yaml` build completes with status
  `Success`.
- On the
  [Artifact Registry > Repositories](https://console.cloud.google.com/artifacts)
  page, open `${AR_REPO}` and verify `flwr-trainer` and `flwr-superlink` both
  carry tag `${IMAGE_TAG}`.

## Deploy FleetPackages and verify workload rollout

### Bind IAM policies, grant Config Delivery RBAC, and bootstrap edge secrets

1. [Workstation] Create the three service accounts (`${EDGE_SA_NAME}`,
   `${CENTRAL_SA_NAME}`, and `${PUBLISHER_SA_NAME}`) and bind the project-level
   Config Delivery publisher roles per
   [Deploy fleet packages](https://docs.cloud.google.com/kubernetes-engine/config-sync/docs/how-to/fleet-packages):

```bash
set -a; source "${SOLUTION_HOME}/.env"; set +a

for sa in "${EDGE_SA_NAME}" "${CENTRAL_SA_NAME}" "${PUBLISHER_SA_NAME}"; do
  gcloud iam service-accounts describe "${sa}@${PROJECT_ID}.iam.gserviceaccount.com" \
    --project="${PROJECT_ID}" >/dev/null 2>&1 || \
    gcloud iam service-accounts create "${sa}" --project="${PROJECT_ID}"
done

for role in roles/configdelivery.resourceBundlePublisher roles/logging.logWriter roles/artifactregistry.writer; do
  gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
    --member="serviceAccount:${PUBLISHER_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com" \
    --role="${role}" --condition=None >/dev/null
done
```

<!-- prettier-ignore -->
> [!NOTE]
> Config Delivery automatically creates and manages the `fleet-packages`
> Artifact Registry repository in `us-central1` when publishing release bundles.
> Scoping `roles/artifactregistry.writer` to that repository is possible only
> after the repository exists, and is not part of the validated reference flow.

2. [Workstation] Bind split least-privilege Cloud Storage, Workload Identity,
   and Artifact Registry permissions for `${CENTRAL_SA_NAME}`,
   `${EDGE_SA_NAME}`, and `ServiceAccount/ar-pull-refresher`. Pass the edge
   bucket IAM condition via `--condition-from-file` so commas in descriptions
   never break `gcloud` flag parsing:

```bash
set -a; source "${SOLUTION_HOME}/.env"; set +a
PROJECT_NUMBER="$(gcloud projects describe "${PROJECT_ID}" --format='value(projectNumber)')"
export PROJECT_NUMBER

gcloud storage buckets add-iam-policy-binding "gs://${GCS_BUCKET}" \
  --member="serviceAccount:${CENTRAL_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com" \
  --role="roles/storage.objectAdmin" \
  --condition=None >/dev/null

gcloud iam service-accounts add-iam-policy-binding \
  "${CENTRAL_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com" \
  --project="${PROJECT_ID}" \
  --role="roles/iam.workloadIdentityUser" \
  --member="serviceAccount:${PROJECT_ID}.svc.id.goog[${CENTRAL_NAMESPACE}/fl-superlink]" >/dev/null

cat <<EOF > "${SOLUTION_HOME}/edge-gcs-condition.json"
{
  "expression": "resource.name.startsWith(\"projects/_/buckets/${GCS_BUCKET}/objects/checkpoints/round-\") || resource.name.startsWith(\"projects/_/buckets/${GCS_BUCKET}/objects/checkpoints/promoted/\")",
  "title": "fed-lora-edge-readonly-checkpoints",
  "description": "Read-only access to round templates, consensus verdicts, and promoted adapters"
}
EOF
gcloud storage buckets add-iam-policy-binding "gs://${GCS_BUCKET}" \
  --member="serviceAccount:${EDGE_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com" \
  --role="roles/storage.objectViewer" \
  --condition-from-file="${SOLUTION_HOME}/edge-gcs-condition.json" >/dev/null

gcloud iam service-accounts add-iam-policy-binding \
  "${EDGE_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com" \
  --project="${PROJECT_ID}" \
  --role="roles/iam.workloadIdentityUser" \
  --member="serviceAccount:${PROJECT_ID}.svc.id.goog[${EDGE_NAMESPACE}/fl-trainer]" >/dev/null

gcloud artifacts repositories add-iam-policy-binding "${AR_REPO}" \
  --project="${PROJECT_ID}" \
  --location="${REGION}" \
  --role="roles/artifactregistry.reader" \
  --member="principal://iam.googleapis.com/projects/${PROJECT_NUMBER}/locations/global/workloadIdentityPools/${PROJECT_ID}.svc.id.goog/subject/ns/${EDGE_NAMESPACE}/sa/ar-pull-refresher" >/dev/null

gcloud artifacts repositories add-iam-policy-binding "${AR_REPO}" \
  --project="${PROJECT_ID}" \
  --location="${REGION}" \
  --role="roles/artifactregistry.reader" \
  --member="serviceAccount:${EDGE_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com" >/dev/null
```

3. [Workstation] Apply
   [`fleet-package/configdelivery-rbac.yaml`](../fleet-package/configdelivery-rbac.yaml)
   on all three clusters to grant Connect Gateway impersonation
   (`ClusterRole/fleet-packages-impersonator`) and `RootSync` management
   (`Role/configdelivery-rootsync-manager`):

```bash
set -a; source "${SOLUTION_HOME}/.env"; set +a

for ctx in central-ctx store-1-ctx store-2-ctx; do
  kubectl --context="${ctx}" create namespace config-management-system \
    --dry-run=client -o yaml | kubectl --context="${ctx}" apply -f -
  kubectl --context="${ctx}" apply -f "${PKG_DIR}/fleet-package/configdelivery-rbac.yaml"
done
```

4. [Workstation] Seed out-of-Git edge secrets in namespace `${EDGE_NAMESPACE}`
   on both edge clusters using
   [`scripts/apply_cluster_secrets.sh`](../scripts/apply_cluster_secrets.sh).
   The script creates `Secret/ar-pull-secret` via Fleet Workload Identity STS
   token exchange (or least-privilege `${EDGE_SA_EMAIL}` impersonation during
   Day-1 bootstrap before `ServiceAccount/ar-pull-refresher` exists, with zero
   personal operator OAuth tokens and zero static keys) and applies optional
   `Secret/hf-token-secret` only when `HF_TOKEN` is set:

```bash
set -a; source "${SOLUTION_HOME}/.env"; set +a

STORE1_CONTEXT="store-1-ctx" \
STORE2_CONTEXT="store-2-ctx" \
  "${PKG_DIR}/scripts/apply_cluster_secrets.sh"
```

<!-- prettier-ignore -->
> [!NOTE]
> After the edge `FleetPackage` reconciles, `CronJob/ar-pull-refresher` (defined
> in
> [`base/credentials/ar-pull-refresher.yaml`](../base/credentials/ar-pull-refresher.yaml))
> refreshes `Secret/ar-pull-secret` strictly inside `${EDGE_NAMESPACE}` every 30
> minutes via Fleet Workload Identity STS token exchange
> (`docker.io/library/python:3.12-slim`). It uses a namespace-scoped `Role` with
> no `ClusterRole` or `gmp-system` access, and `apply_cluster_secrets.sh` never
> modifies `config-management-system/git-creds`. When `HF_TOKEN` is empty,
> `apply_cluster_secrets.sh` skips `Secret/hf-token-secret` because
> `google/gemma-4-E2B-it` is Apache 2.0 and ungated. The edge object-prefix
> condition permits direct object reads (`round-*`, `promoted/*`) while denying
> bucket listings (`403`) and all writes (`403`).

[Cloud Console Verification] In the Google Cloud console, confirm:

- On the
  [IAM & Admin > Service Accounts](https://console.cloud.google.com/iam-admin/serviceaccounts)
  page, `${EDGE_SA_NAME}`, `${CENTRAL_SA_NAME}`, and `${PUBLISHER_SA_NAME}`
  appear in `${PROJECT_ID}`.
- On the
  [Cloud Storage > Buckets](https://console.cloud.google.com/storage/browser)
  page, check `${GCS_BUCKET}` **Permissions**: `${EDGE_SA_NAME}` holds
  conditioned `Storage Object Viewer` and `${CENTRAL_SA_NAME}` holds
  `Storage Object Admin`.

### Label fleet memberships and create the FleetPackages

1. [Workstation] Inspect
   [`fleet-package/fleetpackage-edge.yaml`](../fleet-package/fleetpackage-edge.yaml)
   (and
   [`fleet-package/fleetpackage-central.yaml`](../fleet-package/fleetpackage-central.yaml))
   to verify
   `path: software-only/bare-metal/fed-lora/fleet-package/environments` and
   `variantNameTemplate: ${membership.labels['store']}` route each edge cluster
   variant. If you copied `software-only/bare-metal/fed-lora/` directly to your
   repository root, shorten `path` to `fleet-package/environments`:

```yaml
deletionPropagationPolicy: FOREGROUND
resourceBundleSelector:
  cloudBuildRepository:
    name: projects/YOUR_PROJECT_ID/locations/us-central1/connections/YOUR_CONNECTION/repositories/YOUR_REPOSITORY
    path: software-only/bare-metal/fed-lora/fleet-package/environments
    serviceAccount: projects/YOUR_PROJECT_ID/serviceAccounts/YOUR_PUBLISHER_SA_NAME@YOUR_PROJECT_ID.iam.gserviceaccount.com
    tag: v1.0.0
rolloutStrategy:
  rolling:
    maxConcurrent: 2
target:
  fleet:
    project: projects/YOUR_PROJECT_ID
    selector:
      matchLabels:
        app-tier: fed-lora-edge
variantSelector:
  variantNameTemplate: ${membership.labels['store']}
```

2. [Workstation] Apply fleet membership selector labels
   (`--location="${REGION}"` for GKE; `--location=global` for edge clusters) and
   create `FleetPackage/fed-lora-central-package` followed by
   `FleetPackage/fed-lora-edge-package`:

```bash
set -a; source "${SOLUTION_HOME}/.env"; set +a

gcloud container fleet memberships update "${GKE_CLUSTER_NAME}" \
  --project="${PROJECT_ID}" \
  --location="${REGION}" \
  --update-labels="app-tier=fed-lora-aggregator"

gcloud container fleet memberships update "${STORE1_CLUSTER_NAME}" \
  --project="${PROJECT_ID}" \
  --location=global \
  --update-labels="app-tier=fed-lora-edge,store=store-1"

gcloud container fleet memberships update "${STORE2_CLUSTER_NAME}" \
  --project="${PROJECT_ID}" \
  --location=global \
  --update-labels="app-tier=fed-lora-edge,store=store-2"

gcloud container fleet packages create fed-lora-central-package \
  --source="${PKG_DIR}/fleet-package/fleetpackage-central.yaml" \
  --location="${REGION}" \
  --project="${PROJECT_ID}"

gcloud container fleet packages create fed-lora-edge-package \
  --source="${PKG_DIR}/fleet-package/fleetpackage-edge.yaml" \
  --location="${REGION}" \
  --project="${PROJECT_ID}"
```

Allow several minutes for Config Delivery to build the bundles and converge all
three `RootSync` targets.

<!-- prettier-ignore -->
> [!NOTE]
> Config Delivery forbids switching `resourceBundleSelector` between
> `resourceBundle` and `cloudBuildRepository` on an existing `FleetPackage`. To
> migrate from an OCI-bundle `FleetPackage`, suspend it with
> `deletionPropagationPolicy: ORPHAN` and orphan-delete its `RootSync`
> (`configsync.gke.io/deletion-propagation-policy=Orphan`) first. Creating the
> `cloudBuildRepository` `FleetPackage` then adopts live workloads in place
> without restarting healthy pods.

[Cloud Console Verification] In the Google Cloud console, confirm:

- On the
  [Kubernetes Engine > Fleets](https://console.cloud.google.com/kubernetes/fleet)
  page, the GKE aggregator shows label `app-tier=fed-lora-aggregator` and edge
  clusters show `app-tier=fed-lora-edge` plus `store=store-1` or
  `store=store-2`.
- On the
  [Kubernetes Engine > Config](https://console.cloud.google.com/kubernetes/config_management)
  page, open **Packages** to verify `fed-lora-central-package` and
  `fed-lora-edge-package` initiate rollouts for `${PACKAGE_RELEASE}`.
- On the
  [Cloud Build > History](https://console.cloud.google.com/cloud-build/builds)
  page in `${REGION}`, confirm the auto-created Config Delivery bundle builds
  finish with status `Success`.

### Verify FleetPackage rollout and pod readiness

<!-- prettier-ignore -->
> [!NOTE]
> Do not use `gcloud beta container fleet config-management status` to judge
> rollout health; it can falsely report `NOT_INSTALLED` or `NOT_CONFIGURED` on
> Config Delivery clusters even while `RootSync` objects report `SYNCED`.

1. [Workstation] Verify both `FleetPackage` rollouts reach `COMPLETED` and every
   `RootSync` in `config-management-system` reports `LAST_SYNCED` with empty
   render and sync errors:

```bash
set -a; source "${SOLUTION_HOME}/.env"; set +a

for pkg in fed-lora-central-package fed-lora-edge-package; do
  gcloud container fleet packages rollouts list \
    --fleet-package="${pkg}" \
    --location="${REGION}" \
    --project="${PROJECT_ID}"
done

for ctx in central-ctx store-1-ctx store-2-ctx; do
  kubectl --context="${ctx}" -n config-management-system \
    get rootsyncs.configsync.gke.io \
    -o custom-columns="NAME:.metadata.name,LAST_SYNCED:.status.lastSyncedCommit,RENDER_ERRS:.status.rendering.errorSummary,SYNC_ERRS:.status.sync.errorSummary"
done
```

2. [Workstation] Verify central `Deployment/flwr-superlink` (`1/1`),
   `ServiceAccount/fl-superlink`, and `PodMonitoring/flwr-superlink-monitoring`
   (TCP `9100` OpenMetrics). Confirm `Service/flwr-superlink-service` uses
   `externalTrafficPolicy: Local` and exposes TCP `9092` (Fleet API) only,
   `Service/flwr-server-service` does not exist, and all three central
   `NetworkPolicy` objects (`default-deny-ingress`,
   `allow-superlink-fleet-ingress`, `allow-superlink-metrics-ingress`) exist:

```bash
set -a; source "${SOLUTION_HOME}/.env"; set +a

kubectl --context=central-ctx -n "${CENTRAL_NAMESPACE}" \
  rollout status deployment/flwr-superlink --timeout=180s
kubectl --context=central-ctx -n "${CENTRAL_NAMESPACE}" \
  get sa fl-superlink -o name
kubectl --context=central-ctx -n "${CENTRAL_NAMESPACE}" \
  get svc flwr-superlink-service -o wide
! kubectl --context=central-ctx -n "${CENTRAL_NAMESPACE}" \
  get svc flwr-server-service >/dev/null 2>&1
ilb_ports="$(kubectl --context=central-ctx -n "${CENTRAL_NAMESPACE}" \
  get svc flwr-superlink-service -o jsonpath='{.spec.ports[*].port}')"
ilb_etp="$(kubectl --context=central-ctx -n "${CENTRAL_NAMESPACE}" \
  get svc flwr-superlink-service -o jsonpath='{.spec.externalTrafficPolicy}')"
echo "central-ctx: flwr-superlink-service ports=${ilb_ports} externalTrafficPolicy=${ilb_etp}"
test "${ilb_ports}" = "9092"
test "${ilb_etp}" = "Local"
kubectl --context=central-ctx -n "${CENTRAL_NAMESPACE}" \
  get networkpolicy default-deny-ingress allow-superlink-fleet-ingress \
  allow-superlink-metrics-ingress
kubectl --context=central-ctx -n "${CENTRAL_NAMESPACE}" \
  get podmonitoring flwr-superlink-monitoring
```

3. [Workstation] Verify each edge cluster's
   `PersistentVolumeClaim/shared-model-pvc`, `ServiceAccount/fl-trainer`,
   `Service/vllm-service` (`ClusterIP` on TCP `8000`), and all four
   `NetworkPolicy` objects (`default-deny-ingress`, `allow-vllm-ingress`,
   `allow-supernode-ingress`, `allow-trainer-metrics-ingress`):

```bash
set -a; source "${SOLUTION_HOME}/.env"; set +a

for ctx in store-1-ctx store-2-ctx; do
  kubectl --context="${ctx}" -n "${EDGE_NAMESPACE}" get pvc shared-model-pvc
  kubectl --context="${ctx}" -n "${EDGE_NAMESPACE}" get sa fl-trainer -o name
  vllm_svc_type="$(kubectl --context="${ctx}" -n "${EDGE_NAMESPACE}" \
    get svc vllm-service -o jsonpath='{.spec.type}')"
  echo "${ctx}: vllm-service type=${vllm_svc_type}"
  test "${vllm_svc_type}" = "ClusterIP"
  kubectl --context="${ctx}" -n "${EDGE_NAMESPACE}" \
    get networkpolicy default-deny-ingress allow-vllm-ingress \
    allow-supernode-ingress allow-trainer-metrics-ingress
done
```

4. [Workstation] Wait for `Deployment/vllm-gemma4` (TCP `8000`),
   `Deployment/flwr-supernode` (TCP `9094` ClientAppIo API), and
   `Deployment/flwr-trainer` (TCP `9100` OpenMetrics) to reach `1/1`, then poll
   `GET /v1/models` on `vllm-service:8000` until HTTP `200`. Because
   `Deployment/vllm-gemma4` defines no startup or readiness probe, Kubernetes
   marks the pod `1/1` before the model finishes loading; allow several minutes
   for model initialization:

```bash
set -a; source "${SOLUTION_HOME}/.env"; set +a

for ctx in store-1-ctx store-2-ctx; do
  for deploy in vllm-gemma4 flwr-supernode flwr-trainer; do
    kubectl --context="${ctx}" -n "${EDGE_NAMESPACE}" \
      rollout status "deployment/${deploy}" --timeout=600s
  done
  for attempt in {1..36}; do
    if kubectl --context="${ctx}" -n "${EDGE_NAMESPACE}" exec deploy/flwr-trainer -- \
      curl -sf "http://vllm-service.${EDGE_NAMESPACE}.svc.cluster.local:8000/v1/models" >/dev/null; then
      echo "${ctx}: vllm-service:8000 serving HTTP 200 (attempt ${attempt})"
      break
    fi
    test "${attempt}" -lt 36
    sleep 10
  done
done
```

5. [Workstation] Verify the edge and GPU `PodMonitoring` resources
   (`vllm-gemma4-monitoring` on TCP `8000`, `flwr-trainer-monitoring` on TCP
   `9100`, and `nvidia-dcgm-exporter-monitoring` on TCP `9400`):

```bash
set -a; source "${SOLUTION_HOME}/.env"; set +a

for ctx in store-1-ctx store-2-ctx; do
  kubectl --context="${ctx}" -n "${EDGE_NAMESPACE}" \
    get podmonitoring vllm-gemma4-monitoring flwr-trainer-monitoring
  kubectl --context="${ctx}" -n gpu-operator \
    get podmonitoring nvidia-dcgm-exporter-monitoring
done
```

Confirm these expected results across steps 1–5:

- Both `FleetPackage` rollouts report `COMPLETED` and every `RootSync` shows
  `LAST_SYNCED` with empty `RENDER_ERRS` and `SYNC_ERRS`.
- `Service/flwr-superlink-service` binds `${FLWR_SERVER_INTERNAL_LB_IP}` on TCP
  `9092` only with `externalTrafficPolicy: Local`, `Service/flwr-server-service`
  does not exist, all three central `NetworkPolicy` resources exist in
  `${CENTRAL_NAMESPACE}`, and `Service/vllm-service` is `ClusterIP` behind all
  four edge `NetworkPolicy` resources.
- `ServiceAccount/fl-superlink` and `ServiceAccount/fl-trainer` exist,
  `PersistentVolumeClaim/shared-model-pvc` is `Bound`, all deployments report
  `1/1`, all four `PodMonitoring` resources exist, and `GET /v1/models` returns
  HTTP `200` on every edge cluster.

<!-- prettier-ignore -->
> [!NOTE]
> Edge applications needing external inference should front
> `Service/vllm-service` with a dedicated proxy allowlisting only
> `/v1/chat/completions` and `/v1/models`, keeping `VLLM_SERVER_DEV_MODE=1`
> sleep endpoints cluster-internal.

[Cloud Console Verification] In the Google Cloud console, confirm:

- On the
  [Kubernetes Engine > Config](https://console.cloud.google.com/kubernetes/config_management)
  page, both `FleetPackage` entries show `Active` and every cluster's `RootSync`
  shows `Synced` with zero errors.
- On the
  [Kubernetes Engine > Workloads](https://console.cloud.google.com/kubernetes/workload)
  page, `flwr-superlink` in `${CENTRAL_NAMESPACE}` plus `vllm-gemma4`,
  `flwr-supernode`, and `flwr-trainer` in `${EDGE_NAMESPACE}` all show `OK`
  (`1/1`).

### Stage edge-local training datasets out of band

Raw edge training data never enters Git, Config Delivery OCI bundles, Kubernetes
`ConfigMap` objects, or Cloud Storage. In the repository layout,
[`overlays/`](../overlays) and
[`fleet-package/environments/`](../fleet-package/environments) hold
infrastructure manifests only, while sample datasets live separately under
[`samples/store-1/train.jsonl`](../samples/store-1/train.jsonl) and
[`samples/store-2/train.jsonl`](../samples/store-2/train.jsonl).

- [Workstation] Stage each edge cluster's local JSONL dataset directly onto
  `PersistentVolumeClaim/shared-model-pvc`
  (`/mnt/models/edge-data/store-<ID>/train.jsonl`) out of band using
  [`scripts/stage_store_training_data.sh`](../scripts/stage_store_training_data.sh).
  Pass `--store1-file` and `--store2-file` for custom datasets; omitting them
  stages the bundled [`samples/`](../samples) files:

```bash
set -a; source "${SOLUTION_HOME}/.env"; set +a

STORE1_CONTEXT="store-1-ctx" \
STORE2_CONTEXT="store-2-ctx" \
  "${PKG_DIR}/scripts/stage_store_training_data.sh"
```

Confirm the script prints `[PASS]` with matching SHA-256 checksums for both
`store-1-ctx` and `store-2-ctx`. Repeat this out-of-band command whenever
edge-local datasets refresh without modifying GitOps manifests.

### Deploy the Cloud Monitoring dashboard

- [Workstation] Deploy the custom Cloud Monitoring dashboard
  ([`config/monitoring/fed-lora-demo-dashboard.json`](../config/monitoring/fed-lora-demo-dashboard.json))
  into `${PROJECT_ID}` using
  [`scripts/deploy_demo_dashboard.sh`](../scripts/deploy_demo_dashboard.sh) so
  GMP metrics and structured container logs are ready for platform verification
  and Day-2 rounds:

```bash
set -a; source "${SOLUTION_HOME}/.env"; set +a

"${PKG_DIR}/scripts/deploy_demo_dashboard.sh" \
  --project="${PROJECT_ID}"
```

Confirm the script exits `0` and prints the custom dashboard resource ID and
console URL.

[Cloud Console Verification] In the Google Cloud console, open
[Monitoring > Dashboards](https://console.cloud.google.com/monitoring/dashboards),
select **Federated Learning for Edge AI (Fed-LoRA)**, and confirm all five
sections render:

- **Edge serving:** `vLLM` KV-cache usage and sleep state show data for both
  edge clusters; request latency charts populate after inference traffic runs.
- **GPU (NVIDIA DCGM Exporter):** GPU utilization, memory copy utilization,
  framebuffer used/free, power usage, and temperature show data for both edge
  clusters.
- **Flower and serving pod resources:** CPU, memory, and restarts show data for
  `flwr-supernode`, `flwr-trainer`, and `vllm-openai` on both edge clusters and
  `flwr-superlink` on the aggregator.
- **Federated learning:** Loss, round, canary pass ratio, promotions, payload
  size, and phase duration charts load (`fed_lora_current_round` shows `0` for
  the aggregator before Phase B runs).
- **Logs:** The structured logs panel queries `k8s_container` events carrying
  `event_type` across `fed-lora-poc` and `fed-lora-aggregator` (populated during
  federated learning rounds).

## Verification

Run the four independent platform checks below to confirm the deployed
infrastructure is healthy before installing any Flower application. Building
`.fab` bundles, running local warm-start and Round-0 seeding, and executing
federated rounds live in the [Solution User Guide (SUG)](user-guide.md).

### Verify Flower Control API and SuperNode registration

1. [Workstation] Confirm both edge `flwr-supernode` pods (listening on TCP
   `9094` ClientAppIo API) are `Running` and `READY=true`:

```bash
set -a; source "${SOLUTION_HOME}/.env"; set +a

for ctx in store-1-ctx store-2-ctx; do
  kubectl --context="${ctx}" -n "${EDGE_NAMESPACE}" \
    get pods -l app=flwr-supernode --field-selector=status.phase=Running \
    -o custom-columns="POD:.metadata.name,READY:.status.containerStatuses[0].ready,RESTARTS:.status.containerStatuses[0].restartCount"
done
```

2. [Workstation] Wait until strictly one non-terminating `flwr-superlink` pod is
   `Running`, then open an RBAC-gated local port-forward to
   `Deployment/flwr-superlink` on TCP `9093` (Flower `SuperLink` loopback
   Control API):

```bash
set -a; source "${SOLUTION_HOME}/.env"; set +a

for attempt in {1..18}; do
  active_sl="$(kubectl --context=central-ctx -n "${CENTRAL_NAMESPACE}" get pods \
    -l app=flwr-superlink -o json \
    | jq -r '[.items[] | select(.metadata.deletionTimestamp == null and .status.phase == "Running")] | length')"
  total_sl="$(kubectl --context=central-ctx -n "${CENTRAL_NAMESPACE}" get pods \
    -l app=flwr-superlink -o json | jq -r '.items | length')"
  if [[ "${active_sl}" == "1" && "${total_sl}" == "1" ]]; then
    break
  fi
  test "${attempt}" -lt 18
  sleep 5
done

kubectl --context=central-ctx -n "${CENTRAL_NAMESPACE}" \
  port-forward deploy/flwr-superlink 19093:9093 \
  >"${SOLUTION_HOME}/superlink-pf.log" 2>&1 &
echo $! > "${SOLUTION_HOME}/superlink-pf.pid"
sleep 3
```

3. [Workstation] Configure `~/.flwr/config.toml` for `127.0.0.1:19093` and
   verify the federation is active, every edge `SuperNode` reports `online` over
   TCP `9092` (Fleet API), and the run table is empty:

```bash
mkdir -p "${HOME}/.flwr"
cat <<'EOF' > "${HOME}/.flwr/config.toml"
[superlink]
default = "gke-superlink"

[superlink.gke-superlink]
address = "127.0.0.1:19093"
insecure = true
EOF

cd "${SOLUTION_HOME}"
flwr federation list gke-superlink
flwr supernode list gke-superlink
flwr supernode list gke-superlink --format json
flwr ls gke-superlink
```

Confirm the expected results:

- Both `flwr-supernode` pods show `READY=true`.
- `flwr federation list` returns an active federation over `127.0.0.1:19093`.
- `flwr supernode list` lists every edge `SuperNode` as `online`.
- `flwr ls` returns an empty run table.

<!-- prettier-ignore -->
> [!NOTE]
> After any `flwr-superlink` restart, wait for one non-terminating
> `flwr-superlink` pod and two `online` `SuperNode` workers before opening
> `:19093` or submitting runs.

[Cloud Console Verification] In the Google Cloud console, confirm:

- On the
  [Kubernetes Engine > Workloads](https://console.cloud.google.com/kubernetes/workload)
  page, `flwr-superlink` and both `flwr-supernode` deployments show `OK`
  (`1/1`).
- Open [Logging > Logs Explorer](https://console.cloud.google.com/logs/query)
  and paste the following LQL filter to verify clean startup logs without gRPC
  errors:

```text
resource.type="k8s_container" AND resource.labels.namespace_name=("fed-lora-poc" OR "fed-lora-aggregator") AND resource.labels.container_name=("flwr-superlink" OR "flwr-supernode")
```

### Verify base-model serving and edge data sovereignty

1. [Workstation] Confirm each edge cluster's `vllm-gemma4` server (TCP `8000`,
   `ClusterIP`) lists only base model `google/gemma-4-E2B-it` and answers a base
   chat completion from `flwr-trainer`:

```bash
set -a; source "${SOLUTION_HOME}/.env"; set +a

for idx in 1 2; do
  ctx="store-${idx}-ctx"
  models_json="$(kubectl --context="${ctx}" -n "${EDGE_NAMESPACE}" exec deploy/flwr-trainer -- \
    curl -sf "http://vllm-service.${EDGE_NAMESPACE}.svc.cluster.local:8000/v1/models")"
  echo "${ctx} models:"
  echo "${models_json}" | jq -r '.data[].id'

  reply="$(kubectl --context="${ctx}" -n "${EDGE_NAMESPACE}" exec deploy/flwr-trainer -- \
    curl -sf "http://vllm-service.${EDGE_NAMESPACE}.svc.cluster.local:8000/v1/chat/completions" \
    -H "Content-Type: application/json" \
    -d '{"model":"google/gemma-4-E2B-it","max_tokens":32,"temperature":0.0,"messages":[{"role":"user","content":"Reply with OK."}]}' \
    | jq -re '.choices[0].message.content')"
  echo "${ctx} base completion: ${reply}"
done
```

2. [Workstation] Verify each edge PVC dataset
   (`/mnt/models/edge-data/store-N/train.jsonl`) matches
   [`samples/store-1/train.jsonl`](../samples/store-1/train.jsonl) and
   [`samples/store-2/train.jsonl`](../samples/store-2/train.jsonl) SHA-256,
   `ConfigMap/store-training-data` is absent, rendered GitOps manifests contain
   zero `train.jsonl` entries, and `gs://${GCS_BUCKET}` contains zero `.jsonl`
   files:

```bash
set -a; source "${SOLUTION_HOME}/.env"; set +a

for idx in 1 2; do
  ctx="store-${idx}-ctx"
  repo_sha="$(sha256sum "${PKG_DIR}/samples/store-${idx}/train.jsonl" | awk '{print $1}')"
  pvc_sha="$(kubectl --context="${ctx}" -n "${EDGE_NAMESPACE}" exec deploy/flwr-trainer -- \
    sha256sum "/mnt/models/edge-data/store-${idx}/train.jsonl" | awk '{print $1}')"
  echo "${ctx} train.jsonl sha256=${pvc_sha}"
  test "${pvc_sha}" = "${repo_sha}"
  ! kubectl --context="${ctx}" -n "${EDGE_NAMESPACE}" get configmap store-training-data >/dev/null 2>&1
done

! grep -q "train.jsonl" "${PKG_DIR}/fleet-package/environments/"*/manifests.yaml

gcloud storage buckets describe "gs://${GCS_BUCKET}" --project="${PROJECT_ID}" >/dev/null
jsonl_count="$(gcloud storage ls --recursive "gs://${GCS_BUCKET}/**" --project="${PROJECT_ID}" 2>/dev/null | grep -c '\.jsonl$' || true)"
echo "gcs_jsonl_count=${jsonl_count}"
test "${jsonl_count}" -eq 0
```

Confirm the expected results:

- Each edge cluster lists only `google/gemma-4-E2B-it` and returns a non-empty
  base completion.
- Each edge cluster prints a matching `train.jsonl` SHA-256 hash and
  `ConfigMap/store-training-data` is absent.
- Rendered GitOps manifests contain zero `train.jsonl` entries and
  `gcs_jsonl_count=0` in `gs://${GCS_BUCKET}`.

[Cloud Console Verification] In the Google Cloud console, confirm:

- On the
  [Cloud Storage > Buckets](https://console.cloud.google.com/storage/browser)
  page, open `${GCS_BUCKET}` and verify zero `.jsonl` training files exist in
  the bucket.

### Verify edge network isolation and least-privilege RBAC

1. [Workstation] Verify the `SuperLink` Internal LoadBalancer
   (`${FLWR_SERVER_INTERNAL_LB_IP}`) accepts TCP `9092` (Fleet API) while
   refusing TCP `9093` (Control API):

```bash
set -a; source "${SOLUTION_HOME}/.env"; set +a

kubectl --context=store-1-ctx -n "${EDGE_NAMESPACE}" exec deploy/flwr-trainer -c flwr-trainer -- \
  python3 -c "import socket; s=socket.create_connection(('${FLWR_SERVER_INTERNAL_LB_IP}', 9092), timeout=3); s.close(); print('ILB_9092_OPEN')"
! kubectl --context=store-1-ctx -n "${EDGE_NAMESPACE}" exec deploy/flwr-trainer -c flwr-trainer -- \
  python3 -c "import socket; s=socket.create_connection(('${FLWR_SERVER_INTERNAL_LB_IP}', 9093), timeout=3); s.close()" 2>/dev/null
```

Confirm `ILB_9092_OPEN` prints and the TCP `9093` connection fails.

2. [Workstation] Run an ephemeral probe pod in namespace `default` to confirm
   `NetworkPolicy` rules block cross-namespace access to
   `vllm-service:8000/is_sleeping`, then delete the probe pod:

```bash
set -a; source "${SOLUTION_HOME}/.env"; set +a

probe_out="$(kubectl --context=store-1-ctx -n default run netpol-probe \
  --restart=Never --attach=true \
  --image=docker.io/library/python:3.12-slim --image-pull-policy=IfNotPresent \
  -- python3 -c "import urllib.request
try:
  urllib.request.urlopen('http://vllm-service.${EDGE_NAMESPACE}.svc.cluster.local:8000/is_sleeping', timeout=5)
  print('UNEXPECTED_ALLOW')
except Exception as e:
  print('BLOCKED_AS_EXPECTED', type(e).__name__)" 2>&1 || true)"
kubectl --context=store-1-ctx -n default delete pod netpol-probe --ignore-not-found >/dev/null 2>&1 || true
echo "store-1-ctx netpol-probe: ${probe_out}"
echo "${probe_out}" | grep -q "BLOCKED_AS_EXPECTED"
```

Confirm the probe prints `BLOCKED_AS_EXPECTED` and exits `0`.

3. [Workstation] Verify least-privilege Config Delivery and `ar-pull-refresher`
   RBAC using stateless `SubjectAccessReview` requests (Connect Gateway rejects
   `kubectl auth can-i --as=...` with HTTP `400 BadRequest`):

```bash
set -a; source "${SOLUTION_HOME}/.env"; set +a
PROJECT_NUMBER="$(gcloud projects describe "${PROJECT_ID}" --format='value(projectNumber)')"
export PROJECT_NUMBER

CD_SA="service-${PROJECT_NUMBER}@gcp-sa-configdelivery.iam.gserviceaccount.com"
for ctx in store-1-ctx store-2-ctx; do
  ! kubectl --context="${ctx}" get clusterrole ar-pull-refresher-gmp >/dev/null 2>&1

  cd_patch="$(jq -nc --arg u "${CD_SA}" \
    '{apiVersion:"authorization.k8s.io/v1",kind:"SubjectAccessReview",spec:{user:$u,groups:["system:authenticated"],resourceAttributes:{namespace:"config-management-system",verb:"patch",group:"configsync.gke.io",resource:"rootsyncs"}}}' \
    | kubectl --context="${ctx}" create --raw /apis/authorization.k8s.io/v1/subjectaccessreviews -f - \
    | jq -r '.status.allowed')"
  test "${cd_patch}" = "true"

  cd_imp="$(jq -nc --arg n "${CD_SA}" \
    '{apiVersion:"authorization.k8s.io/v1",kind:"SubjectAccessReview",spec:{user:"system:serviceaccount:gke-connect:connect-agent-sa",groups:["system:serviceaccounts:gke-connect","system:authenticated"],resourceAttributes:{verb:"impersonate",resource:"users",name:$n}}}' \
    | kubectl --context="${ctx}" create --raw /apis/authorization.k8s.io/v1/subjectaccessreviews -f - \
    | jq -r '.status.allowed')"
  test "${cd_imp}" = "true"

  ar_allow="$(jq -nc --arg ns "${EDGE_NAMESPACE}" \
    '{apiVersion:"authorization.k8s.io/v1",kind:"SubjectAccessReview",spec:{user:("system:serviceaccount:"+$ns+":ar-pull-refresher"),groups:[("system:serviceaccounts:"+$ns),"system:authenticated"],resourceAttributes:{namespace:$ns,verb:"patch",resource:"secrets",name:"ar-pull-secret"}}}' \
    | kubectl --context="${ctx}" create --raw /apis/authorization.k8s.io/v1/subjectaccessreviews -f - \
    | jq -r '.status.allowed')"
  test "${ar_allow}" = "true"

  ar_deny="$(jq -nc --arg ns "${EDGE_NAMESPACE}" \
    '{apiVersion:"authorization.k8s.io/v1",kind:"SubjectAccessReview",spec:{user:("system:serviceaccount:"+$ns+":ar-pull-refresher"),groups:[("system:serviceaccounts:"+$ns),"system:authenticated"],resourceAttributes:{namespace:"gmp-system",verb:"patch",resource:"serviceaccounts",name:"collector"}}}' \
    | kubectl --context="${ctx}" create --raw /apis/authorization.k8s.io/v1/subjectaccessreviews -f - \
    | jq -r '.status.allowed')"
  test "${ar_deny}" = "false"

  echo "${ctx}: SAR cd_patch=${cd_patch} cd_imp=${cd_imp} ar_allow=${ar_allow} ar_deny=${ar_deny}"
done
```

Confirm `ClusterRole/ar-pull-refresher-gmp` is absent and both edge contexts
print `cd_patch=true cd_imp=true ar_allow=true ar_deny=false`.

### Verify observability endpoints, metrics, and dashboard

1. [Workstation] Verify the Fed-LoRA OpenMetrics endpoint (TCP `9100`,
   `/metrics`) exposes `fed_lora_supernode_up` (`1`) and `fed_lora_vllm_up`
   (`1`) on both edge clusters, and `fed_lora_current_round` (`0`) on
   `flwr-superlink`:

```bash
set -a; source "${SOLUTION_HOME}/.env"; set +a

for ctx in store-1-ctx store-2-ctx; do
  metrics_out="$(kubectl --context="${ctx}" -n "${EDGE_NAMESPACE}" exec deploy/flwr-trainer -- \
    curl -sf http://127.0.0.1:9100/metrics)"
  echo "${ctx}:"
  echo "${metrics_out}" | grep -E "^fed_lora_(supernode_up|vllm_up)"
  echo "${metrics_out}" | grep -Eq "^fed_lora_supernode_up.* 1$"
  echo "${metrics_out}" | grep -Eq "^fed_lora_vllm_up.* 1$"
done

kubectl --context=central-ctx -n "${CENTRAL_NAMESPACE}" exec deploy/flwr-superlink -- \
  python3 -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:9100/metrics', timeout=5).read().decode())" \
  | grep -E "^fed_lora_current_round"
```

2. [Workstation] Verify Cloud Monitoring registers the deployed custom
   dashboard:

```bash
set -a; source "${SOLUTION_HOME}/.env"; set +a

DASHBOARD_NAME="$(jq -r '.displayName' "${PKG_DIR}/config/monitoring/fed-lora-demo-dashboard.json")"
gcloud monitoring dashboards list \
  --project="${PROJECT_ID}" \
  --filter="displayName=\"${DASHBOARD_NAME}\"" \
  --format="value(name,displayName)"
```

Confirm both edge clusters report `1` for `fed_lora_supernode_up` and
`fed_lora_vllm_up`, `flwr-superlink` exports `fed_lora_current_round`, and
`gcloud monitoring dashboards list` prints the deployed dashboard.

[Cloud Console Verification] In the Google Cloud console, confirm:

- On
  [Monitoring > Dashboards](https://console.cloud.google.com/monitoring/dashboards),
  open **Federated Learning for Edge AI (Fed-LoRA)** and confirm serving, GPU,
  and pod-resource charts show data for both edge clusters and the aggregator.
- Open
  [Monitoring > Metrics Explorer](https://console.cloud.google.com/monitoring/metrics-explorer),
  switch to the **PromQL** tab, and run each of the following PromQL queries to
  verify active edge series (`1` for both health gauges):

```promql
fed_lora_supernode_up{namespace="fed-lora-poc"}
fed_lora_vllm_up{namespace="fed-lora-poc"}
DCGM_FI_DEV_FB_USED{namespace="gpu-operator"}
vllm:kv_cache_usage_perc{namespace="fed-lora-poc"}
```

[Cloud Console Verification] In the Google Cloud console, confirm container log
streaming:

- Open [Logging > Logs Explorer](https://console.cloud.google.com/logs/query)
  and paste the following LQL filter to confirm edge and aggregator container
  logs stream:

```text
resource.type="k8s_container" AND resource.labels.namespace_name=("fed-lora-poc" OR "fed-lora-aggregator")
```

## Operations

For building Flower App Bundles (`.fab`), running local warm-start and federated
rounds, and Day-2 operations, see the
[Solution User Guide (SUG)](user-guide.md).

## Troubleshooting

<!-- mdformat off -->

| Symptom                                                                                                              | Cause                                                                    | Resolution                                                                                                                                                                                                                                                                                                             |
| :------------------------------------------------------------------------------------------------------------------- | :----------------------------------------------------------------------- | :--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `FleetPackage` rollout fails with `KNV2010` (`Kustomization` not hydrated)                                           | Raw `kustomization.yaml` was placed inside `fleet-package/environments/` | Keep overlays under [`overlays/`](../overlays) only and hydrate flat `manifests.yaml` files via [`scripts/render_fleet_manifests.sh`](../scripts/render_fleet_manifests.sh)                                                                                                                                            |
| `FleetPackage` rollout stalls with `403 Forbidden` on `rootsyncs.configsync.gke.io` or Connect Gateway impersonation | Config Delivery service agent or `connect-agent-sa` lacks required RBAC  | Apply [`fleet-package/configdelivery-rbac.yaml`](../fleet-package/configdelivery-rbac.yaml) (`${PKG_DIR}/fleet-package/configdelivery-rbac.yaml`) on the affected cluster context                                                                                                                                      |
| `gcloud container fleet memberships update` returns `NOT_FOUND` during initial labeling                              | Membership location flag (`--location`) mismatches cluster platform type | Use `--location=global` for Distributed Cloud software only edge memberships and `--location="${REGION}"` for the GKE aggregator membership                                                                                                                                                                            |
| `FleetPackage` release creation fails with `PERMISSION_DENIED` publishing OCI bundle                                 | `${PUBLISHER_SA_NAME}` lacks Config Delivery publisher IAM role          | Grant project-level `roles/configdelivery.resourceBundlePublisher`, `roles/logging.logWriter`, and `roles/artifactregistry.writer` to `${PUBLISHER_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com` per [Deploy fleet packages](https://docs.cloud.google.com/kubernetes-engine/config-sync/docs/how-to/fleet-packages) |
| Edge data sovereignty check fails with missing `/mnt/models/edge-data/store-N/train.jsonl`                           | Out-of-band dataset staging was skipped after `FleetPackage` rollout     | Run `STORE1_CONTEXT="store-1-ctx" STORE2_CONTEXT="store-2-ctx" "${PKG_DIR}/scripts/stage_store_training_data.sh"` once `flwr-trainer` is `Running`                                                                                                                                                                     |

<!-- mdformat on -->

For Day-2 training, observability, pull-secret rotation, GPU time-slicing,
sleep-mode, and LoadBalancer firewall troubleshooting, see
[Troubleshooting](user-guide.md#troubleshooting) in the [SUG](user-guide.md).

## Clean up

Remove the deployed platform resources in reverse order so Config Delivery
cleanly prunes cluster workloads without orphaning `RootSync` objects or
disrupting pre-deployed baseline infrastructure.

<!-- prettier-ignore -->
> [!CAUTION]
> Never delete shared Artifact Registry repositories used by other
> `FleetPackage` bundles, container workloads, or teams; delete only the
> `flwr-trainer` and `flwr-superlink` image packages or a dedicated
> single-purpose repository.

1. [Workstation] Stop the local `SuperLink` port-forward, delete the custom
   Cloud Monitoring dashboard, remove Fleet membership selector labels, and
   delete both `FleetPackage` resources:

```bash
set -a; source "${SOLUTION_HOME}/.env"; set +a

if [[ -f "${SOLUTION_HOME}/superlink-pf.pid" ]]; then
  kill "$(cat "${SOLUTION_HOME}/superlink-pf.pid")" 2>/dev/null || true
  rm -f "${SOLUTION_HOME}/superlink-pf.pid"
fi

DASHBOARD_JSON="${PKG_DIR}/config/monitoring/fed-lora-demo-dashboard.json"
if [[ -f "${DASHBOARD_JSON}" ]]; then
  DASHBOARD_NAME="$(jq -r '.displayName' "${DASHBOARD_JSON}")"
  DASHBOARD_ID="$(gcloud monitoring dashboards list --project="${PROJECT_ID}" \
    --filter="displayName=\"${DASHBOARD_NAME}\"" --format="value(name)" | head -n 1 || true)"
  if [[ -n "${DASHBOARD_ID}" ]]; then
    gcloud monitoring dashboards delete "${DASHBOARD_ID}" --project="${PROJECT_ID}" --quiet
  fi
fi

for membership in "${STORE1_CLUSTER_NAME}" "${STORE2_CLUSTER_NAME}"; do
  gcloud container fleet memberships update "${membership}" \
    --project="${PROJECT_ID}" \
    --location=global \
    --remove-labels="app-tier,store"
done

gcloud container fleet memberships update "${GKE_CLUSTER_NAME}" \
  --project="${PROJECT_ID}" \
  --location="${REGION}" \
  --remove-labels="app-tier"

for pkg in fed-lora-edge-package fed-lora-central-package; do
  gcloud container fleet packages delete "${pkg}" \
    --location="${REGION}" \
    --project="${PROJECT_ID}" \
    --force \
    --quiet
done
```

2. [Workstation] Delete the out-of-Git edge secrets, Config Delivery RBAC
   manifests, Cloud Storage checkpoints, built container images, and the local
   working directory:

```bash
set -a; source "${SOLUTION_HOME}/.env"; set +a

for ctx in store-1-ctx store-2-ctx; do
  kubectl --context="${ctx}" -n "${EDGE_NAMESPACE}" \
    delete secret hf-token-secret ar-pull-secret --ignore-not-found
done

for ctx in store-1-ctx store-2-ctx central-ctx; do
  kubectl --context="${ctx}" delete --ignore-not-found \
    -f "${PKG_DIR}/fleet-package/configdelivery-rbac.yaml"
done

gcloud storage rm --recursive \
  "gs://${GCS_BUCKET}/checkpoints/**" \
  "gs://${GCS_BUCKET}/adapters/**" \
  --project="${PROJECT_ID}" 2>/dev/null || true

for img in flwr-trainer flwr-superlink; do
  gcloud artifacts docker images delete \
    "${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}/${img}:${IMAGE_TAG}" \
    --delete-tags --quiet 2>/dev/null || true
done

rm -rf "${SOLUTION_HOME}"
```

Removing membership labels lets Config Delivery prune `fed-lora-poc` (including
all four edge `NetworkPolicy` rules) and `fed-lora-aggregator` (including all
three central `NetworkPolicy` rules) workloads while
`client.lifecycle.config.k8s.io/deletion: detach` preserves the `kube-system`
observability resource. Baseline prerequisites retain
`ConfigMap/time-slicing-config`, `ClusterPolicy/cluster-policy`, and node-local
`/var/mnt/fed-lora-models` storage (`Retain` policy); wipe node-local
directories manually if decommissioning edge datasets.

## What's next

- **[Solution Reference Architecture (SRA)](../README.md):** Review topology,
  VRAM sizing, security boundaries, and design decisions.
- **[Solution User Guide (SUG)](user-guide.md):** Package Flower App Bundles
  (`.fab`), run federated learning rounds, and manage Day-2 operations.
- **[Flower framework documentation](https://flower.ai/docs/framework/):**
  Explore `SuperLink`, `SuperNode`, `SuperExec`, and `.fab` runtime concepts.
