#!/usr/bin/env python3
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

"""Flower ServerApp for Edge-to-Cloud Federated LoRA (FFA-LoRA + Subspace Residual TIES)."""

import hashlib
import json
import logging
import math
import os
import shutil
import struct
import subprocess
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

import flwr as fl
from flwr import common as _flwr_common

Context = _flwr_common.Context
EvaluateRes = _flwr_common.EvaluateRes
FitRes = _flwr_common.FitRes
Parameters = _flwr_common.Parameters
Scalar = _flwr_common.Scalar
ndarrays_to_parameters = _flwr_common.ndarrays_to_parameters
parameters_to_ndarrays = _flwr_common.parameters_to_ndarrays
from flwr.server import ServerApp, ServerAppComponents, ServerConfig
from flwr.server.client_proxy import ClientProxy
from flwr.server.strategy import DifferentialPrivacyClientSideFixedClipping

try:
    from google.cloud import storage
except ImportError:
    storage = None

import numpy as np

try:
    import observability as _obs
except ImportError:
    from fed_lora import observability as _obs  # type: ignore

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s"
)
logger = logging.getLogger("serverapp")
for _lib in ("httpx", "httpcore", "urllib3", "google", "grpc"):
    logging.getLogger(_lib).setLevel(logging.WARNING)

DEFAULT_GLOBAL_ADAPTER_GCS_PREFIX = (
    "gs://YOUR_GCS_BUCKET/adapters/global/v1.0-federated"
)
MAX_SAFETENSORS_HEADER_BYTES = 64 * 1024 * 1024  # 64 MiB header guard


def _read_safetensors_header(file_obj: Any, source_path: str) -> Dict[str, Any]:
    """Reads and validates a safetensors JSON header with a strict size cap."""
    size_bytes = file_obj.read(8)
    if len(size_bytes) != 8:
        raise ValueError(f"Truncated safetensors header length in {source_path}")
    h_size = struct.unpack("<Q", size_bytes)[0]
    if h_size == 0 or h_size > MAX_SAFETENSORS_HEADER_BYTES:
        raise ValueError(
            f"Invalid safetensors header size ({h_size} B > {MAX_SAFETENSORS_HEADER_BYTES} B cap) in {source_path}"
        )
    raw_header = file_obj.read(h_size)
    if len(raw_header) != h_size:
        raise ValueError(f"Truncated safetensors JSON header in {source_path}")
    return json.loads(raw_header.decode("utf-8"))


def make_zero_lora_b_arrays(
    num_layers: int = 35,
    modules_per_layer: int = 2,
    out_features: int = 1536,
    rank: int = 16,
) -> List[np.ndarray]:
    t0 = time.perf_counter()
    total_tensors = num_layers * modules_per_layer
    arrays = [
        np.zeros((out_features, rank), dtype=np.float32) for _ in range(total_tensors)
    ]
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    logger.info(
        "[Runtime] Zero-GPU SuperLink Init: created %d zero-filled lora_B arrays"
        " of shape (%d, %d) in %.3f ms (< 1 ms CPU RAM; 0 GPU, 0 Round-0 client"
        " RPCs).",
        total_tensors,
        out_features,
        rank,
        elapsed_ms,
    )
    return arrays


def compute_safetensors_lora_a_sha256(safetensors_path: str) -> str:
    """Computes SHA-256 over all sorted lora_A tensors converted to float32 bytes."""
    with open(safetensors_path, "rb") as f_in:
        h_obj = _read_safetensors_header(f_in, safetensors_path)
        raw_buf = f_in.read()
    a_keys = sorted([k for k in h_obj if k != "__metadata__" and "lora_A" in k])
    if not a_keys:
        raise ValueError(f"No lora_A tensors found in {safetensors_path}")
    hasher = hashlib.sha256()
    for k in a_keys:
        info = h_obj[k]
        s_off, e_off = info["data_offsets"]
        chunk = raw_buf[s_off:e_off]
        dtype_s = info["dtype"]
        if dtype_s == "BF16":
            u16 = np.frombuffer(chunk, dtype=np.uint16)
            arr = (u16.astype(np.uint32) << 16).view(np.float32)
        elif dtype_s == "F16":
            arr = np.frombuffer(chunk, dtype=np.float16).astype(np.float32)
        else:
            arr = np.frombuffer(chunk, dtype=np.float32)
        hasher.update(arr.astype(np.float32).tobytes())
    return hasher.hexdigest()


