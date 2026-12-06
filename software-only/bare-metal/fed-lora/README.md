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

Federated learning in the context of Edge Computing is a distributed machine
learning paradigm where decentralized edge nodes collaboratively adapt a shared
LLM on local data without centralizing raw records. Only model parameter updates
travel to a central aggregator, preserving data confidentiality, regulatory
compliance, and wide-area network (WAN) bandwidth.

Multi-site enterprises in industries such as retail, manufacturing, healthcare,
and telecommunications generate sensitive operational text at edge locations.
Centralizing raw records violates data-residency rules, increases cloud training
cost, and saturates constrained WAN links. Local retrieval-augmented generation
(Edge RAG) injects volatile catalog facts at query time, yet cannot adapt model
behavior, structured output syntax, or out-of-domain abstention across sites.
Reusing existing edge inference GPUs for off-peak training avoids cloud compute
spend while keeping data on premises.

To make edge LLM fine-tuning practical, the solution architecture proposed in
this document pairs federated learning with Parameter-Efficient Fine-Tuning
(PEFT) and Low-Rank Adaptation (LoRA). Edge training uses QLoRA (LoRA adapters
trained on a 4-bit NF4-quantized frozen base). Each edge node keeps the base LLM
frozen and trains compact adapters instead of full checkpoints, exchanging
lightweight updates that load dynamically into live serving.

