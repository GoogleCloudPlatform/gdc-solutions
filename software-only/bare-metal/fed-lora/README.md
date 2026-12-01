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

# Federated Learning for Edge AI on Distributed Cloud software only reference architecture

## Overview

Federated learning is a distributed machine learning paradigm in which
decentralized edge nodes collaboratively adapt a shared model on local data
without centralizing raw records. Only model parameter updates travel to a
central aggregator, preserving data confidentiality, regulatory compliance, and
wide-area network (WAN) bandwidth.

Multi-site enterprises generate sensitive operational text at edge locations
where centralizing raw records violates data-residency rules, increases cloud
training cost, and saturates constrained WAN links. Local retrieval-augmented
generation (Edge RAG) injects volatile catalog facts at query time, yet cannot
adapt model behavior, structured output syntax, or out-of-domain abstention
across sites. Reusing existing edge inference GPUs for off-peak federated
training avoids redundant cloud compute while keeping raw records strictly on
premises.

To make edge fine-tuning practical, this architecture pairs federated learning
with Parameter-Efficient Fine-Tuning (PEFT) and Low-Rank Adaptation (LoRA). Each
edge node keeps the multi-billion-parameter base model frozen and trains compact
low-rank adapter matrices instead of full multi-gigabyte checkpoints. Only
megabyte-scale adapter deltas cross the network during federated rounds and load
dynamically into live serving.