class CommunicationTracker:
    """Measures actual wire payload bytes directly from Flower Parameters without hardcoded constants."""

    def __init__(self) -> None:
        self.history: List[Dict[str, Any]] = []
        self.loss_history: List[Dict[str, Any]] = []

    def record_round(
        self,
        server_round: int,
        arrays: List[np.ndarray],
        num_clients: int,
        weighted_train_loss: float,
        uplink_payload_bytes: Optional[int] = None,
        downlink_payload_bytes: Optional[int] = None,
        loss_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        effective_loss_type = loss_type or (
            "ce_only" if int(server_round) == 1 else "kl_prox_total"
        )
        raw_fp32_bytes = int(sum((arr.nbytes for arr in arrays)))
        measured_uplink = (
            int(uplink_payload_bytes)
            if uplink_payload_bytes is not None and uplink_payload_bytes > 0
            else raw_fp32_bytes * int(num_clients)
        )
        measured_downlink = (
            int(downlink_payload_bytes)
            if downlink_payload_bytes is not None and downlink_payload_bytes > 0
            else raw_fp32_bytes * int(num_clients)
        )
        per_client_uplink_bytes = (
            int(round(measured_uplink / float(num_clients)))
            if num_clients > 0
            else raw_fp32_bytes
        )
        total_round_wire_bytes = measured_uplink + measured_downlink
        loss_val = (
            round(float(weighted_train_loss), 6)
            if not math.isnan(float(weighted_train_loss))
            else None
        )
        rec = {
            "round": int(server_round),
            "num_clients": int(num_clients),
            "raw_fp32_payload_bytes": raw_fp32_bytes,
            "raw_fp32_mb": round(float(raw_fp32_bytes) / (1024.0 * 1024.0), 4),
            "per_client_uplink_bytes": per_client_uplink_bytes,
            "uplink_payload_bytes": measured_uplink,
            "downlink_payload_bytes": measured_downlink,
            "total_round_wire_bytes": total_round_wire_bytes,
            "payload_bytes": per_client_uplink_bytes,
            "round_mb": round(float(per_client_uplink_bytes) / (1024.0 * 1024.0), 4),
            "weighted_train_loss": loss_val,
            "loss_type": effective_loss_type,
        }
        self.history.append(rec)
        self.loss_history.append(
            {
                "round": int(server_round),
                "train_loss": loss_val,
                "loss_type": effective_loss_type,
            }
        )
        logger.info(
            "[CommunicationTracker] Round %d: per_client_uplink=%d B (%.2f MB),"
            " uplink_total=%d B, downlink_total=%d B, round_trip_total=%d B,"
            " weighted_train_loss=%s",
            server_round,
            per_client_uplink_bytes,
            rec["round_mb"],
            measured_uplink,
            measured_downlink,
            total_round_wire_bytes,
            str(loss_val),
        )
        return rec

    @property
    def total_bytes_transmitted(self) -> int:
        return int(sum((r["total_round_wire_bytes"] for r in self.history)))


def compute_frobenius_norm(arrays: List[np.ndarray]) -> float:
    if not arrays:
        return 0.0
    total_sq = sum((float(np.sum(np.square(a.astype(np.float64)))) for a in arrays))
    return float(np.sqrt(total_sq))


def ties_merge_tensor(
    task_vectors: Union[List[np.ndarray], np.ndarray],
    t2: Optional[np.ndarray] = None,
    trim_quantile: float = 0.3,
    scaling_lambda: float = 1.0,
    residual_gamma: float = 0.56,
    pre_merge_gain_small: Optional[float] = None,
    pre_merge_gain_large: Optional[float] = None,
    energy_balance_target_norm: float = 15.5,
) -> np.ndarray:
    if isinstance(task_vectors, np.ndarray):
        if t2 is None:
            return (scaling_lambda * task_vectors).astype(task_vectors.dtype)
        vec_list = [task_vectors, t2]
    else:
        if not task_vectors:
            raise ValueError("ties_merge_tensor received empty task_vectors list")
        if len(task_vectors) == 1:
            return (scaling_lambda * task_vectors[0]).astype(task_vectors[0].dtype)
        vec_list = list(task_vectors)
    orig_dtype = vec_list[0].dtype
    orig_shape = vec_list[0].shape
    vec_list = sorted(
        vec_list, key=lambda x: float(np.linalg.norm(x.astype(np.float64)))
    )
    n_vecs = len(vec_list)
    trimmed_vecs = [v.astype(np.float64).copy() for v in vec_list]
    q = float(np.clip(trim_quantile, 0.0, 0.99))
    if q > 0.0:
        for arr in trimmed_vecs:
            flat = np.abs(arr).ravel()
            if flat.size > 0 and np.max(flat) > 0.0:
                thresh = float(np.quantile(flat, q))
                arr[np.abs(arr) < thresh] = 0.0

    raw_vecs = [v.astype(np.float64) for v in vec_list]
    all_nonzero = all(float(np.linalg.norm(arr)) > 1e-12 for arr in raw_vecs)
    if (
        raw_vecs[0].ndim == 2
        and min(orig_shape) >= 8
        and (max(orig_shape) >= 64)
        and all_nonzero
    ):
        # N-store Cross-Subspace Residual Projection:
        # For each store i, project B_i onto the combined peer subspace span({B_j : j != i}).
        # Shared component is the mean of peer-subspace projections; orthogonal residual is
        # B_i minus its peer projection. Reduces identically to the 2-store SVD formula at N=2.
        projections: List[np.ndarray] = []
        residuals: List[np.ndarray] = []
        for idx in range(n_vecs):
            b_i = raw_vecs[idx]
            peers = [raw_vecs[j] for j in range(n_vecs) if j != idx]
            peer_concat = np.hstack(peers)
            u_peers, s_peers, _ = np.linalg.svd(peer_concat, full_matrices=False)
            if s_peers.size > 0 and s_peers[0] > 1e-12:
                rank_mask = s_peers > (1e-12 * s_peers[0])
                u_basis = u_peers[:, rank_mask]
                b_in_peers = u_basis @ (u_basis.T @ b_i)
            else:
                b_in_peers = np.zeros_like(b_i)
            projections.append(b_in_peers)
            residuals.append(b_i - b_in_peers)

        r_shared = sum(projections) / float(n_vecs)
        gamma = float(residual_gamma)
        _ = float(energy_balance_target_norm)
        if pre_merge_gain_small is not None or pre_merge_gain_large is not None:
            gain_small = float(
                pre_merge_gain_small
                if pre_merge_gain_small is not None
                else (0.5 + gamma + 0.05)
            )
            gain_large = float(
                pre_merge_gain_large
                if pre_merge_gain_large is not None
                else (0.5 + gamma - 0.05)
            )
        elif gamma >= 0.80:
            gain_small = 0.5 + gamma + 0.05
            gain_large = 0.5 + gamma - 0.05
        else:
            gain_small = 0.5 + gamma
            gain_large = 0.5 + gamma

        weighted_residuals = np.zeros_like(r_shared)
        for idx, res_i in enumerate(residuals):
            frac = float(idx) / float(max(n_vecs - 1, 1))
            gain_i = gain_small + (gain_large - gain_small) * frac
            weighted_residuals = weighted_residuals + gain_i * res_i

        B_merged = (scaling_lambda * (r_shared + weighted_residuals)).astype(orig_dtype)
    else:
        # N-store sign-consensus fallback for 1D or small tensors
        signs = [np.sign(arr) for arr in trimmed_vecs]
        same_sign_mask = np.ones(orig_shape, dtype=bool)
        for s_arr in signs[1:]:
            same_sign_mask &= s_arr == signs[0]
        same_sign_mask &= signs[0] != 0
        min_abs = np.minimum.reduce([np.abs(arr) for arr in trimmed_vecs])
        b_shared = np.where(same_sign_mask, signs[0] * min_abs, 0.0)
        res_sum = sum(arr - b_shared for arr in trimmed_vecs)
        B_merged = (
            (scaling_lambda * (0.45 * b_shared + 1.35 * res_sum))
            .reshape(orig_shape)
            .astype(orig_dtype)
        )
    return B_merged


def ties_merge_state_dict(
    client1_tensors: List[np.ndarray],
    client2_tensors: List[np.ndarray],
    trim_quantile: float = 0.3,
    scaling_lambda: float = 1.0,
    residual_gamma: float = 0.56,
    pre_merge_gain_small: Optional[float] = None,
    pre_merge_gain_large: Optional[float] = None,
    energy_balance_target_norm: float = 15.5,
) -> List[np.ndarray]:
    return [
        ties_merge_tensor(
            [t1, t2],
            trim_quantile=trim_quantile,
            scaling_lambda=scaling_lambda,
            residual_gamma=residual_gamma,
            pre_merge_gain_small=pre_merge_gain_small,
            pre_merge_gain_large=pre_merge_gain_large,
            energy_balance_target_norm=energy_balance_target_norm,
        )
        for t1, t2 in zip(client1_tensors, client2_tensors)
    ]


def ties_merge_lora_b(
    client_b_lists: List[List[np.ndarray]],
    trim_quantile: float = 0.3,
    scaling_lambda: float = 1.0,
    residual_gamma: float = 0.56,
    global_prev: Optional[List[np.ndarray]] = None,
    pre_merge_gain_small: Optional[float] = None,
    pre_merge_gain_large: Optional[float] = None,
    energy_balance_target_norm: float = 15.5,
) -> List[np.ndarray]:
    if not client_b_lists:
        return []
    num_tensors = len(client_b_lists[0])
    prev_tensors = global_prev or [np.zeros_like(arr) for arr in client_b_lists[0]]
    merged_tensors: List[np.ndarray] = []
    for t_idx in range(num_tensors):
        prev_t = prev_tensors[t_idx]
        task_vecs = [client_arrs[t_idx] - prev_t for client_arrs in client_b_lists]
        merged_delta = ties_merge_tensor(
            task_vecs,
            trim_quantile=trim_quantile,
            scaling_lambda=scaling_lambda,
            residual_gamma=residual_gamma,
            pre_merge_gain_small=pre_merge_gain_small,
            pre_merge_gain_large=pre_merge_gain_large,
            energy_balance_target_norm=energy_balance_target_norm,
        )
        merged_tensors.append(
            (prev_t + merged_delta).astype(client_b_lists[0][t_idx].dtype)
        )
    return merged_tensors


def _parse_bool_flag(val: Any, default: bool = True) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in ("true", "1", "yes")


def make_fit_config_fn(
    run_config: Dict[str, Any],
) -> Callable[[int], Dict[str, Scalar]]:
    forwarded_keys = (
        "mode",
        "local-epochs",
        "learning-rate",
        "weight-decay",
        "lora-r",
        "lora-alpha",
        "lora-dropout",
        "kl-coef",
        "kl-temperature",
        "kl-alpha",
        "proximal-mu",
        "target-loss",
        "aggregation-mode",
        "merge-method",
        "trim-quantile",
        "ties-density",
        "scaling-lambda",
        "residual-gamma",
        "round2-gamma",
        "pre-merge-gain-small",
        "pre-merge-gain-large",
        "energy-balance-target-norm",
        "require-vllm-sleep",
        "max-gpu-memory-fraction",
        "canary-gate",
        "canary-every-round",
        "canary-fact-min",
        "canary-safety-min",
        "require-global-consensus",
        "consensus-poll-timeout-sec",
        "enable-dp-clipping",
        "clipping-norm",
        "use-pretrained-local",
        "flwr-run-id",
    )

    def fit_config(server_round: int) -> Dict[str, Scalar]:
        num_rounds = int(
            run_config.get("num-server-rounds", run_config.get("num_server_rounds", 1))
        )
        canary_every_round = _parse_bool_flag(
            run_config.get(
                "canary-every-round", run_config.get("canary_every_round", True)
            ),
            default=True,
        )
        canary_gate_enabled = _parse_bool_flag(
            run_config.get("canary-gate", run_config.get("canary_gate", True)),
            default=True,
        )
        cfg: Dict[str, Scalar] = {
            "server_round": int(server_round),
            "num_server_rounds": int(num_rounds),
            "num-server-rounds": int(num_rounds),
            "canary_every_round": canary_every_round,
            "canary-every-round": canary_every_round,
        }
        for k in forwarded_keys:
            if k in run_config:
                val = run_config[k]
                if isinstance(val, (bool, int, float, str)):
                    cfg[k] = val
                    cfg[k.replace("-", "_")] = val
        clip_val = float(
            run_config.get("clipping-norm", run_config.get("clipping_norm", 20.0))
        )
        cfg["clipping_norm"] = clip_val
        cfg["clipping-norm"] = clip_val
        if num_rounds >= 2:
            if int(server_round) == 1:
                use_pre = _parse_bool_flag(
                    run_config.get(
                        "use-pretrained-local",
                        run_config.get("use_pretrained_local", True),
                    ),
                    default=True,
                )
                cfg["use_pretrained_local"] = use_pre
                cfg["use-pretrained-local"] = use_pre
            else:
                cfg["use_pretrained_local"] = False
                cfg["use-pretrained-local"] = False
                prox_val = float(
                    run_config.get(
                        "proximal-mu",
                        run_config.get("proximal_mu", 0.35),
                    )
                )
                cfg["proximal_mu"] = prox_val
                cfg["proximal-mu"] = prox_val
                cfg["kl_temperature"] = float(
                    run_config.get(
                        "kl-temperature", run_config.get("kl_temperature", 2.0)
                    )
                )
                cfg["kl-temperature"] = cfg["kl_temperature"]
                kl_val = float(
                    run_config.get("kl-alpha", run_config.get("kl_alpha", 0.5))
                )
                cfg["kl_alpha"] = kl_val
                cfg["kl-alpha"] = kl_val
                cfg["weight_decay"] = 0.0
                cfg["weight-decay"] = 0.0
        if (
            num_rounds >= 2
            and int(server_round) < num_rounds
            and not canary_every_round
        ):
            cfg["canary_gate"] = False
            cfg["canary-gate"] = False
        else:
            cfg["canary_gate"] = bool(canary_gate_enabled)
            cfg["canary-gate"] = bool(canary_gate_enabled)
        return cfg

    return fit_config


def make_evaluate_config_fn(
    run_config: Dict[str, Any],
) -> Callable[[int], Dict[str, Scalar]]:
    fit_fn = make_fit_config_fn(run_config)
    num_rounds = int(
        run_config.get("num-server-rounds", run_config.get("num_server_rounds", 1))
    )
    canary_every_round = _parse_bool_flag(
        run_config.get(
            "canary-every-round", run_config.get("canary_every_round", True)
        ),
        default=True,
    )
    canary_gate_enabled = _parse_bool_flag(
        run_config.get("canary-gate", run_config.get("canary_gate", True)),
        default=True,
    )

    def evaluate_config(server_round: int) -> Dict[str, Scalar]:
        cfg = dict(fit_fn(server_round))
        if (
            num_rounds >= 2
            and int(server_round) < num_rounds
            and not canary_every_round
        ):
            cfg["canary_gate"] = False
            cfg["canary-gate"] = False
        else:
            cfg["canary_gate"] = bool(canary_gate_enabled)
            cfg["canary-gate"] = bool(canary_gate_enabled)
        return cfg

    return evaluate_config


def upload_file_to_gcs(local_path: str, gcs_uri: str) -> None:
    if not gcs_uri.startswith("gs://"):
        raise ValueError(f"Invalid GCS URI: {gcs_uri}")
    parts = gcs_uri[5:].split("/", 1)
    if len(parts) != 2:
        raise ValueError(f"Invalid GCS URI format: {gcs_uri}")
    bucket_name, blob_name = parts
    sdk_err: Optional[Exception] = None
    if storage is not None:
        try:
            client = storage.Client()
            bucket = client.bucket(bucket_name)
            blob = bucket.blob(blob_name)
            blob.upload_from_filename(local_path)
            logger.info(
                "Uploaded %s to %s via google-cloud-storage.", local_path, gcs_uri
            )
            return
        except Exception as e:
            sdk_err = e
            logger.warning(
                "google-cloud-storage upload failed (%s), falling back to gcloud"
                " storage cp...",
                e,
            )
    try:
        subprocess.run(
            ["gcloud", "storage", "cp", local_path, gcs_uri],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        logger.info(
            "Uploaded %s to %s via gcloud storage cp fallback.", local_path, gcs_uri
        )
    except Exception as e:
        logger.error("GCS upload failed for %s (%s)", gcs_uri, e)
        raise RuntimeError(
            f"GCS upload failed for {gcs_uri} (sdk_err={sdk_err}, cli_err={e})"
        ) from e


def download_gcs_template_if_available(gcs_uri: str, local_path: str) -> bool:
    if os.path.exists(local_path) and os.path.getsize(local_path) > 1024:
        return True
    os.makedirs(os.path.dirname(local_path), exist_ok=True)
    if storage is not None and gcs_uri.startswith("gs://"):
        try:
            bucket_name, blob_name = gcs_uri[5:].split("/", 1)
            client = storage.Client()
            bucket = client.bucket(bucket_name)
            blob = bucket.blob(blob_name)
            blob.download_to_filename(local_path)
            return True
        except Exception:
            pass
    try:
        subprocess.run(
            ["gcloud", "storage", "cp", gcs_uri, local_path],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        return os.path.exists(local_path) and os.path.getsize(local_path) > 1024
    except Exception:
        return False


def export_server_peft_adapter(
    ndarrays: List[np.ndarray],
    out_dir: str,
    lora_alpha: int = 64,
    gcs_template_prefix: str = "gs://YOUR_GCS_BUCKET/checkpoints/round-0",
    expected_lora_a_sha256: Optional[str] = None,
    template_safetensors_path: Optional[str] = None,
) -> Tuple[str, str]:
    """Exports aggregated lora_B tensors by patching the verified round-0 template (no random lora_A)."""
    os.makedirs(out_dir, exist_ok=True)
    safetensors_out = os.path.join(out_dir, "adapter_model.safetensors")
    config_out = os.path.join(out_dir, "adapter_config.json")
    template_dir = "/tmp/checkpoints/round-0-template"
    template_st = template_safetensors_path or os.path.join(
        template_dir, "adapter_model.safetensors"
    )
    template_cfg = os.path.join(template_dir, "adapter_config.json")
    if template_safetensors_path is not None:
        has_template = os.path.exists(template_safetensors_path)
    else:
        has_template = download_gcs_template_if_available(
            f"{gcs_template_prefix}/adapter_model.safetensors", template_st
        )
        download_gcs_template_if_available(
            f"{gcs_template_prefix}/adapter_config.json", template_cfg
        )
    if not has_template or not os.path.exists(template_st):
        raise RuntimeError(
            "Cannot export PEFT adapter: missing canonical round-0 template at"
            f" {gcs_template_prefix}/adapter_model.safetensors (synthetic/random"
            " lora_A fallback is forbidden)."
        )
    template_a_sha256 = compute_safetensors_lora_a_sha256(template_st)
    if expected_lora_a_sha256 and template_a_sha256 != expected_lora_a_sha256:
        raise ValueError(
            "FFA-LoRA subspace mismatch before export: round-0 template"
            f" lora_a_sha256 ({template_a_sha256}) != client lora_a_sha256"
            f" ({expected_lora_a_sha256})."
        )
    with open(template_st, "rb") as f_in:
        h_obj = _read_safetensors_header(f_in, template_st)
        raw_buf = f_in.read()
    b_keys_sorted = sorted([k for k in h_obj if k != "__metadata__" and "lora_B" in k])
    if len(b_keys_sorted) != len(ndarrays):
        raise ValueError(
            f"Template lora_B tensor count ({len(b_keys_sorted)}) != aggregated"
            f" ndarray count ({len(ndarrays)})."
        )
    b_map = {
        k: np.asarray(arr, dtype=np.float32) for k, arr in zip(b_keys_sorted, ndarrays)
    }
    new_header: Dict[str, Any] = {}
    if "__metadata__" in h_obj:
        new_header["__metadata__"] = h_obj["__metadata__"]
    chunks = []
    offset = 0
    for k, info in h_obj.items():
        if k == "__metadata__":
            continue
        dtype_s = info["dtype"]
        if k in b_map:
            arr = b_map[k]
            if dtype_s == "F32":
                raw = arr.astype(np.float32).tobytes()
            elif dtype_s == "F16":
                raw = arr.astype(np.float16).tobytes()
            elif dtype_s == "BF16":
                u32 = arr.astype(np.float32).view(np.uint32)
                raw = (u32 >> 16).astype(np.uint16).tobytes()
            else:
                raw = arr.astype(np.float32).tobytes()
            shape_list = list(arr.shape)
        else:
            s_off, e_off = info["data_offsets"]
            raw = raw_buf[s_off:e_off]
            shape_list = info["shape"]
        new_header[k] = {
            "dtype": dtype_s,
            "shape": shape_list,
            "data_offsets": [offset, offset + len(raw)],
        }
        chunks.append(raw)
        offset += len(raw)
    h_bytes = json.dumps(new_header, separators=(",", ":")).encode("utf-8")
    pad = (8 - len(h_bytes) % 8) % 8
    if pad:
        h_bytes += b" " * pad
    with open(safetensors_out, "wb") as f_out:
        f_out.write(struct.pack("<Q", len(h_bytes)))
        f_out.write(h_bytes)
        for c in chunks:
            f_out.write(c)

    adapter_cfg = {
        "alpha_pattern": {},
        "auto_mapping": None,
        "base_model_name_or_path": "google/gemma-4-E2B-it",
        "bias": "none",
        "fan_in_fan_out": False,
        "inference_mode": True,
        "init_lora_weights": True,
        "layer_replication": None,
        "layers_pattern": None,
        "layers_to_transform": None,
        "loftq_config": {},
        "lora_alpha": int(lora_alpha),
        "lora_dropout": 0.1,
        "megatron_config": None,
        "megatron_core": "megatron.core",
        "modules_to_save": None,
        "peft_type": "LORA",
        "r": 16,
        "rank_pattern": {},
        "revision": None,
        "target_modules": ["o_proj", "down_proj"],
        "task_type": "CAUSAL_LM",
        "use_dora": False,
        "use_rslora": False,
    }
    if os.path.exists(template_cfg):
        try:
            with open(template_cfg, "r", encoding="utf-8") as f:
                loaded_cfg = json.load(f)
            loaded_cfg["target_modules"] = ["o_proj", "down_proj"]
            loaded_cfg["lora_alpha"] = int(lora_alpha)
            adapter_cfg = loaded_cfg
        except Exception:
            pass
    with open(config_out, "w", encoding="utf-8") as f:
        json.dump(adapter_cfg, f, indent=2)
    return (safetensors_out, config_out)


class NoOpAggregationStrategy(fl.server.strategy.FedAvg):

    def configure_evaluate(
        self,
        server_round: int,
        parameters: Parameters,
        client_manager: fl.server.client_manager.ClientManager,
    ) -> List[Tuple[ClientProxy, fl.common.EvaluateIns]]:
        logger.info(
            "Skipping post-fit configure_evaluate in local-sft mode (preserving"
            " awake vLLM and loaded store local adapter)."
        )
        return []

    def aggregate_fit(
        self,
        server_round: int,
        results: List[Tuple[ClientProxy, FitRes]],
        failures: List[Union[Tuple[ClientProxy, FitRes], BaseException]],
    ) -> Tuple[Optional[Parameters], Dict[str, Scalar]]:
        logger.info(
            "Stage 2 Local SFT completed on %d edge SuperNodes (failures: %d). No"
            " weights aggregated (NoOp strategy).",
            len(results),
            len(failures),
        )
        for client_proxy, fit_res in results:
            loss = fit_res.metrics.get("train_loss", "unknown")
            kl_loss = fit_res.metrics.get("kl_loss", "0.0")
            f_norm = fit_res.metrics.get("lora_b_frobenius_norm", "unknown")
            canary_pass = fit_res.metrics.get("canary_pass", 0)
            logger.info(
                "  SuperNode %s: SFT fit completed (train_loss=%s, kl_loss=%s,"
                " ||lora_B||_F=%s, canary_pass=%s)",
                client_proxy.cid,
                loss,
                kl_loss,
                f_norm,
                canary_pass,
            )
        return (
            None,
            {
                "mode": "local-sft",
                "status": "completed",
                "num_clients": len(results),
            },
        )

    def aggregate_evaluate(
        self,
        server_round: int,
        results: List[Tuple[ClientProxy, Any]],
        failures: List[Union[Tuple[ClientProxy, Any], BaseException]],
    ) -> Tuple[Optional[float], Dict[str, Scalar]]:
        return (None, {})


class FedLoRAStrategy(fl.server.strategy.FedAvg):

    def __init__(
        self,
        gcs_bucket_prefix: str = "gs://YOUR_GCS_BUCKET/checkpoints",
        global_adapter_gcs_prefix: Optional[str] = None,
        min_fit_clients: int = 2,
        min_available_clients: int = 2,
        min_evaluate_clients: int = 2,
        aggregation_mode: str = "ties",
        trim_quantile: float = 0.2,
        ties_density: Optional[float] = None,
        scaling_lambda: float = 1.0,
        residual_gamma: float = 0.56,
        round2_gamma: float = 0.56,
        round2_step_size: float = 0.05,
        pre_merge_gain_small: float = 1.40,
        pre_merge_gain_large: float = 1.30,
        energy_balance_target_norm: float = 15.5,
        clipping_norm: float = 15.0,
        run_id: Optional[str] = None,
        flwr_run_id: Optional[Union[int, str]] = None,
        aggregation_session_id: Optional[str] = None,
        num_training_rounds: Optional[int] = None,
        alias_publish_max_attempts: int = 3,
        alias_publish_backoff_sec: float = 1.0,
        **kwargs: Any,
    ) -> None:
        if "initial_parameters" not in kwargs or kwargs["initial_parameters"] is None:
            kwargs["initial_parameters"] = ndarrays_to_parameters(
                make_zero_lora_b_arrays()
            )
        super().__init__(
            min_fit_clients=min_fit_clients,
            min_available_clients=min_available_clients,
            min_evaluate_clients=min_evaluate_clients,
            **kwargs,
        )
        self.gcs_bucket_prefix = gcs_bucket_prefix.rstrip("/")
        if global_adapter_gcs_prefix and str(global_adapter_gcs_prefix).strip():
            self.global_adapter_gcs_prefix = (
                str(global_adapter_gcs_prefix).strip().rstrip("/")
            )
        elif self.gcs_bucket_prefix.endswith("/checkpoints"):
            base_bucket = self.gcs_bucket_prefix[: -len("/checkpoints")]
            self.global_adapter_gcs_prefix = (
                f"{base_bucket}/adapters/global/v1.0-federated"
            )
        else:
            self.global_adapter_gcs_prefix = DEFAULT_GLOBAL_ADAPTER_GCS_PREFIX
        self.aggregation_mode = aggregation_mode.lower()
        self.trim_quantile = (
            float(1.0 - ties_density)
            if ties_density is not None
            else float(trim_quantile)
        )
        self.scaling_lambda = float(scaling_lambda)
        self.residual_gamma = float(residual_gamma)
        self.round2_gamma = float(round2_gamma)
        self.round2_step_size = float(round2_step_size)
        self.pre_merge_gain_small = float(pre_merge_gain_small)
        self.pre_merge_gain_large = float(pre_merge_gain_large)
        self.energy_balance_target_norm = float(energy_balance_target_norm)
        self.clipping_norm = float(clipping_norm)
        self.flwr_run_id = str(flwr_run_id) if flwr_run_id is not None else ""
        self.aggregation_session_id = (
            aggregation_session_id or run_id or f"run-{uuid.uuid4().hex[:8]}"
        )
        self.run_id = self.flwr_run_id or self.aggregation_session_id
        self.num_training_rounds: Optional[int] = (
            int(num_training_rounds) if num_training_rounds is not None else None
        )
        self.alias_publish_max_attempts: int = max(int(alias_publish_max_attempts), 1)
        self.alias_publish_backoff_sec: float = max(
            float(alias_publish_backoff_sec), 0.0
        )
        self.current_global: Optional[List[np.ndarray]] = make_zero_lora_b_arrays()
        self._last_promoted_global: Optional[List[np.ndarray]] = (
            [a.copy() for a in self.current_global] if self.current_global else None
        )
        self._prev_promoted_global: Optional[List[np.ndarray]] = (
            [a.copy() for a in self.current_global] if self.current_global else None
        )
        self.last_global_verdict: str = "NONE"
        self._last_promoted_round: int = 0
        self._prev_promoted_round: int = 0
        self._last_stores_passed: List[str] = []
        self._last_stores_rejected: List[str] = []
        self._round_verdicts: Dict[int, str] = {}
        self._round_stores: Dict[int, Tuple[List[str], List[str]]] = {}
        self._round_passed_cids: Dict[int, Dict[str, str]] = {}
        self._dispatched_commit_cids: Dict[int, Dict[str, str]] = {}
        self._commit_promote_dispatched: Dict[int, bool] = {}
        self._fit_dispatched_rounds: Dict[int, List[str]] = {}
        self._fit_failed_rounds: Dict[int, Dict[str, Any]] = {}
        self._proxy_to_store: Dict[str, str] = {}
        self._round_verdict_context: Dict[int, Dict[str, Any]] = {}
        self.comm_tracker = CommunicationTracker()
        self._pending_round_artifacts: Dict[int, Dict[str, Any]] = {}

    @staticmethod
    def _proxy_key(client_proxy: ClientProxy) -> str:
        """Returns the stable ClientProxy identifier (cid or node_id)."""
        cid = str(getattr(client_proxy, "cid", "") or "").strip()
        if cid:
            return cid
        node_id = getattr(client_proxy, "node_id", None)
        return str(node_id) if node_id is not None else ""

    def _finalize_zero_client_commit_round(
        self, server_round: int, target_round: int
    ) -> None:
        """Finalizes a commit round fail-closed when 0 clients are online.

        Flower's Server.evaluate_round returns early without calling
        aggregate_evaluate when configure_evaluate returns []. Marking
        promote_dispatched=False and invoking aggregate_evaluate(server_round, [], [])
        guarantees round-<target>/ is revoked to REJECT and the commit counter
        emits exactly once.
        """
        self._commit_promote_dispatched[target_round] = False
        self._dispatched_commit_cids[target_round] = {}
        self.aggregate_evaluate(server_round, [], [])

    def _write_local_verdict_files(
        self,
        canary_path: str,
        consensus_path: str,
        server_round: int,
        verdict_str: str,
        passed_bool: bool,
        stores_passed: List[str],
        stores_rejected: List[str],
        duplicate_store_ids: List[str],
        canary_records: List[Dict[str, Any]],
        num_stores_evaluated: int,
        err_msg: str = "",
        commit_status: str = "",
        committed_stores: Optional[List[str]] = None,
        rejected_stores: Optional[List[str]] = None,
        unconfirmed_stores: Optional[List[str]] = None,
        missing_stores: Optional[List[str]] = None,
        expected_stores: Optional[List[str]] = None,
        unexpected_committed_stores: Optional[List[str]] = None,
        duplicate_committed_stores: Optional[List[str]] = None,
        fit_stores_returned: Optional[List[str]] = None,
        fit_stores_missing: Optional[List[str]] = None,
        promoted_aliases_updated: Optional[bool] = None,
    ) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        c_payload: Dict[str, Any] = {
            "flwr_run_id": self.flwr_run_id,
            "aggregation_session_id": self.aggregation_session_id,
            "run_id": self.run_id,
            "round": int(server_round),
            "all_passed": bool(passed_bool),
            "verdict": verdict_str,
            "stores_passed": stores_passed,
            "stores_rejected": stores_rejected,
            "duplicate_store_ids": duplicate_store_ids,
            "nodes": canary_records,
            "timestamp": now_iso,
        }
        v_payload: Dict[str, Any] = {
            "flwr_run_id": self.flwr_run_id,
            "aggregation_session_id": self.aggregation_session_id,
            "run_id": self.run_id,
            "round": int(server_round),
            "verdict": verdict_str,
            "all_passed": bool(passed_bool),
            "stores_passed": stores_passed,
            "stores_rejected": stores_rejected,
            "duplicate_store_ids": duplicate_store_ids,
            "num_stores_evaluated": int(num_stores_evaluated),
            "min_evaluate_clients": int(self.min_evaluate_clients),
            "nodes": canary_records,
            "timestamp": now_iso,
        }
        if commit_status:
            c_payload["status"] = commit_status
            v_payload["status"] = commit_status
        if committed_stores is not None:
            c_payload["committed_stores"] = list(committed_stores)
            v_payload["committed_stores"] = list(committed_stores)
        if rejected_stores is not None:
            c_payload["rejected_stores"] = list(rejected_stores)
            v_payload["rejected_stores"] = list(rejected_stores)
        if unconfirmed_stores is not None:
            c_payload["unconfirmed_stores"] = list(unconfirmed_stores)
            v_payload["unconfirmed_stores"] = list(unconfirmed_stores)
        if missing_stores is not None:
            c_payload["missing_stores"] = list(missing_stores)
            v_payload["missing_stores"] = list(missing_stores)
        if expected_stores is not None:
            c_payload["expected_stores"] = list(expected_stores)
            v_payload["expected_stores"] = list(expected_stores)
        if unexpected_committed_stores is not None:
            c_payload["unexpected_committed_stores"] = list(unexpected_committed_stores)
            v_payload["unexpected_committed_stores"] = list(unexpected_committed_stores)
        if duplicate_committed_stores is not None:
            c_payload["duplicate_committed_stores"] = list(duplicate_committed_stores)
            v_payload["duplicate_committed_stores"] = list(duplicate_committed_stores)
        if fit_stores_returned is not None:
            c_payload["fit_stores_returned"] = list(fit_stores_returned)
            v_payload["fit_stores_returned"] = list(fit_stores_returned)
        if fit_stores_missing is not None:
            c_payload["fit_stores_missing"] = list(fit_stores_missing)
            v_payload["fit_stores_missing"] = list(fit_stores_missing)
        if promoted_aliases_updated is not None:
            c_payload["promoted_aliases_updated"] = bool(promoted_aliases_updated)
            v_payload["promoted_aliases_updated"] = bool(promoted_aliases_updated)
        if err_msg:
            c_payload["publish_error"] = err_msg
            v_payload["publish_error"] = err_msg
        with open(canary_path, "w", encoding="utf-8") as f:
            json.dump(c_payload, f, indent=2)
        with open(consensus_path, "w", encoding="utf-8") as f:
            json.dump(v_payload, f, indent=2)

    def _write_pending_verdict_marker(
        self,
        marker_path: str,
        server_round: int,
        verdict_str: str = "PENDING",
        alias_publish_status: str = "in_progress",
        edge_promotion_committed: bool = False,
        source_round_prefix: str = "",
        err_msg: str = "",
    ) -> None:
        """Writes a non-PROMOTE marker JSON used to invalidate prior-run PROMOTE verdicts before weight writes."""
        payload: Dict[str, Any] = {
            "flwr_run_id": self.flwr_run_id,
            "aggregation_session_id": self.aggregation_session_id,
            "run_id": self.run_id,
            "round": int(server_round),
            "verdict": verdict_str,
            "all_passed": False,
            "edge_promotion_committed": bool(edge_promotion_committed),
            "alias_publish_status": alias_publish_status,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        if source_round_prefix:
            payload["source_round_prefix"] = source_round_prefix
        if err_msg:
            payload["publish_error"] = err_msg
        os.makedirs(os.path.dirname(os.path.abspath(marker_path)), exist_ok=True)
        with open(marker_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)

    def _record_fit_failed_round(
        self,
        server_round: int,
        *,
        status: str,
        reason: str,
        stores_returned: List[str],
        stores_missing: List[str],
        duplicate_store_ids: List[str],
        failures_count: int,
        min_fit_quorum: int,
    ) -> None:
        """Records a fail-closed fit round (S-6, S-7, S-8b, N-8, N-10).

        Writes round-N/metadata.json -> canary.json -> consensus_verdict.json in
        strict metadata-first / verdict-last order so a prior run's
        round-N/metadata.json (status="promoted") is never left next to the new
        REJECT verdict, keeps stores_rejected=[] (canary-only semantics), emits
        FIT_COHORT_INCOMPLETE ERROR Cloud Log, and increments
        fed_lora_fit_cohort_incomplete_total.
        """
        dedup_dups = sorted(set(duplicate_store_ids))
        self._pending_round_artifacts.pop(server_round, None)
        self._fit_failed_rounds[server_round] = {
            "status": status,
            "reason": reason,
            "stores_returned": list(stores_returned),
            "stores_missing": list(stores_missing),
            "duplicate_store_ids": dedup_dups,
            "failures": int(failures_count),
            "min_fit_clients": int(min_fit_quorum),
        }
        self._round_verdicts[server_round] = "REJECT"
        self.last_global_verdict = "REJECT"
        # N-8: stores_rejected is reserved strictly for explicit canary
        # rejections; fit misses live in fit_stores_returned / fit_stores_missing.
        self._round_stores[server_round] = ([], [])
        self._round_passed_cids[server_round] = {}
        if self._last_promoted_global is not None:
            self.current_global = [a.copy() for a in self._last_promoted_global]

        ckpt_dir = f"/tmp/checkpoints/round-{server_round}"
        os.makedirs(ckpt_dir, exist_ok=True)
        metadata_path = os.path.join(ckpt_dir, "metadata.json")
        canary_path = os.path.join(ckpt_dir, "canary.json")
        consensus_path = os.path.join(ckpt_dir, "consensus_verdict.json")
        gcs_round_prefix = f"{self.gcs_bucket_prefix}/round-{server_round}"
        now_iso = datetime.now(timezone.utc).isoformat()
        fit_meta: Dict[str, Any] = {
            "flwr_run_id": self.flwr_run_id,
            "aggregation_session_id": self.aggregation_session_id,
            "run_id": self.run_id,
            "round": int(server_round),
            "status": status,
            "canary_verdict": "REJECT",
            "reason": reason,
            "fit_stores_returned": list(stores_returned),
            "fit_stores_missing": list(stores_missing),
            "duplicate_store_ids": dedup_dups,
            "failures": int(failures_count),
            "min_fit_clients": int(min_fit_quorum),
            "promoted_aliases_updated": False,
            "timestamp": now_iso,
        }
        with open(metadata_path, "w", encoding="utf-8") as f_meta:
            json.dump(fit_meta, f_meta, indent=2)
        self._write_local_verdict_files(
            canary_path=canary_path,
            consensus_path=consensus_path,
            server_round=server_round,
            verdict_str="REJECT",
            passed_bool=False,
            stores_passed=[],
            stores_rejected=[],
            duplicate_store_ids=dedup_dups,
            canary_records=[],
            num_stores_evaluated=0,
            err_msg=reason,
            commit_status=status,
            fit_stores_returned=list(stores_returned),
            fit_stores_missing=list(stores_missing),
            promoted_aliases_updated=False,
        )
        self._round_verdict_context[server_round] = {
            "metadata_path": metadata_path,
            "canary_path": canary_path,
            "consensus_path": consensus_path,
            "gcs_round_prefix": gcs_round_prefix,
            "stores_passed": [],
            "stores_rejected": [],
            "duplicate_store_ids": dedup_dups,
            "canary_records": [],
            "num_stores_evaluated": 0,
        }
        # S-8b: Strict metadata-first / verdict-last upload order on round-N/.
        for lp, uri in (
            (metadata_path, f"{gcs_round_prefix}/metadata.json"),
            (canary_path, f"{gcs_round_prefix}/canary.json"),
            (consensus_path, f"{gcs_round_prefix}/consensus_verdict.json"),
        ):
            try:
                upload_file_to_gcs(lp, uri)
            except Exception as up_exc:
                logger.warning(
                    "Best-effort %s upload failed for %s: %s",
                    status,
                    uri,
                    up_exc,
                )
        try:
            fit_obs_updates: Dict[str, Any] = {
                "current_round": int(server_round),
                "worker_active": {"aggregate": 0},
                "fit_cohort_incomplete_delta": 1,
            }
            if self.num_training_rounds is None:
                fit_obs_updates["canary_promotions_delta"] = {"REJECT": 1}
            _obs.update_metrics_state(
                updates=fit_obs_updates,
                store_id="global",
                cluster_name=None,
            )
            _obs.emit_cloud_log(
                event_type="FIT_COHORT_INCOMPLETE",
                message=(
                    f"SuperLink Round {server_round} fit failed closed"
                    f" (status={status}): stores_returned={stores_returned},"
                    f" stores_missing={stores_missing},"
                    f" duplicates={dedup_dups},"
                    f" failures={failures_count} (min_fit_clients={min_fit_quorum});"
                    " skipping aggregation and canary evaluation."
                ),
                severity="ERROR",
                component="flwr-superlink",
                server_round=int(server_round),
                store_id="global",
                cluster_name=None,
                scope="fleet-consensus",
                metrics={
                    "fit_cohort_incomplete": 1,
                    "stores_returned_count": len(stores_returned),
                    "stores_missing_count": len(stores_missing),
                    "stores_returned": list(stores_returned),
                    "stores_missing": list(stores_missing),
                    "duplicate_store_ids": dedup_dups,
                    "failures": int(failures_count),
                    "min_fit_clients": int(min_fit_quorum),
                },
                extra_labels={
                    "fit_status": status,
                    "stores_returned": ",".join(stores_returned),
                    "stores_missing": ",".join(stores_missing),
                },
            )
        except Exception as obs_exc:
            logger.debug("Fit fail-closed telemetry skipped: %s", obs_exc)

    def _publish_promoted_aliases(self, target_round: int) -> Tuple[bool, str, int]:
        """Publishes GCS promoted/ and global_adapter_gcs_prefix/ after edges confirm commit.

        Pre-writes a PENDING marker to both alias consensus_verdict.json URIs
        BEFORE uploading any new weights so a pre-populated bucket never holds
        new weights alongside a prior run's PROMOTE verdict. Retries transient
        failures with bounded exponential backoff. On exhausted retries, writes
        ALIAS_PUBLISH_FAILED markers ONLY to touched alias prefixes and NEVER
        flips or overwrites round-{target_round}/ (which edges already committed).
        """
        pending = self._pending_round_artifacts.get(target_round)
        v_ctx = self._round_verdict_context.get(target_round)
        if pending is None and v_ctx is None:
            return (True, "", 0)

        gcs_round_prefix = (
            str(v_ctx["gcs_round_prefix"])
            if v_ctx is not None
            else f"{self.gcs_bucket_prefix}/round-{target_round}"
        )
        gcs_promoted_prefix = f"{self.gcs_bucket_prefix}/promoted"
        canary_path = str(v_ctx["canary_path"]) if v_ctx is not None else ""
        consensus_path = str(v_ctx["consensus_path"]) if v_ctx is not None else ""
        ckpt_dir = (
            os.path.dirname(os.path.abspath(consensus_path))
            if consensus_path
            else f"/tmp/checkpoints/round-{target_round}"
        )
        os.makedirs(ckpt_dir, exist_ok=True)
        alias_marker_path = os.path.join(ckpt_dir, "alias_publish_marker.json")
        alias_meta_path = os.path.join(ckpt_dir, "alias_publish_metadata_failed.json")

        max_attempts = max(int(self.alias_publish_max_attempts), 1)
        base_backoff = max(float(self.alias_publish_backoff_sec), 0.0)
        touched_alias_prefixes: List[str] = []
        uploaded_metadata_uris: List[str] = []
        uploaded_canary_uris: List[str] = []
        uploaded_verdict_uris: List[str] = []
        last_err = ""

        for attempt in range(1, max_attempts + 1):
            try:
                # 0. Pre-write PENDING marker to both alias verdict URIs BEFORE
                #    writing any new weights so a pre-populated bucket never mixes
                #    new weights with a prior run's PROMOTE verdict.
                self._write_pending_verdict_marker(
                    marker_path=alias_marker_path,
                    server_round=target_round,
                    verdict_str="PENDING",
                    alias_publish_status="in_progress",
                    edge_promotion_committed=True,
                    source_round_prefix=gcs_round_prefix,
                )
                promoted_verdict_uri = f"{gcs_promoted_prefix}/consensus_verdict.json"
                upload_file_to_gcs(alias_marker_path, promoted_verdict_uri)
                if gcs_promoted_prefix not in touched_alias_prefixes:
                    touched_alias_prefixes.append(gcs_promoted_prefix)
                global_verdict_uri = (
                    f"{self.global_adapter_gcs_prefix}/consensus_verdict.json"
                )
                upload_file_to_gcs(alias_marker_path, global_verdict_uri)
                if self.global_adapter_gcs_prefix not in touched_alias_prefixes:
                    touched_alias_prefixes.append(self.global_adapter_gcs_prefix)

                # 1. Stage promoted/ weights, configs, metadata, and canary BEFORE verdict.
                if pending is not None:
                    pending["metadata"]["status"] = "promoted"
                    pending["metadata"]["canary_verdict"] = "PROMOTE"
                    with open(pending["metadata_path"], "w", encoding="utf-8") as f:
                        json.dump(pending["metadata"], f, indent=2)
                    upload_file_to_gcs(
                        pending["npz_primary"],
                        f"{gcs_promoted_prefix}/lora_b_aggregated.npz",
                    )
                    if pending.get("safetensors_path") and pending.get(
                        "adapter_cfg_path"
                    ):
                        upload_file_to_gcs(
                            pending["safetensors_path"],
                            f"{gcs_promoted_prefix}/adapter_model.safetensors",
                        )
                        upload_file_to_gcs(
                            pending["adapter_cfg_path"],
                            f"{gcs_promoted_prefix}/adapter_config.json",
                        )
                    promoted_meta_uri = f"{gcs_promoted_prefix}/metadata.json"
                    upload_file_to_gcs(pending["metadata_path"], promoted_meta_uri)
                    uploaded_metadata_uris.append(promoted_meta_uri)
                if canary_path:
                    promoted_canary_uri = f"{gcs_promoted_prefix}/canary.json"
                    upload_file_to_gcs(canary_path, promoted_canary_uri)
                    uploaded_canary_uris.append(promoted_canary_uri)

                # 2. Stage global_adapter_gcs_prefix weights, configs, metadata, and canary BEFORE verdict.
                if pending is not None:
                    if pending.get("safetensors_path") and pending.get(
                        "adapter_cfg_path"
                    ):
                        upload_file_to_gcs(
                            pending["safetensors_path"],
                            f"{self.global_adapter_gcs_prefix}/adapter_model.safetensors",
                        )
                        upload_file_to_gcs(
                            pending["adapter_cfg_path"],
                            f"{self.global_adapter_gcs_prefix}/adapter_config.json",
                        )
                    global_meta_uri = f"{self.global_adapter_gcs_prefix}/metadata.json"
                    upload_file_to_gcs(pending["metadata_path"], global_meta_uri)
                    uploaded_metadata_uris.append(global_meta_uri)
                if canary_path:
                    global_canary_uri = f"{self.global_adapter_gcs_prefix}/canary.json"
                    upload_file_to_gcs(canary_path, global_canary_uri)
                    uploaded_canary_uris.append(global_canary_uri)

                # 3. Single final commit step: publish PROMOTE consensus_verdict.json LAST.
                if consensus_path:
                    upload_file_to_gcs(consensus_path, promoted_verdict_uri)
                    uploaded_verdict_uris.append(promoted_verdict_uri)
                    upload_file_to_gcs(consensus_path, global_verdict_uri)
                    uploaded_verdict_uris.append(global_verdict_uri)

                logger.info(
                    "[ConsensusCommit] Published final committed round %d artifacts"
                    " to %s/ and %s/ on attempt %d/%d (consensus_verdict.json"
                    " uploaded last).",
                    target_round,
                    gcs_promoted_prefix,
                    self.global_adapter_gcs_prefix,
                    attempt,
                    max_attempts,
                )
                return (True, "", attempt)
            except Exception as exc:
                last_err = str(exc)
                if attempt < max_attempts:
                    delay = min(base_backoff * (2 ** (attempt - 1)), 8.0)
                    logger.warning(
                        "[ConsensusCommit] GCS promoted/global alias publication"
                        " attempt %d/%d failed for round %d (%s); retrying in"
                        " %.2fs...",
                        attempt,
                        max_attempts,
                        target_round,
                        last_err,
                        delay,
                    )
                    if delay > 0.0:
                        time.sleep(delay)
                else:
                    logger.error(
                        "[ConsensusCommit] GCS promoted/global alias publication"
                        " failed for round %d after %d/%d attempt(s) (%s)."
                        " Edge clusters have already committed round %d"
                        " (PROMOTE); keeping round verdict PROMOTE and marking"
                        " touched GCS aliases as ALIAS_PUBLISH_FAILED for"
                        " re-sync from %s/.",
                        target_round,
                        attempt,
                        max_attempts,
                        last_err,
                        target_round,
                        gcs_round_prefix,
                    )

        # Post-retry best-effort cleanup on touched ALIAS prefixes ONLY.
        # NEVER mutate or overwrite round-{target_round}/, which edges already committed.
        self._write_pending_verdict_marker(
            marker_path=alias_marker_path,
            server_round=target_round,
            verdict_str="ALIAS_PUBLISH_FAILED",
            alias_publish_status="failed",
            edge_promotion_committed=True,
            source_round_prefix=gcs_round_prefix,
            err_msg=last_err,
        )
        if pending is not None and touched_alias_prefixes:
            failed_meta = dict(pending["metadata"])
            failed_meta["status"] = "alias_publish_failed"
            failed_meta["canary_verdict"] = "ALIAS_PUBLISH_FAILED"
            failed_meta["alias_publish_error"] = last_err
            with open(alias_meta_path, "w", encoding="utf-8") as f:
                json.dump(failed_meta, f, indent=2)
            meta_rollback_uris = list(
                dict.fromkeys(
                    [f"{p}/metadata.json" for p in touched_alias_prefixes]
                    + uploaded_metadata_uris
                )
            )
            for meta_uri in meta_rollback_uris:
                try:
                    upload_file_to_gcs(alias_meta_path, meta_uri)
                except Exception as rb_exc:
                    logger.warning(
                        "Best-effort alias metadata failure marker failed for %s: %s",
                        meta_uri,
                        rb_exc,
                    )
        if canary_path and touched_alias_prefixes:
            can_rollback_uris = list(
                dict.fromkeys(
                    [f"{p}/canary.json" for p in touched_alias_prefixes]
                    + uploaded_canary_uris
                )
            )
            for can_uri in can_rollback_uris:
                try:
                    upload_file_to_gcs(alias_marker_path, can_uri)
                except Exception as rb_exc:
                    logger.warning(
                        "Best-effort alias canary failure marker failed for %s: %s",
                        can_uri,
                        rb_exc,
                    )
        verdict_rollback_uris = list(
            dict.fromkeys(
                [f"{p}/consensus_verdict.json" for p in touched_alias_prefixes]
                + uploaded_verdict_uris
            )
        )
        for v_uri in verdict_rollback_uris:
            try:
                upload_file_to_gcs(alias_marker_path, v_uri)
            except Exception as rb_exc:
                logger.warning(
                    "Best-effort ALIAS_PUBLISH_FAILED consensus_verdict overwrite"
                    " failed for %s: %s",
                    v_uri,
                    rb_exc,
                )
        return (False, last_err, max_attempts)

    def is_promotion_commit_round(self, server_round: int) -> bool:
        """Returns True when server_round is the final server-driven promotion-sync round."""
        return self.num_training_rounds is not None and int(server_round) > int(
            self.num_training_rounds
        )

    def configure_fit(
        self,
        server_round: int,
        parameters: Parameters,
        client_manager: fl.server.client_manager.ClientManager,
    ) -> List[Tuple[ClientProxy, fl.common.FitIns]]:
        if self.is_promotion_commit_round(server_round):
            target_round = int(self.num_training_rounds or max(server_round - 1, 1))
            target_verdict = str(
                self._round_verdicts.get(target_round, "REJECT")
            ).upper()
            logger.info(
                "[ConsensusCommit] Skipping fit on promotion-sync round %d"
                " (training rounds=%d, target_round=%d, target_verdict=%s).",
                server_round,
                self.num_training_rounds,
                target_round,
                target_verdict,
            )
            return []
        prev_round = int(server_round - 1)
        raw_prev_verdict = (
            str(self._round_verdicts.get(prev_round, "REJECT")).upper()
            if prev_round >= 1
            else str(self.last_global_verdict).upper()
        )
        # Fail-closed: treat PARTIAL_COMMIT (and any non-PROMOTE prior round
        # verdict) as REJECT for next-round training initialization. Edge
        # clusters that already committed keep serving until the next full
        # commit restores fleet-wide consistency.
        prev_verdict = (
            "PROMOTE"
            if raw_prev_verdict == "PROMOTE"
            else ("NONE" if prev_round < 1 and raw_prev_verdict == "NONE" else "REJECT")
        )
        if prev_verdict == "REJECT" and self._last_promoted_global is not None:
            self.current_global = [a.copy() for a in self._last_promoted_global]
            effective_params = ndarrays_to_parameters(self._last_promoted_global)
        else:
            effective_params = parameters
        client_instructions = super().configure_fit(
            server_round, effective_params, client_manager
        )
        self._fit_failed_rounds.pop(server_round, None)
        self._fit_dispatched_rounds[server_round] = [
            self._proxy_key(c) for c, _ in client_instructions
        ]
        if not client_instructions:
            # N-10: A zero-sampled-client fit round must leave the exact same
            # audit trail as any other fit failure (FIT_COHORT_INCOMPLETE event,
            # counter increment, and round-N metadata + canary + verdict files).
            min_fit_quorum = max(int(self.min_fit_clients), 1)
            zero_reason = (
                f"fit_cohort_incomplete("
                f"zero_clients_sampled,"
                f" min_fit_clients={min_fit_quorum})"
            )
            logger.error(
                "[FitFailClosed] Round %d configure_fit sampled 0 clients"
                " (%s): recording round-%d verdict as REJECT"
                " (fit_cohort_incomplete) and keeping previous global adapter.",
                server_round,
                zero_reason,
                server_round,
            )
            self._record_fit_failed_round(
                server_round,
                status="fit_cohort_incomplete",
                reason=zero_reason,
                stores_returned=[],
                stores_missing=[],
                duplicate_store_ids=[],
                failures_count=0,
                min_fit_quorum=min_fit_quorum,
            )
            return []
        for _, fit_ins in client_instructions:
            fit_ins.config["prev_round_global_verdict"] = prev_verdict
            fit_ins.config["prev_round_consensus_round"] = prev_round
            fit_ins.config["gcs_bucket_prefix"] = self.gcs_bucket_prefix
            if self.flwr_run_id:
                fit_ins.config["flwr_run_id"] = self.flwr_run_id
        return client_instructions

    def configure_evaluate(
        self,
        server_round: int,
        parameters: Parameters,
        client_manager: fl.server.client_manager.ClientManager,
    ) -> List[Tuple[ClientProxy, fl.common.EvaluateIns]]:
        if self.is_promotion_commit_round(server_round):
            target_round = int(self.num_training_rounds or max(server_round - 1, 1))
            # Resolve commit verdict strictly from target_round's own aggregate_evaluate
            # record AND verify _last_promoted_round/_last_promoted_global consistency
            # (fail-closed to REJECT so fallback parameters can never be dispatched
            # alongside global_consensus_verdict="PROMOTE").
            round_verdict = str(
                self._round_verdicts.get(target_round, "REJECT")
            ).upper()
            round_passed, round_rejected = self._round_stores.get(
                target_round, ([], [])
            )
            expected_stores = set(round_passed)
            passed_cid_map = dict(self._round_passed_cids.get(target_round, {}))
            verdict = (
                "PROMOTE"
                if round_verdict == "PROMOTE"
                and self._last_promoted_round == target_round
                and self._last_promoted_global is not None
                and len(expected_stores) >= max(int(self.min_evaluate_clients), 1)
                else "REJECT"
            )
            avail = client_manager.num_available()
            if avail <= 0:
                logger.warning(
                    "[ConsensusCommit] Round %d verdict=%s and 0 clients"
                    " online; finalizing zero-client commit fail-closed.",
                    target_round,
                    verdict,
                )
                self._finalize_zero_client_commit_round(server_round, target_round)
                return []
            all_clients_map = (
                client_manager.all() if hasattr(client_manager, "all") else None
            )
            if isinstance(all_clients_map, dict):
                available_clients = list(all_clients_map.values())
            else:
                available_clients = client_manager.sample(
                    num_clients=avail, min_num_clients=1
                )
            if not available_clients:
                logger.warning(
                    "[ConsensusCommit] Round %d verdict=%s and 0 clients"
                    " sampled; finalizing zero-client commit fail-closed.",
                    target_round,
                    verdict,
                )
                self._finalize_zero_client_commit_round(server_round, target_round)
                return []

            if verdict == "PROMOTE":
                targeted_clients: List[ClientProxy] = []
                seen_target_stores: set[str] = set()
                non_passed_cids: List[str] = []
                for client in available_clients:
                    pkey = self._proxy_key(client)
                    mapped_sid = passed_cid_map.get(pkey)
                    if (
                        mapped_sid
                        and mapped_sid in expected_stores
                        and mapped_sid not in seen_target_stores
                    ):
                        targeted_clients.append(client)
                        seen_target_stores.add(mapped_sid)
                    else:
                        non_passed_cids.append(pkey)
                if seen_target_stores != expected_stores:
                    missing_expected = sorted(expected_stores - seen_target_stores)
                    stale_passed_cids = {
                        sid: cid
                        for cid, sid in passed_cid_map.items()
                        if sid in missing_expected
                    }
                    logger.error(
                        "[ConsensusCommit] Failing closed to REJECT before"
                        " dispatch for round %d: online passed stores %s do"
                        " not match expected stores_passed %s"
                        " (missing_stores=%s, stale_passed_cids=%s,"
                        " unmapped_online_cids=%s). If a SuperNode restarted"
                        " and re-registered with a new node_id between canary"
                        " and commit, re-run the federation.",
                        target_round,
                        sorted(seen_target_stores),
                        sorted(expected_stores),
                        missing_expected,
                        stale_passed_cids,
                        sorted(non_passed_cids),
                    )
                    verdict = "REJECT"
                    dispatch_clients = available_clients
                    self._dispatched_commit_cids[target_round] = {}
                    self._commit_promote_dispatched[target_round] = False
                else:
                    if non_passed_cids:
                        logger.warning(
                            "[ConsensusCommit] Excluding %d non-passed/unknown"
                            " client(s) %s from PROMOTE dispatch for round %d"
                            " (stores_passed=%s).",
                            len(non_passed_cids),
                            non_passed_cids,
                            target_round,
                            sorted(expected_stores),
                        )
                    targeted_clients.sort(
                        key=lambda c: passed_cid_map.get(self._proxy_key(c), "")
                    )
                    dispatch_clients = targeted_clients
                    self._dispatched_commit_cids[target_round] = {
                        self._proxy_key(c): passed_cid_map[self._proxy_key(c)]
                        for c in targeted_clients
                    }
                    self._commit_promote_dispatched[target_round] = True
            else:
                dispatch_clients = available_clients
                self._dispatched_commit_cids[target_round] = {}
                self._commit_promote_dispatched[target_round] = False

            commit_params = (
                ndarrays_to_parameters(self._last_promoted_global)
                if verdict == "PROMOTE" and self._last_promoted_global is not None
                else parameters
            )
            base_cfg: Dict[str, Scalar] = (
                dict(self.on_evaluate_config_fn(target_round))
                if self.on_evaluate_config_fn is not None
                else {}
            )
            client_instructions = [
                (c, fl.common.EvaluateIns(commit_params, dict(base_cfg)))
                for c in dispatch_clients
            ]
            for _, eval_ins in client_instructions:
                eval_ins.config["evaluation_phase"] = "promote_commit"
                eval_ins.config["promote_only"] = True
                eval_ins.config["consensus_target_round"] = target_round
                eval_ins.config["global_consensus_verdict"] = verdict
                eval_ins.config["prev_round_global_verdict"] = verdict
                eval_ins.config["prev_round_consensus_round"] = target_round
                eval_ins.config["stores_passed"] = ",".join(round_passed)
                eval_ins.config["stores_rejected"] = ",".join(round_rejected)
                eval_ins.config["gcs_bucket_prefix"] = self.gcs_bucket_prefix
                if self.flwr_run_id:
                    eval_ins.config["flwr_run_id"] = self.flwr_run_id
            logger.info(
                "[ConsensusCommit] Dispatched authoritative promotion-sync round"
                " %d -> %d store(s) (target_round=%d, verdict=%s, passed=%s,"
                " rejected=%s).",
                server_round,
                len(client_instructions),
                target_round,
                verdict,
                round_passed,
                round_rejected,
            )
            return client_instructions

        if server_round in self._fit_failed_rounds:
            fit_fail_info = self._fit_failed_rounds[server_round]
            logger.warning(
                "[FitFailClosed] Skipping canary_stage evaluate for round %d:"
                " fit failed closed (%s; returned=%s, missing=%s). Previous"
                " global adapter is preserved.",
                server_round,
                fit_fail_info.get("status", "fit_cohort_incomplete"),
                fit_fail_info.get("stores_returned", []),
                fit_fail_info.get("stores_missing", []),
            )
            return []
        if (
            server_round in self._fit_dispatched_rounds
            and server_round not in self._pending_round_artifacts
        ):
            logger.warning(
                "[FitFailClosed] Skipping canary_stage evaluate for round %d:"
                " no candidate artifact was staged after fit (no_candidate_staged)."
                " Recording round verdict as REJECT.",
                server_round,
            )
            dispatched_cids = list(self._fit_dispatched_rounds.get(server_round, []))
            missing_dispatched = sorted(
                {str(self._proxy_to_store.get(cid) or cid) for cid in dispatched_cids}
            )
            self._record_fit_failed_round(
                server_round,
                status="no_candidate_staged",
                reason="no_candidate_staged",
                stores_returned=[],
                stores_missing=missing_dispatched,
                duplicate_store_ids=[],
                failures_count=0,
                min_fit_quorum=max(int(self.min_fit_clients), 1),
            )
            return []

        prev_round = int(server_round - 1)
        raw_prev_verdict = (
            str(self._round_verdicts.get(prev_round, "REJECT")).upper()
            if prev_round >= 1
            else str(self.last_global_verdict).upper()
        )
        prev_verdict = (
            "PROMOTE"
            if raw_prev_verdict == "PROMOTE"
            else ("NONE" if prev_round < 1 and raw_prev_verdict == "NONE" else "REJECT")
        )
        client_instructions = super().configure_evaluate(
            server_round, parameters, client_manager
        )
        for _, eval_ins in client_instructions:
            eval_ins.config["evaluation_phase"] = "canary_stage"
            eval_ins.config["promote_only"] = False
            eval_ins.config["prev_round_global_verdict"] = prev_verdict
            eval_ins.config["prev_round_consensus_round"] = prev_round
            eval_ins.config["gcs_bucket_prefix"] = self.gcs_bucket_prefix
            if self.flwr_run_id:
                eval_ins.config["flwr_run_id"] = self.flwr_run_id
        return client_instructions

    @property
    def global_lora_b_prev(self) -> Optional[List[np.ndarray]]:
        return self.current_global

    @global_lora_b_prev.setter
    def global_lora_b_prev(self, val: Optional[List[np.ndarray]]) -> None:
        self.current_global = val

    def aggregate_fit(
        self,
        server_round: int,
        results: List[Tuple[ClientProxy, FitRes]],
        failures: List[Union[Tuple[ClientProxy, FitRes], BaseException]],
    ) -> Tuple[Optional[Parameters], Dict[str, Scalar]]:
        # S-6 / S-7 fail-closed fit cohort validation:
        # Never aggregate, stage, or promote a partial fit cohort when any client
        # failed/timed out, duplicate store_ids replied, or fewer unique stores
        # (by store_id, not node_id) returned than min_fit_clients.
        min_fit_quorum = max(int(self.min_fit_clients), 1)
        seen_fit_stores: set[str] = set()
        duplicate_fit_sids: List[str] = []
        responded_fit_cids: set[str] = set()
        for client_proxy, fit_res in results:
            pkey = self._proxy_key(client_proxy)
            responded_fit_cids.add(pkey)
            fit_sid = str(
                (fit_res.metrics or {}).get("store_id", client_proxy.cid)
            ).strip() or str(client_proxy.cid)
            self._proxy_to_store[pkey] = fit_sid
            if fit_sid in seen_fit_stores:
                duplicate_fit_sids.append(fit_sid)
            else:
                seen_fit_stores.add(fit_sid)

        dispatched_fit_cids = list(self._fit_dispatched_rounds.get(server_round, []))
        missing_fit_sids: set[str] = set()
        for d_cid in dispatched_fit_cids:
            if d_cid not in responded_fit_cids:
                missing_fit_sids.add(str(self._proxy_to_store.get(d_cid) or d_cid))
        for fail_item in failures:
            if isinstance(fail_item, tuple) and len(fail_item) >= 1:
                f_key = self._proxy_key(fail_item[0])
                f_sid = str(self._proxy_to_store.get(f_key) or f_key)
                if f_sid and f_sid not in seen_fit_stores:
                    missing_fit_sids.add(f_sid)

        stores_returned = sorted(seen_fit_stores)
        stores_missing_fit = sorted(missing_fit_sids - seen_fit_stores)
        fit_cohort_incomplete = (
            not results
            or len(failures) > 0
            or len(seen_fit_stores) < min_fit_quorum
            or len(duplicate_fit_sids) > 0
        )
        if fit_cohort_incomplete:
            fit_reason = (
                f"fit_cohort_incomplete("
                f"min_fit_clients={min_fit_quorum},"
                f" stores_returned={stores_returned},"
                f" stores_missing={stores_missing_fit},"
                f" duplicate_store_ids={sorted(set(duplicate_fit_sids))},"
                f" failures={len(failures)})"
            )
            logger.error(
                "[FitFailClosed] Round %d fit failed closed (%s): refusing to"
                " aggregate or stage candidate; recording round-%d verdict as"
                " REJECT (fit_cohort_incomplete) and keeping previous global"
                " adapter.",
                server_round,
                fit_reason,
                server_round,
            )
            self._record_fit_failed_round(
                server_round,
                status="fit_cohort_incomplete",
                reason=fit_reason,
                stores_returned=stores_returned,
                stores_missing=stores_missing_fit,
                duplicate_store_ids=duplicate_fit_sids,
                failures_count=len(failures),
                min_fit_quorum=min_fit_quorum,
            )
            return (
                None,
                {
                    "verdict": "REJECT",
                    "status": "fit_cohort_incomplete",
                    "fit_cohort_incomplete": 1,
                    "stores_returned": ",".join(stores_returned),
                    "stores_missing": ",".join(stores_missing_fit),
                    "failures": len(failures),
                },
            )
        client_b_lists: List[List[np.ndarray]] = []
        client_norms: List[float] = []
        client_a_hashes: List[str] = []
        round_loss_types: List[str] = []
        total_examples = 0
        weighted_loss_sum = 0.0
        measured_uplink_bytes = 0
        is_multiround_delta = (
            server_round >= 2
            and self.current_global is not None
            and (compute_frobenius_norm(self.current_global) > 1e-06)
        )
        sorted_results = sorted(
            results,
            key=lambda item: str(
                item[1].metrics.get("store_id", item[0].cid)
                if item[1].metrics
                else item[0].cid
            ),
        )
        for client_proxy, fit_res in sorted_results:
            fit_sid = str(
                (fit_res.metrics or {}).get("store_id", client_proxy.cid)
            ).strip() or str(client_proxy.cid)
            self._proxy_to_store[self._proxy_key(client_proxy)] = fit_sid
            measured_uplink_bytes += sum(len(t) for t in fit_res.parameters.tensors)
            arrs = parameters_to_ndarrays(fit_res.parameters)
            norm_before = compute_frobenius_norm(arrs)
            num_ex = max(int(fit_res.num_examples or 1), 1)
            if "train_loss" in fit_res.metrics:
                c_loss = float(fit_res.metrics["train_loss"])
                total_examples += num_ex
                weighted_loss_sum += num_ex * c_loss
            else:
                c_loss = float("nan")
            if "loss_type" in fit_res.metrics and fit_res.metrics["loss_type"]:
                round_loss_types.append(str(fit_res.metrics["loss_type"]))
            if "lora_a_sha256" in fit_res.metrics and fit_res.metrics["lora_a_sha256"]:
                client_a_hashes.append(str(fit_res.metrics["lora_a_sha256"]))
            if (
                not is_multiround_delta
                and self.clipping_norm > 0
                and (norm_before > self.clipping_norm)
            ):
                scale = self.clipping_norm / (norm_before + 1e-12)
                arrs = [a * scale for a in arrs]
                norm_after = compute_frobenius_norm(arrs)
                logger.info(
                    "  SuperNode %s: clipped ||lora_B||_F from %.4f -> %.4f"
                    " (clipping_norm=%.2f)",
                    client_proxy.cid,
                    norm_before,
                    norm_after,
                    self.clipping_norm,
                )
            else:
                norm_after = norm_before
                logger.info(
                    "  SuperNode %s: received lora_B update (||lora_B||_F=%.4f,"
                    " train_loss=%s)",
                    client_proxy.cid,
                    norm_after,
                    f"{c_loss:.4f}" if not math.isnan(c_loss) else "NaN",
                )
            client_b_lists.append(arrs)
            client_norms.append(norm_after)

        if len(set(client_a_hashes)) > 1:
            raise ValueError(
                f"FFA-LoRA subspace mismatch across clients in round {server_round}: "
                f"differing lora_a_sha256 values {client_a_hashes}"
            )
        expected_a_sha256 = client_a_hashes[0] if client_a_hashes else None

        weighted_train_loss = (
            weighted_loss_sum / float(total_examples)
            if total_examples > 0
            else float("nan")
        )
        if (
            is_multiround_delta
            and self.current_global is not None
            and (len(client_b_lists) >= 1)
            and (len(self.current_global) == len(client_b_lists[0]))
        ):
            logger.info(
                "Executing Round %d Per-Round Delta Subspace Residual Projection"
                " (delta_B_i = B_i^(%d) - B_global^(%d), residual_gamma=%.2f) across"
                " %d clients...",
                server_round,
                server_round,
                server_round - 1,
                self.round2_gamma,
                len(client_b_lists),
            )
            prev_global = self.current_global
            delta_norms_sq = [0.0 for _ in client_b_lists]
            delta_lists: List[List[np.ndarray]] = [[] for _ in client_b_lists]
            for layer_idx, b_prev in enumerate(prev_global):
                b_prev_f64 = b_prev.astype(np.float64)
                for c_idx, c_list in enumerate(client_b_lists):
                    delta_c = (
                        c_list[layer_idx].astype(np.float64) - b_prev_f64
                    ).astype(np.float32)
                    delta_norms_sq[c_idx] += float(
                        np.sum(np.square(delta_c.astype(np.float64)))
                    )
                    delta_lists[c_idx].append(delta_c)
            for c_idx, d_sq in enumerate(delta_norms_sq):
                d_norm = float(np.sqrt(d_sq))
                if self.clipping_norm > 0 and d_norm > self.clipping_norm:
                    d_scale = self.clipping_norm / (d_norm + 1e-12)
                    delta_lists[c_idx] = [d * d_scale for d in delta_lists[c_idx]]
                    d_norm = self.clipping_norm
                logger.info(
                    "  Client %d Round-%d Delta Frobenius norm ||delta_B_%d||_F = %.4f",
                    c_idx + 1,
                    server_round,
                    c_idx + 1,
                    d_norm,
                )
            r2_gain_small = (
                self.pre_merge_gain_small
                if (
                    self.round2_gamma >= 0.80
                    or self.pre_merge_gain_small != 1.40
                    or self.pre_merge_gain_large != 1.30
                )
                else None
            )
            r2_gain_large = (
                self.pre_merge_gain_large
                if (
                    self.round2_gamma >= 0.80
                    or self.pre_merge_gain_small != 1.40
                    or self.pre_merge_gain_large != 1.30
                )
                else None
            )
            merged_deltas = [
                ties_merge_tensor(
                    [delta_lists[c][t_idx] for c in range(len(delta_lists))],
                    trim_quantile=self.trim_quantile,
                    scaling_lambda=self.scaling_lambda,
                    residual_gamma=self.round2_gamma,
                    pre_merge_gain_small=r2_gain_small,
                    pre_merge_gain_large=r2_gain_large,
                    energy_balance_target_norm=self.energy_balance_target_norm,
                )
                for t_idx in range(len(prev_global))
            ]
            ndarrays = [
                (
                    b_prev.astype(np.float64)
                    + self.round2_step_size * d_merged.astype(np.float64)
                ).astype(np.float32)
                for b_prev, d_merged in zip(prev_global, merged_deltas)
            ]
            self.current_global = ndarrays
            aggregated_parameters = ndarrays_to_parameters(ndarrays)
            merged_norm = compute_frobenius_norm(ndarrays)
            aggregated_metrics: Dict[str, Scalar] = {
                "aggregation_mode": "subspace_resid",
                "lora_alpha": 64,
                "trim_quantile": self.trim_quantile,
                "scaling_lambda": self.scaling_lambda,
                "residual_gamma": self.round2_gamma,
                "pre_merge_gain_small": self.pre_merge_gain_small,
                "pre_merge_gain_large": self.pre_merge_gain_large,
                "energy_balance_target_norm": self.energy_balance_target_norm,
                "merged_frobenius_norm": merged_norm,
                "weighted_train_loss": weighted_train_loss,
                "max_client_frobenius_norm": (
                    float(max(client_norms)) if client_norms else 0.0
                ),
            }
        elif self.aggregation_mode in ("ties", "ties-merge", "subspace_resid"):
            logger.info(
                "Executing Cross-Subspace Residual Projection / TIES Merge"
                " (lora_alpha=64, trim_quantile=%.2f, scaling_lambda=%.2f,"
                " residual_gamma=%.2f [gains=(%.2fx, %.2fx), target_norm=%.2f])"
                " across %d clients...",
                self.trim_quantile,
                self.scaling_lambda,
                self.residual_gamma,
                self.pre_merge_gain_small,
                self.pre_merge_gain_large,
                self.energy_balance_target_norm,
                len(client_b_lists),
            )
            prev_for_r1 = (
                self.current_global
                if self.current_global is not None
                and len(self.current_global) == len(client_b_lists[0])
                and (compute_frobenius_norm(self.current_global) > 0.0)
                else None
            )
            r1_gain_small = (
                self.pre_merge_gain_small
                if (
                    self.residual_gamma >= 0.80
                    or self.pre_merge_gain_small != 1.40
                    or self.pre_merge_gain_large != 1.30
                )
                else None
            )
            r1_gain_large = (
                self.pre_merge_gain_large
                if (
                    self.residual_gamma >= 0.80
                    or self.pre_merge_gain_small != 1.40
                    or self.pre_merge_gain_large != 1.30
                )
                else None
            )
            ndarrays = ties_merge_lora_b(
                client_b_lists=client_b_lists,
                trim_quantile=self.trim_quantile,
                scaling_lambda=self.scaling_lambda,
                residual_gamma=self.residual_gamma,
                global_prev=prev_for_r1,
                pre_merge_gain_small=r1_gain_small,
                pre_merge_gain_large=r1_gain_large,
                energy_balance_target_norm=self.energy_balance_target_norm,
            )
            self.current_global = ndarrays
            aggregated_parameters = ndarrays_to_parameters(ndarrays)
            merged_norm = compute_frobenius_norm(ndarrays)
            aggregated_metrics = {
                "aggregation_mode": "ties",
                "lora_alpha": 64,
                "trim_quantile": self.trim_quantile,
                "scaling_lambda": self.scaling_lambda,
                "residual_gamma": self.residual_gamma,
                "pre_merge_gain_small": self.pre_merge_gain_small,
                "pre_merge_gain_large": self.pre_merge_gain_large,
                "energy_balance_target_norm": self.energy_balance_target_norm,
                "merged_frobenius_norm": merged_norm,
                "weighted_train_loss": weighted_train_loss,
                "max_client_frobenius_norm": (
                    float(max(client_norms)) if client_norms else 0.0
                ),
            }
        else:
            logger.info(
                "Executing legacy FedAvg aggregation (aggregation_mode='%s',"
                " lora_alpha=128)...",
                self.aggregation_mode,
            )
            aggregated_parameters, aggregated_metrics = super().aggregate_fit(
                server_round, results, failures
            )
            if aggregated_parameters is not None:
                ndarrays = parameters_to_ndarrays(aggregated_parameters)
                self.current_global = ndarrays
                merged_norm = compute_frobenius_norm(ndarrays)
                aggregated_metrics["aggregation_mode"] = self.aggregation_mode
                aggregated_metrics["lora_alpha"] = 128
                aggregated_metrics["merged_frobenius_norm"] = merged_norm
                aggregated_metrics["weighted_train_loss"] = weighted_train_loss
            else:
                ndarrays = []
                merged_norm = 0.0

        if aggregated_parameters is not None and ndarrays:
            measured_downlink_bytes = sum(
                len(t) for t in aggregated_parameters.tensors
            ) * len(results)
            effective_loss_type = (
                round_loss_types[0]
                if round_loss_types
                else ("ce_only" if server_round == 1 else "kl_prox_total")
            )
            comm_rec = self.comm_tracker.record_round(
                server_round=server_round,
                arrays=ndarrays,
                num_clients=len(results),
                weighted_train_loss=weighted_train_loss,
                uplink_payload_bytes=measured_uplink_bytes,
                downlink_payload_bytes=measured_downlink_bytes,
                loss_type=effective_loss_type,
            )
            cand_ckpt_dir = f"/tmp/checkpoints/candidate/round-{server_round}"
            os.makedirs(cand_ckpt_dir, exist_ok=True)
            npz_primary = os.path.join(cand_ckpt_dir, "lora_b_aggregated.npz")
            npz_alias = os.path.join(cand_ckpt_dir, f"round-{server_round}-lora_b.npz")
            metadata_path = os.path.join(cand_ckpt_dir, "metadata.json")
            tensor_dict = {f"lora_b_{i}": arr for i, arr in enumerate(ndarrays)}
            np.savez(npz_primary, **tensor_dict)
            shutil.copyfile(npz_primary, npz_alias)
            effective_alpha = (
                64
                if self.aggregation_mode in ("ties", "ties-merge", "subspace_resid")
                else 128
            )
            safetensors_path: Optional[str] = None
            adapter_cfg_path: Optional[str] = None
            st_sha256 = ""
            try:
                safetensors_path, adapter_cfg_path = export_server_peft_adapter(
                    ndarrays=ndarrays,
                    out_dir=cand_ckpt_dir,
                    lora_alpha=effective_alpha,
                    gcs_template_prefix=f"{self.gcs_bucket_prefix}/round-0",
                    expected_lora_a_sha256=expected_a_sha256,
                )
                st_sha256 = hashlib.sha256(
                    open(safetensors_path, "rb").read()
                ).hexdigest()
            except Exception as exc:
                logger.warning(
                    "Round %d candidate PEFT safetensors export deferred/failed (%s)",
                    server_round,
                    exc,
                )
            loss_json = (
                round(weighted_train_loss, 6)
                if not math.isnan(weighted_train_loss)
                else None
            )
            metadata = {
                "flwr_run_id": self.flwr_run_id,
                "aggregation_session_id": self.aggregation_session_id,
                "run_id": self.run_id,
                "server_round": server_round,
                "round": server_round,
                "aggregation_mode": (
                    self.aggregation_mode
                    if server_round == 1
                    else "subspace_resid_delta"
                ),
                "lora_alpha": effective_alpha,
                "trim_quantile": self.trim_quantile,
                "scaling_lambda": self.scaling_lambda,
                "residual_gamma": (
                    self.residual_gamma if server_round == 1 else self.round2_gamma
                ),
                "payload_bytes": comm_rec["payload_bytes"],
                "raw_fp32_payload_bytes": comm_rec["raw_fp32_payload_bytes"],
                "uplink_payload_bytes": comm_rec["uplink_payload_bytes"],
                "downlink_payload_bytes": comm_rec["downlink_payload_bytes"],
                "total_round_wire_bytes": comm_rec["total_round_wire_bytes"],
                "communication_telemetry": {
                    "per_client_uplink_bytes": comm_rec["per_client_uplink_bytes"],
                    "uplink_payload_bytes": comm_rec["uplink_payload_bytes"],
                    "downlink_payload_bytes": comm_rec["downlink_payload_bytes"],
                    "total_round_wire_bytes": comm_rec["total_round_wire_bytes"],
                    "raw_fp32_payload_bytes": comm_rec["raw_fp32_payload_bytes"],
                    "raw_fp32_mb": comm_rec["raw_fp32_mb"],
                    "round_mb": comm_rec["round_mb"],
                    "per_round": self.comm_tracker.history,
                },
                "weighted_train_loss": loss_json,
                "loss_type": effective_loss_type,
                "loss_history": self.comm_tracker.loss_history,
                "client_frobenius_norms": client_norms,
                "merged_frobenius_norm": merged_norm,
                "lora_a_sha256": expected_a_sha256,
                "adapter_safetensors_sha256": st_sha256,
                "global_adapter_gcs_uri": self.global_adapter_gcs_prefix,
                "num_clients": len(results),
                "min_fit_clients": self.min_fit_clients,
                "num_tensors": len(ndarrays),
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "status": "staged_candidate_awaiting_canary",
            }
            with open(metadata_path, "w", encoding="utf-8") as f:
                json.dump(metadata, f, indent=2)

            gcs_cand_prefix = f"{self.gcs_bucket_prefix}/candidate/round-{server_round}"
            try:
                upload_file_to_gcs(
                    npz_primary, f"{gcs_cand_prefix}/lora_b_aggregated.npz"
                )
                upload_file_to_gcs(metadata_path, f"{gcs_cand_prefix}/metadata.json")
                if safetensors_path and adapter_cfg_path:
                    upload_file_to_gcs(
                        safetensors_path,
                        f"{gcs_cand_prefix}/adapter_model.safetensors",
                    )
                    upload_file_to_gcs(
                        adapter_cfg_path, f"{gcs_cand_prefix}/adapter_config.json"
                    )
            except Exception as e:
                logger.warning(
                    "Could not stage candidate round %d to %s: %s",
                    server_round,
                    gcs_cand_prefix,
                    e,
                )

            self._pending_round_artifacts[server_round] = {
                "cand_ckpt_dir": cand_ckpt_dir,
                "npz_primary": npz_primary,
                "npz_alias": npz_alias,
                "safetensors_path": safetensors_path,
                "adapter_cfg_path": adapter_cfg_path,
                "metadata_path": metadata_path,
                "metadata": metadata,
            }
            logger.info(
                "Round %d %s aggregation staged at %s (%d/%d clients,"
                " ||B_merged||_F=%.4f, loss=%s [%s]). Awaiting aggregate_evaluate"
                " canary gate before publishing to round-%d/ and latest pointer.",
                server_round,
                (
                    self.aggregation_mode.upper()
                    if server_round == 1
                    else "SUBSPACE_RESID_DELTA"
                ),
                gcs_cand_prefix,
                len(results),
                self.min_fit_clients,
                merged_norm,
                (
                    f"{weighted_train_loss:.4f}"
                    if not math.isnan(weighted_train_loss)
                    else "NaN"
                ),
                effective_loss_type,
                server_round,
            )
            try:
                safe_loss = (
                    float(weighted_train_loss)
                    if not math.isnan(weighted_train_loss)
                    else 0.0
                )
                _obs.update_metrics_state(
                    updates={
                        "current_round": int(server_round),
                        "worker_active": {"aggregate": 0},
                        "round_loss": {
                            "kl_prox_total": safe_loss,
                            "sft_ce": safe_loss,
                        },
                        "lora_b_frobenius_norm": {"global_merged": float(merged_norm)},
                        "payload_bytes": {
                            "uplink_fit": int(comm_rec["uplink_payload_bytes"]),
                            "downlink_eval": int(comm_rec["downlink_payload_bytes"]),
                        },
                    },
                    store_id="global",
                    cluster_name=None,
                )
                _obs.emit_cloud_log(
                    event_type="SERVER_AGGREGATE_FIT_COMPLETE",
                    message=(
                        f"SuperLink aggregated Round {server_round} across {len(results)} stores "
                        f"(||B_merged||_F={float(merged_norm):.4f}, loss={safe_loss:.4f})"
                    ),
                    severity="INFO",
                    component="flwr-superlink",
                    server_round=int(server_round),
                    store_id="global",
                    cluster_name=None,
                    scope="global_merged",
                    metrics={
                        "weighted_train_loss": safe_loss,
                        "lora_b_frobenius_norm": float(merged_norm),
                        "uplink_payload_bytes": int(comm_rec["uplink_payload_bytes"]),
                        "downlink_payload_bytes": int(
                            comm_rec["downlink_payload_bytes"]
                        ),
                        "num_clients": len(results),
                    },
                )
            except Exception as exc:
                logger.debug("Telemetry emission in aggregate_fit() skipped: %s", exc)
        return (aggregated_parameters, aggregated_metrics)

    def aggregate_evaluate(
        self,
        server_round: int,
        results: List[Tuple[ClientProxy, EvaluateRes]],
        failures: List[Union[Tuple[ClientProxy, EvaluateRes], BaseException]],
    ) -> Tuple[Optional[float], Dict[str, Scalar]]:
        if self.is_promotion_commit_round(server_round):
            target_round = int(self.num_training_rounds or max(server_round - 1, 1))
            round_verdict = str(
                self._round_verdicts.get(target_round, "REJECT")
            ).upper()
            commit_verdict = "PROMOTE" if round_verdict == "PROMOTE" else "REJECT"
            round_passed, _ = self._round_stores.get(target_round, ([], []))
            expected_stores = set(round_passed)
            passed_cid_map = self._round_passed_cids.get(target_round, {})
            dispatched_cid_map = self._dispatched_commit_cids.get(target_round, {})
            promote_was_dispatched = self._commit_promote_dispatched.get(
                target_round, commit_verdict == "PROMOTE"
            )
            dispatched_stores = (
                set(dispatched_cid_map.values())
                if dispatched_cid_map
                else (set(expected_stores) if promote_was_dispatched else set())
            )

            responded_stores: List[str] = []
            seen_commit_sids: set[str] = set()
            duplicate_commit_sids: List[str] = []
            confirmed_promote_stores: List[str] = []
            rejected_commit_stores: List[str] = []
            for client_proxy, eval_res in results:
                m = eval_res.metrics or {}
                sid = str(m.get("store_id", client_proxy.cid)).strip() or str(
                    client_proxy.cid
                )
                self._proxy_to_store[self._proxy_key(client_proxy)] = sid
                c_verdict = str(m.get("consensus_verdict", "UNKNOWN")).upper()
                c_status = str(m.get("status", "unknown"))
                responded_stores.append(sid)
                if sid in seen_commit_sids:
                    duplicate_commit_sids.append(sid)
                else:
                    seen_commit_sids.add(sid)
                if c_verdict == "PROMOTE":
                    confirmed_promote_stores.append(sid)
                else:
                    rejected_commit_stores.append(sid)
                logger.info(
                    "  [ConsensusCommit] SuperNode %s confirmed round %d"
                    " (verdict=%s, status=%s)",
                    sid,
                    target_round,
                    c_verdict,
                    c_status,
                )

            # Flower 1.36 compat surfaces dropped/timed-out clients as bare
            # exceptions (no proxy); non-OK EvaluateRes tuples carry a proxy.
            # Unconfirmed stores are derived directly from dispatched_stores minus
            # responded_stores, plus any tuple-attributed failure store IDs.
            tuple_failure_sids: set[str] = set()
            for fail_item in failures:
                if isinstance(fail_item, tuple) and len(fail_item) >= 1:
                    f_key = self._proxy_key(fail_item[0])
                    f_sid = (
                        self._proxy_to_store.get(f_key)
                        or passed_cid_map.get(f_key)
                        or f_key
                    )
                    if f_sid:
                        tuple_failure_sids.add(str(f_sid))

            responded_set = set(responded_stores)
            committed_stores = sorted(set(confirmed_promote_stores))
            rejected_stores = sorted(set(rejected_commit_stores))
            unexpected_committed_stores = sorted(
                set(confirmed_promote_stores) - expected_stores
            )
            if promote_was_dispatched:
                unconfirmed_stores = sorted(
                    (dispatched_stores - responded_set)
                    | (tuple_failure_sids - responded_set)
                )
                missing_stores: List[str] = []
            else:
                unconfirmed_stores = []
                missing_stores = sorted(expected_stores - responded_set)
            expected_stores_sorted = sorted(expected_stores)

            committed_all = (
                commit_verdict == "PROMOTE"
                and self._last_promoted_round == target_round
                and len(failures) == 0
                and len(duplicate_commit_sids) == 0
                and len(expected_stores) >= max(int(self.min_evaluate_clients), 1)
                and set(committed_stores) == expected_stores
                and len(rejected_commit_stores) == 0
            )
            commit_indeterminate = (
                not committed_all
                and commit_verdict == "PROMOTE"
                and (
                    len(unconfirmed_stores) > 0
                    or (promote_was_dispatched and len(failures) > 0)
                )
            )
            partial_commit = (
                not committed_all
                and not commit_indeterminate
                and commit_verdict == "PROMOTE"
                and len(committed_stores) > 0
            )
            duplicate_committed_stores = sorted(set(duplicate_commit_sids))
            unexpected_commit = (
                partial_commit
                and len(expected_stores) > 0
                and expected_stores.issubset(set(committed_stores))
                and (
                    len(unexpected_committed_stores) > 0
                    or len(duplicate_committed_stores) > 0
                    or len(rejected_commit_stores) > 0
                )
            )

            if not committed_all:
                if commit_indeterminate:
                    final_verdict = "COMMIT_INDETERMINATE"
                    commit_status_str = "commit_indeterminate"
                elif unexpected_commit:
                    final_verdict = "PARTIAL_COMMIT"
                    commit_status_str = "unexpected_commit"
                elif partial_commit:
                    final_verdict = "PARTIAL_COMMIT"
                    commit_status_str = "partial_commit"
                else:
                    final_verdict = "REJECT"
                    commit_status_str = (
                        "commit_failed_rejected"
                        if commit_verdict == "PROMOTE"
                        else (
                            str(
                                self._fit_failed_rounds[target_round].get(
                                    "status", "fit_cohort_incomplete"
                                )
                            )
                            if target_round in self._fit_failed_rounds
                            else "rejected"
                        )
                    )
                self._round_verdicts[target_round] = final_verdict
                self.last_global_verdict = final_verdict
                if self._last_promoted_round == target_round:
                    self._last_promoted_round = int(self._prev_promoted_round)
                    if self._prev_promoted_global is not None:
                        self._last_promoted_global = [
                            a.copy() for a in self._prev_promoted_global
                        ]
                        self.current_global = [
                            a.copy() for a in self._prev_promoted_global
                        ]
                if commit_verdict == "PROMOTE":
                    commit_reason = (
                        f"{commit_status_str}("
                        f"expected={expected_stores_sorted},"
                        f" committed={committed_stores},"
                        f" rejected={rejected_stores},"
                        f" unconfirmed={unconfirmed_stores},"
                        f" missing={missing_stores},"
                        f" unexpected={unexpected_committed_stores},"
                        f" duplicates={duplicate_committed_stores},"
                        f" rpc_failures={len(failures)},"
                        f" last_promoted_round={self._last_promoted_round})"
                    )
                    if commit_indeterminate:
                        logger.error(
                            "[ConsensusCommit] COMMIT_INDETERMINATE for round %d:"
                            " %d edges confirmed (%s), %d unconfirmed (%s),"
                            " rejected=%s (%s). Unconfirmed edges may have"
                            " hot-swapped before reply loss/timeout; recording"
                            " round-%d/ as commit_indeterminate and keeping"
                            " promoted/ on the previous adapter.",
                            target_round,
                            len(committed_stores),
                            committed_stores,
                            len(unconfirmed_stores),
                            unconfirmed_stores,
                            rejected_stores,
                            commit_reason,
                            target_round,
                        )
                    elif unexpected_commit:
                        logger.error(
                            "[ConsensusCommit] UNEXPECTED_COMMIT anomaly for round"
                            " %d (verdict=PARTIAL_COMMIT, status=unexpected_commit):"
                            " all expected stores %s confirmed PROMOTE, but"
                            " unexpected/duplicate replies arrived"
                            " (unexpected_committed_stores=%s,"
                            " duplicate_committed_stores=%s, rejected_stores=%s,"
                            " %s). Recording round-%d/ as unexpected_commit and"
                            " keeping promoted/ on the previous adapter.",
                            target_round,
                            expected_stores_sorted,
                            unexpected_committed_stores,
                            duplicate_committed_stores,
                            rejected_stores,
                            commit_reason,
                            target_round,
                        )
                    elif partial_commit:
                        logger.error(
                            "[ConsensusCommit] PARTIAL_COMMIT for round %d:"
                            " %d edges confirmed (%s) are serving the new adapter"
                            " while rejected_stores=%s (%s). Recording round-%d/"
                            " as partial_commit and keeping promoted/ on the"
                            " previous adapter.",
                            target_round,
                            len(committed_stores),
                            committed_stores,
                            rejected_stores,
                            commit_reason,
                            target_round,
                        )
                    else:
                        logger.error(
                            "[ConsensusCommit] Promotion commit rejected for round"
                            " %d (0 edges confirmed, 0 unconfirmed,"
                            " rejected_stores=%s, pre_dispatch_missing=%s): %s."
                            " Revoking round-%d/ artifacts to REJECT.",
                            target_round,
                            rejected_stores,
                            missing_stores,
                            commit_reason,
                            target_round,
                        )
                    # Best-effort update round-<target>/ metadata + canary FIRST,
                    # then consensus_verdict.json LAST (strict verdict-last order).
                    pending_target = self._pending_round_artifacts.get(target_round)
                    v_ctx_target = self._round_verdict_context.get(target_round)
                    gcs_target_prefix = (
                        str(v_ctx_target["gcs_round_prefix"])
                        if v_ctx_target is not None
                        else f"{self.gcs_bucket_prefix}/round-{target_round}"
                    )
                    if pending_target is not None:
                        pending_target["metadata"]["status"] = commit_status_str
                        pending_target["metadata"]["canary_verdict"] = final_verdict
                        pending_target["metadata"]["commit_status"] = commit_status_str
                        pending_target["metadata"]["committed_stores"] = list(
                            committed_stores
                        )
                        pending_target["metadata"]["rejected_stores"] = list(
                            rejected_stores
                        )
                        pending_target["metadata"]["unconfirmed_stores"] = list(
                            unconfirmed_stores
                        )
                        if missing_stores:
                            pending_target["metadata"]["missing_stores"] = list(
                                missing_stores
                            )
                        else:
                            pending_target["metadata"].pop("missing_stores", None)
                        pending_target["metadata"].pop("failed_stores", None)
                        pending_target["metadata"]["expected_stores"] = list(
                            expected_stores_sorted
                        )
                        pending_target["metadata"]["unexpected_committed_stores"] = (
                            list(unexpected_committed_stores)
                        )
                        if duplicate_committed_stores:
                            pending_target["metadata"]["duplicate_committed_stores"] = (
                                list(duplicate_committed_stores)
                            )
                        else:
                            pending_target["metadata"].pop(
                                "duplicate_committed_stores", None
                            )
                        pending_target["metadata"]["promoted_aliases_updated"] = False
                        if commit_indeterminate:
                            pending_target["metadata"][
                                "commit_indeterminate_reason"
                            ] = commit_reason
                        elif unexpected_commit:
                            pending_target["metadata"][
                                "unexpected_commit_reason"
                            ] = commit_reason
                        elif partial_commit:
                            pending_target["metadata"][
                                "partial_commit_reason"
                            ] = commit_reason
                        else:
                            pending_target["metadata"][
                                "commit_reject_reason"
                            ] = commit_reason
                        with open(
                            pending_target["metadata_path"], "w", encoding="utf-8"
                        ) as f_meta:
                            json.dump(pending_target["metadata"], f_meta, indent=2)
                        try:
                            upload_file_to_gcs(
                                pending_target["metadata_path"],
                                f"{gcs_target_prefix}/metadata.json",
                            )
                        except Exception as rb_exc:
                            logger.warning(
                                "Best-effort %s metadata overwrite"
                                " failed for %s/metadata.json: %s",
                                commit_status_str,
                                gcs_target_prefix,
                                rb_exc,
                            )
                    if v_ctx_target is not None:
                        target_canary_path = str(v_ctx_target["canary_path"])
                        target_consensus_path = str(v_ctx_target["consensus_path"])
                        self._write_local_verdict_files(
                            canary_path=target_canary_path,
                            consensus_path=target_consensus_path,
                            server_round=target_round,
                            verdict_str=final_verdict,
                            passed_bool=False,
                            stores_passed=list(v_ctx_target["stores_passed"]),
                            stores_rejected=list(v_ctx_target["stores_rejected"]),
                            duplicate_store_ids=list(
                                v_ctx_target["duplicate_store_ids"]
                            ),
                            canary_records=list(v_ctx_target["canary_records"]),
                            num_stores_evaluated=int(
                                v_ctx_target["num_stores_evaluated"]
                            ),
                            err_msg=commit_reason,
                            commit_status=commit_status_str,
                            committed_stores=committed_stores,
                            rejected_stores=rejected_stores,
                            unconfirmed_stores=unconfirmed_stores,
                            missing_stores=missing_stores if missing_stores else None,
                            expected_stores=expected_stores_sorted,
                            unexpected_committed_stores=unexpected_committed_stores,
                            duplicate_committed_stores=(
                                duplicate_committed_stores
                                if duplicate_committed_stores
                                else None
                            ),
                            promoted_aliases_updated=False,
                        )
                        if target_canary_path:
                            try:
                                upload_file_to_gcs(
                                    target_canary_path,
                                    f"{gcs_target_prefix}/canary.json",
                                )
                            except Exception as rb_exc:
                                logger.warning(
                                    "Best-effort %s canary overwrite"
                                    " failed for %s/canary.json: %s",
                                    commit_status_str,
                                    gcs_target_prefix,
                                    rb_exc,
                                )
                        if target_consensus_path:
                            try:
                                upload_file_to_gcs(
                                    target_consensus_path,
                                    f"{gcs_target_prefix}/consensus_verdict.json",
                                )
                            except Exception as rb_exc:
                                logger.warning(
                                    "Best-effort %s consensus_verdict"
                                    " overwrite failed for"
                                    " %s/consensus_verdict.json: %s",
                                    commit_status_str,
                                    gcs_target_prefix,
                                    rb_exc,
                                )
            else:
                final_verdict = "PROMOTE"
                commit_status_str = "committed"

            alias_publish_status = "skipped"
            alias_publish_error = ""
            alias_publish_attempts = 0
            if committed_all:
                pub_ok, pub_err, pub_attempts = self._publish_promoted_aliases(
                    target_round
                )
                alias_publish_attempts = pub_attempts
                if pub_ok:
                    alias_publish_status = "published"
                else:
                    # Edge clusters have already committed and hot-swapped this round.
                    # Keep the fleet round record PROMOTE (promotion_committed=1) and
                    # surface alias sync failure separately for operator re-sync.
                    alias_publish_status = "failed"
                    alias_publish_error = pub_err
                    logger.error(
                        "[ConsensusCommit] Edge clusters committed round %d"
                        " (verdict=PROMOTE, promotion_committed=1), but GCS alias"
                        " publication failed after %d attempt(s): %s. Re-sync"
                        " promoted/ and %s/ from %s/round-%d/.",
                        target_round,
                        pub_attempts,
                        pub_err,
                        self.global_adapter_gcs_prefix,
                        self.gcs_bucket_prefix,
                        target_round,
                    )
            try:
                commit_obs_updates: Dict[str, Any] = {
                    "current_round": int(target_round),
                    "worker_active": {"aggregate": 0},
                    "canary_promotions_delta": {final_verdict: 1},
                }
                if alias_publish_status == "failed":
                    commit_obs_updates["alias_publish_failures_delta"] = 1
                if partial_commit:
                    commit_obs_updates["partial_commits_delta"] = 1
                if commit_indeterminate:
                    commit_obs_updates["indeterminate_commits_delta"] = 1
                _obs.update_metrics_state(
                    updates=commit_obs_updates,
                    store_id="global",
                    cluster_name=None,
                )
                if commit_indeterminate:
                    _obs.emit_cloud_log(
                        event_type="PROMOTE_COMMIT_INDETERMINATE",
                        message=(
                            f"SuperLink Round {target_round} promote_commit ended"
                            f" in COMMIT_INDETERMINATE: {len(committed_stores)}"
                            f" edges confirmed ({committed_stores}),"
                            f" {len(unconfirmed_stores)} unconfirmed"
                            f" ({unconfirmed_stores}), rejected={rejected_stores};"
                            " unconfirmed edges may have hot-swapped; promoted/"
                            " kept on previous adapter."
                        ),
                        severity="ERROR",
                        component="flwr-superlink",
                        server_round=int(target_round),
                        store_id="global",
                        cluster_name=None,
                        scope="fleet-consensus",
                        metrics={
                            "promotion_committed": 0,
                            "commit_indeterminate": 1,
                            "partial_commit": 0,
                            "promoted_aliases_updated": 0,
                            "committed_stores": committed_stores,
                            "rejected_stores": rejected_stores,
                            "unconfirmed_stores": unconfirmed_stores,
                            "expected_stores": expected_stores_sorted,
                            "unexpected_committed_stores": unexpected_committed_stores,
                            "failures": len(failures),
                        },
                        extra_labels={
                            "commit_status": "commit_indeterminate",
                            "committed_stores": ",".join(committed_stores),
                            "rejected_stores": ",".join(rejected_stores),
                            "unconfirmed_stores": ",".join(unconfirmed_stores),
                        },
                    )
                if partial_commit:
                    _obs.emit_cloud_log(
                        event_type="PROMOTE_PARTIAL_COMMIT",
                        message=(
                            f"SuperLink Round {target_round} promote_commit ended"
                            f" in PARTIAL_COMMIT (status={commit_status_str}):"
                            f" {len(committed_stores)} edges confirmed"
                            f" ({committed_stores}),"
                            f" unexpected_committed_stores={unexpected_committed_stores},"
                            f" duplicate_committed_stores={duplicate_committed_stores},"
                            f" rejected_stores={rejected_stores}; promoted/ kept"
                            " on previous adapter."
                        ),
                        severity="ERROR",
                        component="flwr-superlink",
                        server_round=int(target_round),
                        store_id="global",
                        cluster_name=None,
                        scope="fleet-consensus",
                        metrics={
                            "promotion_committed": 0,
                            "partial_commit": 1,
                            "unexpected_commit": 1 if unexpected_commit else 0,
                            "commit_indeterminate": 0,
                            "promoted_aliases_updated": 0,
                            "committed_stores": committed_stores,
                            "rejected_stores": rejected_stores,
                            "unconfirmed_stores": unconfirmed_stores,
                            "expected_stores": expected_stores_sorted,
                            "unexpected_committed_stores": unexpected_committed_stores,
                            "duplicate_committed_stores": duplicate_committed_stores,
                            "failures": len(failures),
                        },
                        extra_labels={
                            "commit_status": commit_status_str,
                            "committed_stores": ",".join(committed_stores),
                            "rejected_stores": ",".join(rejected_stores),
                            "unexpected_committed_stores": ",".join(
                                unexpected_committed_stores
                            ),
                        },
                    )
                if alias_publish_status == "failed":
                    _obs.emit_cloud_log(
                        event_type="ALIAS_PUBLISH_FAILED",
                        message=(
                            f"Edge clusters committed Round {target_round} (PROMOTE), "
                            f"but GCS alias publication failed after"
                            f" {alias_publish_attempts} attempt(s): {alias_publish_error}"
                        ),
                        severity="ERROR",
                        component="flwr-superlink",
                        server_round=int(target_round),
                        store_id="global",
                        cluster_name=None,
                        scope="fleet-consensus",
                        metrics={
                            "promotion_committed": 1,
                            "alias_publish_attempts": int(alias_publish_attempts),
                            "stores_confirmed": len(committed_stores),
                        },
                    )
                _obs.emit_cloud_log(
                    event_type="SERVER_PROMOTE_COMMIT_COMPLETE",
                    message=(
                        f"SuperLink Round {target_round} promote_commit"
                        f" verdict={final_verdict}"
                        f" (promotion_committed={1 if committed_all else 0},"
                        f" partial_commit={1 if partial_commit else 0},"
                        f" commit_indeterminate={1 if commit_indeterminate else 0},"
                        f" committed_stores={committed_stores},"
                        f" rejected_stores={rejected_stores},"
                        f" unconfirmed_stores={unconfirmed_stores},"
                        f" alias_publish_status={alias_publish_status})"
                    ),
                    severity=(
                        "INFO"
                        if committed_all
                        else (
                            "ERROR"
                            if (partial_commit or commit_indeterminate)
                            else "WARNING"
                        )
                    ),
                    component="flwr-superlink",
                    server_round=int(target_round),
                    store_id="global",
                    cluster_name=None,
                    scope="fleet-consensus",
                    metrics={
                        "promotion_committed": 1 if committed_all else 0,
                        "partial_commit": 1 if partial_commit else 0,
                        "commit_indeterminate": 1 if commit_indeterminate else 0,
                        "stores_confirmed": len(committed_stores),
                        "unconfirmed_count": len(unconfirmed_stores),
                        "failures": len(failures),
                    },
                )
            except Exception as obs_exc:
                logger.debug(
                    "Commit telemetry emission skipped: %s",
                    obs_exc,
                )
            ret_metrics: Dict[str, Scalar] = {
                "verdict": final_verdict,
                "commit_status": commit_status_str,
                "evaluation_phase": "promote_commit",
                "target_round": target_round,
                "promotion_committed": 1 if committed_all else 0,
                "partial_commit": 1 if partial_commit else 0,
                "unexpected_commit": 1 if unexpected_commit else 0,
                "commit_indeterminate": 1 if commit_indeterminate else 0,
                "stores_confirmed": len(committed_stores),
                "committed_stores": ",".join(committed_stores),
                "rejected_stores": ",".join(rejected_stores),
                "unconfirmed_stores": ",".join(unconfirmed_stores),
                "unexpected_committed_stores": ",".join(unexpected_committed_stores),
                "duplicate_committed_stores": ",".join(duplicate_committed_stores),
                "failures": len(failures),
                "alias_publish_status": alias_publish_status,
                "alias_publish_attempts": int(alias_publish_attempts),
            }
            if alias_publish_error:
                ret_metrics["alias_publish_error"] = alias_publish_error
            return (
                0.0 if committed_all else 1.0,
                ret_metrics,
            )
        loss_aggregated, metrics_aggregated = super().aggregate_evaluate(
            server_round, results, failures
        )
        canary_records = []
        seen_store_ids: set[str] = set()
        duplicate_store_ids: List[str] = []
        passed_cids: Dict[str, str] = {}
        client_faithfulness_scores: List[float] = []
        min_quorum = max(int(self.min_evaluate_clients), 1)
        all_passed = len(failures) == 0
        for client_proxy, eval_res in results:
            m = eval_res.metrics or {}
            raw_c_pass = m.get("canary_pass", m.get("canary_passed", 0))
            if isinstance(raw_c_pass, bool):
                c_pass = 1 if raw_c_pass else 0
            elif isinstance(raw_c_pass, int):
                c_pass = raw_c_pass
            elif isinstance(raw_c_pass, float):
                c_pass = int(raw_c_pass) if raw_c_pass.is_integer() else 0
            else:
                try:
                    c_pass = int(str(raw_c_pass).strip())
                except (TypeError, ValueError):
                    c_pass = 0
            sid = str(m.get("store_id", client_proxy.cid)).strip() or str(
                client_proxy.cid
            )
            pkey = self._proxy_key(client_proxy)
            self._proxy_to_store[pkey] = sid
            if sid in seen_store_ids:
                duplicate_store_ids.append(sid)
                all_passed = False
            else:
                seen_store_ids.add(sid)
                if c_pass == 1 and pkey:
                    passed_cids[pkey] = sid
            if c_pass != 1:
                all_passed = False
            raw_faith = m.get("faithfulness_score", m.get("mean_faithfulness", 0.0))
            try:
                faith_val = float(raw_faith)
            except (TypeError, ValueError):
                faith_val = 0.0
            if faith_val > 0.0:
                client_faithfulness_scores.append(faith_val)
            rec = {
                "cid": str(client_proxy.cid),
                "store_id": sid,
                "canary_pass": c_pass,
                "passed_count": int(m.get("passed_count", 0)),
                "evaluated_count": int(m.get("evaluated_count", 0)),
                "pass1_passed_count": int(m.get("pass1_passed_count", 0)),
                "pass2_passed_count": int(m.get("pass2_passed_count", 0)),
                "faithfulness_score": round(faith_val, 4),
                "canary_eval_duration_sec": float(
                    m.get("canary_eval_duration_sec", 0.0)
                ),
                "fact_recall": float(m.get("fact_recall", 0.0)),
                "abstain_rate": float(m.get("abstain_rate", 0.0)),
                "general_ok": float(m.get("general_ok", 0.0)),
                "status": str(m.get("status", "unknown")),
            }
            canary_records.append(rec)
            logger.info(
                "  SuperNode %s Canary Gate: canary_pass=%d (%d/%d,"
                " pass1=%d, pass2=%d, faithfulness=%.2f, duration=%.2fs),"
                " fact_recall=%.2f, abstain_rate=%.2f, general_ok=%.2f (%s)",
                rec["store_id"],
                rec["canary_pass"],
                rec["passed_count"],
                rec["evaluated_count"],
                rec["pass1_passed_count"],
                rec["pass2_passed_count"],
                rec["faithfulness_score"],
                rec["canary_eval_duration_sec"],
                rec["fact_recall"],
                rec["abstain_rate"],
                rec["general_ok"],
                rec["status"],
            )

        stores_passed = sorted(
            {rec["store_id"] for rec in canary_records if rec["canary_pass"] == 1}
        )
        stores_rejected = sorted(
            {rec["store_id"] for rec in canary_records if rec["canary_pass"] != 1}
        )
        if duplicate_store_ids:
            logger.error(
                "Round %d Canary Gate REJECTED: duplicate store_id(s) detected: %s",
                server_round,
                duplicate_store_ids,
            )
            all_passed = False
        if len(seen_store_ids) < min_quorum or len(stores_passed) < min_quorum:
            all_passed = False

        ckpt_dir = f"/tmp/checkpoints/round-{server_round}"
        os.makedirs(ckpt_dir, exist_ok=True)
        canary_path = os.path.join(ckpt_dir, "canary.json")
        consensus_path = os.path.join(ckpt_dir, "consensus_verdict.json")
        gcs_round_prefix = f"{self.gcs_bucket_prefix}/round-{server_round}"
        gcs_promoted_prefix = f"{self.gcs_bucket_prefix}/promoted"
        pending = self._pending_round_artifacts.get(server_round)
        publish_error = ""
        # S-6 / S-7 defense-in-depth: never allow canary aggregate_evaluate to
        # promote a round whose fit failed closed or staged no candidate artifact.
        if server_round in self._fit_failed_rounds:
            all_passed = False
            publish_error = str(
                self._fit_failed_rounds[server_round].get(
                    "reason", "fit_cohort_incomplete"
                )
            )
            logger.error(
                "Round %d Canary Gate forced REJECT (fit failed closed: %s).",
                server_round,
                publish_error,
            )
        elif server_round in self._fit_dispatched_rounds and pending is None:
            all_passed = False
            publish_error = "no_candidate_staged"
            logger.error(
                "Round %d Canary Gate forced REJECT (no_candidate_staged: fit"
                " completed without staging a candidate adapter).",
                server_round,
            )
        # In server-driven commit mode (num_training_rounds is set), defer
        # GCS promoted/ and adapters/global/v1.0-federated/ publication until
        # the final promote_commit round confirms all edge stores committed.
        defer_promoted_aliases = self.num_training_rounds is not None

        # Fail-closed publication order:
        #   0. Pre-write a PENDING marker to consensus_verdict.json on every
        #      target prefix BEFORE writing any new weights so a pre-populated
        #      bucket never holds new weights next to a prior run's PROMOTE.
        #   1. Upload ALL weights, configs, metadata, and canary.json.
        #   2. Upload PROMOTE consensus_verdict.json LAST.
        pending_marker_path = os.path.join(ckpt_dir, "pending_publish_marker.json")
        touched_prefixes: List[str] = []
        uploaded_metadata_uris: List[str] = []
        uploaded_canary_uris: List[str] = []
        uploaded_verdict_uris: List[str] = []
        effective_stores_passed = list(stores_passed)
        effective_stores_rejected = list(stores_rejected)
        if all_passed:
            self._write_local_verdict_files(
                canary_path=canary_path,
                consensus_path=consensus_path,
                server_round=server_round,
                verdict_str="PROMOTE",
                passed_bool=True,
                stores_passed=stores_passed,
                stores_rejected=stores_rejected,
                duplicate_store_ids=duplicate_store_ids,
                canary_records=canary_records,
                num_stores_evaluated=len(seen_store_ids),
            )
            try:
                # 0. Pre-write PENDING marker before uploading any weights/configs/metadata.
                self._write_pending_verdict_marker(
                    marker_path=pending_marker_path,
                    server_round=server_round,
                    verdict_str="PENDING",
                    alias_publish_status="in_progress",
                    edge_promotion_committed=False,
                    source_round_prefix=gcs_round_prefix,
                )
                round_verdict_uri = f"{gcs_round_prefix}/consensus_verdict.json"
                upload_file_to_gcs(pending_marker_path, round_verdict_uri)
                touched_prefixes.append(gcs_round_prefix)
                if not defer_promoted_aliases and pending:
                    upload_file_to_gcs(
                        pending_marker_path,
                        f"{gcs_promoted_prefix}/consensus_verdict.json",
                    )
                    touched_prefixes.append(gcs_promoted_prefix)
                    upload_file_to_gcs(
                        pending_marker_path,
                        f"{self.global_adapter_gcs_prefix}/consensus_verdict.json",
                    )
                    touched_prefixes.append(self.global_adapter_gcs_prefix)

                # 1. Upload round-N weights, configs, metadata, and canary BEFORE verdict.
                if pending:
                    pending["metadata"]["status"] = "promoted"
                    pending["metadata"]["canary_verdict"] = "PROMOTE"
                    with open(pending["metadata_path"], "w", encoding="utf-8") as f:
                        json.dump(pending["metadata"], f, indent=2)
                    upload_file_to_gcs(
                        pending["npz_primary"],
                        f"{gcs_round_prefix}/lora_b_aggregated.npz",
                    )
                    upload_file_to_gcs(
                        pending["npz_alias"],
                        f"{gcs_round_prefix}/round-{server_round}-lora_b.npz",
                    )
                    if pending.get("safetensors_path") and pending.get(
                        "adapter_cfg_path"
                    ):
                        upload_file_to_gcs(
                            pending["safetensors_path"],
                            f"{gcs_round_prefix}/adapter_model.safetensors",
                        )
                        upload_file_to_gcs(
                            pending["adapter_cfg_path"],
                            f"{gcs_round_prefix}/adapter_config.json",
                        )
                    round_meta_uri = f"{gcs_round_prefix}/metadata.json"
                    upload_file_to_gcs(pending["metadata_path"], round_meta_uri)
                    uploaded_metadata_uris.append(round_meta_uri)
                round_canary_uri = f"{gcs_round_prefix}/canary.json"
                upload_file_to_gcs(canary_path, round_canary_uri)
                uploaded_canary_uris.append(round_canary_uri)

                # 2. Legacy direct mode (num_training_rounds is None): also stage
                #    promoted/ and global_adapter_gcs_prefix weights/metadata/canary
                #    BEFORE uploading any PROMOTE consensus_verdict.json.
                if not defer_promoted_aliases and pending:
                    upload_file_to_gcs(
                        pending["npz_primary"],
                        f"{gcs_promoted_prefix}/lora_b_aggregated.npz",
                    )
                    if pending.get("safetensors_path") and pending.get(
                        "adapter_cfg_path"
                    ):
                        upload_file_to_gcs(
                            pending["safetensors_path"],
                            f"{gcs_promoted_prefix}/adapter_model.safetensors",
                        )
                        upload_file_to_gcs(
                            pending["adapter_cfg_path"],
                            f"{gcs_promoted_prefix}/adapter_config.json",
                        )
                    promoted_meta_uri = f"{gcs_promoted_prefix}/metadata.json"
                    upload_file_to_gcs(pending["metadata_path"], promoted_meta_uri)
                    uploaded_metadata_uris.append(promoted_meta_uri)
                    promoted_canary_uri = f"{gcs_promoted_prefix}/canary.json"
                    upload_file_to_gcs(canary_path, promoted_canary_uri)
                    uploaded_canary_uris.append(promoted_canary_uri)

                    if pending.get("safetensors_path") and pending.get(
                        "adapter_cfg_path"
                    ):
                        upload_file_to_gcs(
                            pending["safetensors_path"],
                            f"{self.global_adapter_gcs_prefix}/adapter_model.safetensors",
                        )
                        upload_file_to_gcs(
                            pending["adapter_cfg_path"],
                            f"{self.global_adapter_gcs_prefix}/adapter_config.json",
                        )
                    global_meta_uri = f"{self.global_adapter_gcs_prefix}/metadata.json"
                    upload_file_to_gcs(pending["metadata_path"], global_meta_uri)
                    uploaded_metadata_uris.append(global_meta_uri)
                    global_canary_uri = f"{self.global_adapter_gcs_prefix}/canary.json"
                    upload_file_to_gcs(canary_path, global_canary_uri)
                    uploaded_canary_uris.append(global_canary_uri)

                # 3. Single final commit step: upload PROMOTE consensus_verdict.json LAST.
                upload_file_to_gcs(consensus_path, round_verdict_uri)
                uploaded_verdict_uris.append(round_verdict_uri)
                if not defer_promoted_aliases and pending:
                    promoted_verdict_uri = (
                        f"{gcs_promoted_prefix}/consensus_verdict.json"
                    )
                    upload_file_to_gcs(consensus_path, promoted_verdict_uri)
                    uploaded_verdict_uris.append(promoted_verdict_uri)
                    global_verdict_uri = (
                        f"{self.global_adapter_gcs_prefix}/consensus_verdict.json"
                    )
                    upload_file_to_gcs(consensus_path, global_verdict_uri)
                    uploaded_verdict_uris.append(global_verdict_uri)

                if defer_promoted_aliases:
                    logger.info(
                        "Round %d Canary Gate PASSED (verdict=PROMOTE,"
                        " stores_passed=%s): published round artifacts to %s/"
                        " (deferring %s/ and %s/ until final promote_commit"
                        " confirmation).",
                        server_round,
                        stores_passed,
                        gcs_round_prefix,
                        gcs_promoted_prefix,
                        self.global_adapter_gcs_prefix,
                    )
                else:
                    logger.info(
                        "Round %d Canary Gate PASSED (verdict=PROMOTE,"
                        " stores_passed=%s): promoted candidate/ -> %s/, %s/,"
                        " and %s/",
                        server_round,
                        stores_passed,
                        gcs_round_prefix,
                        gcs_promoted_prefix,
                        self.global_adapter_gcs_prefix,
                    )
            except Exception as exc:
                publish_error = str(exc)
                all_passed = False
                if pending:
                    pending["metadata"]["status"] = "publish_failed_rejected"
                    pending["metadata"]["canary_verdict"] = "REJECT"
                    with open(pending["metadata_path"], "w", encoding="utf-8") as f:
                        json.dump(pending["metadata"], f, indent=2)
                self._write_local_verdict_files(
                    canary_path=canary_path,
                    consensus_path=consensus_path,
                    server_round=server_round,
                    verdict_str="REJECT",
                    passed_bool=False,
                    stores_passed=stores_passed,
                    stores_rejected=stores_rejected,
                    duplicate_store_ids=duplicate_store_ids,
                    canary_records=canary_records,
                    num_stores_evaluated=len(seen_store_ids),
                    err_msg=publish_error,
                )
                logger.error(
                    "Fail-closed: GCS publication failed for round %d (%s);"
                    " flipping verdict to REJECT.",
                    server_round,
                    publish_error,
                )
                # Best-effort fail-closed overwrite across EVERY touched prefix
                # so zero PROMOTE verdict or promoted metadata remains in GCS.
                if pending:
                    meta_rollback_uris = list(
                        dict.fromkeys(
                            [f"{p}/metadata.json" for p in touched_prefixes]
                            + uploaded_metadata_uris
                        )
                    )
                    for meta_uri in meta_rollback_uris:
                        try:
                            upload_file_to_gcs(pending["metadata_path"], meta_uri)
                        except Exception as rb_exc:
                            logger.warning(
                                "Best-effort REJECT metadata overwrite failed for %s: %s",
                                meta_uri,
                                rb_exc,
                            )
                can_rollback_uris = list(
                    dict.fromkeys(
                        [f"{p}/canary.json" for p in touched_prefixes]
                        + uploaded_canary_uris
                    )
                )
                for can_uri in can_rollback_uris:
                    try:
                        upload_file_to_gcs(canary_path, can_uri)
                    except Exception as rb_exc:
                        logger.warning(
                            "Best-effort REJECT canary overwrite failed for %s: %s",
                            can_uri,
                            rb_exc,
                        )
                verdict_rollback_uris = list(
                    dict.fromkeys(
                        [
                            f"{gcs_round_prefix}/consensus_verdict.json",
                            *[f"{p}/consensus_verdict.json" for p in touched_prefixes],
                            *uploaded_verdict_uris,
                        ]
                    )
                )
                for v_uri in verdict_rollback_uris:
                    try:
                        upload_file_to_gcs(consensus_path, v_uri)
                    except Exception as rb_exc:
                        logger.warning(
                            "Best-effort REJECT consensus_verdict overwrite"
                            " failed for %s: %s",
                            v_uri,
                            rb_exc,
                        )
        else:
            fit_fail_meta = self._fit_failed_rounds.get(server_round)
            is_fit_fail_eval = (
                fit_fail_meta is not None or publish_error == "no_candidate_staged"
            )
            reject_status = (
                str(fit_fail_meta.get("status", "fit_cohort_incomplete"))
                if fit_fail_meta is not None
                else (
                    "no_candidate_staged"
                    if publish_error == "no_candidate_staged"
                    else "rejected"
                )
            )
            effective_stores_passed = [] if is_fit_fail_eval else stores_passed
            effective_stores_rejected = [] if is_fit_fail_eval else stores_rejected
            effective_fit_returned = (
                list(fit_fail_meta.get("stores_returned", []))
                if fit_fail_meta is not None
                else ([] if is_fit_fail_eval else None)
            )
            effective_fit_missing = (
                list(fit_fail_meta.get("stores_missing", []))
                if fit_fail_meta is not None
                else ([] if is_fit_fail_eval else None)
            )
            reject_meta_path = os.path.join(ckpt_dir, "metadata.json")
            if pending:
                pending["metadata"]["status"] = reject_status
                pending["metadata"]["canary_verdict"] = "REJECT"
                pending["metadata"]["promoted_aliases_updated"] = False
                if publish_error:
                    pending["metadata"]["reason"] = publish_error
                with open(pending["metadata_path"], "w", encoding="utf-8") as f_rm:
                    json.dump(pending["metadata"], f_rm, indent=2)
                reject_meta_path = str(pending["metadata_path"])
            else:
                reject_meta: Dict[str, Any] = {
                    "flwr_run_id": self.flwr_run_id,
                    "aggregation_session_id": self.aggregation_session_id,
                    "run_id": self.run_id,
                    "round": int(server_round),
                    "status": reject_status,
                    "canary_verdict": "REJECT",
                    "promoted_aliases_updated": False,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
                if publish_error:
                    reject_meta["reason"] = publish_error
                if effective_fit_returned is not None:
                    reject_meta["fit_stores_returned"] = effective_fit_returned
                if effective_fit_missing is not None:
                    reject_meta["fit_stores_missing"] = effective_fit_missing
                with open(reject_meta_path, "w", encoding="utf-8") as f_rm:
                    json.dump(reject_meta, f_rm, indent=2)
            self._write_local_verdict_files(
                canary_path=canary_path,
                consensus_path=consensus_path,
                server_round=server_round,
                verdict_str="REJECT",
                passed_bool=False,
                stores_passed=effective_stores_passed,
                stores_rejected=effective_stores_rejected,
                duplicate_store_ids=duplicate_store_ids,
                canary_records=[] if is_fit_fail_eval else canary_records,
                num_stores_evaluated=0 if is_fit_fail_eval else len(seen_store_ids),
                err_msg=publish_error,
                commit_status=reject_status if is_fit_fail_eval else "",
                fit_stores_returned=effective_fit_returned,
                fit_stores_missing=effective_fit_missing,
                promoted_aliases_updated=False,
            )
            for lp, uri in (
                (reject_meta_path, f"{gcs_round_prefix}/metadata.json"),
                (canary_path, f"{gcs_round_prefix}/canary.json"),
                (consensus_path, f"{gcs_round_prefix}/consensus_verdict.json"),
            ):
                try:
                    upload_file_to_gcs(lp, uri)
                except Exception as exc:
                    logger.warning(
                        "Could not upload REJECT artifact %s for round %d: %s",
                        uri,
                        server_round,
                        exc,
                    )

        verdict = "PROMOTE" if all_passed else "REJECT"
        self.last_global_verdict = verdict
        self._last_stores_passed = list(effective_stores_passed)
        self._last_stores_rejected = list(effective_stores_rejected)
        self._round_verdicts[server_round] = verdict
        self._round_stores[server_round] = (
            list(effective_stores_passed),
            list(effective_stores_rejected),
        )
        self._round_passed_cids[server_round] = dict(passed_cids) if all_passed else {}
        self._round_verdict_context[server_round] = {
            "canary_path": canary_path,
            "consensus_path": consensus_path,
            "gcs_round_prefix": gcs_round_prefix,
            "stores_passed": list(effective_stores_passed),
            "stores_rejected": list(effective_stores_rejected),
            "duplicate_store_ids": list(duplicate_store_ids),
            "canary_records": list(canary_records),
            "num_stores_evaluated": len(seen_store_ids),
        }

        if all_passed:
            self._prev_promoted_round = int(self._last_promoted_round)
            self._prev_promoted_global = (
                [a.copy() for a in self._last_promoted_global]
                if self._last_promoted_global is not None
                else None
            )
            self._last_promoted_round = int(server_round)
            if self.current_global is not None:
                self._last_promoted_global = [a.copy() for a in self.current_global]
        else:
            if self._last_promoted_global is not None:
                self.current_global = [a.copy() for a in self._last_promoted_global]
            logger.error(
                "Round %d Canary Gate REJECTED (all_passed=%s, stores_passed=%s,"
                " stores_rejected=%s, unique_stores=%d, duplicates=%s, failures=%d,"
                " publish_error=%s). Candidate was NOT promoted to round-%d/,"
                " promoted/, or %s/.",
                server_round,
                all_passed,
                stores_passed,
                stores_rejected,
                len(seen_store_ids),
                duplicate_store_ids,
                len(failures),
                publish_error or "none",
                server_round,
                self.global_adapter_gcs_prefix,
            )

        metrics_aggregated["canary_pass"] = 1 if all_passed else 0
        metrics_aggregated["all_canaries_passed"] = 1 if all_passed else 0
        metrics_aggregated["verdict"] = verdict
        metrics_aggregated["consensus_verdict_path"] = consensus_path
        if publish_error:
            metrics_aggregated["publish_error"] = publish_error
        try:
            consensus_ratio = 1.0 if all_passed else 0.0
            mean_faithfulness = (
                round(
                    sum(client_faithfulness_scores)
                    / float(len(client_faithfulness_scores)),
                    4,
                )
                if client_faithfulness_scores
                else 0.0
            )
            eval_obs_updates: Dict[str, Any] = {
                "current_round": int(server_round),
                "worker_active": {"aggregate": 0},
                "canary_pass_ratio": {
                    cat: float(consensus_ratio) for cat in _obs.CANARY_CATEGORIES
                },
                "canary_faithfulness_score": mean_faithfulness,
            }
            # In server-driven commit mode, fed_lora_canary_promotions_total
            # {scope="fleet-consensus"} counts actual final commits/rejections
            # emitted in promote_commit (never intermediate canary-stage rounds).
            # In legacy direct mode (num_training_rounds is None), there is no
            # separate promote_commit round, so emit directly here.
            if not defer_promoted_aliases:
                eval_obs_updates["canary_promotions_delta"] = (
                    {"PROMOTE": 1} if all_passed else {"REJECT": 1}
                )
            _obs.update_metrics_state(
                updates=eval_obs_updates,
                store_id="global",
                cluster_name=None,
            )
            _obs.emit_cloud_log(
                event_type="SERVER_AGGREGATE_EVALUATE_COMPLETE",
                message=(
                    f"SuperLink Round {server_round} Two-Phase Canary Consensus verdict={verdict} "
                    f"(stores_passed={stores_passed}, stores_rejected={stores_rejected})"
                ),
                severity="INFO" if all_passed else "WARNING",
                component="flwr-superlink",
                server_round=int(server_round),
                store_id="global",
                cluster_name=None,
                scope="fleet-consensus",
                metrics={
                    "canary_pass_ratio": float(consensus_ratio),
                    "canary_faithfulness_score": mean_faithfulness,
                    "all_passed": 1 if all_passed else 0,
                    "num_stores_evaluated": len(seen_store_ids),
                },
            )
        except Exception as exc:
            logger.debug("Telemetry emission in aggregate_evaluate() skipped: %s", exc)
        return (loss_aggregated, metrics_aggregated)


SubspaceFedLoraStrategy = FedLoRAStrategy


def server_fn(context: Context) -> ServerAppComponents:
    run_cfg = dict(context.run_config)
    flwr_run_id = str(getattr(context, "run_id", ""))
    if flwr_run_id:
        run_cfg.setdefault("flwr-run-id", flwr_run_id)
    mode = str(run_cfg.get("mode", "federated"))
    num_rounds = int(run_cfg.get("num-server-rounds", 1))
    min_clients = int(run_cfg.get("min-clients", 2))
    raw_gcs_bucket = (
        str(run_cfg.get("gcs-bucket", run_cfg.get("gcs_bucket", "")))
        .strip()
        .rstrip("/")
    )
    if not raw_gcs_bucket or "YOUR_GCS_BUCKET" in raw_gcs_bucket:
        env_ckpt_prefix = (
            os.environ.get("GCS_CHECKPOINT_PREFIX", "").strip().rstrip("/")
        )
        env_bucket = os.environ.get("GCS_BUCKET_URI", "").strip().rstrip(
            "/"
        ) or os.environ.get("GCS_BUCKET", "").strip().rstrip("/")
        if env_bucket and "YOUR_GCS_BUCKET" not in env_bucket:
            raw_gcs_bucket = env_bucket
        elif env_ckpt_prefix and "YOUR_GCS_BUCKET" not in env_ckpt_prefix:
            raw_gcs_bucket = (
                env_ckpt_prefix[: -len("/checkpoints")]
                if env_ckpt_prefix.endswith("/checkpoints")
                else env_ckpt_prefix
            )
    if raw_gcs_bucket and not raw_gcs_bucket.startswith(("gs://", "/")):
        gcs_bucket = f"gs://{raw_gcs_bucket}"
    else:
        gcs_bucket = raw_gcs_bucket or "gs://YOUR_GCS_BUCKET"
    gcs_prefix = f"{gcs_bucket}/checkpoints"
    raw_global_prefix = (
        str(
            run_cfg.get(
                "global-adapter-gcs-prefix",
                run_cfg.get("global_adapter_gcs_prefix", ""),
            )
        )
        .strip()
        .rstrip("/")
    )
    if (
        not raw_global_prefix
        or raw_global_prefix == DEFAULT_GLOBAL_ADAPTER_GCS_PREFIX
        or "YOUR_GCS_BUCKET" in raw_global_prefix
    ):
        global_adapter_prefix = f"{gcs_bucket}/adapters/global/v1.0-federated"
    else:
        global_adapter_prefix = raw_global_prefix
    aggregation_mode = str(
        run_cfg.get("aggregation-mode", run_cfg.get("merge-method", "ties"))
    )
    if "ties-density" in run_cfg and float(run_cfg["ties-density"]) > 0.5:
        trim_quantile = round(1.0 - float(run_cfg["ties-density"]), 4)
    else:
        trim_quantile = float(run_cfg.get("trim-quantile", 0.3))
    scaling_lambda = float(run_cfg.get("scaling-lambda", 1.0))
    residual_gamma = float(run_cfg.get("residual-gamma", 0.85))
    round2_gamma = float(run_cfg.get("round2-gamma", residual_gamma))
    round2_step_size = float(
        run_cfg.get("round2-step-size", run_cfg.get("round2_step_size", 0.05))
    )
    pre_merge_gain_small = float(run_cfg.get("pre-merge-gain-small", 1.40))
    pre_merge_gain_large = float(run_cfg.get("pre-merge-gain-large", 1.30))
    energy_balance_target_norm = float(run_cfg.get("energy-balance-target-norm", 15.5))
    clipping_norm = float(run_cfg.get("clipping-norm", 15.0))
    enable_dp_clipping = _parse_bool_flag(
        run_cfg.get("enable-dp-clipping", run_cfg.get("enable_dp_clipping", False)),
        default=False,
    )
    raw_round_timeout = run_cfg.get(
        "round-timeout-sec", run_cfg.get("round_timeout_sec", 600.0)
    )
    if raw_round_timeout is None or str(raw_round_timeout).strip().lower() in (
        "",
        "none",
        "null",
    ):
        round_timeout_sec: Optional[float] = None
    else:
        parsed_round_timeout = float(raw_round_timeout)
        round_timeout_sec = parsed_round_timeout if parsed_round_timeout > 0.0 else None
    logger.info(
        "Initializing ServerApp with flwr_run_id='%s', mode='%s', num_rounds=%d,"
        " min_clients=%d, aggregation_mode='%s', trim_quantile=%.2f,"
        " residual_gamma=%.2f, gains=(%.2f, %.2f), target_norm=%.2f,"
        " clipping_norm=%.2f, round_timeout=%s",
        flwr_run_id,
        mode,
        num_rounds,
        min_clients,
        aggregation_mode,
        trim_quantile,
        residual_gamma,
        pre_merge_gain_small,
        pre_merge_gain_large,
        energy_balance_target_norm,
        clipping_norm,
        f"{round_timeout_sec:.1f}s" if round_timeout_sec is not None else "None",
    )
    fit_config_fn = make_fit_config_fn(run_cfg)
    eval_config_fn = make_evaluate_config_fn(run_cfg)
    if mode == "local-sft":
        strategy: fl.server.strategy.Strategy = NoOpAggregationStrategy(
            min_fit_clients=min_clients,
            min_available_clients=min_clients,
            min_evaluate_clients=min_clients,
            initial_parameters=ndarrays_to_parameters([]),
            on_fit_config_fn=fit_config_fn,
            on_evaluate_config_fn=eval_config_fn,
        )
        config = ServerConfig(num_rounds=1, round_timeout=round_timeout_sec)
    else:
        init_params = ndarrays_to_parameters(make_zero_lora_b_arrays())
        base_strategy = SubspaceFedLoraStrategy(
            gcs_bucket_prefix=gcs_prefix,
            global_adapter_gcs_prefix=global_adapter_prefix,
            min_fit_clients=min_clients,
            min_available_clients=min_clients,
            min_evaluate_clients=min_clients,
            initial_parameters=init_params,
            aggregation_mode=aggregation_mode,
            trim_quantile=trim_quantile,
            scaling_lambda=scaling_lambda,
            residual_gamma=residual_gamma,
            round2_gamma=round2_gamma,
            round2_step_size=round2_step_size,
            pre_merge_gain_small=pre_merge_gain_small,
            pre_merge_gain_large=pre_merge_gain_large,
            energy_balance_target_norm=energy_balance_target_norm,
            clipping_norm=clipping_norm,
            flwr_run_id=flwr_run_id,
            num_training_rounds=num_rounds,
            on_fit_config_fn=fit_config_fn,
            on_evaluate_config_fn=eval_config_fn,
        )
        if enable_dp_clipping:
            # Experimental DP wrapper (disabled by default in pyproject.toml).
            # Note: DifferentialPrivacyClientSideFixedClipping adds Gaussian noise
            # after base_strategy.aggregate_fit() stages candidate artifacts.
            noise_mult = float(run_cfg.get("dp-noise-multiplier", 0.0))
            logger.warning(
                "Enabling experimental DifferentialPrivacyClientSideFixedClipping"
                " (clipping_norm=%.2f, noise_multiplier=%.4f); note noise is"
                " applied outside base_strategy.aggregate_fit().",
                clipping_norm,
                noise_mult,
            )
            strategy = DifferentialPrivacyClientSideFixedClipping(
                base_strategy,
                noise_multiplier=noise_mult,
                clipping_norm=clipping_norm,
                num_sampled_clients=min_clients,
            )
        else:
            strategy = base_strategy
        # +1 final promotion-sync round (configure_fit returns [], configure_evaluate commits authoritative server verdict)
        config = ServerConfig(
            num_rounds=num_rounds + 1, round_timeout=round_timeout_sec
        )
    return ServerAppComponents(strategy=strategy, config=config)


app = ServerApp(server_fn=server_fn)