This Solution Reference Architecture (SRA) is a reusable blueprint for deploying
[Flower (`flwr`)](https://flower.ai/docs/framework/) on
[Distributed Cloud software only](https://cloud.google.com/kubernetes-engine/distributed-cloud/bare-metal/docs)
to fine-tune and serve open-weight LLMs at the edge. It pairs single-node or
three-node bare-metal edge clusters with a central Google Kubernetes Engine
(GKE) aggregator under a shared Google Cloud Fleet.

The blueprint delivers an end-to-end MLOps lifecycle decoupling platform
operations from model adaptation. GitOps and Config Delivery `FleetPackage`
resources manage core platform components (vLLM, SuperLink, SuperNode, and
SuperExec), while Flower applications fine-tune and update LoRA adapters at the
serving layer in two phases:

- **Phase A (baseline prerequisites and platform deployment, SRI):** Verify
  pre-deployed edge clusters, GKE aggregator, GPU time-slicing, Fleet
  memberships, and serving baselines; deploy platform services, identities,
  observability, and local data staging.
- **Phase B (Flower application and MLOps lifecycle, SUG):** Package and run
  Flower App Bundles (`.fab`) for federated QLoRA fine-tuning, canary consensus
  gating, live vLLM hot-swapping, and Day-2 MLOps operations.

A sample Flower application validates this blueprint in a retail edge scenario,
fine-tuning and serving an open-weight LLM (Gemma 4, `google/gemma-4-E2B-it`)
across two retail stores while keeping store data confidential. A companion
GitOps repository supplies the platform manifests: operators hydrate the
Apache-2.0 solution package from `GoogleCloudPlatform/gdc-solutions` into a
customer-owned private Git repository, and Config Delivery `FleetPackage`
resources sync manifests by release tag. This solution is a proof of concept
(MVP) demonstrating federated learning feasibility on Distributed Cloud software
only. Its sample app and configurations target functional validation, not
production readiness. For production hardening, especially security, engage
Google sales and support for Google products and community support for
open-source components such as Flower.

<!-- prettier-ignore -->
> [!IMPORTANT]
> **SRA versus SRI/SUG scope:** This SRA defines topology, Flower roles, VRAM
> sizing, security boundaries, and trade-offs. See the
> [SRI](docs/reference-implementation.md) for Phase A deployment and the
> [SUG](docs/user-guide.md) for Phase B MLOps. For cluster and GPU
> prerequisites, see **Before you begin** in the
> [SRI](docs/reference-implementation.md#before-you-begin).

<!-- prettier-ignore -->
> [!WARNING]
> **Disclaimer:** This is not an officially supported Google product. This
> project and solution guide are provided for architectural evaluation,
> reference, and educational purposes only on a best-effort basis. They carry no
> official support or service level agreement (SLA), and are not eligible for
> the [Google Open Source Software Vulnerability Rewards
> Program](https://bughunters.google.com/open-source-security). This solution
> excludes model weights: obtain any model you deploy yourself and comply with
> its upstream license (`google/gemma-4-E2B-it` is ungated under the [Apache
> License 2.0](https://ai.google.dev/gemma/docs/gemma_4_license)). Organizations
> planning a deployment must independently analyze, test, and validate all
> sizing, availability, security, and operational considerations against their
> specific production requirements.

### Features and capabilities

- **Sovereign edge fine-tuning:** Keeps raw datasets on local edge storage,
  uploading only compact LoRA-B adapter deltas outbound over gRPC.
- **Single-GPU serving and training:** Pairs GPU time-slicing with vLLM Level-1
  sleep and QLoRA so serving and training share one edge GPU.
- **Non-IID retention:** Preserves asymmetric site knowledge across
  heterogeneous clusters via frozen-A LoRA, base-model anchoring, and
  subspace-aware merging.
- **Canary consensus gate:** Quarantines candidate adapters until edge-local
  canary evaluation reaches fleet-wide consensus (fail-closed), then performs a
  sub-second vLLM hot-swap.
- **Two-track delivery:** Decouples tag-pinned `FleetPackage` platform rollouts
  from rapid Python updates in compact Flower App Bundles (`.fab`).

### Architectural principles

- **Data sovereignty by construction:** Datasets stage out of band onto local
  edge storage (never GitOps, ConfigMaps, or Cloud Storage); outbound traffic
  carries only adapter updates and metrics.
- **Least-privilege keyless identity:** Pods exchange short-lived projected
  tokens via Fleet Workload Identity Federation with zero static keys.
- **Outbound-only networking:** Edge SuperNodes initiate gRPC connections to a
  regional GKE internal `LoadBalancer`, needing zero inbound edge ports.
- **Fail-safe serving continuity:** Wake-up hooks, a sleep watchdog, ephemeral
  trainer subprocess exit, offline-first local serving, and fail-closed rollback
  protect inference.
- **GPU-agnostic sizing:** GPU choice per edge node is driven by served model
  size, not by the federated learning framework (for example, Flower).

## Architecture and design

The topology links N single-node or three-node Distributed Cloud software only
bare-metal edge clusters to one regional GKE aggregator under a shared Google
Cloud Fleet. Local edge serving stays offline-first over the site LAN during WAN
or aggregator outages and rejoins rounds upon recovery.

### Flower architecture roles

Five Flower (`flwr` 1.36.0) components separate persistent Phase A
infrastructure from versioned Phase B ML logic:

- **SuperLink (central coordinator):** Persistent CPU control plane on GKE
  handling outbound Fleet API connections, operator Control API submissions, run
  state, and routing.
- **SuperNode (edge daemon):** Persistent CPU pod per edge cluster (no GPU
  slice) holding outbound gRPC to SuperLink and dispatching local tasks to
  SuperExec.
- **SuperExec (GPU worker runtime):** Runs inside the `flwr-trainer` pod with
  one GPU slice, spawning an isolated subprocess per task so trainer VRAM
  returns completely on exit.
- **ServerApp and ClientApp (ML logic):** Python logic; ServerApp drives
  seeding, merging, and consensus on GKE, while ClientApp runs sleep, QLoRA,
  wake-up, and canary probes at the edge.
- **Flower App Bundle (`.fab`):** Packages ServerApp, ClientApp, and run
  configuration into a compact archive (typically a few hundred KB),
  hash-addressed and unsigned in PoC mode. Operators submit `.fab` bundles via
  `flwr run` without rebuilding multi-GB CUDA images.

### Components

**Edge cluster platform workloads (for example, namespace `fed-lora-poc`, Phase
A platform deployment):**

- **`vllm-gemma4` (`Deployment`, `ClusterIP` `Service`):** Cluster-internal vLLM
  server (port 8000) serving `google/gemma-4-E2B-it` with LoRA hot-swap, Level-1
  sleep, and default-deny `NetworkPolicy` isolation (no external exposure). For
  this PoC, the OpenAI-compatible endpoint is cluster-internal with no TLS or
  authentication; production deployments require authentication and TLS (see
  [Security and compliance](#security-and-compliance)).
- **`flwr-supernode` (`Deployment`, `ClusterIP` `Service`):** Runs
  `flwr/supernode:1.36.0` on CPU with local task handoff on port 9094.
- **`flwr-trainer` (`Deployment`):** GPU SuperExec worker (`fl-trainer`)
  executing QLoRA subprocesses, read-only checkpoint pulls, a sleep watchdog,
  and port 9100 metrics.
- **`shared-model-pvc` (`PersistentVolumeClaim`):** Node-local 50 GiB volume at
  `/mnt/models` holding base weights, out-of-band fine-tuning `train.jsonl`
  datasets, candidates, and promoted adapters.
- **`ar-pull-refresher` (`CronJob`, `ConfigMap`):** Namespace-scoped STS rotator
  refreshing Artifact Registry pull secrets and Workload Identity configs.

**Edge cluster baseline prerequisites (Phase A baseline):**

- **Distributed Cloud software only cluster (1.36.0):** Single-node or
  three-node bare-metal edge cluster Fleet-registered globally with a `store`
  membership label.
- **NVIDIA GPU Operator (v26.7.0):** Runs open kernel driver 595.91.07 and DCGM
  exporter (port 9400). Phase A GPU time-slicing advertises two slices per GPU
  (one for the vLLM inference pod and one for the `flwr-trainer` pod, never
  active at the same time).
- **Config Sync:** Reconciles GitOps fleet manifests via `RootSync`.
- **Managed Service for Prometheus (GMP):** Scrapes edge `PodMonitoring` targets
  for Cloud Monitoring.

**Central Google Cloud hub (for example, namespace `fed-lora-aggregator` and
cloud services):**

- **`flwr-superlink` (`Deployment`, `Service`, Phase A):** CPU hub
  (`flwr/superlink:1.36.0`, `fl-superlink`) behind central `NetworkPolicy`
  isolation. Internal `LoadBalancer` `flwr-superlink-service`
  (`externalTrafficPolicy: Local`) exposes Fleet API (9092) only; Control API
  (9093) binds strictly to pod loopback (`127.0.0.1:9093`), alongside port 9100
  metrics.
- **Flower ServerApp (`apps/fed-lora` `.fab`, Phase B):** Drives Round-0
  seeding, adapter merging, candidate staging, and consensus across N edge
  clusters.
- **Config Delivery (`FleetPackage`s, Phase A):** Syncs release-tag-pinned
  manifests from the customer's private Git repository via scoped Connect
  Gateway RBAC.
- **Cloud Storage:** Holds Round-0 seeds plus quarantined candidate and promoted
  adapter checkpoints.
- **Artifact Registry:** Hosts customer-built runtime container images for
  serving and federated workloads.
- **Cloud Monitoring:** Aggregates fleet telemetry and renders the unified
  operational dashboard.

### High-level architecture overview

The diagram maps the control, data, and delivery planes from top to bottom. It
traces manifests and `.fab` bundles from the central GKE hub across outbound WAN
gRPC to the single-GPU edge runtime.

![Federated learning for edge AI on Distributed Cloud software only architecture diagram](docs/images/fed-lora-architecture.png)

### Federated learning workflow

The numbered callouts trace platform rollout and one federated round:

1. **GitOps rollout and bundle dispatch (1, 1a–1c):** Config Delivery selects
   overlays by `store` label and syncs via `RootSync`. In Phase B, `flwr run`
   submits the `.fab` bundle to `deploy/flwr-superlink` loopback port 9093 via
   `kubectl port-forward`, seeding Round-0 LoRA-B weights.
2. **Sleep handoff and local QLoRA (2a–2d, 3):** SuperLink queues tasks via
   SuperNode (9094) to SuperExec in `flwr-trainer`. The ephemeral ClientApp
   triggers vLLM Level-1 sleep (8000), runs QLoRA on `train.jsonl`, wakes vLLM
   in a try/finally hook, and exits to zero VRAM.
3. **Outbound adapter upload (3a–3b):** Edge nodes upload only updated LoRA-B
   tensors and metrics outbound over gRPC to SuperLink (9092); raw `train.jsonl`
   stays on `/mnt/models`.
4. **Central adapter merge (4):** ServerApp merges incoming LoRA-B deltas on
   CPU-only GKE nodes while preserving asymmetric site knowledge.
5. **Canary quarantine and consensus (5):** ServerApp stages candidates in
   `checkpoints/candidate/round-N/` without altering serving. Edge nodes write
   detailed canary reports locally and send only aggregate counts and ratios.
   Unanimous unique-node consensus uploads the round artifacts to
   `checkpoints/round-N/` with the verdict written last, failing closed on
   publish or quorum errors while preserving committed adapters.
6. **Promotion and live hot-swap (6a–6b):** After the final training round, a
   promotion-sync round dispatches that round's verdict to all edge clusters.
   Edge nodes commit the approved adapter on `/mnt/models` and perform a
   sub-second hot-swap in vLLM (8000). Only after all edge clusters confirm
   commit does ServerApp publish the promoted aliases (`checkpoints/promoted/`
   and `adapters/global/v1.0-federated/`). See
   [Example Flower app and algorithm parameters](docs/user-guide.md#example-flower-app-and-algorithm-parameters)
   in the SUG.

### Hardware constraints

Edge GPU selection is driven by served model size, KV-cache concurrency, and
QLoRA training peak, not by the federated learning framework (for example,
Flower). SuperLink and SuperNode run on CPU, while the GPU hosts vLLM serving
and periodic QLoRA training.

GPU time-slicing exposes two scheduling slices per physical GPU so Kubernetes
co-schedules `vllm-gemma4` and `flwr-trainer` without eviction, yet **does not
partition physical VRAM**. Safe coexistence therefore enforces **mutually
exclusive VRAM windows** via vLLM Level-1 sleep and ephemeral SuperExec
subprocess exit.

To qualify any candidate GPU with physical GPU VRAM (`G`), verify each operating
window:

<!-- mdformat off -->

| Operating window                                | What must fit                                                                                                | Qualification rule                                                      |
| :---------------------------------------------- | :----------------------------------------------------------------------------------------------------------- | :---------------------------------------------------------------------- |
| **Serving window** (vLLM awake, trainer idle)   | vLLM memory pool (serving weights, active LoRA slot, KV cache) plus CUDA overhead                            | vLLM pool + CUDA overhead ≤ `G` minus a driver safety margin            |
| **Sleep handoff** (vLLM Level-1 sleep)          | Serving weights offloaded to pinned host RAM (`cudaMallocHost`); KV cache freed, minimal CUDA context on GPU | Pod memory limit and free node RAM ≥ serving weights + process overhead |
| **Training window** (vLLM asleep, QLoRA active) | Residual sleeping vLLM context plus QLoRA trainer peak (quantized base, LoRA-B, optimizer, activations)      | Residual context + trainer peak ≤ `G` minus a driver safety margin      |

<!-- mdformat on -->

Reference lab validation uses **1× NVIDIA RTX PRO 6000 Blackwell (96 GB GPU
VRAM, 192 GiB host RAM)** per edge node; see example runtime settings in the
[SRI](docs/reference-implementation.md#example-platform-runtime-parameters) and
[SUG](docs/user-guide.md#example-flower-app-and-algorithm-parameters).

<!-- prettier-ignore -->
> [!WARNING]
> Do not assume fit on untested GPU SKUs. Verify KV-cache capacity, host RAM
> headroom for sleep offload, and QLoRA training peak for your model, then test
> sleep/train/wake cycles under load.

## Supportability matrix (responsibilities)

The matrix below defines generic operational and support ownership across the
customer, systems integrator, Google Cloud, and upstream hardware or open-source
communities.

<!-- mdformat off -->

| Component                                             | Managed by                                   | Notes                                                                                                                                                                    |
| :---------------------------------------------------- | :------------------------------------------- | :----------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Edge servers, GPUs, and edge WAN**                  | Customer (OEM / GPU vendors)                 | Bare-metal hosts, power, local disk (`/var/mnt/fed-lora-models`), and private routing to Google Cloud                                                                    |
| **Distributed Cloud software only clusters (1.36.0)** | Customer (with Google Product-level Support) | Customer manages host OS and cluster lifecycle; Google supports platform binaries and Fleet agents                                                                       |
| **GPU Operator and host drivers**                     | Customer (GPU vendors)                       | Customer manages driver lifecycle, ClusterPolicy, and GPU time-slicing per Distributed Cloud compatibility matrices                                                      |
| **GKE, Fleet Config Delivery, and Cloud Storage**     | Customer (with Google Product-level Support) | Google operates managed cloud control planes and services under product SLA; customer configures clusters, IAM, `FleetPackage`s, and buckets                             |
| **Reference `Fed-LoRA` package and docs**             | Google (best-effort Apache-2.0 PoC)          | No product SLA on sample PoC code; customer owns private Git copy and integrator adapts templates                                                                        |
| **Open-source FL, serving, and PEFT frameworks**      | Customer (OSS community / ISV)               | Open-source frameworks built into customer Artifact Registry containers and app bundles; enterprise software support for Flower can be sought from the ISV (Flower Labs) |
| **Open-weight models and edge datasets**              | Customer                                     | Customer obtains model weights under upstream license terms (such as Apache 2.0 for Gemma 4) and governs local data confidentiality, quality, and canary policy          |
| **Cloud Monitoring, Cloud Logging, and collectors**   | Joint                                        | Google operates Managed Service for Prometheus backends; customer manages dashboards and alerts                                                                          |
| **Production hardening (mTLS, SecAgg+, HA)**          | Customer / Integrator                        | Out-of-scope PoC non-goal; engage Google sales and support for GCP products and OSS/ISV for FL                                                                           |

<!-- mdformat on -->

## Concepts and technologies

### Infrastructure and platform

- **Distributed Cloud software only and Fleet management:** Single-node or
  three-node edge clusters register with the GKE aggregator in one
  [Google Cloud Fleet](https://docs.cloud.google.com/kubernetes-engine/fleet-management/docs/overview)
  for unified governance and Connect Gateway access.
- **GitOps with Config Delivery and Config Sync:**
  [Config Delivery `FleetPackage`](https://docs.cloud.google.com/kubernetes-engine/config-sync/docs/concepts/fleet-packages)
  resources roll out tag-pinned manifests from a private Git repository while
  Config Sync reconciles edge clusters continuously.
- **Keyless identity:**
  [Fleet Workload Identity Federation](https://docs.cloud.google.com/kubernetes-engine/distributed-cloud/bare-metal/docs/how-to/use-fleet-workload-identity)
  issues short-lived projected tokens so pods access Artifact Registry and Cloud
  Storage without static keys.
- **GPU sharing and cloud repositories:** The GPU Operator provides declarative
  time-slicing for mutually exclusive serving and training windows. Artifact
  Registry hosts container images, and Cloud Storage holds versioned adapter
  checkpoints.

### Services and logic

- **Open-weight serving with dynamic LoRA and sleep:** vLLM serves the frozen
  base LLM locally and hot-swaps promoted LoRA adapters without restarts.
  Level-1 sleep frees GPU memory for QLoRA rounds.
- **Decoupled Flower runtime (`SuperLink`, `SuperNode`, `SuperExec`):**
  [Flower](https://flower.ai/docs/framework/) separates central coordination
  (`SuperLink` on GKE) from CPU edge connectivity (`SuperNode`) and ephemeral
  GPU subprocesses (`SuperExec`) for clean memory release.
- **Flower App Bundles (`.fab`):** Compact `.fab` archives decouple Python
  `ServerApp` and `ClientApp` iteration from Kubernetes platform upgrades and
  multi-GB CUDA image rebuilds.

### Observability and Google Cloud integration

- **Managed Service for Prometheus and Cloud Monitoring:** Managed Service for
  Prometheus scrapes serving, GPU, training, and coordinator metrics into a
  unified Cloud Monitoring fleet dashboard.
- **Cloud Logging:** Cluster log forwarders export structured workload logs to
  Cloud Logging without shipping raw training datasets or confidential edge
  records.

## Considerations

### Scalability and performance

- **Low WAN overhead:** Transferring compact LoRA-B updates instead of full
  checkpoints keeps branch WAN traffic lightweight.
- **Off-peak training windows:** Single-GPU nodes briefly pause serving during
  rounds (completing in under a minute in the reference lab), so operators
  schedule off-hours or staggered cohorts.
- **CPU-only hub scaling:** Compact adapter merging lets a CPU-only GKE
  aggregator coordinate multi-cluster fleets without cloud GPUs.

### Resource management

- **Mutually exclusive GPU windows:** Daytime serving holds most VRAM for
  weights and KV cache, while Level-1 sleep frees GPU memory before QLoRA
  training.
- **Host RAM for sleep offload:** Serving pods and edge hosts need sufficient
  host RAM to absorb offloaded weights during sleep without evictions.
- **Zero idle trainer memory:** Ephemeral subprocess exit returns all trainer
  GPU memory before serving resumes.

### Availability and reliability

- **Offline-first edge serving:** Edge clusters sustain local inference during
  WAN or aggregator outages and rejoin rounds automatically upon recovery.
- **Wake-up recovery and fail-closed promotion:** Wake-up hooks and an
  independent watchdog restore serving after errors. Quarantined candidates
  promote only on unanimous fleet consensus.
- **Ephemeral coordinator state:** Coordinator restarts reset in-flight runs in
  the reference package while durable checkpoints persist in Cloud Storage.

### Operational complexity

- **Coordinated two-track lifecycle:** Platform updates ship through tag-pinned
  GitOps `FleetPackage` releases while ML recipes ship independently as `.fab`
  bundles; teams coordinate runtime compatibility across tracks.
- **Model-to-PEFT compatibility:** Newer LLM architectures (such as
  hybrid-attention models like Gemma 4) require verifying LoRA layer
  compatibility and cache behavior before rollout
  ([SRI](docs/reference-implementation.md#build-container-images-with-cloud-build)).
- **Dataset and registry hygiene:** Local datasets stay outside GitOps and need
  local curation; during teardown, operators must preserve shared Artifact
  Registry repositories used by other workloads.

### Security and compliance

- **Edge data-residency boundary:** Raw datasets and detailed canary reports
  stay on local edge storage (`/mnt/models/canary-reports/`) and never enter
  GitOps, logs, or Cloud Storage. Outbound traffic carries only adapter updates
  and aggregate counts and ratios, with redacted application logs.
- **Least-privilege keyless identities:** Fleet Workload Identity Federation
  eliminates static keys; edge trainers get read-only checkpoint access while
  only the central hub writes checkpoints.
- **Network isolation and PoC posture:** Edge clusters connect outbound over
  gRPC to a CIDR-restricted GKE internal LoadBalancer
  (`externalTrafficPolicy: Local`, port 9092 only) guarded by central
  default-deny `NetworkPolicy` rules (`allow-superlink-fleet-ingress`,
  `allow-superlink-metrics-ingress`). The Control API binds strictly to pod
  loopback (`127.0.0.1:9093`, GKE RBAC port-forward only), and edge vLLM stays
  cluster-internal behind default-deny policies. In this PoC, the
  cluster-internal vLLM endpoint has no TLS or authentication.
- **Production hardening (documented non-goal):** Flower gRPC mTLS, SuperNode
  auth, SecAgg+, differential privacy, vLLM TLS/auth, and HA SuperLink state are
  PoC non-goals, not Phase 2 commitments. Implement them before production.

## Design decisions

### Federated learning framework: Flower versus alternatives

Edge fleets need a framework-agnostic orchestrator compatible with PyTorch and
vLLM that connects outbound from firewalled edge clusters and updates ML code
without image rebuilds.

- **Selected option:**
  - Open-source [Flower (`flwr`)](https://flower.ai/docs/framework/) 1.36.0
    (Apache-2.0) with SuperLink on GKE, outbound SuperNodes, SuperExec GPU
    workers, and `.fab` bundles.
- **Rationale:**
  - Framework-agnostic across PyTorch and Hugging Face with published LLM
    fine-tuning examples.
  - Separates persistent CPU daemons from ephemeral GPU workers with
    outbound-only edge connectivity.
  - Compact `.fab` bundles (typically a few hundred KB) update Python logic
    without rebuilding multi-GB CUDA images.
- **Possible alternatives to be considered:**
  - _NVIDIA FLARE (Apache-2.0):_ Good fit for NVIDIA AI workflows or built-in
    site certificate provisioning; not selected because startup-kit lifecycle
    adds overhead for rapid bundle iteration.
  - _TensorFlow Federated (Apache-2.0):_ A TensorFlow-centric framework oriented
    toward research and simulation. Development continues in the open, but the
    release cadence has slowed (latest published release in 2024), and no
    commercial enterprise software support offering is available. It can fit
    research-led teams standardized on TensorFlow; customers that require
    enterprise software support may prefer a framework with a vendor-backed
    support option. It was not selected here because this blueprint targets
    PyTorch and vLLM edge serving.
  - _OpenFL (Apache-2.0, Linux Foundation):_ Good fit for regulated consortia
    preferring Director/Collaborator Plans with CA-managed mTLS; not selected
    because it lacks decoupled `.fab` packaging.

### Single-GPU sharing: GPU time-slicing with vLLM sleep mode versus alternatives

Cost-constrained edge nodes typically host one GPU that must serve daytime
inference at high KV-cache capacity while supporting periodic off-peak QLoRA
training.

- **Selected option:**
  - GPU Operator time-slicing (two slices) paired with vLLM Level-1 sleep mode
    and subprocess-isolated QLoRA training.
- **Rationale:**
  - Portable across workstation and data-center edge GPUs without requiring
    hardware partitioning.
  - Preserves daytime VRAM for KV cache while yielding clean VRAM handoff via
    sleep and subprocess exit without restarts or a second GPU.
- **Possible alternatives to be considered:**
  - _Multi-Instance GPU (MIG):_ Strong fit on MIG-capable data-center GPUs
    needing hardware VRAM isolation; not selected because MIG is unavailable on
    many workstation GPUs and statically reduces daytime KV cache.
  - _Static low vLLM memory caps:_ Viable for small models with low concurrency;
    not selected because static caps starve daytime KV cache on larger LLMs.
  - _Host-RAM layer streaming:_ Useful when host RAM vastly exceeds VRAM without
    competing pinned workloads; not selected because streaming contends with
    Kubernetes agents and sleeping weights on constrained hosts.
  - _In-process serving and training:_ Simplifies single-container prototyping;
    not selected because it couples failure domains and risks VRAM
    fragmentation.

### Package delivery: Config Delivery FleetPackages plus Flower App Bundles versus alternatives

The platform combines slow-changing Kubernetes infrastructure manifests with
rapidly iterating Python federated learning strategies and canary code.

- **Selected option:**
  - Two-track delivery pairing Config Delivery `FleetPackage` manifests
    (selected by `store` label) for Phase A platform lifecycle with `flwr run`
    `.fab` bundles for Phase B Flower logic.
- **Rationale:**
  - Tag-pinned GitOps rollouts provide fleet-wide drift reconciliation and
    deterministic rollbacks for Kubernetes manifests.
  - Decoupled `.fab` bundles ship Python updates rapidly without multi-GB image
    rebuilds or pod restarts.
- **Possible alternatives to be considered:**
  - _Single-track GitOps with Python baked into images:_ Strong fit where policy
    demands immutable signed digests for every code change; not selected because
    multi-GB CUDA rebuilds slow ML iteration.
  - _Imperative `kubectl` scripting:_ Fast for single-cluster prototypes; not
    selected because it lacks continuous drift reconciliation across
    multi-cluster fleets.

### Central aggregator placement and edge-to-cloud networking: GKE internal load balancer with outbound-only gRPC versus alternatives

Edge clusters sit behind NAT and branch firewalls, while the central aggregator
must coordinate rounds without inbound edge pinholes or public job-submission
exposure.

- **Selected option:**
  - Central CPU-only SuperLink on regional GKE behind central default-deny
    `NetworkPolicy` rules, exposing Fleet API (9092) only on a CIDR-restricted
    internal `LoadBalancer` (`externalTrafficPolicy: Local`).
  - Control API (9093) bound strictly to pod loopback (`127.0.0.1:9093`) with no
    Kubernetes `Service`, accessed via GKE RBAC-gated `kubectl port-forward`.
- **Rationale:**
  - Outbound gRPC traverses private VPN or Interconnect links with zero inbound
    edge firewall pinholes.
  - Binding Control API to pod loopback with central default-deny
    `NetworkPolicy` rules blocks lateral cluster access and restricts run
    submission to operators with GKE RBAC via port-forward.
- **Possible alternatives to be considered:**
  - _Inbound hub-to-edge push:_ Viable in flat corporate networks with
    bidirectional routing; not selected because most edge firewalls prohibit
    inbound WAN pinholes.
  - _Public LoadBalancer or cluster-reachable Control API Service:_ Simplifies
    lab access without private routing or port-forwarding; not selected because
    network-reachable federation or job-submission endpoints widen the attack
    surface.

## Assumptions and limitations

### Assumptions

- **Pre-deployed Phase A clusters:** Single-node or three-node Distributed Cloud
  software only 1.36.0 edge clusters and a regional GKE 1.35+ cluster are
  Fleet-registered, running NVIDIA GPU Operator v26.7.0 (driver 595.91.07).
- **Private Git repository copy:** Operators maintain a **private** copy of
  `GoogleCloudPlatform/gdc-solutions` (`software-only/bare-metal/fed-lora/`),
  never a public fork, for Config Delivery sync.
- **Private WAN and model access:** Edge clusters have private routing (VPN or
  Interconnect) to the GKE internal LoadBalancer (9092) and HTTPS egress to
  Google Cloud APIs. Operators obtain model weights directly under each model's
  upstream license (`google/gemma-4-E2B-it` is ungated under Apache License
  2.0).

### Limitations

- **Validated hardware and scale:** Federation logic supports N edge clusters;
  live lab validation uses two edge clusters with 1× NVIDIA RTX PRO 6000
  Blackwell (96 GB) each. Qualify other GPUs by served model size via
  [Hardware constraints](#hardware-constraints).
- **Brief serving pause:** Single-GPU nodes briefly pause inference during sleep
  training rounds (under a minute in the reference lab); schedule off-peak or
  stagger cohorts.
- **Production hardening non-goal:** Flower mTLS, SuperNode auth, SecAgg+,
  differential privacy, and vLLM TLS/auth are PoC non-goals. Front
  `vllm-service` with an authenticated proxy for external edge apps.
- **Ephemeral SuperLink state:** In-memory `state.db` resets active runs on
  SuperLink restart, though Cloud Storage checkpoints and promoted adapters
  persist.
- **Gemma 4 adapter scope:** Reference serving scopes LoRA to compatible text
  linear layers with a startup compatibility hook
  ([SRI](docs/reference-implementation.md)).

## What's next

- **[Solution Reference Implementation (SRI)](docs/reference-implementation.md):**
  Verify Phase A baseline prerequisites, configure Fleet Workload Identity
  Federation and Config Delivery `FleetPackage`s, and deploy the edge and
  central platform workloads.
- **[Solution User Guide (SUG)](docs/user-guide.md):** Package and run Phase B
  Flower App Bundles, validate federated learning rounds and canary promotion,
  monitor fleet telemetry, and execute Day-2 upgrades and rollbacks.
- **[Flower framework documentation](https://flower.ai/docs/framework/):**
  Review SuperLink, SuperNode, SuperExec, and Flower App Bundle (`.fab`)
  architecture and runtime concepts.