This Solution Reference Architecture (SRA) is a reusable blueprint for deploying
[Flower (`flwr`)](https://flower.ai/docs/framework/) on
[Distributed Cloud software only](https://cloud.google.com/kubernetes-engine/distributed-cloud/bare-metal/docs)
to fine-tune and serve open-weight models at the edge. It pairs single-node or
three-node bare-metal edge clusters with a centralized Google Kubernetes Engine
(GKE) aggregator under a shared Google Cloud Fleet.

The blueprint delivers an end-to-end MLOps lifecycle that decouples platform
operations from continuous model adaptation across the edge fleet. GitOps and
Config Delivery `FleetPackage` resources manage core platform components (vLLM,
SuperLink, SuperNode, and SuperExec), while Flower applications fine-tune and
update LoRA adapters at the serving layer. Delivery splits into two phases:

- **Phase A (baseline prerequisites and platform deployment, SRI):** Verify
  pre-deployed edge clusters, central GKE aggregator, GPU time-slicing, Fleet
  memberships, and serving baselines. Deploy the Flower-app-agnostic platform
  services, workload identities, observability, and edge-local data staging.
- **Phase B (Flower application and MLOps lifecycle, SUG):** Package and run
  versioned Flower App Bundles (`.fab`) for multi-round fine-tuning, canary
  consensus gating, and live vLLM hot-swapping. Manage Day-2 MLOps monitoring,
  upgrades, and rollbacks.

A sample Flower application validates this blueprint in retail, fine-tuning and
serving a text open-weight model (Gemma 4, `google/gemma-4-E2B-it`) across two
retail stores while keeping store data confidential. This solution is a proof of
concept (MVP) demonstrating federated learning feasibility on Distributed Cloud
software only. Its sample Flower app and configurations target functional
validation, not production readiness. For production hardening, especially
security, engage Google sales and support for Google products and community
support for open-source components such as Flower.

<!-- prettier-ignore -->
> [!IMPORTANT]
> **SRA versus SRI scope:** This SRA defines topology, Flower component roles,
> VRAM sizing, security boundaries, and trade-offs. See the
> [SRI](docs/reference-implementation.md) for Phase A platform deployment and
> the [SUG](docs/user-guide.md) for Phase B MLOps. For cluster prerequisites,
> see [Open model serving on Distributed Cloud software
> only](https://docs.cloud.google.com/kubernetes-engine/distributed-cloud/bare-metal/docs/solutions/open-model-serving-sw-only).

<!-- prettier-ignore -->
> [!WARNING]
> **Disclaimer:** This is not an officially supported Google product. This
> project and solution guide are provided for architectural evaluation,
> reference, and educational purposes only, on a best-effort basis, with no
> official support and no service level agreement (SLA), and are not eligible
> for the [Google Open Source Software Vulnerability Rewards
> Program](https://bughunters.google.com/open-source-security). This solution
> does not include model weights: you must obtain any model you deploy yourself
> and comply with its upstream license (for example, the [Gemma Terms of
> Use](https://ai.google.dev/gemma/terms) before deploying Gemma 4 weights in
> your environment). Organizations planning a deployment must independently
> analyze, test, and validate all sizing, availability, security, and
> operational considerations against their specific production requirements.

### Features and capabilities

- **Sovereign edge fine-tuning:** Retains raw datasets on node-local edge
  storage while sending only compact LoRA-B matrices (megabyte-scale payloads
  per round) outbound over gRPC.
- **Single-GPU serving and training:** Pairs GPU time-slicing (two scheduling
  slices) with vLLM Level-1 sleep and quantized QLoRA so both workloads coexist
  on one edge GPU.
- **Non-IID knowledge retention:** Preserves asymmetric site knowledge across
  heterogeneous edge clusters via frozen-A LoRA (FFA-LoRA), base-model
  anchoring, and subspace-aware residual merging.
- **Two-phase canary consensus gate:** Quarantines merged candidate adapters in
  Cloud Storage until server-driven unanimous edge validation succeeds
  (fail-closed), then hot-swaps vLLM (< 100 ms lab-observed).
- **Two-track fleet delivery:** Decouples tag-pinned Kubernetes `FleetPackage`
  manifest rollouts from rapid Python strategy updates via ~258 KB Flower App
  Bundles (`.fab`).

### Architectural principles

- **Data sovereignty by construction:** Training datasets stage out of band onto
  edge-local `PersistentVolumeClaim` storage (never GitOps, ConfigMaps, or Cloud
  Storage). Outbound WAN traffic carries only LoRA-B tensors and scalar metrics.
- **Least-privilege keyless identity:** Dedicated Kubernetes and Google service
  accounts exchange short-lived projected STS tokens through Fleet Workload
  Identity Federation with zero static keys.
- **Outbound-only edge networking:** Edge-initiated SuperNode gRPC connections
  target a regional GKE internal `LoadBalancer`, requiring zero inbound ports or
  firewall pinholes at edge sites.
- **Fail-safe serving continuity:** Try/finally wake-up hooks, an independent
  sleep-recovery watchdog, ephemeral GPU subprocess exit, offline-first local
  serving, and fail-closed canary rollback protect live inference.
- **GPU-agnostic sizing:** The federated learning framework remains
  GPU-agnostic; GPU selection on each edge node is driven by served model size,
  not by the FL framework.

---

## Architecture and design

The reference topology connects N single-node or three-node Distributed Cloud
software only bare-metal edge clusters to one regional GKE aggregator cluster
under a shared Google Cloud Fleet. Edge inference stays local and offline-first
over each site's LAN during WAN or aggregator outages, while federated rounds
resume automatically once outbound connectivity returns.

### Flower architecture roles

This blueprint uses five Flower (`flwr` 1.36.0) building blocks to separate
persistent platform infrastructure (Phase A) from versioned ML application logic
(Phase B):

- **SuperLink (central coordinator):** Runs on GKE as a persistent CPU-only
  control plane. It accepts outbound edge connections on Fleet API (9092),
  receives submissions on Control API (9093), tracks run state, and routes
  messages.
- **SuperNode (edge connectivity daemon):** Runs on every edge cluster as a
  persistent CPU-only pod without a GPU slice. It maintains the outbound gRPC
  session to SuperLink and dispatches tasks to SuperExec over port 9094.
- **SuperExec (ephemeral GPU worker runtime):** Runs inside `flwr-trainer` with
  one GPU slice. It spawns an isolated Python subprocess per training or
  evaluation task so 100% of trainer VRAM returns on exit.
- **ServerApp and ClientApp (federated ML logic):** Implement adaptation logic
  in Python. ServerApp runs on GKE for Round-0 seeding, subspace-aware merging,
  and consensus; ClientApp runs in edge SuperExec subprocesses for sleep, QLoRA,
  wake-up, and canary probes.
- **Flower App Bundle (`.fab`):** Packages ServerApp, ClientApp, and run
  configuration into a compact ~258 KB archive (lab-measured). Operators submit
  `.fab` bundles via `flwr run` without rebuilding ~10–11 GB CUDA images.

### Components

**Edge cluster platform workloads (namespace `fed-lora-poc`, Phase A platform
deployment):**

- **`vllm-gemma4` (`Deployment`, `ClusterIP` `Service`):** Cluster-internal vLLM
  server (port 8000) serving `google/gemma-4-E2B-it` with dynamic LoRA
  hot-swapping, Level-1 sleep/wake support, and default-deny `NetworkPolicy`
  isolation.
- **`flwr-supernode` (`Deployment`, `ClusterIP` `Service`):** CPU-only
  `flwr/supernode:1.36.0` daemon maintaining outbound SuperLink gRPC
  connectivity and TCP port 9094 probes for local task handoff.
- **`flwr-trainer` (`Deployment`):** GPU SuperExec worker bound to `fl-trainer`.
  It runs ephemeral QLoRA subprocesses, pulls read-only Cloud Storage
  checkpoints, runs an independent sleep watchdog, and exposes port 9100
  OpenMetrics.
- **`shared-model-pvc` (`PersistentVolumeClaim`):** Node-local 50 GiB
  `ReadWriteOnce` volume at `/mnt/models` holding base weights, out-of-band
  `train.jsonl` datasets, quarantined candidates, and promoted LoRA adapters.
- **`ar-pull-refresher` (`CronJob`, `ConfigMap`):** Namespace-scoped 30-minute
  STS rotator refreshing Artifact Registry pull secrets in `fed-lora-poc` and
  read-only Workload Identity configurations.

**Edge cluster baseline prerequisites (Phase A baseline):**

- **Distributed Cloud software only cluster (1.36.0):** Single-node or
  three-node bare-metal edge cluster registered globally to the Fleet with a
  `store` membership label for variant selection.
- **NVIDIA GPU Operator (v26.7.0):** Runs open kernel driver 595.91.07 and DCGM
  exporter (port 9400). Phase A GPU time-slicing
  (`prerequisites/gpu-time-slicing/`, `ClusterPolicy`,
  `ConfigMap/time-slicing-config`) advertises two slices per GPU.
- **Config Sync and Managed Service for Prometheus:** Reconciles GitOps fleet
  manifests via `RootSync` and scrapes edge `PodMonitoring` targets for Cloud
  Monitoring.

**Central Google Cloud hub (namespace `fed-lora-aggregator` and cloud
services):**

- **`flwr-superlink` (`Deployment`, `Service`, Phase A):** CPU-only hub
  (`flwr/superlink:1.36.0`, `fl-superlink`) exposing Fleet API (9092) on an
  internal `LoadBalancer`. Control API (9093) stays `ClusterIP`-only on
  `flwr-server-service`, alongside port 9100 metrics.
- **Flower ServerApp (`apps/fed-lora` `.fab`, Phase B):** Runs Round-0 zero
  seeding, frozen-A subspace-aware merging, Cloud Storage candidate staging, and
  server-driven two-phase consensus across N edge clusters.
- **Config Delivery (`FleetPackage`s, Phase A):** Managed GitOps service rolling
  out tag-pinned private GitHub manifests to central and edge clusters via
  scoped Connect Gateway RBAC.
- **Cloud Storage, Artifact Registry, and Cloud Monitoring:** Holds Round-0
  seeds plus candidate and promoted checkpoints, hosts container images, and
  renders the 4-quadrant fleet dashboard.

### High-level architecture overview

The diagram maps the control, data, and delivery planes from left to right. It
traces manifests and `.fab` bundles from the central GKE hub across outbound WAN
gRPC to the single-GPU edge runtime.

![Federated learning for edge AI on Distributed Cloud software only architecture diagram](docs/images/fed-lora-architecture.png)

### Federated learning workflow

The numbered callouts in the diagram trace platform rollout plus one end-to-end
federated adaptation and promotion round:

1. **GitOps rollout and bundle dispatch (1, 1a–1c):** Config Delivery selects
   edge overlays by the `store` membership label and syncs Kubernetes manifests
   via `RootSync`. In Phase B, an operator submits the `.fab` bundle with
   `flwr run` to `ClusterIP` `flwr-server-service` (port 9093) via port-forward.
   ServerApp seeds zeroed LoRA-B weights (< 1 ms) into Cloud Storage.
2. **GPU sleep handoff and local QLoRA training (2a–2d, 3):** SuperLink queues a
   round to SuperNodes, which dispatch tasks (port 9094) to SuperExec inside
   `flwr-trainer`. The ephemeral ClientApp subprocess triggers vLLM Level-1
   sleep (port 8000), offloading weights to pinned host RAM and freeing KV
   cache. ClientApp runs quantized frozen-A QLoRA with proximal and
   output-distribution anchoring on local `train.jsonl`, wakes vLLM in a
   try/finally hook, and exits to zero VRAM.
3. **Outbound adapter upload (3a–3b):** Each edge node uploads only updated
   LoRA-B tensors (megabyte-scale payloads) and scalar metrics outbound over
   gRPC to SuperLink (port 9092). Raw `train.jsonl` records and local prompts
   never leave `/mnt/models`.
4. **Subspace-aware central merge (4):** ServerApp aggregates LoRA-B deltas from
   participating edge clusters on CPU-only GKE nodes. Using frozen-A LoRA with
   sign-consistent pruning and singular value decomposition (SVD) residual
   projection, it preserves asymmetric local knowledge without uniform-averaging
   dilution.
5. **Canary quarantine and fleet consensus (5):** ServerApp stages the merged
   candidate in `checkpoints/candidate/round-N/` without changing live serving.
   Edge nodes pull the candidate read-only and run local deterministic probes
   (plus optional zero-VRAM advisory base-model telemetry). Only unanimous fleet
   pass publishes `checkpoints/promoted/` and `checkpoints/round-N/`; missing or
   failed verdicts fail closed.
6. **Server-driven promotion and live hot-swap (6a–6b):** A promotion-sync round
   dispatches the unanimous verdict to all edge clusters. Each edge node commits
   the approved adapter on `/mnt/models` and hot-swaps vLLM (port 8000) in
   memory (< 100 ms lab-observed) with zero restarts. See
   [Example Flower app and algorithm parameters](docs/user-guide.md#example-flower-app-and-algorithm-parameters)
   in the SUG.

### Hardware constraints

The federated learning framework is GPU-agnostic; GPU selection on each edge
node is driven by served open-weight model size, KV-cache concurrency, and
quantized training peak, not by Flower. SuperLink and SuperNode run entirely on
CPU, while the GPU hosts vLLM serving and periodic QLoRA fine-tuning.

NVIDIA GPU time-slicing exposes two `nvidia.com/gpu` scheduling slices per
physical GPU so Kubernetes schedules `vllm-gemma4` and `flwr-trainer`
concurrently without pod eviction. Crucially, time-slicing multiplexes compute
scheduling and **does not partition physical VRAM**. Safe single-GPU coexistence
therefore enforces **mutually exclusive VRAM windows** by pairing vLLM Level-1
sleep mode with ephemeral SuperExec subprocess exit.

To qualify **any** candidate edge GPU with physical VRAM G (reserving a 1.5–2.0
GiB driver safety margin M_safety) before hardware procurement, verify three
operating-window equations:

- **Serving window (vLLM awake, trainer idle at 0 GiB VRAM):** Require (G ×
  u_vllm) + V_cuda ≤ G − M_safety. The configured vLLM pool (G × u_vllm) holds
  serving weights W_serve, runtime LoRA buffers V_lora, and activations V_act.
  Remaining KV-cache capacity is V_kv = (G × u_vllm) − W_serve − V_lora − V_act;
  confirm V_kv covers your concurrency budget.
- **Sleep handoff (host RAM capacity for `/sleep?level=1`):** Require
  RAM_pod_limit ≥ RAM_proc + W_serve and RAM_node_free ≥ W_serve. Level-1 sleep
  drops KV-cache pages, copies W_serve into pinned host RAM (`cudaMallocHost`),
  and leaves residual CUDA context V_sleep (~1.1–1.5 GiB). Sizing both pod
  limits and node free RAM prevents cgroup OOM kills during offload.
- **Training window (vLLM asleep, QLoRA subprocess active):** Require V_sleep +
  W_quant + V_peft_opt + V_grad_act ≤ G − M_safety. Training VRAM sums sleeping
  vLLM context V_sleep, quantized weights W_quant, LoRA-B plus optimizer states
  V_peft_opt, and gradient activations V_grad_act. Subprocess termination
  guarantees zero lingering VRAM fragmentation before `/wake_up`.

Reference lab validation used **1× NVIDIA RTX PRO 6000 Blackwell (G = 96 GB
GDDR7, 192 GiB host RAM)** per edge node (example settings:
[platform runtime](docs/reference-implementation.md#example-platform-runtime-parameters)
in the SRI,
[Flower app](docs/user-guide.md#example-flower-app-and-algorithm-parameters) in
the SUG):

<!-- mdformat off -->

| Operating window                                         | 96 GB RTX PRO 6000 capacity profile (lab-validated)                                                                                             | Peak GPU VRAM                | Host RAM constraint                                                    |
| :------------------------------------------------------- | :---------------------------------------------------------------------------------------------------------------------------------------------- | :--------------------------- | :--------------------------------------------------------------------- |
| **Serving window** (daytime inference)                   | ~81.6 GiB vLLM pool (~18 GiB BF16 serving weights + active LoRA adapter slot + >60 GiB KV cache) + ~2.1 GiB CUDA context; trainer idle at 0 GiB | ~83.7 GiB (~12.3 GiB free)   | `vllm-gemma4` pod memory limit exceeds `W_serve + RAM_proc`            |
| **Sleep handoff** (`/sleep?level=1`, < 1 s lab-observed) | KV cache freed; ~18 GiB serving weights copied to pinned host RAM, leaving residual CUDA context V_sleep                                        | ~1.1 GiB (~94.9 GiB free)    | Pod memory headroom prevents cgroup OOM kills during `cudaMallocHost`  |
| **Training window** (quantized QLoRA)                    | ~1.1 GiB sleeping vLLM context + ~3.5 GiB quantized base weights + trainable LoRA-B, optimizer, and activation buffers                          | ~12–36 GiB (~60–84 GiB free) | Subprocess exits to 0 GiB VRAM before `/wake_up` (~0.8 s lab-observed) |

<!-- mdformat on -->

<!-- prettier-ignore -->
> [!WARNING]
> Do not assume fit on untested GPU SKUs. Compute V_kv, RAM_pod_limit, and QLoRA
> training peak with these equations for your target model and sequence profile.
> Benchmark full sleep/train/wake cycles under realistic serving load before
> procurement.

---

## Supportability matrix (responsibilities)

The matrix below defines generic operational and support ownership across the
customer, systems integrator, Google Cloud, and upstream hardware or open-source
communities.

<!-- mdformat off -->

| Component                                             | Managed by                          | Notes                                                                                                               |
| :---------------------------------------------------- | :---------------------------------- | :------------------------------------------------------------------------------------------------------------------ |
| **Edge servers, GPUs, and edge WAN**                  | Customer (OEM / GPU vendors)        | Bare-metal hosts, power, local disk (`/var/mnt/fed-lora-models`), and private routing to Google Cloud               |
| **Distributed Cloud software only clusters (1.36.0)** | Customer (Google-supported)         | Customer manages host OS and cluster lifecycle; Google supports platform binaries and Fleet agents                  |
| **GPU Operator and host drivers**                     | Customer (GPU vendors)              | Customer manages driver lifecycle, ClusterPolicy, and GPU time-slicing per Distributed Cloud compatibility matrices |
| **GKE, Fleet Config Delivery, and Cloud Storage**     | Google                              | Managed control planes, FleetPackage rollouts, Workload Identity pools, and bucket storage                          |
| **Reference `Fed-LoRA` package and docs**             | Google (best-effort Apache-2.0 PoC) | No product SLA on sample PoC code; customer owns private Git copy and integrator adapts templates                   |
| **Open-source FL, serving, and PEFT frameworks**      | Customer (OSS community / ISV)      | Open-source frameworks built into customer Artifact Registry containers and app bundles                             |
| **Open-weight models and edge datasets**              | Customer                            | Customer accepts model license terms and governs local data confidentiality, quality, and canary policy             |
| **Cloud Monitoring, Cloud Logging, and collectors**   | Joint                               | Google operates Managed Service for Prometheus backends; customer manages dashboards and alerts                     |
| **Production hardening (mTLS, SecAgg+, HA)**          | Customer / Integrator               | Out-of-scope PoC non-goal; engage Google sales and support for GCP products and OSS/ISV for FL                      |

<!-- mdformat on -->

---

## Concepts and technologies

This section summarizes cross-cutting storage bindings, GitOps delivery tracks,
service port boundaries, and fleet observability (concrete platform settings
live in the
[SRI](docs/reference-implementation.md#example-platform-runtime-parameters)).

### Infrastructure and platform

- **GPU time-slicing (Phase A prerequisite):** `prerequisites/gpu-time-slicing/`
  applies `ConfigMap/time-slicing-config` and `ClusterPolicy/cluster-policy`
  outside edge overlays. Its `FleetPackage` detach-on-delete lifecycle preserves
  shared GPU slicing when workloads are pruned.
- **Node-local storage and co-location:** vLLM and the non-root trainer share
  `shared-model-pvc` (50 GiB `ReadWriteOnce` at `/mnt/models`). Co-location
  relies on pod affinity, shared group permissions, and an expanded `/dev/shm`
  tmpfs.
- **Two-track fleet delivery:** Track 1 (Phase A) deploys
  `fed-lora-edge-package` (`fleet-package/fleetpackage-edge.yaml`) and
  `fed-lora-central-package` (`fleet-package/fleetpackage-central.yaml`),
  selecting overlays by membership label `store` from
  `software-only/bare-metal/fed-lora/{apps/fed-lora/, base/, overlays/, prerequisites/, fleet-package/, samples/, scripts/, docker/, config/}`.
- **Bundle delivery and GitHub pipeline:** Track 2 (Phase B) ships
  `apps/fed-lora` (~258 KB `.fab`) via `flwr run` without container rebuilds.
  Track 1 synchronizes GitHub-backed `FleetPackage` sources through a Cloud
  Build 2nd-gen GitHub connection
  ([SRI](docs/reference-implementation.md#verify-cloud-build-repository-connection-registries-and-gemma-access)).

### Services and port boundaries

- **Edge runtime ports (`8000`, `9094`, `9100`):** `vllm-service` (port 8000)
  stays `ClusterIP`-only behind edge `NetworkPolicy` isolation. SuperNode
  exposes cluster-internal port 9094 for task handoff, while `flwr-trainer`
  exports OpenMetrics on port 9100.
- **Aggregator ports (`9092`, `9093`, `9100`):** Internal LoadBalancer
  `flwr-superlink-service` restricts Fleet API (9092) exclusively to edge
  cluster CIDRs. `ClusterIP` `flwr-server-service` isolates Control API (9093)
  for operator port-forwarding, and port 9100 exports coordinator metrics.

### Observability and Google Cloud integration

- **Cluster telemetry enablement:** Edge clusters configure the
  `addons.gke.io/v1alpha1` logging and monitoring resource in `kube-system`
  (detached on deletion) for Managed Service for Prometheus scraping and Cloud
  Logging collection.
- **Prometheus metrics and structured logs:** Four `PodMonitoring` resources
  scrape vLLM (8000), DCGM (9400), trainer (9100), and SuperLink (9100),
  streaming `fed_lora_*` OpenMetrics and JSON logs into
  `config/monitoring/fed-lora-demo-dashboard.json`.

---

## Considerations

### Scalability and performance

- **Minimal WAN footprint:** Freezing a shared LoRA-A projection shrinks edge
  uploads to megabyte-scale LoRA-B tensors per round instead of transferring
  multi-gigabyte checkpoints.
- **Off-peak training windows:** Level-1 sleep pauses serving for ~40 s per
  round (lab-observed) on single-GPU edge nodes; schedule rounds off-hours or
  stagger edge cohorts.
- **CPU-only hub scaling:** Sub-millisecond Round-0 seeding and compact LoRA-B
  SVD merging let a lightweight CPU-only GKE Deployment coordinate multi-cluster
  edge cohorts without cloud GPUs.

### Resource management

- **Deterministic VRAM sawtooth:** Daytime vLLM holds most VRAM for weights and
  KV cache, dropping cleanly to ~1.1 GiB during sleep before QLoRA allocates
  training tensors.
- **Pinned host RAM ceiling:** `vllm-gemma4` pod limits and node free RAM must
  exceed `RAM_proc + W_serve` (~18 GiB BF16) to prevent `cudaMallocHost` OOM
  kills.
- **Zero idle trainer memory:** SuperExec subprocess exit returns 100% of
  trainer VRAM after every task, preventing allocator fragmentation before vLLM
  wakes.

### Availability and reliability

- **Guaranteed wake-up recovery:** Local training wraps Level-1 sleep in
  try/finally wake-up hooks, and a `flwr-trainer` watchdog calls `/wake_up` if a
  subprocess crashes.
- **Fail-closed quarantined promotion:** Candidates stay isolated in Cloud
  Storage until unanimous consensus succeeds; failed, stale, or timed-out checks
  keep the prior verified adapter.
- **In-memory SuperLink state:** Unpersisted `state.db` resets active runs on
  SuperLink restart, while Cloud Storage preserves Round-0 seeds, candidate
  checkpoints, and promoted adapters.

### Operational complexity

- **Regional versus global fleet memberships:** Central GKE memberships register
  regionally whereas Distributed Cloud software only edge memberships register
  globally; fleet commands must pass matching locations.
- **Config Sync CLI false negative:** `config-management status` can report
  `NOT_INSTALLED` while `RootSync` objects reconcile as `SYNCED`; verify
  `RootSync` resources directly.
- **Model-specific PEFT compatibility:** Hybrid-attention models such as Gemma 4
  require scoping LoRA to compatible linear layers and preserving KV-sharing
  cache semantics. See
  [Build container images with Cloud Build](docs/reference-implementation.md#build-container-images-with-cloud-build)
  in the SRI.
- **Shared Artifact Registry safety:** Never delete a shared Artifact Registry
  repository during teardown if other packages depend on it.

### Security and compliance

- **Data-egress and residency boundary:** Raw `train.jsonl` files stage out of
  band onto node-local `shared-model-pvc` (never GitOps, ConfigMaps, logs, or
  Cloud Storage). Only megabyte-scale LoRA-B tensors and scalar metrics cross
  outbound gRPC to GKE, while Cloud Storage holds only Round-0 seeds and merged
  checkpoints.
- **Split least-privilege keyless identities:** Pod-to-GCP authentication uses
  Fleet Workload Identity Federation projected STS tokens with zero static keys.
  Edge `fl-trainer` maps to a read-only Google service account IAM-conditioned
  strictly to round and promoted checkpoints (zero writes). Central
  `fl-superlink` holds checkpoint write access, and `ar-pull-refresher` stays
  namespace-scoped.
- **Network isolation and control-plane protection:** Internal LoadBalancer
  `flwr-superlink-service` exposes only port 9092 to explicit edge cluster CIDRs
  (preventing automated firewall purges on `0.0.0.0/0`). Control API (9093) and
  edge vLLM (8000) stay `ClusterIP`-only behind default-deny edge
  `NetworkPolicy` rules shielding unauthenticated sleep endpoints.
- **Production hardening (documented non-goal):** Flower gRPC mTLS, SuperNode
  authentication on the plaintext Fleet API, secure aggregation (SecAgg+),
  differential privacy, and persistent/HA SuperLink state are PoC non-goals, not
  Phase 2 commitments. Implement them before production exposure.

---

## Design decisions

### Federated learning framework: Flower versus alternatives

- **Selected option:** [Flower (`flwr`)](https://flower.ai/docs/framework/)
  1.36.0 (Apache-2.0) running SuperLink on GKE, outbound-only SuperNodes on edge
  clusters, process-isolated SuperExec workers, and `.fab` bundles.
- **Rationale:** Flower is framework-agnostic across PyTorch and Hugging Face
  with published LLM fine-tuning examples and clean separation between CPU
  daemons and ephemeral GPU workers. Outbound SuperNode connections fit
  firewalled edge clusters, and ~258 KB `.fab` bundles update Python logic
  without rebuilding ~10–11 GB CUDA images (lab-measured).
- **Alternatives rejected:** NVIDIA FLARE (Apache-2.0) relies on provisioned
  startup kits and site certificates, adding lifecycle overhead for rapid bundle
  iteration. TensorFlow Federated is TensorFlow-centric and simulation-oriented.
  OpenFL (Apache-2.0, Linux Foundation) uses Director/Collaborator Plans with
  CA-managed mTLS rather than decoupled `.fab` packaging.

### Single-GPU sharing: GPU time-slicing with vLLM sleep mode versus MIG and in-process serving

- **Selected option:** GPU Operator time-slicing (two scheduling slices) paired
  with vLLM Level-1 sleep mode and subprocess-isolated quantized QLoRA training.
- **Rationale:** Time-slicing is portable across workstation and data-center
  edge GPUs, reserving most VRAM for daytime weights and KV cache. Level-1 sleep
  releases active weights and KV pages in < 1 s (lab-observed), while subprocess
  exit guarantees zero residual trainer memory without restarts or a second GPU.
- **Alternatives rejected:** Multi-Instance GPU (MIG) is unavailable on many
  edge GPUs (such as L4 and RTX Ada) and statically fragments VRAM. Static low
  vLLM caps starve daytime KV cache, and host-RAM layer streaming contends
  heavily with OS and sleeping serving memory on constrained hosts. In-process
  training couples serving and training failure domains.

### Non-IID aggregation: frozen-A LoRA with subspace-aware merging and canary gating versus plain FedAvg

- **Selected option:** Frozen-A LoRA (FFA-LoRA) with subspace-aware residual
  merging, proximal base-model anchoring, and a server-driven edge canary
  consensus gate.
- **Rationale:** Averaging both LoRA matrices introduces bilinear cross-term
  noise and dilutes site knowledge by 1/N across N edge clusters. Freezing
  shared LoRA-A, applying sign-consistent pruning with SVD orthogonal residual
  projection, and anchoring to the base model preserve asymmetric local patterns
  behind unanimous fail-closed validation.
- **Alternatives rejected:** Plain FedAvg diluted asymmetric site policies
  across rounds and introduced cross-matrix interference. Unanchored local
  fine-tuning drifted on general queries and out-of-domain abstention, while
  unsupervised promotion risked pushing regressed adapters into live inference.

### Package delivery: Config Delivery FleetPackages plus Flower app bundles versus single-track GitOps

- **Selected option:** Two-track delivery pairing Config Delivery `FleetPackage`
  manifests (variant-selected by membership label `store`) for Phase A platform
  lifecycle with `flwr run` `.fab` bundles for Phase B Flower logic.
- **Rationale:** Slow-changing Kubernetes manifests benefit from tag-pinned
  GitOps rollouts, drift reconciliation, and deterministic forward rollbacks.
  Conversely, ML strategies and canary probes iterate rapidly; `.fab` bundles
  ship Python updates in seconds without multi-gigabyte image rebuilds or
  fleet-wide restarts.
- **Alternatives rejected:** Single-track GitOps baking Python code into CUDA
  images forces slow multi-gigabyte rebuilds and edge pulls per experiment.
  Imperative `kubectl` scripting scales poorly across edge clusters and causes
  configuration drift.

### Edge-to-cloud networking: outbound-only gRPC to an internal load balancer versus inbound edge endpoints

- **Selected option:** Outbound-only gRPC from edge SuperNodes to regional GKE
  internal LoadBalancer `flwr-superlink-service` (port 9092 only, edge cluster
  CIDRs), keeping Control API (9093) `ClusterIP`-only on `flwr-server-service`.
- **Rationale:** Edge clusters sit behind NAT and strict firewalls blocking
  inbound WAN traffic. Outbound gRPC traverses private VPN or Interconnect links
  with zero inbound edge ports. Isolating Control API on `ClusterIP` ensures
  only authorized operators with GKE RBAC can submit runs via port-forward.
- **Alternatives rejected:** Hub-to-edge push requires inbound firewall pinholes
  and per-site routing across every edge site. Exposing port 9093 on the
  LoadBalancer or public IP addresses widens the job-submission attack surface.

### Quality gating: edge-local deterministic probes and zero-VRAM judge versus cloud judges

- **Selected option:** Edge-local two-pass canary combining authoritative
  deterministic probes with a zero-VRAM resident base-model judge (advisory
  default, opt-in enforceable) behind server-driven unanimous consensus.
- **Rationale:** Local evaluation keeps prompts and edge records on premises
  while consuming 0 MB of extra VRAM. Deterministic probes guarantee
  reproducible gating, while the resident base model adds advisory semantic
  telemetry (reporting unavailability honestly, or failing closed when enforced)
  with zero cloud egress.
- **Alternatives rejected:** Cloud-hosted LLM judges add external dependencies,
  per-token cost, and sensitive prompt egress across the WAN. Purely generative
  LLM gating risks non-deterministic false rejections on valid paraphrases.

---

## Assumptions and limitations

### Assumptions

- **Pre-deployed Phase A clusters:** Single-node or three-node Distributed Cloud
  software only 1.36.0 edge clusters and a regional GKE 1.35+ cluster are
  Fleet-registered. Edge nodes run NVIDIA GPU Operator v26.7.0 (driver
  595.91.07).
- **Private repository copy:** Operators maintain a **private** copy of
  `GoogleCloudPlatform/gdc-solutions` (`software-only/bare-metal/fed-lora/`),
  never a public fork, for Config Delivery synchronization.
- **Private WAN and model access:** Edge clusters have private IP routing (VPN
  or Interconnect) to the GKE internal LoadBalancer (port 9092) and HTTPS egress
  to Google Cloud APIs. Operators have accepted applicable open-model license
  terms.

### Limitations

- **Validated GPU SKU:** Lab validation covered 1× NVIDIA RTX PRO 6000 Blackwell
  (96 GB) per edge node; GPU choice follows served model size and must be
  verified with [Hardware constraints](#hardware-constraints) before rollout.
- **Brief serving pause:** Single-GPU edge nodes pause local inference for ~40 s
  per round (lab-observed) during Level-1 sleep training, requiring off-peak
  scheduling or cohort staggering.
- **Production hardening non-goal:** Flower gRPC mTLS, SuperNode authentication,
  SecAgg+, and differential privacy are out-of-scope PoC non-goals. Front
  `vllm-service` with an allowlisting proxy before exposing inference to
  external edge apps.
- **Ephemeral SuperLink state:** In-memory `state.db` resets active runs on
  SuperLink restart, though Cloud Storage checkpoints and promoted adapters
  remain durable.
- **Gemma 4 adapter scope:** The reference implementation scopes LoRA adaptation
  to compatible text linear layers and applies a container startup compatibility
  hook (see the [SRI](docs/reference-implementation.md)).

---

## What's next

- Complete Phase A (baseline prerequisites and platform deployment) in the
  [Solution Reference Implementation (SRI)](docs/reference-implementation.md).
- Run Phase B (Flower app build, federated rounds, telemetry, upgrades, and
  rollbacks) in the [Solution User Guide (SUG)](docs/user-guide.md).
- Review
  [Open model serving on Distributed Cloud software only](https://docs.cloud.google.com/kubernetes-engine/distributed-cloud/bare-metal/docs/solutions/open-model-serving-sw-only)
  and [Flower documentation](https://flower.ai/docs/framework/).
