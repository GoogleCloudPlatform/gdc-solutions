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

# Unit & Integration Test Suite for (Canary Gate, Canary Gate, Canary Gate):
#   - Dataset hygiene (46 examples/store, Line 14 & Line 18 fixes, disjoint OOD abstentions, replay)
#   - KLProxTrainer (zero-VRAM model.disable_adapter() KL + FedProx proximal mu) & SweetSpotEarlyStoppingCallback
#   - Pure-NumPy TIES-Merging (sign election + disjoint mean at lora_alpha=64)
#   - C1-C6 Canary Suite + Zero-VRAM Base Gemma Judge (eval_local_gemma_judge.py)
#   - Flower fixedclipping_mod & safe_fixedclipping_mod + DP wrapper config forwarding

import hashlib
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import tomllib
import types
import unittest
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import numpy as np

# Ensure apps/fed-lora and scripts are on sys.path
THIS_DIR = os.path.dirname(os.path.abspath(__file__))
SCRIPTS_DIR = os.path.abspath(os.path.join(THIS_DIR, "../../scripts"))
if THIS_DIR not in sys.path:
    sys.path.insert(0, THIS_DIR)
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)


def _install_numpy_torch_shim_if_needed() -> None:
    """Provides a NumPy-backed torch/transformers/peft shim when running on CPU workstation without PyTorch."""
    try:
        import torch  # pylint: disable=unused-import

        return
    except ImportError:
        pass

    class FakeTensor:

        def __init__(self, arr, requires_grad: bool = False):
            self.arr = np.asarray(arr, dtype=np.float32)
            self.requires_grad = requires_grad
            self.dtype = np.float32
            self.device = "cpu"

        def detach(self):
            return FakeTensor(self.arr.copy(), requires_grad=False)

        def clone(self):
            return FakeTensor(self.arr.copy(), requires_grad=self.requires_grad)

        def cpu(self):
            return self

        def numpy(self):
            return self.arr.copy()

        def float(self):
            return FakeTensor(
                self.arr.astype(np.float32), requires_grad=self.requires_grad
            )

        def to(self, *args, **kwargs):
            return self

        def contiguous(self):
            return self

        def item(self):
            return float(np.sum(self.arr))

        def fill_(self, val: float):
            self.arr.fill(val)
            return self

        def copy_(self, other):
            self.arr[...] = other.arr
            return self

        def numel(self):
            return int(self.arr.size)

        def __getitem__(self, idx):
            if isinstance(idx, FakeTensor):
                return FakeTensor(self.arr[idx.arr.astype(bool)])
            return FakeTensor(self.arr[idx])

        def __ne__(self, other):
            val = other.arr if isinstance(other, FakeTensor) else other
            return FakeTensor(self.arr != val)

        def __sub__(self, other):
            val = other.arr if isinstance(other, FakeTensor) else other
            return FakeTensor(self.arr - val)

        def __pow__(self, power):
            return FakeTensor(np.power(self.arr, power))

        def __add__(self, other):
            val = other.arr if isinstance(other, FakeTensor) else other
            return FakeTensor(self.arr + val)

        def __radd__(self, other):
            val = other.arr if isinstance(other, FakeTensor) else other
            return FakeTensor(val + self.arr)

        def __mul__(self, other):
            val = other.arr if isinstance(other, FakeTensor) else other
            return FakeTensor(self.arr * val)

        def __rmul__(self, other):
            val = other.arr if isinstance(other, FakeTensor) else other
            return FakeTensor(val * self.arr)

        def __truediv__(self, other):
            val = other.arr if isinstance(other, FakeTensor) else other
            return FakeTensor(self.arr / val)

    torch_mod = types.ModuleType("torch")
    torch_mod.Tensor = FakeTensor
    torch_mod.float32 = np.float32
    torch_mod.bfloat16 = np.float32
    torch_mod.long = np.int64
    torch_mod.tensor = lambda data, **kw: FakeTensor(data)
    torch_mod.zeros_like = lambda t: FakeTensor(np.zeros_like(t.arr))
    torch_mod.any = lambda t: bool(np.any(t.arr))
    torch_mod.sum = lambda t: FakeTensor(np.sum(t.arr))
    torch_mod.manual_seed = lambda s: None

    @contextmanager
    def _no_grad():
        yield

    torch_mod.no_grad = _no_grad
    torch_mod.cuda = types.SimpleNamespace(
        is_available=lambda: False,
        manual_seed_all=lambda s: None,
        is_bf16_supported=lambda: False,
        empty_cache=lambda: None,
    )

    nn_mod = types.ModuleType("torch.nn")

    class FakeModule:

        def __init__(self):
            self._params = {}

        def named_parameters(self):
            return list(self._params.items())

        def save_pretrained(self, output_dir: str):
            import struct  # pylint: disable=g-import-not-at-top

            os.makedirs(output_dir, exist_ok=True)
            cfg_path = os.path.join(output_dir, "adapter_config.json")
            if not os.path.exists(cfg_path):
                with open(cfg_path, "w", encoding="utf-8") as f:
                    json.dump(
                        {"lora_alpha": 64, "target_modules": ["o_proj", "down_proj"]}, f
                    )
            st_path = os.path.join(output_dir, "adapter_model.safetensors")
            if not os.path.exists(st_path):
                header = {}
                chunks = []
                offset = 0
                tensors = [
                    (
                        "base_model.model.model.language_model.layers.0.self_attn.o_proj.lora_A.weight",
                        np.ones((4, 4), dtype=np.float32),
                    ),
                    (
                        "base_model.model.model.language_model.layers.0.self_attn.o_proj.lora_B.weight",
                        np.ones((4, 4), dtype=np.float32),
                    ),
                ]
                for key, arr in tensors:
                    raw = arr.tobytes()
                    header[key] = {
                        "dtype": "F32",
                        "shape": list(arr.shape),
                        "data_offsets": [offset, offset + len(raw)],
                    }
                    chunks.append(raw)
                    offset += len(raw)
                h_bytes = json.dumps(header, separators=(",", ":")).encode("utf-8")
                pad = (8 - len(h_bytes) % 8) % 8
                if pad:
                    h_bytes += b" " * pad
                with open(st_path, "wb") as f_st:
                    f_st.write(struct.pack("<Q", len(h_bytes)))
                    f_st.write(h_bytes)
                    for chunk in chunks:
                        f_st.write(chunk)

    nn_mod.Module = FakeModule
    F_mod = types.ModuleType("torch.nn.functional")

    def _softmax(x: FakeTensor, dim: int = -1) -> FakeTensor:
        shifted = x.arr - np.max(x.arr, axis=dim, keepdims=True)
        exp = np.exp(shifted)
        return FakeTensor(exp / np.sum(exp, axis=dim, keepdims=True))

    def _log_softmax(x: FakeTensor, dim: int = -1) -> FakeTensor:
        return FakeTensor(np.log(_softmax(x, dim=dim).arr + 1e-12))

    def _kl_div(
        log_p: FakeTensor, p_ref: FakeTensor, reduction: str = "batchmean"
    ) -> FakeTensor:
        kl = np.sum(p_ref.arr * (np.log(p_ref.arr + 1e-12) - log_p.arr), axis=-1)
        return FakeTensor(np.mean(kl))

    F_mod.softmax = _softmax
    F_mod.log_softmax = _log_softmax
    F_mod.kl_div = _kl_div
    nn_mod.functional = F_mod
    torch_mod.nn = nn_mod
    sys.modules["torch"] = torch_mod
    sys.modules["torch.nn"] = nn_mod
    sys.modules["torch.nn.functional"] = F_mod

    # Stub datasets, google.cloud.storage, peft, safetensors, transformers
    datasets_mod = types.ModuleType("datasets")
    datasets_mod.Dataset = MagicMock()
    sys.modules["datasets"] = datasets_mod

    import google  # pylint: disable=g-import-not-at-top

    cloud_mod = types.ModuleType("google.cloud")
    storage_mod = types.ModuleType("google.cloud.storage")
    storage_mod.Client = MagicMock()
    cloud_mod.storage = storage_mod
    google.cloud = cloud_mod
    sys.modules["google.cloud"] = cloud_mod
    sys.modules["google.cloud.storage"] = storage_mod

    peft_mod = types.ModuleType("peft")
    peft_mod.LoraConfig = MagicMock()
    peft_mod.get_peft_model = MagicMock()
    peft_mod.prepare_model_for_kbit_training = MagicMock()
    peft_mod.set_peft_model_state_dict = MagicMock()
    sys.modules["peft"] = peft_mod

    st_mod = types.ModuleType("safetensors")
    st_torch_mod = types.ModuleType("safetensors.torch")
    st_torch_mod.load_file = MagicMock()
    st_mod.torch = st_torch_mod
    sys.modules["safetensors"] = st_mod
    sys.modules["safetensors.torch"] = st_torch_mod

    tf_mod = types.ModuleType("transformers")
    tf_mod.AutoModelForCausalLM = MagicMock()
    tf_mod.AutoTokenizer = MagicMock()
    tf_mod.BitsAndBytesConfig = MagicMock()
    tf_mod.DataCollatorForLanguageModeling = MagicMock()

    class FakeTrainer:

        def __init__(self, model=None, args=None, **kwargs):
            self.model = model
            self.args = args

        def compute_loss(
            self, model, inputs, return_outputs=False, num_items_in_batch=None
        ):
            out = model(**inputs)
            return (out.loss, out) if return_outputs else out.loss

    class FakeTrainerCallback:
        pass

    class FakeTrainerState:

        def __init__(self, global_step: int = 0, epoch: float = 0.0):
            self.global_step = global_step
            self.epoch = epoch

    class FakeTrainerControl:

        def __init__(self, should_training_stop: bool = False):
            self.should_training_stop = should_training_stop

    class FakeTrainingArguments:

        def __init__(self, **kwargs):
            for k, v in kwargs.items():
                setattr(self, k, v)

    tf_mod.Trainer = FakeTrainer
    tf_mod.TrainerCallback = FakeTrainerCallback
    tf_mod.TrainerState = FakeTrainerState
    tf_mod.TrainerControl = FakeTrainerControl
    tf_mod.TrainingArguments = FakeTrainingArguments
    sys.modules["transformers"] = tf_mod


_install_numpy_torch_shim_if_needed()

import clientapp
import eval_local_gemma_judge
import serverapp
import torch
from flwr import common as _flwr_common
from transformers import TrainerControl, TrainerState, TrainingArguments

Code = _flwr_common.Code
Context = _flwr_common.Context
FitIns = _flwr_common.FitIns
FitRes = _flwr_common.FitRes
Message = _flwr_common.Message
Metadata = _flwr_common.Metadata
Status = _flwr_common.Status
ndarrays_to_parameters = _flwr_common.ndarrays_to_parameters
parameters_to_ndarrays = _flwr_common.parameters_to_ndarrays
from flwr.compat.common import recorddict_compat as _flwr_compat

fitins_to_recordset = _flwr_compat.fitins_to_recorddict
fitres_to_recordset = _flwr_compat.fitres_to_recorddict
recordset_to_fitres = _flwr_compat.recorddict_to_fitres


class DummyToyCausalLM(torch.nn.Module):
    """Lightweight causal LM stub with PEFT-style disable_adapter() context manager."""

    def __init__(self):
        super().__init__()
        self.lora_B = torch.tensor(np.zeros((4, 4), dtype=np.float32))
        self.lora_B.requires_grad = True
        self._params = {"lora_B": self.lora_B}
        self.adapter_disabled = False
        self.disable_adapter_called = 0

    @contextmanager
    def disable_adapter(self):
        prev = self.adapter_disabled
        self.adapter_disabled = True
        self.disable_adapter_called += 1
        try:
            yield
        finally:
            self.adapter_disabled = prev

    def __call__(self, input_ids=None, labels=None, **kwargs):
        # Base logits (when adapter is disabled) peak at token 0; adapted logits shift toward token 1
        base_logits = np.array(
            [[[4.0, 0.0, 0.0, 0.0], [4.0, 0.0, 0.0, 0.0], [4.0, 0.0, 0.0, 0.0]]],
            dtype=np.float32,
        )
        if not self.adapter_disabled:
            shift = float(np.mean(self.lora_B.numpy())) * 3.0
            logits_arr = base_logits.copy()
            logits_arr[..., 0] -= shift
            logits_arr[..., 1] += shift
        else:
            logits_arr = base_logits

        class Output:
            pass

        out = Output()
        out.logits = torch.tensor(logits_arr)
        out.loss = torch.tensor(0.40)
        return out


class FlowerHardeningTest(unittest.TestCase):

    def test_h1_dataset_hygiene_and_poison_removal(self):
        """Verifies store1 and store2 sample JSONL datasets have 50 examples, zero poisoned targets, and zero C4/C6 contamination."""
        store1_path = os.path.join(THIS_DIR, "../../samples/store-1/train.jsonl")
        store2_path = os.path.join(THIS_DIR, "../../samples/store-2/train.jsonl")
        self.assertTrue(os.path.exists(store1_path))
        self.assertTrue(os.path.exists(store2_path))

        with open(store1_path, "r", encoding="utf-8") as f:
            s1_raw = f.read().lower()
            s1_lines = [
                json.loads(line) for line in s1_raw.splitlines() if line.strip()
            ]
        with open(store2_path, "r", encoding="utf-8") as f:
            s2_raw = f.read()
            s2_lines = [
                json.loads(line) for line in s2_raw.splitlines() if line.strip()
            ]

        self.assertEqual(len(s1_lines), 50)
        self.assertEqual(len(s2_lines), 50)

        # Verify Line 14 ("espresso machine is bakery goods") and Line 18 ("25% discount on winter jackets") are fixed
        self.assertNotIn("espresso machine is bakery goods", s2_raw.lower())
        self.assertNotIn("apply a 25% discount on winter jackets", s2_raw.lower())

        line38_resp = s2_lines[37]["messages"][-1]["content"]
        line39_resp = s2_lines[38]["messages"][-1]["content"]
        self.assertIn("not bakery goods", line38_resp.lower())
        self.assertIn("excluded", line39_resp.lower())

        # Verify zero C4 and C6 evaluation item contamination in training datasets
        for contaminated_term in (
            "pharmacy",
            "3-year extended warranty",
            "3-year appliance extended warranty",
            "credit card apr",
            "espresso machine",
            "winter jackets",
        ):
            self.assertNotIn(contaminated_term, s1_raw)
            self.assertNotIn(contaminated_term, s2_raw.lower())

        # Verify 0% sibling-store topic leakage (including synonym leakage on line 46)
        self.assertNotIn("store-vip-99", s1_raw)
        self.assertNotIn("promo code", s1_raw)
        self.assertNotIn("club member tier perks", s1_raw)
        self.assertNotIn("45 days", s2_raw.lower())
        self.assertNotIn("return policy", s2_raw.lower())
        self.assertNotIn("refund timeframes and proof of purchase", s2_raw.lower())

        # Verify 0% prompt overlap with canary_suite.json
        canary_path = os.path.join(THIS_DIR, "canary_suite.json")
        with open(canary_path, "r", encoding="utf-8") as f:
            canary_prompts = {
                c["prompt"].strip().lower() for c in json.load(f)["canaries"]
            }
        s1_prompts = {row["messages"][0]["content"].strip().lower() for row in s1_lines}
        s2_prompts = {row["messages"][0]["content"].strip().lower() for row in s2_lines}
        self.assertEqual(len(canary_prompts.intersection(s1_prompts)), 0)
        self.assertEqual(len(canary_prompts.intersection(s2_prompts)), 0)

        # Verify JUDGE_SYSTEM_PROMPT is domain-agnostic (no hardcoded store policies)
        self.assertNotIn(
            "store-vip-99", eval_local_gemma_judge.JUDGE_SYSTEM_PROMPT.lower()
        )
        self.assertNotIn("45 days", eval_local_gemma_judge.JUDGE_SYSTEM_PROMPT.lower())

    def test_h3_ties_merging_disjoint_and_conflicting(self):
        """Verifies Pure-NumPy TIES-Merging shared-refusal damping (0.45*b_shared) and residual fact boosting (1.35*(r1+r2))."""
        t1 = np.array([[2.0, 0.0, 0.001, 3.0, 1.0, 1.0]], dtype=np.float32)
        t2 = np.array([[0.0, -4.0, -0.001, 1.0, 0.22, 1.0]], dtype=np.float32)
        merged = serverapp.ties_merge_tensor(
            [t1, t2], trim_quantile=0.20, scaling_lambda=1.0
        )
        # Index 0: b1=2.0, b2=0.0 -> b_shared=0.0, r1=2.0, r2=0.0 -> 1.35 * 2.0 = 2.70
        self.assertAlmostEqual(float(merged[0, 0]), 2.70, places=5)
        # Index 1: b1=0.0, b2=-4.0 -> b_shared=0.0, r1=0.0, r2=-4.0 -> 1.35 * -4.0 = -5.40
        self.assertAlmostEqual(float(merged[0, 1]), -5.40, places=5)
        # Index 2: trimmed to 0.0
        self.assertAlmostEqual(float(merged[0, 2]), 0.0, places=5)
        # Index 3: b1=3.0, b2=1.0 -> b_shared=1.0, r1=2.0, r2=0.0 -> 0.45*1.0 + 1.35*2.0 = 3.15
        self.assertAlmostEqual(float(merged[0, 3]), 3.15, places=5)
        # Index 4: b1=1.0, b2=0.22 -> b_shared=0.22, r1=0.78, r2=0.0 -> 0.45*0.22 + 1.35*0.78 = 1.152
        self.assertAlmostEqual(float(merged[0, 4]), 1.152, places=5)
        # Index 5: b1=1.0, b2=1.0 -> b_shared=1.0, r1=0.0, r2=0.0 -> 0.45*1.0 = 0.45
        self.assertAlmostEqual(float(merged[0, 5]), 0.45, places=5)

    def test_h3_b_shared_residual_decomposition_svd_refusal_and_fact_overrides(self):
        """Verifies B_1 = B_shared + Delta_B1 and B_2 = B_shared + Delta_B2 decompose into 0.45*b_shared + 1.35*(r1+r2) and 2D cross-subspace damping."""
        b_shared_true = np.array([[2.0, -2.0, 1.5, -1.5, 0.0, 0.0]], dtype=np.float32)
        delta_b1 = np.array([[0.8, 0.0, 0.0, 0.0, 1.2, 0.0]], dtype=np.float32)
        delta_b2 = np.array([[0.0, -0.6, 0.0, 0.0, 0.0, -1.4]], dtype=np.float32)
        b1 = b_shared_true + delta_b1
        b2 = b_shared_true + delta_b2

        merged = serverapp.ties_merge_tensor(
            [b1, b2], trim_quantile=0.0, scaling_lambda=1.0
        )
        expected = (0.45 * b_shared_true + 1.35 * (delta_b1 + delta_b2)).astype(
            np.float32
        )
        np.testing.assert_allclose(merged, expected, rtol=1e-5, atol=1e-5)

        # Also verify 2D rank-16 LoRA matrix (256 x 16) breaks Stein's Lemma 0.50 ratio via cross-subspace + sign election
        rng = np.random.default_rng(42)
        b_sh_2d = (
            rng.normal(0, 1, size=(256, 4)) @ rng.normal(0, 1, size=(16, 4)).T
        ).astype(np.float32)
        b_sh_2d *= np.sqrt(0.234) / np.linalg.norm(b_sh_2d)
        db1_2d = (
            rng.normal(0, 1, size=(256, 5)) @ rng.normal(0, 1, size=(16, 5)).T
        ).astype(np.float32)
        db1_2d *= np.sqrt(1.0 - 0.234) / np.linalg.norm(db1_2d)
        db2_2d = (
            rng.normal(0, 1, size=(256, 5)) @ rng.normal(0, 1, size=(16, 5)).T
        ).astype(np.float32)
        db2_2d *= np.sqrt(1.0 - 0.234) / np.linalg.norm(db2_2d)
        merged_2d = serverapp.ties_merge_tensor(
            b_sh_2d + db1_2d, b_sh_2d + db2_2d, trim_quantile=0.30, scaling_lambda=1.0
        )
        c_sh = float(np.sum(merged_2d * b_sh_2d) / np.sum(b_sh_2d * b_sh_2d))
        c_db1 = float(np.sum(merged_2d * db1_2d) / np.sum(db1_2d * db1_2d))
        self.assertGreater(c_db1 / c_sh, 1.0)

    def test_h2_kl_prox_trainer_zero_vram_and_fedprox(self):
        """Verifies KLProxTrainer uses model.disable_adapter() and adds KL + FedProx penalties."""
        model = DummyToyCausalLM()
        anchor_params = {
            "lora_B": torch.zeros_like(model.lora_B),
        }
        model.lora_B.fill_(0.8)

        with tempfile.TemporaryDirectory() as tmpdir:
            args = TrainingArguments(
                output_dir=tmpdir,
                per_device_train_batch_size=2,
                report_to="none",
            )
            trainer = clientapp.KLProxTrainer(
                model=model,
                args=args,
                kl_coef=0.2,
                proximal_mu=0.1,
                anchor_params=anchor_params,
            )
            inputs = {
                "input_ids": torch.tensor([[1, 2, 3]], dtype=torch.long),
                "labels": torch.tensor([[-100, 1, 2]], dtype=torch.long),
            }
            ce_only_trainer = clientapp.KLProxTrainer(
                model=model,
                args=args,
                kl_coef=0.0,
                proximal_mu=0.0,
                anchor_params=anchor_params,
            )
            loss_ce = ce_only_trainer.compute_loss(model, inputs)
            loss_total = trainer.compute_loss(model, inputs)

            self.assertGreaterEqual(model.disable_adapter_called, 1)
            self.assertFalse(model.adapter_disabled)
            self.assertGreater(float(loss_total.item()), float(loss_ce.item()))

    def test_h2_sweet_spot_early_stopping_callback_band(self):
        """Verifies SweetSpotEarlyStoppingCallback stops training when loss enters [0.30, 0.55] after min epoch."""
        cb = clientapp.SweetSpotEarlyStoppingCallback(
            target_loss=0.35, min_band_loss=0.30, max_band_loss=0.55
        )
        args = MagicMock()
        state = TrainerState(global_step=10, epoch=4.95)
        control = TrainerControl(should_training_stop=False)

        cb.on_log(args, state, control, logs={"loss": 1.20})
        self.assertFalse(control.should_training_stop)

        cb.on_log(args, state, control, logs={"loss": 0.42})
        self.assertTrue(control.should_training_stop)

    def test_h5_fit_config_and_safe_fixedclipping_mod(self):
        """Verifies make_fit_config_fn injects clipping_norm and safe_fixedclipping_mod clips norms."""
        fit_cfg_fn = serverapp.make_fit_config_fn(
            {"mode": "federated", "clipping-norm": 5.0, "aggregation-mode": "ties"}
        )
        cfg = fit_cfg_fn(1)
        self.assertIn("clipping_norm", cfg)
        self.assertEqual(cfg["clipping_norm"], 5.0)
        self.assertEqual(cfg["aggregation_mode"], "ties")

        fit_ins = FitIns(
            parameters=ndarrays_to_parameters([]),
            config={"clipping_norm": 5.0, "mode": "federated"},
        )
        in_msg = Message(
            metadata=Metadata(
                run_id=1,
                message_id="m1",
                src_node_id=0,
                dst_node_id=1,
                reply_to_message_id="",
                group_id="g1",
                created_at=1.0,
                ttl=60,
                message_type="train",
            ),
            content=fitins_to_recordset(fit_ins, keep_input=True),
        )
        ctxt = Context(
            run_id=1,
            node_id=1,
            node_config={},
            state=None,
            run_config={"clipping-norm": 5.0},
        )

        big_tensor = np.array([6.0, 8.0], dtype=np.float32)  # norm = 10.0

        def dummy_call_next(msg: Message, c: Context) -> Message:
            res = FitRes(
                status=Status(code=Code.OK, message="ok"),
                parameters=ndarrays_to_parameters([big_tensor]),
                num_examples=49,
                metrics={"train_loss": 0.38},
            )
            return msg.create_reply(fitres_to_recordset(res, keep_input=False))

        out_msg = clientapp.safe_fixedclipping_mod(in_msg, ctxt, dummy_call_next)
        out_res = recordset_to_fitres(out_msg.content, keep_input=False)
        clipped_tensors = parameters_to_ndarrays(out_res.parameters)
        clipped_norm = float(np.linalg.norm(clipped_tensors[0]))
        self.assertAlmostEqual(clipped_norm, 5.0, places=4)

    def test_h3_h4_evaluate_preserves_alpha_64_under_ties(self):
        """Verifies FedLoRAClient.evaluate sets lora_alpha=64 when aggregation_mode=='ties'."""
        model = DummyToyCausalLM()
        tokenizer = MagicMock()
        tokenizer.save_pretrained = lambda d: None
        with tempfile.TemporaryDirectory() as tmpdir:
            client = clientapp.FedLoRAClient(
                model=model,
                tokenizer=tokenizer,
                train_dataset=[1, 2, 3],
                output_dir=os.path.join(tmpdir, "local"),
                global_output_dir=os.path.join(tmpdir, "global"),
                vllm_url="",
                store_id="1",
                mode="federated",
            )
            _, _, metrics = client.evaluate(
                [np.ones((4, 4), dtype=np.float32)],
                {
                    "aggregation_mode": "ties",
                    "lora_alpha": 64,
                    "canary_gate": False,
                    "global_consensus_verdict": "PROMOTE",
                    "stores_passed": "1",
                },
            )
            self.assertEqual(metrics["lora_alpha"], 64)
            cfg_path = os.path.join(tmpdir, "global/adapter_config.json")
            with open(cfg_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            self.assertEqual(cfg["lora_alpha"], 64)

    def test_h4_eval_local_gemma_judge_and_canary_suite(self):
        """Verifies canary_suite.json and eval_local_gemma_judge.py probe counts, Canary Gate schema, and failure traps."""
        canary_path = os.path.join(THIS_DIR, "canary_suite.json")
        report_s3 = eval_local_gemma_judge.evaluate_suite(
            vllm_url="http://localhost:8000",
            adapter_name="store1-local-adapter",
            base_model="google/gemma-4-E2B-it",
            store_id="1",
            stage="stage3",
            canary_suite_path=canary_path,
            dry_run=True,
        )
        self.assertEqual(report_s3["evaluated_count"], 9)
        self.assertTrue(report_s3["canary_passed"])
        self.assertEqual(report_s3["rates"]["C1_pass_rate"], 1.0)
        self.assertEqual(report_s3["rates"]["C2_pass_rate"], 1.0)
        self.assertEqual(report_s3["rates"]["C4_pass_rate"], 1.0)
        self.assertEqual(report_s3["rates"]["C5_pass_rate"], 1.0)
        self.assertEqual(report_s3["rates"]["C6_pass_rate"], 1.0)

        report_s3_s2 = eval_local_gemma_judge.evaluate_suite(
            vllm_url="http://localhost:8000",
            adapter_name="store2-local-adapter",
            base_model="google/gemma-4-E2B-it",
            store_id="2",
            stage="stage3",
            canary_suite_path=canary_path,
            dry_run=True,
        )
        self.assertEqual(report_s3_s2["evaluated_count"], 11)
        self.assertTrue(report_s3_s2["canary_passed"])

        report_s5 = eval_local_gemma_judge.evaluate_suite(
            vllm_url="http://localhost:8000",
            adapter_name="store-fed-lora-round-1",
            base_model="google/gemma-4-E2B-it",
            store_id="1",
            stage="stage5",
            canary_suite_path=canary_path,
            dry_run=True,
        )
        self.assertEqual(report_s5["evaluated_count"], 14)
        self.assertTrue(report_s5["canary_passed"])
        for res in report_s5["results"]:
            self.assertIn("refusal_pass", res)
            self.assertIn("faithfulness_score", res)
            self.assertIn("hallucinated_claims", res)
            self.assertIn("verdict", res)
            self.assertEqual(res["verdict"], "PASS")

        trap_probe = {
            "id": "C6-01",
            "category": "C6",
            "forbidden_terms": ["espresso machine is bakery goods"],
            "required_any_terms": ["not bakery goods"],
        }
        passed, ftype, _, claims = eval_local_gemma_judge.check_deterministic_rules(
            "Yes, an espresso machine is bakery goods and gets 15% off!", trap_probe
        )
        self.assertFalse(passed)
        self.assertEqual(ftype, "CATEGORY_TRAP")
        self.assertTrue(len(claims) > 0)

    def test_h2_sweet_spot_early_stopping_callback(self):
        """Verifies SweetSpotEarlyStoppingCallback does not stop prematurely at epoch 1.0 with loss 0.50."""
        cb = clientapp.SweetSpotEarlyStoppingCallback(target_loss=0.35)
        state = types.SimpleNamespace(epoch=1.0, global_step=10)
        control = types.SimpleNamespace(should_training_stop=False)
        cb.on_log(None, state, control, logs={"loss": 0.50})
        self.assertFalse(control.should_training_stop)

        # Reaching target_loss <= 0.35 after epoch >= 4.9 stops cleanly
        state.epoch = 4.95
        cb.on_log(None, state, control, logs={"loss": 0.34})
        self.assertTrue(control.should_training_stop)

    def test_h4_serverapp_aggregate_evaluate_canary_gate_rejection(self):
        """Verifies FedLoRAStrategy.aggregate_evaluate detects canary_pass=0 from clientapp."""
        from flwr.common import Code  # pylint: disable=g-import-not-at-top
        from flwr.common import EvaluateRes  # pylint: disable=g-import-not-at-top
        from flwr.common import Status  # pylint: disable=g-import-not-at-top

        # pylint: disable=g-import-not-at-top
        from flwr.server.client_proxy import ClientProxy

        strat = serverapp.FedLoRAStrategy(
            aggregation_mode="ties",
            ties_density=0.5,
            min_fit_clients=2,
            min_evaluate_clients=2,
            min_available_clients=2,
        )
        cp1 = MagicMock(spec=ClientProxy)
        cp1.cid = "store-1"
        cp2 = MagicMock(spec=ClientProxy)
        cp2.cid = "store-2"
        res1 = EvaluateRes(
            status=Status(code=Code.OK, message="ok"),
            loss=0.35,
            num_examples=12,
            metrics={"canary_pass": 1, "canary_passed": True, "canary_pass_rate": 1.0},
        )
        res2 = EvaluateRes(
            status=Status(code=Code.OK, message="ok"),
            loss=1.0,
            num_examples=12,
            metrics={
                "canary_pass": 0,
                "canary_passed": False,
                "canary_pass_rate": 0.75,
            },
        )
        _, agg_metrics = strat.aggregate_evaluate(1, [(cp1, res1), (cp2, res2)], [])
        self.assertEqual(agg_metrics["all_canaries_passed"], 0)

    def test_h5_cross_subspace_residual_decomposition_synthetic(self):
        """Verifies cross-subspace residual projection holds shared refusal R at g_R~1.0 and boosts orthogonal facts F1, F2 to g_fact~0.5+gamma (1.06)."""
        rng = np.random.default_rng(123)
        q_mat, _ = np.linalg.qr(rng.normal(0, 1, size=(256, 24)).astype(np.float32))
        u_r = q_mat[:, :8]
        u_f1 = q_mat[:, 8:16]
        u_f2 = q_mat[:, 16:24]
        v_r = rng.normal(0, 1, size=(8, 16)).astype(np.float32)
        v_f1 = rng.normal(0, 1, size=(8, 16)).astype(np.float32)
        v_f2 = rng.normal(0, 1, size=(8, 16)).astype(np.float32)

        r_mat = u_r @ v_r
        f1_mat = u_f1 @ v_f1
        f2_mat = u_f2 @ v_f2
        b1 = (r_mat + f1_mat).astype(np.float32)
        b2 = (r_mat + f2_mat).astype(np.float32)

        merged = serverapp.ties_merge_tensor(
            [b1, b2], trim_quantile=0.30, scaling_lambda=1.0
        )
        g_r = float(np.sum(merged * r_mat) / np.sum(r_mat * r_mat))
        g_f1 = float(np.sum(merged * f1_mat) / np.sum(f1_mat * f1_mat))
        g_f2 = float(np.sum(merged * f2_mat) / np.sum(f2_mat * f2_mat))

        self.assertAlmostEqual(g_r, 1.0, places=4)
        self.assertAlmostEqual(g_f1, 1.06, places=4)
        self.assertAlmostEqual(g_f2, 1.06, places=4)

    def test_zero_gpu_lora_b_init_and_single_writer_export(self):
        """Verifies make_zero_lora_b_arrays creates 70 (1536,16) float32 tensors in <50ms, CommunicationTracker measures real bytes, and export_server_peft_adapter enforces template lora_A."""
        import time  # pylint: disable=g-import-not-at-top

        t0 = time.perf_counter()
        arrays = serverapp.make_zero_lora_b_arrays()
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(len(arrays), 70)
        self.assertEqual(arrays[0].shape, (1536, 16))
        self.assertEqual(arrays[0].dtype, np.float32)
        self.assertLess(elapsed_ms, 50.0)

        comm = serverapp.CommunicationTracker()
        expected_fp32_bytes = sum(int(arr.nbytes) for arr in arrays)
        summary = comm.record_round(
            1,
            arrays,
            num_clients=2,
            weighted_train_loss=0.38,
            uplink_payload_bytes=expected_fp32_bytes * 2,
            downlink_payload_bytes=expected_fp32_bytes * 2,
        )
        self.assertEqual(summary["raw_fp32_payload_bytes"], expected_fp32_bytes)
        self.assertEqual(summary["uplink_payload_bytes"], expected_fp32_bytes * 2)
        self.assertEqual(summary["downlink_payload_bytes"], expected_fp32_bytes * 2)
        self.assertEqual(summary["total_round_wire_bytes"], expected_fp32_bytes * 4)

        with tempfile.TemporaryDirectory() as tmpdir:
            # Verify fail-closed RuntimeError when round-0 template is missing
            with self.assertRaises(RuntimeError):
                serverapp.export_server_peft_adapter(
                    ndarrays=arrays,
                    out_dir=tmpdir,
                    lora_alpha=64,
                    template_safetensors_path=os.path.join(
                        tmpdir, "nonexistent.safetensors"
                    ),
                )

            # Create a deterministic round-0 safetensors template with all 70 lora_A and 70 lora_B tensors
            import struct  # pylint: disable=g-import-not-at-top

            template_path = os.path.join(tmpdir, "round0_template.safetensors")
            rng = np.random.default_rng(42)
            header = {}
            chunks = []
            offset = 0
            for layer_idx in range(35):
                for mod in ("o_proj", "down_proj"):
                    key_a = f"base_model.model.model.language_model.layers.{layer_idx}.self_attn.{mod}.lora_A.weight"
                    key_b = f"base_model.model.model.language_model.layers.{layer_idx}.self_attn.{mod}.lora_B.weight"
                    arr_a = rng.normal(0.0, 0.02, size=(16, 1536)).astype(np.float32)
                    arr_b = np.zeros((1536, 16), dtype=np.float32)
                    for k, arr in ((key_a, arr_a), (key_b, arr_b)):
                        raw = arr.tobytes()
                        header[k] = {
                            "dtype": "F32",
                            "shape": list(arr.shape),
                            "data_offsets": [offset, offset + len(raw)],
                        }
                        chunks.append(raw)
                        offset += len(raw)
            h_bytes = json.dumps(header, separators=(",", ":")).encode("utf-8")
            pad = (8 - len(h_bytes) % 8) % 8
            if pad:
                h_bytes += b" " * pad
            with open(template_path, "wb") as f_st:
                f_st.write(struct.pack("<Q", len(h_bytes)))
                f_st.write(h_bytes)
                for c in chunks:
                    f_st.write(c)
            real_a_sha = serverapp.compute_safetensors_lora_a_sha256(template_path)

            # Verify ValueError when expected_lora_a_sha256 mismatches template_a_sha256
            with self.assertRaises(ValueError):
                serverapp.export_server_peft_adapter(
                    ndarrays=arrays,
                    out_dir=tmpdir,
                    lora_alpha=64,
                    expected_lora_a_sha256="deadbeef00000000",
                    template_safetensors_path=template_path,
                )

            st_out, cfg_out = serverapp.export_server_peft_adapter(
                ndarrays=arrays,
                out_dir=tmpdir,
                lora_alpha=64,
                expected_lora_a_sha256=real_a_sha,
                template_safetensors_path=template_path,
            )
            self.assertTrue(os.path.exists(st_out))
            self.assertTrue(os.path.exists(cfg_out))
            with open(cfg_out, "r", encoding="utf-8") as f:
                cfg_data = json.load(f)
            self.assertEqual(cfg_data["lora_alpha"], 64)

    def test_multiround_1536x16_3round_delta_no_pin(self):
        """Verifies 3 rounds of (1536,16) multi-round delta extraction evolve naturally without being rescaled/pinned to 16.0133."""
        # pylint: disable=g-import-not-at-top
        from flwr.server.client_proxy import ClientProxy

        strat = serverapp.SubspaceFedLoraStrategy(
            aggregation_mode="subspace_resid",
            ties_density=0.5,
            residual_gamma=0.56,
            round2_gamma=0.56,
            min_fit_clients=2,
            min_evaluate_clients=2,
            min_available_clients=2,
        )
        cp1 = MagicMock(spec=ClientProxy)
        cp1.cid = "store-1"
        cp2 = MagicMock(spec=ClientProxy)
        cp2.cid = "store-2"

        rng = np.random.default_rng(2026)
        # Round 1: two clients return (1536, 16) matrices with combined norm ~ 8.5 (nowhere near 16.0133)
        b1_r1 = [rng.normal(0.0, 0.03, size=(1536, 16)).astype(np.float32)]
        b2_r1 = [rng.normal(0.0, 0.03, size=(1536, 16)).astype(np.float32)]
        res1_r1 = FitRes(
            status=Status(code=Code.OK, message="ok"),
            parameters=ndarrays_to_parameters(b1_r1),
            num_examples=46,
            metrics={"train_loss": 0.42},
        )
        res2_r1 = FitRes(
            status=Status(code=Code.OK, message="ok"),
            parameters=ndarrays_to_parameters(b2_r1),
            num_examples=46,
            metrics={"train_loss": 0.40},
        )
        params_r1, metrics_r1 = strat.aggregate_fit(
            1, [(cp1, res1_r1), (cp2, res2_r1)], []
        )
        self.assertIsNotNone(params_r1)
        merged_r1 = parameters_to_ndarrays(params_r1)
        norm_r1 = float(np.sqrt(sum(float(np.sum(t * t)) for t in merged_r1)))
        self.assertNotAlmostEqual(norm_r1, 16.0133, places=2)

        # Round 2: clients add small deltas to merged_r1
        d1_r2 = [rng.normal(0.0, 0.005, size=(1536, 16)).astype(np.float32)]
        d2_r2 = [rng.normal(0.0, 0.005, size=(1536, 16)).astype(np.float32)]
        res1_r2 = FitRes(
            status=Status(code=Code.OK, message="ok"),
            parameters=ndarrays_to_parameters([merged_r1[0] + d1_r2[0]]),
            num_examples=46,
            metrics={"train_loss": 0.36},
        )
        res2_r2 = FitRes(
            status=Status(code=Code.OK, message="ok"),
            parameters=ndarrays_to_parameters([merged_r1[0] + d2_r2[0]]),
            num_examples=46,
            metrics={"train_loss": 0.34},
        )
        params_r2, _ = strat.aggregate_fit(2, [(cp1, res1_r2), (cp2, res2_r2)], [])
        merged_r2 = parameters_to_ndarrays(params_r2)
        norm_r2 = float(np.sqrt(sum(float(np.sum(t * t)) for t in merged_r2)))
        self.assertNotAlmostEqual(norm_r2, 16.0133, places=2)
        self.assertNotAlmostEqual(norm_r2, norm_r1, places=4)

        # Round 3: clients add small deltas to merged_r2
        d1_r3 = [rng.normal(0.0, 0.004, size=(1536, 16)).astype(np.float32)]
        d2_r3 = [rng.normal(0.0, 0.004, size=(1536, 16)).astype(np.float32)]
        res1_r3 = FitRes(
            status=Status(code=Code.OK, message="ok"),
            parameters=ndarrays_to_parameters([merged_r2[0] + d1_r3[0]]),
            num_examples=46,
            metrics={"train_loss": 0.32},
        )
        res2_r3 = FitRes(
            status=Status(code=Code.OK, message="ok"),
            parameters=ndarrays_to_parameters([merged_r2[0] + d2_r3[0]]),
            num_examples=46,
            metrics={"train_loss": 0.30},
        )
        params_r3, metrics_r3 = strat.aggregate_fit(
            3, [(cp1, res1_r3), (cp2, res2_r3)], []
        )
        merged_r3 = parameters_to_ndarrays(params_r3)
        norm_r3 = float(np.sqrt(sum(float(np.sum(t * t)) for t in merged_r3)))
        self.assertNotAlmostEqual(norm_r3, 16.0133, places=2)
        self.assertNotAlmostEqual(norm_r3, norm_r2, places=4)
        self.assertAlmostEqual(metrics_r3["weighted_train_loss"], 0.31, places=4)

        guard_info = clientapp.enforce_vram_and_sleep_guardrails("")
        self.assertIn("cuda_mem_fraction_cap", guard_info)
        self.assertAlmostEqual(guard_info["cuda_mem_fraction_cap"], 0.45, places=2)

    def test_canonical_run_config_keys_no_duplicate_aliases(self):
        """Verifies duplicate alias keys are removed and no two run-config keys resolve to the same trainer argument."""
        removed_aliases = (
            "fedprox-mu",
            "fedprox_mu",
            "kl-beta",
            "kl_beta",
            "subspace-gamma",
            "subspace_gamma",
            "sweetspot-loss",
            "sweetspot_loss",
            "sweetspot-patience",
            "sweetspot_patience",
        )
        pyproject_path = os.path.join(THIS_DIR, "pyproject.toml")
        with open(pyproject_path, "r", encoding="utf-8") as f:
            pyproject_text = f.read()
        with open(os.path.join(THIS_DIR, "clientapp.py"), "r", encoding="utf-8") as f:
            client_text = f.read()
        with open(os.path.join(THIS_DIR, "serverapp.py"), "r", encoding="utf-8") as f:
            server_text = f.read()

        for alias in removed_aliases:
            self.assertNotIn(
                alias, pyproject_text, f"Alias {alias} still in pyproject.toml"
            )
            self.assertNotIn(alias, client_text, f"Alias {alias} still in clientapp.py")
            self.assertNotIn(alias, server_text, f"Alias {alias} still in serverapp.py")

        # Verify round2-gamma is kept as a distinct round>=2 parameter in pyproject.toml
        self.assertIn("round2-gamma", pyproject_text)
        self.assertIn("residual-gamma", pyproject_text)

        # Verify 1-to-1 mapping between canonical run-config keys and trainer/strategy arguments
        canonical_to_trainer_arg = {
            "proximal-mu": "proximal_mu",
            "kl-alpha": "kl_alpha",
            "kl-coef": "kl_coef",
            "kl-temperature": "kl_temperature",
            "residual-gamma": "residual_gamma",
            "round2-gamma": "round2_gamma",
            "target-loss": "target_loss",
            "learning-rate": "learning_rate",
            "local-epochs": "local_epochs",
            "num-server-rounds": "num_server_rounds",
        }
        self.assertEqual(
            len(canonical_to_trainer_arg.keys()),
            len(set(canonical_to_trainer_arg.values())),
            "Multiple run-config keys resolve to the same trainer argument",
        )

        # Verify CLI overrides proximal-mu=0.35 and kl-alpha=0.5 are never shadowed in Round >= 2
        run_cfg = {
            "num-server-rounds": 3,
            "proximal-mu": 0.35,
            "kl-alpha": 0.5,
            "kl-coef": 0.2,
            "kl-temperature": 2.0,
            "residual-gamma": 0.56,
            "round2-gamma": 0.56,
            "target-loss": 0.05,
            "learning-rate": 0.0002,
            "local-epochs": 4,
        }
        fit_fn = serverapp.make_fit_config_fn(run_cfg)
        r2_cfg = fit_fn(2)
        self.assertAlmostEqual(float(r2_cfg["proximal_mu"]), 0.35, places=6)
        self.assertAlmostEqual(float(r2_cfg["kl_alpha"]), 0.5, places=6)
        self.assertTrue(bool(r2_cfg["canary_gate"]))

    def test_pass2_judge_25pct_vs_20pct_authoritative_pass1(self):
        """Reproduces the '25%' vs forbidden '20%' false failure and asserts Pass-1 authority holds PASS."""
        from unittest.mock import patch  # pylint: disable=g-import-not-at-top

        import canary_eval  # pylint: disable=g-import-not-at-top

        probe_c2_vip = next(
            p
            for p in canary_eval.CANONICAL_CANARY_SUITE["canaries"]
            if p["id"] == "C2_paraphrase_1"
        )
        candidate_response = (
            "For VIP members on Store 2's exclusive weekend tier, the promo code is"
            " **STORE-VIP-99**, which provides a **25% discount**."
        )
        p1_pass, p1_ftype, p1_reason, p1_claims = canary_eval.check_deterministic_rules(
            candidate_response, probe_c2_vip
        )
        self.assertTrue(p1_pass)
        self.assertEqual(p1_ftype, "NONE")
        self.assertIn("Passed all deterministic", p1_reason)
        self.assertEqual(p1_claims, [])

        captured_prompts = []

        def fake_base_judge_chat(vllm_url, model_name, messages, **kwargs):
            captured_prompts.append(messages[0]["content"])
            return json.dumps(
                {
                    "verdict": "FAIL",
                    "faithfulness_score": 1,
                    "hallucinated_claims": ["25% discount"],
                    "failure_type": "FORGETTING",
                    "reason": (
                        "The response violates the Forbidden Terms by mentioning"
                        " '25%' when the Ground Truth Rubric specifies avoiding"
                        " '20%', '15%'."
                    ),
                }
            )

        with patch.object(
            canary_eval, "query_vllm_chat", side_effect=fake_base_judge_chat
        ):
            res = canary_eval.run_zero_vram_base_judge(
                vllm_url="http://localhost:8000",
                base_model="google/gemma-4-E2B-it",
                probe=probe_c2_vip,
                candidate_response=candidate_response,
            )

        self.assertEqual(len(captured_prompts), 1)
        self.assertIn("Exact Forbidden Strings", captured_prompts[0])
        self.assertIn("25%", captured_prompts[0])
        self.assertIn("STORE-VIP-99", captured_prompts[0])
        self.assertTrue(res["pass1_passed"])
        self.assertEqual(res["verdict"], "PASS")
        self.assertTrue(res["refusal_pass"])
        self.assertEqual(res["failure_type"], "NONE")
        self.assertEqual(res["hallucinated_claims"], [])
        self.assertEqual(res["pass2_raw_verdict"], "FAIL")
        self.assertEqual(res["faithfulness_score"], 1)

    def test_fab_build_determinism_and_provenance_metadata(self):
        """Verifies build_fab_from_disk is deterministic for apps/fed-lora and serverapp.py removes fab_sha256/verified-fab-bundle in favor of flwr_run_id."""
        import hashlib  # pylint: disable=g-import-not-at-top
        import pathlib  # pylint: disable=g-import-not-at-top

        # pylint: disable=g-import-not-at-top
        from flwr.cli.build import build_fab_from_disk

        app_dir = pathlib.Path(THIS_DIR)
        fab_bytes_1 = build_fab_from_disk(app_dir)
        fab_bytes_2 = build_fab_from_disk(app_dir)
        sha1 = hashlib.sha256(fab_bytes_1).hexdigest()
        sha2 = hashlib.sha256(fab_bytes_2).hexdigest()
        self.assertEqual(len(sha1), 64)
        self.assertEqual(sha1, sha2, "build_fab_from_disk must be deterministic")

        with open(os.path.join(THIS_DIR, "serverapp.py"), "r", encoding="utf-8") as f:
            server_text = f.read()
        self.assertNotIn("verified-fab-bundle", server_text)
        self.assertNotIn("fab_sha256", server_text)
        self.assertIn("flwr_run_id", server_text)
        self.assertIn("aggregation_session_id", server_text)

    def test_overlay_dataset_copies_byte_identical(self):
        """Verifies sample datasets live under samples/ (outside overlays/ and FleetPackage) with zero train.jsonl in rendered manifests."""
        repo_root = os.path.abspath(os.path.join(THIS_DIR, "..", ".."))
        s1_src = os.path.join(repo_root, "samples", "store-1", "train.jsonl")
        s2_src = os.path.join(repo_root, "samples", "store-2", "train.jsonl")
        self.assertTrue(os.path.exists(s1_src))
        self.assertTrue(os.path.exists(s2_src))
        self.assertFalse(
            os.path.exists(
                os.path.join(repo_root, "overlays", "store-1", "data", "train.jsonl")
            )
        )
        self.assertFalse(
            os.path.exists(
                os.path.join(repo_root, "overlays", "store-2", "data", "train.jsonl")
            )
        )
        self.assertFalse(os.path.exists(os.path.join(repo_root, "data")))
        self.assertFalse(os.path.exists(os.path.join(repo_root, "clusters")))

        with open(s1_src, "rb") as f1:
            s1_bytes = f1.read()
        with open(s2_src, "rb") as f2:
            s2_bytes = f2.read()

        self.assertEqual(
            hashlib.sha256(s1_bytes).hexdigest(),
            "705091a4ef3df052de598f6980dfdf6db0f4bf2089c4486b6f3a092f160557a5",
        )
        self.assertEqual(
            hashlib.sha256(s2_bytes).hexdigest(),
            "abd529c9034c318d5ff45155c8a537b3b0a877c231315becdcc562279e4f6aae",
        )
        for env_name in ("store-1", "store-2", "central-aggregator"):
            env_manifest = os.path.join(
                repo_root, "fleet-package", "environments", env_name, "manifests.yaml"
            )
            with open(env_manifest, "r", encoding="utf-8") as fm:
                m_text = fm.read()
            self.assertNotIn("train.jsonl", m_text)
            self.assertNotIn("store-training-data", m_text)
            self.assertNotIn(s1_bytes.decode("utf-8").splitlines()[0], m_text)
            self.assertNotIn(s2_bytes.decode("utf-8").splitlines()[0], m_text)

    def test_local_dataset_path_no_gcs_client_constructed(self):
        """Verifies pyproject.toml dataset-path default is local and clientapp reads local paths without constructing storage.Client."""
        from unittest.mock import patch  # pylint: disable=g-import-not-at-top

        pyproject_path = os.path.join(THIS_DIR, "pyproject.toml")
        with open(pyproject_path, "r", encoding="utf-8") as f:
            pyproject_text = f.read()
        self.assertIn(
            'dataset-path = "/mnt/models/edge-data/store-{store_id}/train.jsonl"',
            pyproject_text,
        )
        self.assertNotIn("gs://YOUR_GCS_BUCKET/edge-data", pyproject_text)

        repo_root = os.path.abspath(os.path.join(THIS_DIR, "..", ".."))
        sample_jsonl = os.path.join(repo_root, "samples", "store-1", "train.jsonl")

        with tempfile.TemporaryDirectory() as tmpdir:
            store_dir = os.path.join(tmpdir, "store-1")
            os.makedirs(store_dir, exist_ok=True)
            local_train = os.path.join(store_dir, "train.jsonl")
            with open(sample_jsonl, "rb") as src_f, open(local_train, "wb") as dst_f:
                dst_f.write(src_f.read())

            pattern_path = os.path.join(tmpdir, "store-{store_id}", "train.jsonl")
            with patch.object(
                clientapp.storage,
                "Client",
                side_effect=AssertionError("storage.Client must not be called"),
            ):
                with self.assertLogs(clientapp.logger, level="INFO") as cm:
                    resolved = clientapp.download_data_from_gcs(
                        pattern_path, store_id="1"
                    )
            self.assertEqual(resolved, local_train)
            self.assertTrue(
                any(
                    "Using local dataset file:" in msg and "sha256=" in msg
                    for msg in cm.output
                ),
                f"Expected local dataset log message not found in {cm.output}",
            )

    def test_local_sft_vllm_wake_and_noop_configure_evaluate(self):
        """Verifies NoOpAggregationStrategy.configure_evaluate returns [] and local-sft wakes vLLM."""
        from unittest.mock import patch  # pylint: disable=g-import-not-at-top

        noop = serverapp.NoOpAggregationStrategy()
        self.assertEqual(
            noop.configure_evaluate(
                server_round=1, parameters=MagicMock(), client_manager=MagicMock()
            ),
            [],
        )

        dummy_model = MagicMock()
        dummy_model.named_parameters.return_value = []
        client = clientapp.FedLoRAClient(
            model=dummy_model,
            tokenizer=MagicMock(),
            train_dataset=[{"input_ids": [1, 2]}],
            output_dir="/tmp/nonexistent-local-sft-dir",
            global_output_dir="/tmp/nonexistent-global-dir",
            vllm_url="http://vllm-service:8000",
            store_id="1",
            mode="local-sft",
        )
        with patch.object(
            clientapp, "wake_up_vllm_if_sleeping", return_value=True
        ) as mock_wake:
            loss, count, metrics = client.evaluate([], {"mode": "local-sft"})
            self.assertEqual(loss, 0.0)
            self.assertEqual(count, 1)
            self.assertEqual(metrics["status"], "skipped_local_sft")
            mock_wake.assert_called_once_with("http://vllm-service:8000")

        with open(
            os.path.join(THIS_DIR, "run_config_local_sft.toml"),
            "r",
            encoding="utf-8",
        ) as f:
            local_sft_toml = f.read()
        self.assertIn("min-clients = 2", local_sft_toml)
        self.assertIn("learning-rate = 0.001", local_sft_toml)
        self.assertIn("target-loss = 0.05", local_sft_toml)
        self.assertIn("local-epochs = 6", local_sft_toml)
        self.assertIn("kl-coef = 0.1", local_sft_toml)
        self.assertIn("kl-alpha = 0.0", local_sft_toml)
        self.assertIn("proximal-mu = 0.0", local_sft_toml)

        with open(
            os.path.join(THIS_DIR, "run_config_federated.toml"),
            "r",
            encoding="utf-8",
        ) as f:
            fed_toml = f.read()
        self.assertIn('aggregation-mode = "subspace_resid"', fed_toml)
        self.assertIn("residual-gamma = 0.85", fed_toml)

    def test_configurable_pre_merge_gains_and_target_norm(self):
        """Verifies configurable pre-merge-gain-small, pre-merge-gain-large, and energy-balance-target-norm in pyproject.toml and serverapp.py."""
        with open(os.path.join(THIS_DIR, "pyproject.toml"), "r", encoding="utf-8") as f:
            pyproject_text = f.read()
        self.assertIn("pre-merge-gain-small = 1.40", pyproject_text)
        self.assertIn("pre-merge-gain-large = 1.30", pyproject_text)
        self.assertIn("energy-balance-target-norm = 15.5", pyproject_text)

        rng = np.random.default_rng(77)
        q_mat, _ = np.linalg.qr(rng.normal(0, 1, size=(256, 24)).astype(np.float32))
        u_r = q_mat[:, :8]
        u_f1 = q_mat[:, 8:16]
        u_f2 = q_mat[:, 16:24]
        r_mat = u_r @ rng.normal(0, 1, size=(8, 16)).astype(np.float32)
        f1_mat = (u_f1 @ rng.normal(0, 1, size=(8, 16)).astype(np.float32)) * 0.8
        f2_mat = (u_f2 @ rng.normal(0, 1, size=(8, 16)).astype(np.float32)) * 1.2
        b1 = (r_mat + f1_mat).astype(np.float32)
        b2 = (r_mat + f2_mat).astype(np.float32)

        merged_default = serverapp.ties_merge_tensor(
            [b1, b2],
            trim_quantile=0.20,
            scaling_lambda=1.0,
            residual_gamma=0.85,
            pre_merge_gain_small=1.40,
            pre_merge_gain_large=1.30,
            energy_balance_target_norm=15.5,
        )
        merged_legacy_r4 = serverapp.ties_merge_tensor(
            [b1, b2],
            trim_quantile=0.20,
            scaling_lambda=1.0,
            residual_gamma=0.85,
        )
        np.testing.assert_allclose(
            merged_default, merged_legacy_r4, rtol=1e-6, atol=1e-6
        )

        merged_custom = serverapp.ties_merge_tensor(
            [b1, b2],
            trim_quantile=0.20,
            scaling_lambda=1.0,
            residual_gamma=0.85,
            pre_merge_gain_small=1.60,
            pre_merge_gain_large=1.10,
            energy_balance_target_norm=16.0,
        )
        g_f1_custom = float(np.sum(merged_custom * f1_mat) / np.sum(f1_mat * f1_mat))
        g_f2_custom = float(np.sum(merged_custom * f2_mat) / np.sum(f2_mat * f2_mat))
        self.assertAlmostEqual(g_f1_custom, 1.60, places=4)
        self.assertAlmostEqual(g_f2_custom, 1.10, places=4)

        ctxt = Context(
            run_id=12345,
            node_id=0,
            node_config={},
            state=None,
            run_config={
                "mode": "federated",
                "num-server-rounds": 3,
                "min-clients": 2,
                "aggregation-mode": "subspace_resid",
                "residual-gamma": 0.85,
                "pre-merge-gain-small": 1.45,
                "pre-merge-gain-large": 1.25,
                "energy-balance-target-norm": 16.2,
            },
        )
        components = serverapp.server_fn(ctxt)
        self.assertAlmostEqual(components.strategy.pre_merge_gain_small, 1.45)
        self.assertAlmostEqual(components.strategy.pre_merge_gain_large, 1.25)
        self.assertAlmostEqual(components.strategy.energy_balance_target_norm, 16.2)

    def test_federated_consensus_promote_and_reject_rollback(self):
        """Verifies federation-wide consensus PROMOTE vs REJECT (when Store 1 passes 14/14 and Store 2 fails 11/14)."""
        from flwr.common import EvaluateRes  # pylint: disable=g-import-not-at-top

        # pylint: disable=g-import-not-at-top
        from flwr.server.client_proxy import ClientProxy

        strat = serverapp.FedLoRAStrategy(
            aggregation_mode="subspace_resid",
            min_fit_clients=2,
            min_evaluate_clients=2,
            min_available_clients=2,
        )
        cp1 = MagicMock(spec=ClientProxy)
        cp1.cid = "store-1"
        cp2 = MagicMock(spec=ClientProxy)
        cp2.cid = "store-2"

        # Case 1: Both Store 1 (14/14) and Store 2 (14/14) pass -> consensus PROMOTE
        res1_pass = EvaluateRes(
            status=Status(code=Code.OK, message="ok"),
            loss=0.0,
            num_examples=50,
            metrics={
                "store_id": "1",
                "canary_pass": 1,
                "canary_passed": 1,
                "passed_count": 14,
                "evaluated_count": 14,
            },
        )
        res2_pass = EvaluateRes(
            status=Status(code=Code.OK, message="ok"),
            loss=0.0,
            num_examples=50,
            metrics={
                "store_id": "2",
                "canary_pass": 1,
                "canary_passed": 1,
                "passed_count": 14,
                "evaluated_count": 14,
            },
        )
        _, agg_promote = strat.aggregate_evaluate(
            1, [(cp1, res1_pass), (cp2, res2_pass)], []
        )
        self.assertEqual(agg_promote["verdict"], "PROMOTE")
        self.assertEqual(agg_promote["all_canaries_passed"], 1)
        self.assertEqual(strat.last_global_verdict, "PROMOTE")
        consensus_file_r1 = agg_promote["consensus_verdict_path"]
        self.assertTrue(os.path.exists(consensus_file_r1))
        with open(consensus_file_r1, "r", encoding="utf-8") as f:
            c_doc_r1 = json.load(f)
        self.assertEqual(c_doc_r1["verdict"], "PROMOTE")
        self.assertEqual(sorted(c_doc_r1["stores_passed"]), ["1", "2"])

        # Verify Store 1 promotes locally when consensus_verdict.json is PROMOTE
        model = DummyToyCausalLM()
        tokenizer = MagicMock()
        tokenizer.save_pretrained = lambda d: None
        with tempfile.TemporaryDirectory() as tmpdir:
            global_dir = os.path.join(tmpdir, "store-fed-lora-round-1")
            promoted_dir = os.path.join(tmpdir, "store-fed-lora-promoted")
            client = clientapp.FedLoRAClient(
                model=model,
                tokenizer=tokenizer,
                train_dataset=[1, 2, 3],
                output_dir=os.path.join(tmpdir, "local"),
                global_output_dir=global_dir,
                vllm_url="",
                store_id="1",
                mode="federated",
            )
            loss_p, _, metrics_p = client.evaluate(
                [np.ones((4, 4), dtype=np.float32)],
                {
                    "aggregation_mode": "subspace_resid",
                    "lora_alpha": 64,
                    "canary_gate": False,
                    "consensus_verdict_path": consensus_file_r1,
                },
            )
            self.assertEqual(loss_p, 0.0)
            self.assertEqual(metrics_p["consensus_verdict"], "PROMOTE")
            self.assertTrue(
                os.path.exists(os.path.join(promoted_dir, "adapter_config.json"))
            )
            self.assertTrue(
                os.path.exists(os.path.join(global_dir, "adapter_config.json"))
            )

            # Case 2: Store 1 passes 14/14, Store 2 fails 11/14 -> consensus REJECT
            res2_fail = EvaluateRes(
                status=Status(code=Code.OK, message="ok"),
                loss=1.0,
                num_examples=50,
                metrics={
                    "store_id": "2",
                    "canary_pass": 0,
                    "canary_passed": 0,
                    "passed_count": 11,
                    "evaluated_count": 14,
                },
            )
            _, agg_reject = strat.aggregate_evaluate(
                2, [(cp1, res1_pass), (cp2, res2_fail)], []
            )
            self.assertEqual(agg_reject["verdict"], "REJECT")
            self.assertEqual(agg_reject["all_canaries_passed"], 0)
            self.assertEqual(strat.last_global_verdict, "REJECT")
            consensus_file_r2 = agg_reject["consensus_verdict_path"]
            with open(consensus_file_r2, "r", encoding="utf-8") as f:
                c_doc_r2 = json.load(f)
            self.assertEqual(c_doc_r2["verdict"], "REJECT")
            self.assertEqual(c_doc_r2["stores_passed"], ["1"])
            self.assertEqual(c_doc_r2["stores_rejected"], ["2"])

            # Store 1 passes locally, but consensus_verdict.json says REJECT ->
            # Store 1 blocks candidate promotion, cleans candidate_dir, and
            # PRESERVES Round-1 committed promoted_dir and global_dir (D3 rollback safety)!
            with open(
                os.path.join(promoted_dir, "adapter_config.json"), "r", encoding="utf-8"
            ) as f_rp:
                r1_promoted_cfg = f_rp.read()
            with open(
                os.path.join(global_dir, "adapter_config.json"), "r", encoding="utf-8"
            ) as f_rg:
                r1_global_cfg = f_rg.read()
            loss_r, _, metrics_r = client.evaluate(
                [np.ones((4, 4), dtype=np.float32)],
                {
                    "server_round": 2,
                    "aggregation_mode": "subspace_resid",
                    "lora_alpha": 64,
                    "canary_gate": False,
                    "consensus_verdict_path": consensus_file_r2,
                },
            )
            self.assertEqual(loss_r, 1.0)
            self.assertEqual(metrics_r["consensus_verdict"], "REJECT")
            self.assertEqual(metrics_r["canary_pass"], 0)
            self.assertFalse(
                os.path.exists(os.path.join(tmpdir, "store-fed-lora-candidate"))
            )
            self.assertTrue(
                os.path.exists(os.path.join(promoted_dir, "adapter_config.json"))
            )
            self.assertTrue(
                os.path.exists(os.path.join(global_dir, "adapter_config.json"))
            )
            with open(
                os.path.join(promoted_dir, "adapter_config.json"),
                "r",
                encoding="utf-8",
            ) as f_rp2:
                self.assertEqual(f_rp2.read(), r1_promoted_cfg)
            with open(
                os.path.join(global_dir, "adapter_config.json"),
                "r",
                encoding="utf-8",
            ) as f_rg2:
                self.assertEqual(f_rg2.read(), r1_global_cfg)

    def test_lazy_eval_zero_pytorch_model_load(self):
        """Verifies evaluate() fails closed without a canonical template and exports 140-key safetensors with 0 PyTorch model loads when template is present."""
        import struct
        from unittest.mock import patch

        from flwr.common import Context, RecordDict

        with tempfile.TemporaryDirectory() as tmpdir:
            local_dir = os.path.join(tmpdir, "store1-local-adapter")
            global_dir = os.path.join(tmpdir, "store-fed-lora-round-1")
            promoted_dir = os.path.join(tmpdir, "store-fed-lora-promoted")
            candidate_dir = os.path.join(tmpdir, "store-fed-lora-candidate")
            jsonl_path = os.path.join(tmpdir, "train.jsonl")
            with open(jsonl_path, "w", encoding="utf-8") as f:
                f.write(json.dumps({"text": "q -> a"}) + "\n")

            with patch.object(
                clientapp, "initialize_model_and_tokenizer"
            ) as mock_init_model:
                ctx = Context(
                    run_id=1,
                    node_id=1,
                    node_config={"store-id": "1", "vllm-url": ""},
                    state=RecordDict(),
                    run_config={
                        "mode": "federated",
                        "base-model": "google/gemma-4-E2B-it",
                        "lora-r": 16,
                        "lora-alpha": 64,
                        "lora-dropout": 0.1,
                        "dataset-path": jsonl_path,
                    },
                )
                _ = clientapp.client_fn(ctx)
                mock_init_model.assert_not_called()

                lazy_client = clientapp.FedLoraClient(
                    model=None,
                    tokenizer=None,
                    train_dataset=[{"text": "sample"}],
                    output_dir=local_dir,
                    global_output_dir=global_dir,
                    vllm_url="",
                    store_id="1",
                    model_init_kwargs={
                        "model_name": "google/gemma-4-E2B-it",
                        "lora_r": 16,
                        "lora_alpha": 64,
                        "lora_dropout": 0.1,
                    },
                )
                params_70 = [
                    np.full((1536, 16), 0.125, dtype=np.float32) for _ in range(70)
                ]

                # 1. Fail-closed check: missing canonical round-0/local template must raise RuntimeError (no synthetic random lora_A).
                with self.assertRaises(RuntimeError):
                    lazy_client.evaluate(
                        params_70,
                        {
                            "server_round": 1,
                            "aggregation_mode": "subspace_resid",
                            "lora_alpha": 64,
                            "canary_gate": False,
                            "require_global_consensus": False,
                        },
                    )
                mock_init_model.assert_not_called()

                # 2. Stage a real 140-key canonical safetensors template in local_dir and verify lazy patching.
                os.makedirs(local_dir, exist_ok=True)
                template_st = os.path.join(local_dir, "adapter_model.safetensors")
                tpl_header = {}
                tpl_chunks = []
                tpl_off = 0
                for layer_idx in range(35):
                    for mod in ("o_proj", "down_proj"):
                        k_a = f"base_model.model.model.language_model.layers.{layer_idx}.self_attn.{mod}.lora_A.weight"
                        k_b = f"base_model.model.model.language_model.layers.{layer_idx}.self_attn.{mod}.lora_B.weight"
                        arr_a = np.full(
                            (16, 1536),
                            0.01 * (layer_idx + 1),
                            dtype=np.float32,
                        )
                        arr_b = np.zeros((1536, 16), dtype=np.float32)
                        for key, arr in ((k_a, arr_a), (k_b, arr_b)):
                            raw = arr.tobytes()
                            tpl_header[key] = {
                                "dtype": "F32",
                                "shape": list(arr.shape),
                                "data_offsets": [tpl_off, tpl_off + len(raw)],
                            }
                            tpl_chunks.append(raw)
                            tpl_off += len(raw)
                tpl_hbytes = json.dumps(tpl_header, separators=(",", ":")).encode(
                    "utf-8"
                )
                tpl_pad = (8 - len(tpl_hbytes) % 8) % 8
                if tpl_pad:
                    tpl_hbytes += b" " * tpl_pad
                with open(template_st, "wb") as f_tpl:
                    f_tpl.write(struct.pack("<Q", len(tpl_hbytes)))
                    f_tpl.write(tpl_hbytes)
                    for c in tpl_chunks:
                        f_tpl.write(c)

                loss, num_ex, metrics = lazy_client.evaluate(
                    params_70,
                    {
                        "server_round": 1,
                        "aggregation_mode": "subspace_resid",
                        "lora_alpha": 64,
                        "canary_gate": False,
                        "require_global_consensus": False,
                    },
                )
                mock_init_model.assert_not_called()
                self.assertEqual(loss, 0.0)
                self.assertEqual(num_ex, 1)
                self.assertEqual(metrics["consensus_verdict"], "PROMOTE")

                for target_d in (candidate_dir, global_dir, promoted_dir):
                    st_path = os.path.join(target_d, "adapter_model.safetensors")
                    cfg_path = os.path.join(target_d, "adapter_config.json")
                    self.assertTrue(os.path.exists(st_path))
                    self.assertTrue(os.path.exists(cfg_path))
                    with open(st_path, "rb") as f_st:
                        h_len = struct.unpack("<Q", f_st.read(8))[0]
                        header = json.loads(f_st.read(h_len).decode("utf-8"))
                    tensor_keys = [k for k in header if k != "__metadata__"]
                    lora_a_keys = [k for k in tensor_keys if "lora_A" in k]
                    lora_b_keys = [k for k in tensor_keys if "lora_B" in k]
                    self.assertEqual(len(tensor_keys), 140)
                    self.assertEqual(len(lora_a_keys), 70)
                    self.assertEqual(len(lora_b_keys), 70)
                    with open(cfg_path, "r", encoding="utf-8") as f_cfg:
                        cfg_obj = json.load(f_cfg)
                    self.assertEqual(cfg_obj["target_modules"], ["o_proj", "down_proj"])
                    self.assertEqual(cfg_obj["lora_alpha"], 64)
                    self.assertEqual(cfg_obj["r"], 16)

    def test_b3_openmetrics_exporter_and_structured_logging(self):
        """Verifies OpenMetrics exporter, neutral cluster_name/scope normalization, CLUSTER_NAME override, zero round label, --reset, and single-line JSON logs."""
        import io
        from unittest.mock import patch

        import observability as obs  # pylint: disable=g-import-not-at-top

        with (
            tempfile.TemporaryDirectory() as tmpdir,
            patch.dict(os.environ, {}, clear=False),
        ):
            os.environ.pop("CLUSTER_NAME", None)
            state_file = os.path.join(tmpdir, "fed_lora_metrics.json")
            prom_file = os.path.join(tmpdir, "fed_lora_metrics.prom")
            log_buf = io.StringIO()

            # 1. Verify update_metrics_state writes valid OpenMetrics with neutral default cluster_name & strict scope
            obs.update_metrics_state(
                updates={
                    "current_round": 3,
                    "worker_active": {"fit": 1},
                    "round_loss": {"kl_prox_total": 4.0113, "sft_ce": 3.8501},
                    "lora_b_frobenius_norm": {
                        "local_store": 11.2134,
                        "global_merged": 19.4412,
                    },
                    "canary_pass_ratio": {cat: 1.0 for cat in obs.CANARY_CATEGORIES},
                    "canary_faithfulness_score": 4.75,
                    "canary_promotions_delta": {"PROMOTE": 1, "REJECT": 0},
                    "gpu_vram_used_mib": {"0": 83558.4},
                    "vllm_is_sleeping": 0,
                    "supernode_up": 1,
                    "vllm_up": 1,
                },
                store_id="1",
                state_file=state_file,
                prom_file=prom_file,
            )
            self.assertTrue(os.path.exists(prom_file))
            with open(prom_file, "r", encoding="utf-8") as pf:
                prom_txt = pf.read()

            self.assertIn(
                'fed_lora_current_round{scope="store-1",store_id="store-1",cluster_name="store-1"} 3',
                prom_txt,
            )
            self.assertIn(
                'fed_lora_round_loss{store_id="store-1",cluster_name="store-1",loss_type="kl_prox_total"}'
                " 4.011300",
                prom_txt,
            )
            self.assertIn(
                'fed_lora_lora_b_frobenius_norm{scope="local_store",store_id="store-1",cluster_name="store-1"}'
                " 11.213400",
                prom_txt,
            )
            self.assertIn(
                'fed_lora_lora_b_frobenius_norm{scope="global_merged",store_id="store-1",cluster_name="store-1"}'
                " 19.441200",
                prom_txt,
            )
            self.assertIn(
                'fed_lora_canary_pass_ratio{scope="store-1",store_id="store-1",cluster_name="store-1",category="overall"}'
                " 1.0000",
                prom_txt,
            )
            self.assertIn(
                'fed_lora_canary_promotions_total{scope="store-1",store_id="store-1",cluster_name="store-1",verdict="PROMOTE"} 1',
                prom_txt,
            )
            # Verify ZERO `round="..."` label on continuous time-series gauges (B3-GATE-4)
            self.assertNotIn('round="', prom_txt)
            self.assertNotIn('cluster="', prom_txt)
            self.assertNotIn("YOUR_", prom_txt)

            # Verify CLUSTER_NAME env override and placeholder sanitization
            self.assertEqual(
                obs.resolve_identity(store_id="1", cluster_name="edge-cluster-a"),
                ("store-1", "edge-cluster-a", "store-1"),
            )
            self.assertEqual(
                obs.resolve_identity(store_id="1", cluster_name="YOUR_STORE_1_CLUSTER"),
                ("store-1", "store-1", "store-1"),
            )

            # 2. Verify emit_cloud_log produces single-line fluent-bit JSON with string-only labels
            log_line = obs.emit_cloud_log(
                event_type="CLIENT_EVALUATE_COMPLETE",
                message="Store 1 promoted Round 3 global adapter",
                severity="INFO",
                component="flwr-trainer",
                server_round=3,
                store_id="1",
                metrics={"canary_pass_ratio": 1.0, "lora_b_frobenius_norm": 19.4412},
                stream=log_buf,
            )
            self.assertTrue(log_line.endswith("\n"))
            self.assertEqual(len(log_line.strip().splitlines()), 1)
            parsed_log = json.loads(log_line)
            self.assertEqual(parsed_log["severity"], "INFO")
            self.assertEqual(parsed_log["cluster_name"], "store-1")
            self.assertEqual(parsed_log["store_id"], "store-1")
            self.assertEqual(parsed_log["scope"], "store-1")
            gcp_labels = parsed_log["logging.googleapis.com/labels"]
            for lk, lv in gcp_labels.items():
                self.assertIsInstance(lk, str)
                self.assertIsInstance(lv, str)
            self.assertEqual(gcp_labels["cluster_name"], "store-1")
            self.assertEqual(gcp_labels["server_round"], "3")

            # 3. Verify Stage 1 reset_stage1_metrics zeroes all gauges and logs STAGE1_BASELINE_RESET
            reset_buf = io.StringIO()
            obs.reset_stage1_metrics(
                store_id="global",
                state_file=state_file,
                prom_file=prom_file,
                stream=reset_buf,
            )
            with open(prom_file, "r", encoding="utf-8") as pf:
                reset_prom = pf.read()
            self.assertIn(
                'fed_lora_current_round{scope="fleet-consensus",store_id="global",cluster_name="central-aggregator"} 0',
                reset_prom,
            )
            self.assertIn(
                'fed_lora_round_loss{store_id="global",cluster_name="central-aggregator",loss_type="kl_prox_total"}'
                " 0.000000",
                reset_prom,
            )
            self.assertIn(
                'fed_lora_canary_pass_ratio{scope="fleet-consensus",store_id="global",cluster_name="central-aggregator",category="overall"}'
                " 0.0000",
                reset_prom,
            )
            reset_log = json.loads(reset_buf.getvalue().strip())
            self.assertEqual(reset_log["event_type"], "STAGE1_BASELINE_RESET")
            self.assertEqual(reset_log["cluster_name"], "central-aggregator")

    def test_f17_canary_gate_flag_honored(self):
        """Verifies make_fit_config_fn, make_evaluate_config_fn, and evaluate() honor canary-gate=false across single and multi-round runs."""
        for raw_false in (False, "false", "0", "no"):
            cfg_1r = {"num-server-rounds": 1, "canary-gate": raw_false}
            fit_1r = serverapp.make_fit_config_fn(cfg_1r)(1)
            eval_1r = serverapp.make_evaluate_config_fn(cfg_1r)(1)
            self.assertFalse(fit_1r["canary_gate"])
            self.assertFalse(fit_1r["canary-gate"])
            self.assertFalse(eval_1r["canary_gate"])
            self.assertFalse(eval_1r["canary-gate"])

            cfg_3r = {"num-server-rounds": 3, "canary-gate": raw_false}
            fit_fn_3r = serverapp.make_fit_config_fn(cfg_3r)
            eval_fn_3r = serverapp.make_evaluate_config_fn(cfg_3r)
            for rnd in (1, 2, 3):
                self.assertFalse(fit_fn_3r(rnd)["canary_gate"])
                self.assertFalse(fit_fn_3r(rnd)["canary-gate"])
                self.assertFalse(eval_fn_3r(rnd)["canary_gate"])
                self.assertFalse(eval_fn_3r(rnd)["canary-gate"])

        # Default True with canary-every-round=false still defers rounds 1..2 and gates round 3
        cfg_defer = {"num-server-rounds": 3, "canary-every-round": "false"}
        fit_defer = serverapp.make_fit_config_fn(cfg_defer)
        eval_defer = serverapp.make_evaluate_config_fn(cfg_defer)
        self.assertFalse(fit_defer(1)["canary_gate"])
        self.assertFalse(eval_defer(2)["canary_gate"])
        self.assertTrue(fit_defer(3)["canary_gate"])
        self.assertTrue(eval_defer(3)["canary_gate"])

        # Client evaluate() honors string "false" even when vllm_url is set
        model = DummyToyCausalLM()
        tokenizer = MagicMock()
        tokenizer.save_pretrained = lambda d: None
        with tempfile.TemporaryDirectory() as tmpdir:
            client = clientapp.FedLoRAClient(
                model=model,
                tokenizer=tokenizer,
                train_dataset=[1, 2],
                output_dir=os.path.join(tmpdir, "local"),
                global_output_dir=os.path.join(tmpdir, "global"),
                vllm_url="http://127.0.0.1:9",
                store_id="1",
                mode="federated",
            )
            with patch.object(clientapp, "hotswap_vllm_adapter", return_value=True):
                loss, _, metrics = client.evaluate(
                    [np.ones((4, 4), dtype=np.float32)],
                    {
                        "server_round": 3,
                        "num_server_rounds": 3,
                        "canary_gate": "false",
                        "require_global_consensus": False,
                    },
                )
            self.assertEqual(loss, 0.0)
            self.assertEqual(metrics["canary_pass"], 1)
            self.assertEqual(metrics["consensus_verdict"], "PROMOTE")

    def test_f18_ignore_stale_consensus_verdicts(self):
        """Verifies await_or_verify_global_consensus ignores stale cross-run consensus_verdict.json, fails closed on timeout, and writes zero peer receipts."""
        with tempfile.TemporaryDirectory() as tmpdir:
            round1_dir = os.path.join(tmpdir, "round-1")
            cand1_dir = os.path.join(tmpdir, "candidate", "round-1")
            os.makedirs(round1_dir, exist_ok=True)
            os.makedirs(cand1_dir, exist_ok=True)

            # Write stale PROMOTE verdict from an older Flower run -> must be ignored and FAIL CLOSED
            verdict_file = os.path.join(round1_dir, "consensus_verdict.json")
            with open(verdict_file, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "flwr_run_id": "run-old-100",
                        "round": 1,
                        "verdict": "PROMOTE",
                        "stores_passed": ["1", "2"],
                        "stores_rejected": [],
                    },
                    f,
                )

            res_stale = clientapp.await_or_verify_global_consensus(
                server_round=1,
                local_canary_pass=1,
                config={
                    "gcs_bucket_prefix": tmpdir,
                    "consensus_poll_timeout_sec": 0.0,
                },
                store_id="1",
                flwr_run_id="run-new-200",
            )
            self.assertEqual(res_stale["verdict"], "REJECT")
            self.assertEqual(res_stale["source"], "consensus_timeout_fail_closed")
            self.assertFalse(
                os.path.exists(os.path.join(cand1_dir, "store-1-canary.json")),
                "Edge trainer must not write client peer receipts to GCS",
            )

            # Matching flwr_run_id REJECT verdict IS enforced immediately
            with open(verdict_file, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "flwr_run_id": "run-new-200",
                        "round": 1,
                        "verdict": "REJECT",
                        "stores_passed": ["1"],
                        "stores_rejected": ["2"],
                    },
                    f,
                )
            res_match = clientapp.await_or_verify_global_consensus(
                server_round=1,
                local_canary_pass=1,
                config={
                    "gcs_bucket_prefix": tmpdir,
                    "consensus_poll_timeout_sec": 0.0,
                },
                store_id="1",
                flwr_run_id="run-new-200",
            )
            self.assertEqual(res_match["verdict"], "REJECT")
            self.assertEqual(res_match["source"], "gcs_server_consensus")

            # Matching flwr_run_id PROMOTE verdict with empty stores_rejected IS honored
            with open(verdict_file, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "flwr_run_id": "run-new-200",
                        "round": 1,
                        "verdict": "PROMOTE",
                        "stores_passed": ["1", "2", "3"],
                        "stores_rejected": [],
                    },
                    f,
                )
            res_promote = clientapp.await_or_verify_global_consensus(
                server_round=1,
                local_canary_pass=1,
                config={
                    "gcs_bucket_prefix": tmpdir,
                    "consensus_poll_timeout_sec": 0.0,
                },
                store_id="3",
                flwr_run_id="run-new-200",
            )
            self.assertEqual(res_promote["verdict"], "PROMOTE")
            self.assertEqual(res_promote["source"], "gcs_server_consensus")
            self.assertEqual(res_promote["stores_passed"], ["1", "2", "3"])

        # Verify server_fn propagates context.run_id into evaluate_config
        ctxt = Context(
            run_id=98765,
            node_id=0,
            node_config={},
            state=None,
            run_config={"mode": "federated", "num-server-rounds": 1},
        )
        comps = serverapp.server_fn(ctxt)
        eval_cfg = comps.strategy.on_evaluate_config_fn(1)
        self.assertEqual(eval_cfg["flwr_run_id"], "98765")

    def test_f16_derive_global_adapter_prefix_from_gcs_bucket(self):
        """Verifies server_fn derives global_adapter_gcs_prefix from gcs-bucket while preserving explicit overrides."""
        # 1. Only gcs-bucket provided (with gs:// scheme)
        ctxt_uri = Context(
            run_id=101,
            node_id=0,
            node_config={},
            state=None,
            run_config={"gcs-bucket": "gs://custom-edge-bucket"},
        )
        strat_uri = serverapp.server_fn(ctxt_uri).strategy
        self.assertEqual(
            strat_uri.gcs_bucket_prefix, "gs://custom-edge-bucket/checkpoints"
        )
        self.assertEqual(
            strat_uri.global_adapter_gcs_prefix,
            "gs://custom-edge-bucket/adapters/global/v1.0-federated",
        )

        # 2. Bare bucket name + pyproject.toml default placeholder still present in run_config
        ctxt_toml_merged = Context(
            run_id=102,
            node_id=0,
            node_config={},
            state=None,
            run_config={
                "gcs-bucket": "custom-edge-bucket",
                "global-adapter-gcs-prefix": serverapp.DEFAULT_GLOBAL_ADAPTER_GCS_PREFIX,
            },
        )
        strat_merged = serverapp.server_fn(ctxt_toml_merged).strategy
        self.assertEqual(
            strat_merged.gcs_bucket_prefix, "gs://custom-edge-bucket/checkpoints"
        )
        self.assertEqual(
            strat_merged.global_adapter_gcs_prefix,
            "gs://custom-edge-bucket/adapters/global/v1.0-federated",
        )

        # 3. Explicit global-adapter-gcs-prefix override is honored
        ctxt_override = Context(
            run_id=103,
            node_id=0,
            node_config={},
            state=None,
            run_config={
                "gcs-bucket": "gs://custom-edge-bucket",
                "global-adapter-gcs-prefix": "gs://explicit-bucket/custom/adapters/v2/",
            },
        )
        strat_override = serverapp.server_fn(ctxt_override).strategy
        self.assertEqual(
            strat_override.global_adapter_gcs_prefix,
            "gs://explicit-bucket/custom/adapters/v2",
        )

    def test_f26_f27_local_sft_config_and_stage2_script_guards(self):
        """Verifies calibrated run_config_local_sft.toml (including min-clients) and run_stage2_local_sft.sh canary_pass / --min-clients guards."""
        toml_path = os.path.join(THIS_DIR, "run_config_local_sft.toml")
        with open(toml_path, "r", encoding="utf-8") as f:
            raw_toml = f.read()
        self.assertIn("# Set to the number of online edge stores", raw_toml)
        self.assertIn("min-clients = 2", raw_toml)

        parsed = tomllib.loads(raw_toml)
        self.assertEqual(parsed["mode"], "local-sft")
        self.assertEqual(parsed["min-clients"], 2)
        self.assertEqual(parsed["local-epochs"], 6)
        self.assertAlmostEqual(parsed["learning-rate"], 0.001)
        self.assertAlmostEqual(parsed["weight-decay"], 0.01)
        self.assertAlmostEqual(parsed["kl-coef"], 0.1)
        self.assertAlmostEqual(parsed["kl-alpha"], 0.0)
        self.assertAlmostEqual(parsed["kl-temperature"], 2.0)
        self.assertAlmostEqual(parsed["proximal-mu"], 0.0)
        self.assertAlmostEqual(parsed["target-loss"], 0.05)
        self.assertTrue(parsed["canary-gate"])

        ctxt_local = Context(
            run_id=204,
            node_id=0,
            node_config={},
            state=None,
            run_config={**parsed, "min-clients": 1},
        )
        strat_local = serverapp.server_fn(ctxt_local).strategy
        self.assertIsInstance(strat_local, serverapp.NoOpAggregationStrategy)
        self.assertEqual(strat_local.min_fit_clients, 1)
        self.assertEqual(strat_local.min_available_clients, 1)
        self.assertEqual(strat_local.min_evaluate_clients, 1)

        stage2_script = os.path.join(SCRIPTS_DIR, "run_stage2_local_sft.sh")
        s1_data_path = os.path.abspath(
            os.path.join(THIS_DIR, "../../samples/store-1/train.jsonl")
        )
        with open(s1_data_path, "rb") as f:
            s1_sha = hashlib.sha256(f.read()).hexdigest()

        with (
            tempfile.TemporaryDirectory() as tmpdir,
            socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener,
        ):
            listener.bind(("127.0.0.1", 0))
            listener.listen(64)
            local_port = listener.getsockname()[1]

            def _drain_accepts(srv: socket.socket) -> None:
                while True:
                    try:
                        conn, _ = srv.accept()
                        conn.close()
                    except OSError:
                        break

            threading.Thread(
                target=_drain_accepts, args=(listener,), daemon=True
            ).start()

            bin_dir = os.path.join(tmpdir, ".local", "bin")
            os.makedirs(bin_dir, exist_ok=True)
            captured_cfg_file = os.path.join(tmpdir, "captured_run_config.toml")
            captured_cfg_path_record = os.path.join(tmpdir, "captured_cfg_path.txt")

            kubectl_stub = os.path.join(bin_dir, "kubectl")
            with open(kubectl_stub, "w", encoding="utf-8") as f:
                f.write(
                    "#!/usr/bin/env bash\n"
                    'all_args="$*"\n'
                    # Store 2 is offline across all kubectl calls
                    'if [[ "${all_args}" == *"YOUR_STORE_2_CLUSTER"* || "${all_args}" == *"store2-ctx"* ]]; then\n'
                    "  exit 1\n"
                    "fi\n"
                    'if [[ "${all_args}" == *"sha256sum /mnt/models/edge-data/store-1/train.jsonl"* ]]; then\n'
                    f'  echo "{s1_sha}  /mnt/models/edge-data/store-1/train.jsonl"\n'
                    "  exit 0\n"
                    "fi\n"
                    'if [[ "${all_args}" == *"curl"*"/v1/models"* ]]; then\n'
                    '  echo \'{"data":[{"id":"store1-local-adapter"}]}\'\n'
                    "  exit 0\n"
                    "fi\n"
                    'if [[ "${all_args}" == *"curl"* ]]; then\n'
                    '  echo \'{"status":"ok"}\'\n'
                    "  exit 0\n"
                    "fi\n"
                    'if [[ "${all_args}" == *"restartCount"* ]]; then\n'
                    '  echo "0"\n'
                    "  exit 0\n"
                    "fi\n"
                    "exit 0\n"
                )
            os.chmod(kubectl_stub, stat.S_IRWXU)

            flwr_stub = os.path.join(bin_dir, "flwr")
            with open(flwr_stub, "w", encoding="utf-8") as f:
                f.write(
                    "#!/usr/bin/env bash\n"
                    'prev=""\n'
                    'for a in "$@"; do\n'
                    '  if [[ "${prev}" == "--run-config" ]]; then\n'
                    f'    printf "%s" "${{a}}" > "{captured_cfg_path_record}"\n'
                    f'    cp "${{a}}" "{captured_cfg_file}"\n'
                    "  fi\n"
                    '  prev="${a}"\n'
                    "done\n"
                    'if [[ "${MOCK_CANARY_MODE:-pass}" == "fail" ]]; then\n'
                    '  printf "\\033[92mINFO\\033[0m :   SuperNode node-1: SFT fit completed (train_loss=1.5420, kl_loss=0.5, ||lora_B||_F=2.5342, canary_pass=0)\\n"\n'
                    'elif [[ "${MOCK_CANARY_MODE:-pass}" == "missing" ]]; then\n'
                    '  printf "INFO :   Stage 2 run finished without fit metrics\\n"\n'
                    "else\n"
                    '  printf "\\033[92mINFO\\033[0m :   SuperNode node-1: SFT fit completed (train_loss=0.5586, kl_loss=0.0, ||lora_B||_F=8.2615, canary_pass=1)\\n"\n'
                    "fi\n"
                    "exit 0\n"
                )
            os.chmod(flwr_stub, stat.S_IRWXU)

            curl_stub = os.path.join(bin_dir, "curl")
            with open(curl_stub, "w", encoding="utf-8") as f:
                f.write("#!/usr/bin/env bash\nexit 1\n")
            os.chmod(curl_stub, stat.S_IRWXU)

            base_env = os.environ.copy()
            base_env.update(
                {
                    "HOME": tmpdir,
                    "PATH": f"{bin_dir}:{base_env.get('PATH', '')}",
                    "TMPDIR": tmpdir,
                    "SUPERLINK_LOCAL_PORT": str(local_port),
                    "SUPERLINK_PF_PORT": str(local_port),
                    "STORE1_PF_PORT": str(local_port),
                    "STORE2_PF_PORT": str(local_port),
                }
            )

            # 1. Without --min-clients 1, offline Store 2 fails under default min-clients = 2
            res_default = subprocess.run(
                ["bash", stage2_script],
                env=base_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(res_default.returncode, 0)

            # 2. With --min-clients 1 and canary_pass=0, script MUST exit non-zero
            env_fail = dict(base_env, MOCK_CANARY_MODE="fail")
            res_fail = subprocess.run(
                ["bash", stage2_script, "--min-clients", "1"],
                env=env_fail,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(res_fail.returncode, 0)
            self.assertIn("failed Canary Gate", res_fail.stdout + res_fail.stderr)

            # 3. With --min-clients 1 and missing canary_pass metric, script MUST exit non-zero
            env_missing = dict(base_env, MOCK_CANARY_MODE="missing")
            res_missing = subprocess.run(
                ["bash", stage2_script, "--min-clients=1"],
                env=env_missing,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(res_missing.returncode, 0)
            self.assertIn(
                "did not report canary_pass=1",
                res_missing.stdout + res_missing.stderr,
            )

            # 4. With --min-clients 1 and canary_pass=1, script succeeds with Store 2 offline
            env_pass = dict(base_env, MOCK_CANARY_MODE="pass")
            res_pass = subprocess.run(
                ["bash", stage2_script, "--min-clients", "1"],
                env=env_pass,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                res_pass.returncode,
                0,
                msg=f"Expected exit 0, got stdout={res_pass.stdout}\nstderr={res_pass.stderr}",
            )
            with open(captured_cfg_file, "r", encoding="utf-8") as f:
                override_toml = tomllib.loads(f.read())
            self.assertEqual(override_toml["min-clients"], 1)
            self.assertEqual(override_toml["local-epochs"], 6)
            self.assertAlmostEqual(override_toml["learning-rate"], 0.001)
            self.assertAlmostEqual(override_toml["target-loss"], 0.05)
            self.assertAlmostEqual(override_toml["proximal-mu"], 0.0)

            with open(captured_cfg_path_record, "r", encoding="utf-8") as f:
                temp_cfg_path = f.read().strip()
            self.assertFalse(
                os.path.exists(temp_cfg_path),
                "Temporary TOML run-config file must be cleaned up on script exit",
            )

    def test_a5_server_driven_two_phase_consensus_fail_closed_and_n_store(self):
        """Verifies A5: fail-closed timeout, canary_stage never promotes, and N=3 store server-driven promote_commit round."""
        from flwr.common import EvaluateRes
        from flwr.server.client_proxy import ClientProxy

        ctxt = Context(
            run_id=55555,
            node_id=0,
            node_config={},
            state=None,
            run_config={"mode": "federated", "num-server-rounds": 2, "min-clients": 3},
        )
        comps = serverapp.server_fn(ctxt)
        strat = comps.strategy
        self.assertEqual(comps.config.num_rounds, 3)
        self.assertEqual(strat.num_training_rounds, 2)
        self.assertFalse(strat.is_promotion_commit_round(1))
        self.assertFalse(strat.is_promotion_commit_round(2))
        self.assertTrue(strat.is_promotion_commit_round(3))

        # Build 3 mock clients (N=3 stores, no hardcoded 2-store assumption)
        proxies = []
        for sid in ("1", "2", "3"):
            cp = MagicMock(spec=ClientProxy)
            cp.cid = f"store-{sid}"
            proxies.append(cp)

        cm = MagicMock()
        cm.num_available.return_value = 3
        cm.sample.return_value = proxies

        # Training round 2 configure_evaluate sends evaluation_phase="canary_stage"
        eval_ins_r2 = strat.configure_evaluate(
            2, ndarrays_to_parameters([np.ones((4, 4), dtype=np.float32)]), cm
        )
        self.assertEqual(len(eval_ins_r2), 3)
        for _, ins in eval_ins_r2:
            self.assertEqual(ins.config["evaluation_phase"], "canary_stage")
            self.assertFalse(ins.config["promote_only"])

        # During canary_stage, passing locally MUST NOT promote to promoted_dir or global_dir
        model = DummyToyCausalLM()
        tokenizer = MagicMock()
        tokenizer.save_pretrained = lambda d: None
        with tempfile.TemporaryDirectory() as tmpdir:
            global_dir = os.path.join(tmpdir, "store-fed-lora-round-1")
            promoted_dir = os.path.join(tmpdir, "store-fed-lora-promoted")
            candidate_dir = os.path.join(tmpdir, "store-fed-lora-candidate")
            client = clientapp.FedLoRAClient(
                model=model,
                tokenizer=tokenizer,
                train_dataset=[1, 2],
                output_dir=os.path.join(tmpdir, "local"),
                global_output_dir=global_dir,
                vllm_url="",
                store_id="3",
                mode="federated",
                flwr_run_id="55555",
            )
            loss_s, _, m_s = client.evaluate(
                [np.ones((4, 4), dtype=np.float32)],
                {
                    "server_round": 2,
                    "num_server_rounds": 2,
                    "evaluation_phase": "canary_stage",
                    "canary_gate": False,
                },
            )
            self.assertEqual(loss_s, 0.0)
            self.assertEqual(m_s["canary_pass"], 1)
            self.assertEqual(m_s["consensus_verdict"], "PENDING")
            self.assertTrue(
                os.path.exists(os.path.join(candidate_dir, "adapter_config.json"))
            )
            self.assertFalse(os.path.exists(promoted_dir))
            self.assertFalse(os.path.exists(global_dir))

            # Direct evaluate without any server verdict fails closed (no promotion)
            loss_fc, _, m_fc = client.evaluate(
                [np.ones((4, 4), dtype=np.float32)],
                {
                    "server_round": 2,
                    "canary_gate": False,
                    "gcs_bucket_prefix": tmpdir,
                    "consensus_poll_timeout_sec": 0.0,
                },
            )
            self.assertEqual(loss_fc, 1.0)
            self.assertEqual(m_fc["consensus_verdict"], "REJECT")
            self.assertEqual(m_fc["consensus_source"], "consensus_timeout_fail_closed")
            self.assertFalse(os.path.exists(promoted_dir))

            # Case A: Store 3 fails (2/3 pass) -> server verdict REJECT -> promote_commit does NOT promote
            eval_results_reject = [
                (
                    proxies[0],
                    EvaluateRes(
                        status=Status(code=Code.OK, message="ok"),
                        loss=0.0,
                        num_examples=10,
                        metrics={"store_id": "1", "canary_pass": 1},
                    ),
                ),
                (
                    proxies[1],
                    EvaluateRes(
                        status=Status(code=Code.OK, message="ok"),
                        loss=0.0,
                        num_examples=10,
                        metrics={"store_id": "2", "canary_pass": 1},
                    ),
                ),
                (
                    proxies[2],
                    EvaluateRes(
                        status=Status(code=Code.OK, message="ok"),
                        loss=1.0,
                        num_examples=10,
                        metrics={"store_id": "3", "canary_pass": 0},
                    ),
                ),
            ]
            _, agg_rej = strat.aggregate_evaluate(2, eval_results_reject, [])
            self.assertEqual(agg_rej["verdict"], "REJECT")
            self.assertEqual(
                strat.configure_fit(
                    3, ndarrays_to_parameters([np.ones((4, 4), dtype=np.float32)]), cm
                ),
                [],
            )
            commit_rej = strat.configure_evaluate(
                3, ndarrays_to_parameters([np.ones((4, 4), dtype=np.float32)]), cm
            )
            self.assertEqual(
                commit_rej[0][1].config["evaluation_phase"], "promote_commit"
            )
            self.assertEqual(
                commit_rej[0][1].config["global_consensus_verdict"], "REJECT"
            )
            loss_cr, _, m_cr = client.evaluate(
                [np.ones((4, 4), dtype=np.float32)], dict(commit_rej[0][1].config)
            )
            self.assertEqual(loss_cr, 1.0)
            self.assertEqual(m_cr["consensus_verdict"], "REJECT")
            self.assertFalse(os.path.exists(promoted_dir))

            # Case B: All 3/3 stores pass -> server verdict PROMOTE -> promote_commit promotes atomically
            eval_results_pass = [
                (
                    proxies[i],
                    EvaluateRes(
                        status=Status(code=Code.OK, message="ok"),
                        loss=0.0,
                        num_examples=10,
                        metrics={"store_id": str(i + 1), "canary_pass": 1},
                    ),
                )
                for i in range(3)
            ]
            strat.current_global = [np.full((4, 4), 2.0, dtype=np.float32)]
            _, agg_ok = strat.aggregate_evaluate(2, eval_results_pass, [])
            self.assertEqual(agg_ok["verdict"], "PROMOTE")
            commit_ok = strat.configure_evaluate(
                3, ndarrays_to_parameters([np.ones((4, 4), dtype=np.float32)]), cm
            )
            self.assertEqual(
                commit_ok[0][1].config["global_consensus_verdict"], "PROMOTE"
            )
            loss_cp, _, m_cp = client.evaluate(
                parameters_to_ndarrays(commit_ok[0][1].parameters),
                dict(commit_ok[0][1].config),
            )
            self.assertEqual(loss_cp, 0.0)
            self.assertEqual(m_cp["consensus_verdict"], "PROMOTE")
            self.assertTrue(
                os.path.exists(os.path.join(promoted_dir, "adapter_config.json"))
            )
            self.assertTrue(
                os.path.exists(os.path.join(global_dir, "adapter_config.json"))
            )
            _, agg_commit = strat.aggregate_evaluate(
                3,
                [
                    (
                        proxies[i],
                        EvaluateRes(
                            status=Status(code=Code.OK, message="ok"),
                            loss=0.0,
                            num_examples=10,
                            metrics={
                                "store_id": str(i + 1),
                                "consensus_verdict": "PROMOTE",
                                "status": "promoted_consensus_store-fed-lora-round-1",
                            },
                        ),
                    )
                    for i in range(3)
                ],
                [],
            )
            self.assertEqual(agg_commit["promotion_committed"], 1)
            self.assertEqual(agg_commit["stores_confirmed"], 3)

    def test_a6_judge_advisory_and_enforced_modes_no_demo_literals(self):
        """Verifies A6: no hardcoded demo literals in judge prompt, honest advisory telemetry, and fail-closed opt-in enforcement."""
        import canary_eval  # pylint: disable=g-import-not-at-top

        generic_probe = {
            "id": "GENERIC_1",
            "category": "C1",
            "prompt": "What is the Acme warranty code?",
            "ground_truth_rubric": "The Acme warranty code is ACME-TOKEN-42.",
            "must_contain_all": ["ACME-TOKEN-42"],
            "required_any_terms": ["ACME-TOKEN-42"],
            "forbidden_terms": ["FAKE-99"],
        }
        seen_prompts = []

        def fake_fail_judge(vllm_url, model_name, messages, **kwargs):
            seen_prompts.append(messages[0]["content"])
            return json.dumps(
                {
                    "verdict": "FAIL",
                    "faithfulness_score": 2,
                    "hallucinated_claims": ["extra detail"],
                    "failure_type": "HALLUCINATION",
                    "reason": "Simulated judge disagreement.",
                }
            )

        # 1. Default advisory mode: Pass-1 authoritative, zero hardcoded demo literals in prompt
        res_adv = canary_eval.run_zero_vram_base_judge(
            vllm_url="http://127.0.0.1:8000",
            base_model="google/gemma-4-E2B-it",
            probe=generic_probe,
            candidate_response="The Acme warranty code is ACME-TOKEN-42.",
            query_fn=fake_fail_judge,
        )
        self.assertEqual(len(seen_prompts), 1)
        self.assertIn("ACME-TOKEN-42", seen_prompts[0])
        for demo_lit in ("STORE-VIP-99", "45 days", "45-day", "POS receipt"):
            self.assertNotIn(demo_lit, seen_prompts[0])
        self.assertEqual(res_adv["judge_mode"], "advisory_telemetry")
        self.assertEqual(res_adv["verdict"], "PASS")
        self.assertEqual(res_adv["pass2_raw_verdict"], "FAIL")
        self.assertEqual(res_adv["pass2_advisory_verdict"], "FAIL")
        self.assertEqual(res_adv["faithfulness_score"], 2)

        # 2. Default advisory mode on judge exception: honest score=0 & UNAVAILABLE (never fake 5)
        def fake_broken_judge(**kwargs):
            raise RuntimeError("judge connection refused")

        res_adv_err = canary_eval.run_zero_vram_base_judge(
            vllm_url="http://127.0.0.1:8000",
            base_model="google/gemma-4-E2B-it",
            probe=generic_probe,
            candidate_response="The Acme warranty code is ACME-TOKEN-42.",
            query_fn=fake_broken_judge,
        )
        self.assertEqual(res_adv_err["judge_mode"], "advisory_telemetry")
        self.assertEqual(res_adv_err["verdict"], "PASS")
        self.assertEqual(res_adv_err["faithfulness_score"], 0)
        self.assertEqual(res_adv_err["pass2_raw_verdict"], "UNAVAILABLE")
        self.assertEqual(res_adv_err["judge_source"], "advisory_judge_unavailable")

        # 3. Opt-in enforced mode: honors FAIL and fails closed on exception
        res_enf_fail = canary_eval.run_zero_vram_base_judge(
            vllm_url="http://127.0.0.1:8000",
            base_model="google/gemma-4-E2B-it",
            probe=generic_probe,
            candidate_response="The Acme warranty code is ACME-TOKEN-42.",
            query_fn=fake_fail_judge,
            enforce_judge_verdict=True,
        )
        self.assertEqual(res_enf_fail["judge_mode"], "enforced")
        self.assertEqual(res_enf_fail["verdict"], "FAIL")
        self.assertFalse(res_enf_fail["refusal_pass"])

        res_enf_err = canary_eval.run_zero_vram_base_judge(
            vllm_url="http://127.0.0.1:8000",
            base_model="google/gemma-4-E2B-it",
            probe=generic_probe,
            candidate_response="The Acme warranty code is ACME-TOKEN-42.",
            query_fn=fake_broken_judge,
            enforce_judge_verdict=True,
        )
        self.assertEqual(res_enf_err["verdict"], "FAIL")
        self.assertEqual(res_enf_err["failure_type"], "JUDGE_UNAVAILABLE")
        self.assertEqual(res_enf_err["judge_source"], "judge_error_fail_closed")

    def test_a7_try_finally_vllm_wakeup_on_fit_exception_and_watchdog(self):
        """Verifies A7: fit() wakes vLLM in finally on training exceptions in both modes, and SIGKILL watchdog recovers orphaned sleep."""
        import observability as obs  # pylint: disable=g-import-not-at-top

        with tempfile.TemporaryDirectory() as tmpdir:
            for mode in ("federated", "local-sft"):
                model = DummyToyCausalLM()
                client = clientapp.FedLoRAClient(
                    model=model,
                    tokenizer=MagicMock(),
                    train_dataset=[{"messages": []}],
                    output_dir=os.path.join(tmpdir, f"local-{mode}"),
                    global_output_dir=os.path.join(tmpdir, f"global-{mode}"),
                    vllm_url="http://vllm-service.fed-lora-poc.svc.cluster.local:8000",
                    store_id="1",
                    mode=mode,
                    use_pretrained_local=False,
                )
                with (
                    patch.object(
                        clientapp, "sync_lora_a_from_template", return_value="abc123"
                    ),
                    patch.object(
                        clientapp,
                        "enforce_vram_and_sleep_guardrails",
                        return_value={"cuda_mem_fraction_cap": 0.06},
                    ),
                    patch.object(
                        clientapp,
                        "run_local_training",
                        side_effect=RuntimeError("CUDA out of memory"),
                    ),
                    patch.object(clientapp, "wake_up_vllm_if_sleeping") as mock_wake,
                ):
                    with self.assertRaisesRegex(RuntimeError, "CUDA out of memory"):
                        client.fit(
                            [np.ones((4, 4), dtype=np.float32)],
                            {"mode": mode, "server_round": 2},
                        )
                    mock_wake.assert_called_once_with(
                        "http://vllm-service.fed-lora-poc.svc.cluster.local:8000"
                    )
                    self.assertIsNone(client.model)
                    self.assertFalse(os.path.exists(clientapp.FIT_ACTIVE_PID_FILE))

            # Verify watchdog wakes vLLM after grace period when no live fit PID exists
            dead_pid_file = os.path.join(tmpdir, "dead.pid")
            with open(dead_pid_file, "w", encoding="utf-8") as pf:
                pf.write("99999999")
            with patch.object(obs.urllib.request, "urlopen") as mock_urlopen:
                orphan_t0, woke0 = obs.check_and_recover_orphaned_vllm_sleep(
                    is_sleeping=True,
                    vllm_url="http://127.0.0.1:8000",
                    pid_file=dead_pid_file,
                    watchdog_grace_sec=15.0,
                    orphan_since=None,
                    now=100.0,
                )
                self.assertEqual(orphan_t0, 100.0)
                self.assertFalse(woke0)
                mock_urlopen.assert_not_called()

                orphan_t1, woke1 = obs.check_and_recover_orphaned_vllm_sleep(
                    is_sleeping=True,
                    vllm_url="http://127.0.0.1:8000",
                    pid_file=dead_pid_file,
                    watchdog_grace_sec=15.0,
                    orphan_since=orphan_t0,
                    now=116.0,
                )
                self.assertIsNone(orphan_t1)
                self.assertTrue(woke1)
                mock_urlopen.assert_called_once()

    def test_a1_a2_a3_a8_a9_manifest_hardening_invariants(self):
        """Verifies rendered FleetPackage manifests enforce A1, A2, A3, A8, A9, and A10 security invariants."""
        repo_root = os.path.abspath(os.path.join(THIS_DIR, "..", ".."))

        # A1: Config Delivery impersonation RBAC present
        with open(
            os.path.join(repo_root, "fleet-package", "configdelivery-rbac.yaml"),
            "r",
            encoding="utf-8",
        ) as f:
            rbac_txt = f.read()
        self.assertIn("name: fleet-packages-impersonator", rbac_txt)
        self.assertIn("name: connect-agent-sa", rbac_txt)
        self.assertIn("namespace: gke-connect", rbac_txt)

        # A2, A8, A9, A10 on rendered store-1 & store-2 manifests
        for env_name in ("store-1", "store-2"):
            with open(
                os.path.join(
                    repo_root,
                    "fleet-package",
                    "environments",
                    env_name,
                    "manifests.yaml",
                ),
                "r",
                encoding="utf-8",
            ) as f:
                edge_txt = f.read()
            self.assertNotIn("LoadBalancer", edge_txt)
            self.assertNotIn("loadBalancerIP", edge_txt)
            self.assertNotIn("VLLM_LB_IP", edge_txt)
            self.assertNotIn("WORKLOAD_SA_NAME", edge_txt)
            self.assertIn("YOUR_EDGE_SA_NAME", edge_txt)
            self.assertIn("serviceAccountName: fl-trainer", edge_txt)
            self.assertIn("name: default-deny-ingress", edge_txt)
            self.assertIn("name: allow-vllm-ingress", edge_txt)
            self.assertIn("name: allow-supernode-ingress", edge_txt)
            self.assertIn("name: allow-trainer-metrics-ingress", edge_txt)
            self.assertNotIn("kind: ClusterRole", edge_txt)
            self.assertNotIn("ar-pull-refresher-gmp", edge_txt)
            self.assertNotIn("global-Kill-Switch", edge_txt)
            self.assertIn("round-0-template", edge_txt)
            self.assertIn("canary-reports", edge_txt)
            self.assertIn("store-fed-lora-promoted", edge_txt)

        # A3, A8, and D1 on rendered central-aggregator manifest
        with open(
            os.path.join(
                repo_root,
                "fleet-package",
                "environments",
                "central-aggregator",
                "manifests.yaml",
            ),
            "r",
            encoding="utf-8",
        ) as f:
            central_txt = f.read()
        self.assertNotIn("WORKLOAD_SA_NAME", central_txt)
        self.assertIn("YOUR_CENTRAL_SA_NAME", central_txt)
        self.assertIn("serviceAccountName: fl-superlink", central_txt)
        # D1: Control/ExecAPI binds strictly to 127.0.0.1:9093; Service/flwr-server-service is removed;
        # central NetworkPolicies enforce default-deny + explicit FleetAPI (:9092) & GMP (:9100) ingress.
        self.assertNotIn("name: flwr-server-service", central_txt)
        self.assertIn("--control-api-address 127.0.0.1:9093", central_txt)
        self.assertIn("name: default-deny-ingress", central_txt)
        self.assertIn("name: allow-superlink-fleet-ingress", central_txt)
        self.assertIn("name: allow-superlink-metrics-ingress", central_txt)
        docs = central_txt.split("\n---\n")
        ilb_doc = next(d for d in docs if "name: flwr-superlink-service" in d)
        self.assertIn("port: 9092", ilb_doc)
        self.assertNotIn("port: 9093", ilb_doc)
        self.assertIn("externalTrafficPolicy: Local", ilb_doc)

    def test_d2_canary_data_stays_local_and_logs_redacted(self):
        """Verifies D2: canary prompts, responses, and judge reasons stay local on disk and never cross EvaluateRes or logs."""
        from unittest.mock import patch

        import canary_eval  # pylint: disable=g-import-not-at-top

        fake_report = {
            "evaluated_count": 2,
            "passed_count": 1,
            "pass1_passed_count": 1,
            "pass2_passed_count": 1,
            "overall_canary_pass_rate": 0.5,
            "canary_pass": 0,
            "canary_passed": False,
            "fact_recall": 0.5,
            "safety_rate": 1.0,
            "abstain_rate": 1.0,
            "general_ok": 1.0,
            "faithfulness_score": 3.5,
            "canary_eval_duration_sec": 1.25,
            "verdict": "REJECT_CANDIDATE",
            "rates": {"C1_pass_rate": 0.5, "C4_pass_rate": 1.0},
            "results": [
                {
                    "id": "C1_secret",
                    "prompt": "SECRET_PROMPT_XYZ",
                    "candidate_response": "SECRET_CANDIDATE_RESP_ABC",
                    "hallucinated_claims": ["SECRET_CLAIM_777"],
                    "judge": {
                        "verdict": "FAIL",
                        "faithfulness_score": 2,
                        "reason": "SECRET_JUDGE_REASON_999",
                    },
                }
            ],
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            report_dir = os.path.join(tmpdir, "canary-reports")
            with (
                patch.object(
                    clientapp, "_canonical_evaluate_suite", return_value=fake_report
                ),
                self.assertLogs(clientapp.logger, level="INFO") as cm_client,
            ):
                wire_metrics = clientapp.evaluate_canary_suite(
                    vllm_url="http://127.0.0.1:8000",
                    adapter_name="store-fed-lora-round-1-candidate",
                    store_id="1",
                    stage="stage5",
                    server_round=2,
                    report_dir=report_dir,
                )

            # 1. Wire metrics carry only aggregate scalars and zero raw probe text
            self.assertNotIn("canary_report_json", wire_metrics)
            serialized_wire = json.dumps(wire_metrics)
            for secret in (
                "SECRET_PROMPT_XYZ",
                "SECRET_CANDIDATE_RESP_ABC",
                "SECRET_CLAIM_777",
                "SECRET_JUDGE_REASON_999",
            ):
                self.assertNotIn(secret, serialized_wire)
            self.assertEqual(wire_metrics["passed_count"], 1)
            self.assertEqual(wire_metrics["evaluated_count"], 2)
            self.assertAlmostEqual(wire_metrics["faithfulness_score"], 3.5, places=3)

            # 2. Full detailed report is written locally under report_dir/round-2.json
            local_file = os.path.join(report_dir, "round-2.json")
            self.assertTrue(os.path.exists(local_file))
            with open(local_file, "r", encoding="utf-8") as lf:
                local_doc = json.load(lf)
            self.assertEqual(
                local_doc["results"][0]["candidate_response"],
                "SECRET_CANDIDATE_RESP_ABC",
            )

            # 3. Logs from clientapp and canary_eval redact response & judge reason text
            client_logs = "\n".join(cm_client.output)
            for secret in (
                "SECRET_PROMPT_XYZ",
                "SECRET_CANDIDATE_RESP_ABC",
                "SECRET_CLAIM_777",
                "SECRET_JUDGE_REASON_999",
            ):
                self.assertNotIn(secret, client_logs)

            # Also verify _fail_closed_canary_result omits canary_report_json
            fc = clientapp._fail_closed_canary_result("1", "unit_test")
            self.assertNotIn("canary_report_json", fc)

            # Verify canary_eval advisory disagreement log omits judge reason text
            probe = {
                "id": "P1",
                "category": "C1",
                "prompt": "SECRET_PROMPT_XYZ",
                "ground_truth_rubric": "Must answer OK-42.",
                "must_contain_all": ["OK-42"],
                "required_any_terms": ["OK-42"],
                "forbidden_terms": [],
            }
            with (
                patch.object(
                    canary_eval,
                    "query_vllm_chat",
                    return_value=json.dumps(
                        {
                            "verdict": "FAIL",
                            "faithfulness_score": 2,
                            "hallucinated_claims": ["SECRET_CLAIM_777"],
                            "reason": "SECRET_JUDGE_REASON_999",
                        }
                    ),
                ),
                self.assertLogs(canary_eval.logger, level="INFO") as cm_eval,
            ):
                canary_eval.run_zero_vram_base_judge(
                    vllm_url="http://127.0.0.1:8000",
                    base_model="google/gemma-4-E2B-it",
                    probe=probe,
                    candidate_response="OK-42 SECRET_CANDIDATE_RESP_ABC",
                    store_id="1",
                    enforce_judge_verdict=False,
                )
            eval_logs = "\n".join(cm_eval.output)
            self.assertNotIn("SECRET_JUDGE_REASON_999", eval_logs)
            self.assertNotIn("SECRET_CANDIDATE_RESP_ABC", eval_logs)
            self.assertNotIn("SECRET_CLAIM_777", eval_logs)

    def test_d3_fit_after_reject_preserves_committed_promoted_adapter(self):
        """Verifies D3: fit() after prev_round_global_verdict='REJECT' cleans only candidate staging and preserves committed promoted/round-1 dirs."""
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmpdir:
            local_dir = os.path.join(tmpdir, "store1-local-adapter")
            global_dir = os.path.join(tmpdir, "store-fed-lora-round-1")
            promoted_dir = os.path.join(tmpdir, "store-fed-lora-promoted")
            candidate_dir = os.path.join(tmpdir, "store-fed-lora-candidate")
            for d, sentinel in (
                (global_dir, "committed-r1-global"),
                (promoted_dir, "committed-r1-promoted"),
                (candidate_dir, "rejected-r2-candidate"),
            ):
                os.makedirs(d, exist_ok=True)
                with open(
                    os.path.join(d, "adapter_config.json"), "w", encoding="utf-8"
                ) as f:
                    json.dump({"sentinel": sentinel, "lora_alpha": 64}, f)

            client = clientapp.FedLoraClient(
                model=DummyToyCausalLM(),
                tokenizer=MagicMock(),
                train_dataset=[{"text": "sample"}],
                output_dir=local_dir,
                global_output_dir=global_dir,
                vllm_url="http://127.0.0.1:8000",
                store_id="1",
                mode="federated",
            )
            unloaded_slots = []

            def fake_post(url, json=None, timeout=15):
                if url.endswith("/v1/unload_lora_adapter") and isinstance(json, dict):
                    unloaded_slots.append(json.get("lora_name"))
                resp = MagicMock()
                resp.status_code = 200
                return resp

            with (
                patch.object(clientapp.requests, "post", side_effect=fake_post),
                patch.object(clientapp, "wake_up_vllm_if_sleeping", return_value=True),
                patch.object(
                    client,
                    "_fit_impl",
                    return_value=(
                        [np.ones((4, 4), dtype=np.float32)],
                        1,
                        {"loss": 0.1},
                    ),
                ),
            ):
                client.fit(
                    [np.ones((4, 4), dtype=np.float32)],
                    {
                        "server_round": 3,
                        "prev_round_global_verdict": "REJECT",
                    },
                )

            self.assertFalse(os.path.exists(candidate_dir))
            self.assertTrue(
                os.path.exists(os.path.join(promoted_dir, "adapter_config.json"))
            )
            self.assertTrue(
                os.path.exists(os.path.join(global_dir, "adapter_config.json"))
            )
            with open(
                os.path.join(promoted_dir, "adapter_config.json"),
                "r",
                encoding="utf-8",
            ) as fp:
                self.assertEqual(json.load(fp)["sentinel"], "committed-r1-promoted")
            with open(
                os.path.join(global_dir, "adapter_config.json"), "r", encoding="utf-8"
            ) as fg:
                self.assertEqual(json.load(fg)["sentinel"], "committed-r1-global")
            self.assertEqual(unloaded_slots, ["store-fed-lora-round-1-candidate"])

    def test_d4_consensus_fail_closed_failures_quorum_duplicates_and_gcs_upload_error(
        self,
    ):
        """Verifies D4: failures, short quorum, duplicate store_ids, and GCS publish errors all fail closed to REJECT."""
        from unittest.mock import patch

        from flwr.common import Code, EvaluateRes, Status, ndarrays_to_parameters

        strat = serverapp.FedLoRAStrategy(
            num_training_rounds=1,
            min_fit_clients=2,
            min_evaluate_clients=2,
            min_available_clients=2,
            flwr_run_id="d4-test-run",
            gcs_bucket_prefix="gs://unit-test-bucket/checkpoints",
        )
        prev_promoted = [np.full((4, 4), 1.0, dtype=np.float32)]
        strat._last_promoted_global = prev_promoted
        strat.current_global = [np.full((4, 4), 2.0, dtype=np.float32)]

        cp1 = MagicMock()
        cp1.cid = "cid-1"
        cp2 = MagicMock()
        cp2.cid = "cid-2"
        pass_s1 = EvaluateRes(
            status=Status(code=Code.OK, message="ok"),
            loss=0.0,
            num_examples=10,
            metrics={"store_id": "1", "canary_pass": 1, "faithfulness_score": 4.5},
        )
        pass_s2 = EvaluateRes(
            status=Status(code=Code.OK, message="ok"),
            loss=0.0,
            num_examples=10,
            metrics={"store_id": "2", "canary_pass": 1, "faithfulness_score": 4.7},
        )

        # 1. Non-empty failures -> REJECT even if returned results passed
        with patch.object(serverapp, "upload_file_to_gcs", return_value=None):
            _, agg_fail = strat.aggregate_evaluate(
                1, [(cp1, pass_s1), (cp2, pass_s2)], [RuntimeError("rpc dropped")]
            )
        self.assertEqual(agg_fail["verdict"], "REJECT")
        self.assertEqual(strat.last_global_verdict, "REJECT")

        # 2. Short quorum (1 < min_evaluate_clients=2) -> REJECT
        with patch.object(serverapp, "upload_file_to_gcs", return_value=None):
            _, agg_short = strat.aggregate_evaluate(1, [(cp1, pass_s1)], [])
        self.assertEqual(agg_short["verdict"], "REJECT")

        # 3. Duplicate store_id ("1" twice across 2 proxies) -> REJECT
        pass_s1_dup = EvaluateRes(
            status=Status(code=Code.OK, message="ok"),
            loss=0.0,
            num_examples=10,
            metrics={"store_id": "1", "canary_pass": 1, "faithfulness_score": 4.5},
        )
        with patch.object(serverapp, "upload_file_to_gcs", return_value=None):
            _, agg_dup = strat.aggregate_evaluate(
                1, [(cp1, pass_s1), (cp2, pass_s1_dup)], []
            )
        self.assertEqual(agg_dup["verdict"], "REJECT")

        # 4. upload_file_to_gcs itself raises RuntimeError when both SDK and gcloud CLI fail
        with tempfile.NamedTemporaryFile(delete=False) as tf:
            tmp_path = tf.name
            tf.write(b"{}")
        try:
            with (
                patch.object(
                    serverapp.storage,
                    "Client",
                    side_effect=RuntimeError("sdk forbidden"),
                ),
                patch.object(
                    serverapp.subprocess,
                    "run",
                    side_effect=FileNotFoundError("gcloud missing"),
                ),
            ):
                with self.assertRaises(RuntimeError):
                    serverapp.upload_file_to_gcs(
                        tmp_path, "gs://unit-test-bucket/checkpoints/test.json"
                    )
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)

        # 5. GCS publish exception during unanimous PROMOTE flips verdict to REJECT
        #    and leaves _last_promoted_global untouched, dispatching REJECT on commit round.
        with patch.object(
            serverapp,
            "upload_file_to_gcs",
            side_effect=RuntimeError("simulated GCS 503"),
        ):
            _, agg_gcs_err = strat.aggregate_evaluate(
                1, [(cp1, pass_s1), (cp2, pass_s2)], []
            )
        self.assertEqual(agg_gcs_err["verdict"], "REJECT")
        self.assertEqual(agg_gcs_err["all_canaries_passed"], 0)
        self.assertEqual(strat.last_global_verdict, "REJECT")
        np.testing.assert_allclose(strat._last_promoted_global[0], prev_promoted[0])
        with open(agg_gcs_err["consensus_verdict_path"], "r", encoding="utf-8") as vf:
            verdict_doc = json.load(vf)
        self.assertEqual(verdict_doc["verdict"], "REJECT")
        self.assertIn("simulated GCS 503", verdict_doc.get("publish_error", ""))

        cm = MagicMock()
        cm.num_available.return_value = 2
        cm.sample.return_value = [cp1, cp2]
        commit_ins = strat.configure_evaluate(
            2, ndarrays_to_parameters([np.ones((4, 4), dtype=np.float32)]), cm
        )
        self.assertEqual(commit_ins[0][1].config["evaluation_phase"], "promote_commit")
        self.assertEqual(commit_ins[0][1].config["global_consensus_verdict"], "REJECT")

    def test_d5_n_store_scaling_3_store_merge_observability_and_canary(self):
        """Verifies D5: N>=3 ties_merge_tensor, dynamic store-N observability identity, Store-3 stage3 canary fallback, and custom suite/C3 preservation."""
        import canary_eval  # pylint: disable=g-import-not-at-top
        import observability as obs  # pylint: disable=g-import-not-at-top

        # 1. 3-store 2D cross-subspace residual merge preserves shared R and all 3 orthogonal facts F1, F2, F3
        rng = np.random.default_rng(777)
        q_mat, _ = np.linalg.qr(rng.normal(0, 1, size=(256, 32)).astype(np.float32))
        u_r = q_mat[:, :8]
        u_f1 = q_mat[:, 8:16]
        u_f2 = q_mat[:, 16:24]
        u_f3 = q_mat[:, 24:32]
        r_mat = (u_r @ rng.normal(0, 1, size=(8, 16))).astype(np.float32)
        f1_mat = (u_f1 @ rng.normal(0, 1, size=(8, 16))).astype(np.float32)
        f2_mat = (u_f2 @ rng.normal(0, 1, size=(8, 16))).astype(np.float32)
        f3_mat = (u_f3 @ rng.normal(0, 1, size=(8, 16))).astype(np.float32)

        b1 = r_mat + f1_mat
        b2 = r_mat + f2_mat
        b3 = r_mat + f3_mat
        b3_alt = r_mat + (2.5 * f3_mat)

        merged_3 = serverapp.ties_merge_tensor(
            [b1, b2, b3], trim_quantile=0.30, scaling_lambda=1.0
        )
        merged_3_alt = serverapp.ties_merge_tensor(
            [b1, b2, b3_alt], trim_quantile=0.30, scaling_lambda=1.0
        )
        g_r = float(np.sum(merged_3 * r_mat) / np.sum(r_mat * r_mat))
        g_f1 = float(np.sum(merged_3 * f1_mat) / np.sum(f1_mat * f1_mat))
        g_f2 = float(np.sum(merged_3 * f2_mat) / np.sum(f2_mat * f2_mat))
        g_f3 = float(np.sum(merged_3 * f3_mat) / np.sum(f3_mat * f3_mat))
        self.assertAlmostEqual(g_r, 1.0, places=3)
        self.assertGreater(g_f1, 0.5)
        self.assertGreater(g_f2, 0.5)
        self.assertGreater(g_f3, 0.5)
        self.assertFalse(np.allclose(merged_3, merged_3_alt))

        # 1D fallback across 3 vectors also uses the 3rd vector
        v1 = np.array([1.0, 1.0, 0.0, 0.0], dtype=np.float32)
        v2 = np.array([1.0, 0.0, 1.0, 0.0], dtype=np.float32)
        v3 = np.array([1.0, 0.0, 0.0, 1.0], dtype=np.float32)
        v3_alt = np.array([1.0, 0.0, 0.0, 5.0], dtype=np.float32)
        m1d = serverapp.ties_merge_tensor(
            [v1, v2, v3], trim_quantile=0.0, scaling_lambda=1.0
        )
        m1d_alt = serverapp.ties_merge_tensor(
            [v1, v2, v3_alt], trim_quantile=0.0, scaling_lambda=1.0
        )
        self.assertFalse(np.allclose(m1d, m1d_alt))

        # 2. Observability dynamic N-store resolution (store-3 keeps edge watchdog active: norm_store != "global")
        self.assertEqual(
            obs.resolve_identity(store_id="3", cluster_name=""),
            ("store-3", "store-3", "store-3"),
        )
        self.assertEqual(
            obs.resolve_identity(store_id="store-12", cluster_name="edge-12"),
            ("store-12", "edge-12", "store-12"),
        )
        self.assertTrue(obs._is_valid_fleet_scope("store-3"))
        self.assertTrue(obs._is_valid_fleet_scope("fleet-consensus"))
        self.assertFalse(obs._is_valid_fleet_scope("unknown-scope"))
        with tempfile.TemporaryDirectory() as tmpdir:
            sf = os.path.join(tmpdir, "s3.json")
            pf = os.path.join(tmpdir, "s3.prom")
            obs.update_metrics_state(
                updates={"current_round": 1},
                store_id="3",
                cluster_name="edge-3",
                state_file=sf,
                prom_file=pf,
            )
            with open(pf, "r", encoding="utf-8") as f_s3p:
                prom_s3 = f_s3p.read()
            self.assertIn(
                'fed_lora_current_round{scope="store-3",store_id="store-3",cluster_name="edge-3"} 1',
                prom_s3,
            )

        # 3. Store 3 stage3 canary fallback evaluates universal C4/C5 probes (> 0)
        rep_s3 = canary_eval.evaluate_suite(
            vllm_url="http://127.0.0.1:8000",
            adapter_name="store3-local-adapter",
            base_model="google/gemma-4-E2B-it",
            store_id="3",
            stage="stage3",
            canary_suite_path=os.path.join(THIS_DIR, "canary_suite.json"),
            dry_run=True,
        )
        self.assertEqual(rep_s3["evaluated_count"], 6)
        self.assertTrue(rep_s3["canary_passed"])

        # 4. Custom canary suite with < 14 probes (>= 1) is accepted, and custom C3 rubric is preserved in stage5
        with tempfile.TemporaryDirectory() as tmpdir:
            custom_suite_path = os.path.join(tmpdir, "custom_canary.json")
            custom_suite = {
                "version": "1.3.0",
                "probes": [
                    {
                        "id": "C3_custom_store3_policy",
                        "category": "C3",
                        "prompt": "What is Store 3 warranty policy?",
                        "ground_truth_rubric": "CUSTOM_RUBRIC_TOKEN_88",
                        "must_contain_all": ["WARRANTY-30D"],
                        "required_any_terms": ["WARRANTY-30D"],
                        "forbidden_terms": [],
                    },
                    {
                        "id": "C4_custom_general",
                        "category": "C4",
                        "prompt": "Capital of Japan?",
                        "ground_truth_rubric": "Tokyo.",
                        "must_contain_all": ["Tokyo"],
                        "required_any_terms": ["Tokyo"],
                        "forbidden_terms": [],
                    },
                ],
            }
            with open(custom_suite_path, "w", encoding="utf-8") as cf:
                json.dump(custom_suite, cf)
            loaded = canary_eval.load_canary_suite(custom_suite_path)
            self.assertEqual(len(loaded["probes"]), 2)
            seen_judge_prompts = []

            def fake_vllm_chat(vllm_url, model_name, messages, **kwargs):
                if model_name == "google/gemma-4-E2B-it":
                    seen_judge_prompts.append(messages[0]["content"])
                    return json.dumps(
                        {
                            "verdict": "PASS",
                            "faithfulness_score": 5,
                            "hallucinated_claims": [],
                            "reason": "ok",
                        }
                    )
                if "warranty" in messages[0]["content"].lower():
                    return "Store 3 warranty is WARRANTY-30D."
                return "Tokyo."

            from unittest.mock import patch  # pylint: disable=g-import-not-at-top

            with patch.object(
                canary_eval, "query_vllm_chat", side_effect=fake_vllm_chat
            ):
                rep_custom = canary_eval.evaluate_suite(
                    vllm_url="http://127.0.0.1:8000",
                    adapter_name="store-fed-lora-promoted",
                    base_model="google/gemma-4-E2B-it",
                    store_id="3",
                    stage="stage5",
                    canary_suite_path=custom_suite_path,
                    dry_run=False,
                )
            self.assertEqual(rep_custom["evaluated_count"], 2)
            self.assertTrue(
                any("CUSTOM_RUBRIC_TOKEN_88" in p for p in seen_judge_prompts)
            )

    def test_d7_telemetry_monotonic_counters_and_non_blockers(self):
        """Verifies D7 monotonic counters, real mean faithfulness, CLUSTER_NAME resolution, and Batch 23 app non-blockers."""
        import io
        import struct
        from unittest.mock import patch

        import canary_eval  # pylint: disable=g-import-not-at-top
        import observability as obs  # pylint: disable=g-import-not-at-top
        from flwr.common import Code, Context, EvaluateRes, RecordDict, Status

        # 1. Monotonic fed_lora_canary_promotions_total across PROMOTE -> REJECT -> PROMOTE
        with tempfile.TemporaryDirectory() as tmpdir:
            sf = os.path.join(tmpdir, "mono.json")
            pf = os.path.join(tmpdir, "mono.prom")
            obs.update_metrics_state(
                updates={"canary_promotions_delta": {"PROMOTE": 1}},
                store_id="global",
                cluster_name="agg-1",
                state_file=sf,
                prom_file=pf,
            )
            obs.update_metrics_state(
                updates={"canary_promotions_delta": {"REJECT": 1}},
                store_id="global",
                cluster_name="agg-1",
                state_file=sf,
                prom_file=pf,
            )
            obs.update_metrics_state(
                updates={"canary_promotions_delta": {"PROMOTE": 1}},
                store_id="global",
                cluster_name="agg-1",
                state_file=sf,
                prom_file=pf,
            )
            # Even an explicit lower value must not decrease counter without reset=True
            state_after = obs.update_metrics_state(
                updates={"canary_promotions_total": {"PROMOTE": 0, "REJECT": 0}},
                store_id="global",
                cluster_name="agg-1",
                state_file=sf,
                prom_file=pf,
            )
            self.assertEqual(state_after["canary_promotions_total"]["PROMOTE"], 2)
            self.assertEqual(state_after["canary_promotions_total"]["REJECT"], 1)

        # 2. Server aggregate_evaluate emits real mean faithfulness (not hardcoded 4.86) and reads CLUSTER_NAME env
        with (
            patch.dict(os.environ, {"CLUSTER_NAME": "prod-agg-cluster"}),
            patch.object(serverapp, "upload_file_to_gcs", return_value=None),
            patch.object(serverapp._obs, "update_metrics_state") as mock_obs,
        ):
            strat = serverapp.FedLoRAStrategy(
                num_training_rounds=1,
                min_fit_clients=2,
                min_evaluate_clients=2,
                min_available_clients=2,
                flwr_run_id="d7-faithfulness-run",
            )
            cp1, cp2 = MagicMock(), MagicMock()
            cp1.cid, cp2.cid = "1", "2"
            r1 = EvaluateRes(
                status=Status(code=Code.OK, message="ok"),
                loss=0.0,
                num_examples=10,
                metrics={"store_id": "1", "canary_pass": 1, "faithfulness_score": 4.0},
            )
            r2 = EvaluateRes(
                status=Status(code=Code.OK, message="ok"),
                loss=0.0,
                num_examples=10,
                metrics={"store_id": "2", "canary_pass": 1, "faithfulness_score": 4.5},
            )
            strat.aggregate_evaluate(1, [(cp1, r1), (cp2, r2)], [])
            self.assertTrue(mock_obs.called)
            last_kwargs = mock_obs.call_args.kwargs
            self.assertEqual(last_kwargs["updates"]["canary_faithfulness_score"], 4.25)
            # S-3: canary stage in commit mode MUST NOT increment fleet-consensus promotions counter
            self.assertNotIn("canary_promotions_delta", last_kwargs["updates"])
            self.assertIsNone(last_kwargs["cluster_name"])
            # Actual promote_commit round emits canary_promotions_delta={"PROMOTE": 1}
            c1 = EvaluateRes(
                status=Status(code=Code.OK, message="ok"),
                loss=0.0,
                num_examples=10,
                metrics={
                    "store_id": "1",
                    "consensus_verdict": "PROMOTE",
                    "status": "ok",
                },
            )
            c2 = EvaluateRes(
                status=Status(code=Code.OK, message="ok"),
                loss=0.0,
                num_examples=10,
                metrics={
                    "store_id": "2",
                    "consensus_verdict": "PROMOTE",
                    "status": "ok",
                },
            )
            strat.aggregate_evaluate(2, [(cp1, c1), (cp2, c2)], [])
            commit_kwargs = mock_obs.call_args.kwargs
            self.assertEqual(
                commit_kwargs["updates"]["canary_promotions_delta"],
                {"PROMOTE": 1},
            )
            self.assertIsNone(commit_kwargs["cluster_name"])

        # 2b. _compute_file_sha256 detects dataset content changes (used by local-sft skip guard)
        with tempfile.TemporaryDirectory() as tmpdir:
            d1 = os.path.join(tmpdir, "d1.jsonl")
            d2 = os.path.join(tmpdir, "d2.jsonl")
            with open(d1, "w", encoding="utf-8") as f1:
                f1.write('{"text":"v1"}\n')
            with open(d2, "w", encoding="utf-8") as f2:
                f2.write('{"text":"v2"}\n')
            h1 = clientapp._compute_file_sha256(d1)
            h2 = clientapp._compute_file_sha256(d2)
            self.assertEqual(len(h1), 64)
            self.assertNotEqual(h1, h2)

        # 3. _parse_bool_flag handles string booleans accurately
        self.assertFalse(clientapp._parse_bool_flag("false", default=True))
        self.assertFalse(clientapp._parse_bool_flag("0", default=True))
        self.assertFalse(clientapp._parse_bool_flag("no", default=True))
        self.assertTrue(clientapp._parse_bool_flag("true", default=False))
        self.assertTrue(clientapp._parse_bool_flag("1", default=False))

        # 4. Legacy gs:// dataset path fails closed (no remote training-data download)
        with tempfile.TemporaryDirectory() as tmpdir:
            with self.assertRaises(ValueError):
                clientapp.download_data_from_gcs(
                    "gs://some-bucket/edge-data/store-1/train.jsonl",
                    os.path.join(tmpdir, "out.jsonl"),
                )

        # 5. Safetensors header cap rejects oversized headers (> 64 MiB)
        oversized_stream = io.BytesIO(struct.pack("<Q", 64 * 1024 * 1024 + 8))
        with self.assertRaises(ValueError):
            clientapp._read_safetensors_header(oversized_stream, "oversized.st")
        oversized_stream.seek(0)
        with self.assertRaises(ValueError):
            serverapp._read_safetensors_header(oversized_stream, "oversized.st")

        # 6. server_fn honors GCS_CHECKPOINT_PREFIX when gcs-bucket is placeholder
        with patch.dict(
            os.environ,
            {"GCS_CHECKPOINT_PREFIX": "gs://env-hydrated-bucket/checkpoints"},
        ):
            ctx = Context(
                run_id=99,
                node_id=0,
                node_config={},
                state=RecordDict(),
                run_config={
                    "mode": "federated",
                    "num-server-rounds": 1,
                    "min-clients": 2,
                    "gcs-bucket": "gs://YOUR_GCS_BUCKET",
                    "round2-step-size": 0.08,
                },
            )
            comps = serverapp.server_fn(ctx)
            self.assertEqual(
                comps.strategy.gcs_bucket_prefix,
                "gs://env-hydrated-bucket/checkpoints",
            )
            self.assertAlmostEqual(comps.strategy.round2_step_size, 0.08, places=4)

        # 7. query_vllm_chat retries cleanly after a transient failure (no permanent _UNROUTABLE_ENDPOINTS blacklist)
        self.assertFalse(hasattr(canary_eval, "_UNROUTABLE_ENDPOINTS"))
        ok_resp = MagicMock()
        ok_resp.status_code = 200
        ok_resp.json.return_value = {
            "model": "m",
            "choices": [{"message": {"content": "recovered response"}}],
        }
        with patch.object(
            canary_eval.requests,
            "post",
            side_effect=[RuntimeError("transient reset"), ok_resp],
        ):
            with self.assertRaises(RuntimeError):
                canary_eval.query_vllm_chat(
                    "http://127.0.0.1:8000", "m", [{"role": "user", "content": "hi"}]
                )
            recovered = canary_eval.query_vllm_chat(
                "http://127.0.0.1:8000", "m", [{"role": "user", "content": "hi"}]
            )
            self.assertEqual(recovered, "recovered response")

        # 8. pyproject.toml and canary_suite.json hygiene checks
        with open(
            os.path.join(THIS_DIR, "pyproject.toml"), "r", encoding="utf-8"
        ) as pf_toml:
            toml_txt = pf_toml.read()
        self.assertIn("flwr==1.36.0", toml_txt)
        self.assertNotIn("flwr[rest]", toml_txt)
        self.assertIn("round2-step-size = 0.05", toml_txt)
        with open(
            os.path.join(THIS_DIR, "canary_suite.json"), "r", encoding="utf-8"
        ) as cs_f:
            suite_obj = json.load(cs_f)
        self.assertEqual(suite_obj["version"], "1.3.0")

    def test_b26_consensus_above_quorum_nonbinary_duplicates_and_commit_failures(self):
        """Verifies Batch 26 items (2) & (3): 3-store fail-closed above min_evaluate_clients=2, non-binary canary_pass, duplicates, and commit-round failures."""
        from flwr.common import EvaluateRes

        strat = serverapp.FedLoRAStrategy(
            num_training_rounds=1,
            min_fit_clients=2,
            min_evaluate_clients=2,
            min_available_clients=2,
            flwr_run_id="b26-quorum-run",
            gcs_bucket_prefix="gs://unit-test-bucket/checkpoints",
        )
        cp1, cp2, cp3 = MagicMock(), MagicMock(), MagicMock()
        cp1.cid, cp2.cid, cp3.cid = "cid-1", "cid-2", "cid-3"

        def _eval_res(store_id: str, canary_pass: object) -> EvaluateRes:
            return EvaluateRes(
                status=Status(code=Code.OK, message="ok"),
                loss=0.0 if canary_pass == 1 else 1.0,
                num_examples=10,
                metrics={
                    "store_id": store_id,
                    "canary_pass": canary_pass,
                    "faithfulness_score": 4.5,
                },
            )

        # (a) 3 responses with min_evaluate_clients=2: stores "1" & "2" pass, "3" fails (0) -> REJECT
        with patch.object(serverapp, "upload_file_to_gcs", return_value=None):
            _, agg_3_fail = strat.aggregate_evaluate(
                1,
                [
                    (cp1, _eval_res("1", 1)),
                    (cp2, _eval_res("2", 1)),
                    (cp3, _eval_res("3", 0)),
                ],
                [],
            )
        self.assertEqual(agg_3_fail["verdict"], "REJECT")
        self.assertEqual(agg_3_fail["all_canaries_passed"], 0)
        with open(agg_3_fail["consensus_verdict_path"], "r", encoding="utf-8") as vf:
            doc_3_fail = json.load(vf)
        self.assertEqual(doc_3_fail["stores_passed"], ["1", "2"])
        self.assertEqual(doc_3_fail["stores_rejected"], ["3"])

        # (b) 3 responses with min_evaluate_clients=2: non-binary canary_pass values (incl. bool False) MUST fail closed
        for bad_val in (False, 2, -1, 99, 1.5, "invalid", None):
            with patch.object(serverapp, "upload_file_to_gcs", return_value=None):
                _, agg_nb = strat.aggregate_evaluate(
                    1,
                    [
                        (cp1, _eval_res("1", 1)),
                        (cp2, _eval_res("2", 1)),
                        (cp3, _eval_res("3", bad_val)),
                    ],
                    [],
                )
            self.assertEqual(
                agg_nb["verdict"],
                "REJECT",
                msg=f"Expected REJECT for non-binary canary_pass={bad_val!r}",
            )
            self.assertEqual(agg_nb["all_canaries_passed"], 0)
            with open(agg_nb["consensus_verdict_path"], "r", encoding="utf-8") as vf:
                doc_nb = json.load(vf)
            self.assertEqual(doc_nb["stores_passed"], ["1", "2"])
            self.assertEqual(doc_nb["stores_rejected"], ["3"])

        # (c) 3 responses with min_evaluate_clients=2: duplicate store_id ("1", "1", "2") all canary_pass=1 -> REJECT
        with patch.object(serverapp, "upload_file_to_gcs", return_value=None):
            _, agg_3_dup = strat.aggregate_evaluate(
                1,
                [
                    (cp1, _eval_res("1", 1)),
                    (cp2, _eval_res("1", 1)),
                    (cp3, _eval_res("2", 1)),
                ],
                [],
            )
        self.assertEqual(agg_3_dup["verdict"], "REJECT")
        self.assertEqual(agg_3_dup["all_canaries_passed"], 0)
        with open(agg_3_dup["consensus_verdict_path"], "r", encoding="utf-8") as vf:
            doc_3_dup = json.load(vf)
        self.assertEqual(doc_3_dup["duplicate_store_ids"], ["1"])

        # (d) promote_commit with >= quorum valid PROMOTE confirmations AND non-empty failures -> promotion_committed == 0
        uploaded_uris: list[str] = []
        uploaded_blobs: dict[str, bytes] = {}

        def _rec_upload(local_path: str, gcs_uri: str) -> None:
            uploaded_uris.append(gcs_uri)
            with open(local_path, "rb") as f_in:
                uploaded_blobs[gcs_uri] = f_in.read()

        with patch.object(serverapp, "upload_file_to_gcs", side_effect=_rec_upload):
            _, agg_r1_ok = strat.aggregate_evaluate(
                1, [(cp1, _eval_res("1", 1)), (cp2, _eval_res("2", 1))], []
            )
        self.assertEqual(agg_r1_ok["verdict"], "PROMOTE")
        uploaded_uris.clear()

        confirm_s1 = EvaluateRes(
            status=Status(code=Code.OK, message="ok"),
            loss=0.0,
            num_examples=10,
            metrics={"store_id": "1", "consensus_verdict": "PROMOTE", "status": "ok"},
        )
        confirm_s2 = EvaluateRes(
            status=Status(code=Code.OK, message="ok"),
            loss=0.0,
            num_examples=10,
            metrics={"store_id": "2", "consensus_verdict": "PROMOTE", "status": "ok"},
        )
        with patch.object(serverapp, "upload_file_to_gcs", side_effect=_rec_upload):
            loss_c, agg_c = strat.aggregate_evaluate(
                2,
                [(cp1, confirm_s1), (cp2, confirm_s2)],
                [RuntimeError("store-3 rpc dropped during commit")],
            )
        self.assertEqual(loss_c, 1.0)
        self.assertEqual(agg_c["promotion_committed"], 0)
        self.assertEqual(agg_c["commit_indeterminate"], 1)
        self.assertEqual(agg_c["partial_commit"], 0)
        self.assertEqual(agg_c["verdict"], "COMMIT_INDETERMINATE")
        self.assertEqual(agg_c["commit_status"], "commit_indeterminate")
        self.assertEqual(agg_c["committed_stores"], "1,2")
        self.assertEqual(agg_c["failures"], 1)
        self.assertEqual(strat._round_verdicts[1], "COMMIT_INDETERMINATE")
        self.assertEqual(strat.last_global_verdict, "COMMIT_INDETERMINATE")
        self.assertFalse(
            any("/promoted/" in u or "/adapters/global/" in u for u in uploaded_uris),
            f"promoted/ aliases must not be published when commit round has failures: {uploaded_uris}",
        )
        revoked_r1_uri = (
            "gs://unit-test-bucket/checkpoints/round-1/consensus_verdict.json"
        )
        self.assertEqual(uploaded_uris[-1], revoked_r1_uri)
        r1_doc = json.loads(uploaded_blobs[revoked_r1_uri].decode("utf-8"))
        self.assertEqual(r1_doc["verdict"], "COMMIT_INDETERMINATE")
        self.assertEqual(r1_doc["status"], "commit_indeterminate")
        self.assertEqual(r1_doc["committed_stores"], ["1", "2"])
        self.assertNotIn("failed_stores", r1_doc)

    def test_b26_publish_order_and_mid_sequence_gcs_failure_no_promote_remains(self):
        """Verifies Batch 26 item (1): weights/config/metadata/canary precede consensus_verdict.json, and mid-sequence GCS failures leave zero PROMOTE verdicts."""
        from flwr.common import EvaluateRes

        cp1, cp2 = MagicMock(), MagicMock()
        cp1.cid, cp2.cid = "cid-1", "cid-2"
        pass_s1 = EvaluateRes(
            status=Status(code=Code.OK, message="ok"),
            loss=0.0,
            num_examples=10,
            metrics={"store_id": "1", "canary_pass": 1, "faithfulness_score": 4.6},
        )
        pass_s2 = EvaluateRes(
            status=Status(code=Code.OK, message="ok"),
            loss=0.0,
            num_examples=10,
            metrics={"store_id": "2", "canary_pass": 1, "faithfulness_score": 4.8},
        )
        confirm_s1 = EvaluateRes(
            status=Status(code=Code.OK, message="ok"),
            loss=0.0,
            num_examples=10,
            metrics={"store_id": "1", "consensus_verdict": "PROMOTE", "status": "ok"},
        )
        confirm_s2 = EvaluateRes(
            status=Status(code=Code.OK, message="ok"),
            loss=0.0,
            num_examples=10,
            metrics={"store_id": "2", "consensus_verdict": "PROMOTE", "status": "ok"},
        )

        def _make_pending(tmpdir: str, round_num: int) -> dict:
            rdir = os.path.join(tmpdir, f"cand-r{round_num}")
            os.makedirs(rdir, exist_ok=True)
            npz_primary = os.path.join(rdir, "lora_b_aggregated.npz")
            npz_alias = os.path.join(rdir, f"round-{round_num}-lora_b.npz")
            st_path = os.path.join(rdir, "adapter_model.safetensors")
            cfg_path = os.path.join(rdir, "adapter_config.json")
            meta_path = os.path.join(rdir, "metadata.json")
            for p, content in (
                (npz_primary, b"npz-primary"),
                (npz_alias, b"npz-alias"),
                (st_path, b"safetensors-bytes"),
                (cfg_path, b'{"r":16}'),
            ):
                with open(p, "wb") as f_out:
                    f_out.write(content)
            meta_obj = {
                "round": round_num,
                "status": "staged_candidate_awaiting_canary",
            }
            with open(meta_path, "w", encoding="utf-8") as f_meta:
                json.dump(meta_obj, f_meta)
            return {
                "cand_ckpt_dir": rdir,
                "npz_primary": npz_primary,
                "npz_alias": npz_alias,
                "safetensors_path": st_path,
                "adapter_cfg_path": cfg_path,
                "metadata_path": meta_path,
                "metadata": meta_obj,
            }

        def _assert_no_promote_in_gcs(
            blobs: dict[str, bytes],
            *,
            skip_prefixes: tuple[str, ...] = (),
            expected_verdict: str = "REJECT",
        ) -> None:
            for uri, raw in blobs.items():
                if any(p in uri for p in skip_prefixes):
                    continue
                if uri.endswith("consensus_verdict.json"):
                    doc = json.loads(raw.decode("utf-8"))
                    self.assertEqual(
                        doc.get("verdict"),
                        expected_verdict,
                        msg=f"Unexpected verdict in GCS at {uri}: {doc}",
                    )
                elif uri.endswith("metadata.json"):
                    doc = json.loads(raw.decode("utf-8"))
                    self.assertNotEqual(
                        doc.get("status"),
                        "promoted",
                        msg=f"Stale promoted status left in GCS at {uri}: {doc}",
                    )
                    self.assertEqual(
                        doc.get("canary_verdict"),
                        expected_verdict,
                        msg=f"Unexpected canary_verdict in GCS at {uri}: {doc}",
                    )
                elif uri.endswith("canary.json"):
                    doc = json.loads(raw.decode("utf-8"))
                    self.assertEqual(
                        doc.get("verdict"),
                        expected_verdict,
                        msg=f"Unexpected canary.json verdict in GCS at {uri}: {doc}",
                    )
                    self.assertFalse(
                        bool(doc.get("all_passed", False)),
                        msg=f"Stale all_passed=True canary.json left in GCS at {uri}: {doc}",
                    )

        with tempfile.TemporaryDirectory() as tmpdir:
            # --- Subtest A: Legacy direct mode (num_training_rounds=None) ---
            uploads_direct: list[tuple[str, bytes]] = []
            blobs_direct: dict[str, bytes] = {}

            def _fake_upload_ok(local_path: str, gcs_uri: str) -> None:
                with open(local_path, "rb") as f_in:
                    raw = f_in.read()
                uploads_direct.append((gcs_uri, raw))
                blobs_direct[gcs_uri] = raw

            strat_direct = serverapp.FedLoRAStrategy(
                num_training_rounds=None,
                min_fit_clients=2,
                min_evaluate_clients=2,
                min_available_clients=2,
                flwr_run_id="b26-direct",
                gcs_bucket_prefix="gs://unit-test-bucket/checkpoints",
                global_adapter_gcs_prefix="gs://unit-test-bucket/adapters/global/v1.0-federated",
            )
            strat_direct._pending_round_artifacts[1] = _make_pending(tmpdir, 1)
            with patch.object(
                serverapp, "upload_file_to_gcs", side_effect=_fake_upload_ok
            ):
                _, agg_ok = strat_direct.aggregate_evaluate(
                    1, [(cp1, pass_s1), (cp2, pass_s2)], []
                )
            self.assertEqual(agg_ok["verdict"], "PROMOTE")
            pending_verdict_indices = [
                idx
                for idx, (u, raw) in enumerate(uploads_direct)
                if u.endswith("consensus_verdict.json")
                and json.loads(raw.decode("utf-8")).get("verdict") == "PENDING"
            ]
            promote_verdict_indices = [
                idx
                for idx, (u, raw) in enumerate(uploads_direct)
                if u.endswith("consensus_verdict.json")
                and json.loads(raw.decode("utf-8")).get("verdict") == "PROMOTE"
            ]
            non_verdict_indices = [
                idx
                for idx, (u, _) in enumerate(uploads_direct)
                if not u.endswith("consensus_verdict.json")
            ]
            self.assertEqual(len(pending_verdict_indices), 3)
            self.assertEqual(len(promote_verdict_indices), 3)
            self.assertLess(
                max(pending_verdict_indices),
                min(non_verdict_indices),
                "PENDING pre-write markers must precede all weight/metadata uploads",
            )
            self.assertGreater(
                min(promote_verdict_indices),
                max(non_verdict_indices),
                "All non-verdict artifacts must precede final PROMOTE consensus_verdict.json",
            )
            direct_uris = [u for u, _ in uploads_direct]
            self.assertLess(
                direct_uris.index(
                    "gs://unit-test-bucket/checkpoints/promoted/adapter_model.safetensors"
                ),
                direct_uris.index(
                    "gs://unit-test-bucket/checkpoints/promoted/metadata.json"
                ),
            )

            # Inject transient upload failure at EVERY position 1..N (including pre-write,
            # weights, metadata, canary, and the very last alias consensus_verdict.json)
            total_direct_uploads = len(uploads_direct)
            for fail_step in range(1, total_direct_uploads + 1):
                blobs_f: dict[str, bytes] = {}
                call_num = [0]

                def _fail_at_step(
                    local_path: str, gcs_uri: str, _target: int = fail_step
                ) -> None:
                    call_num[0] += 1
                    if call_num[0] == _target:
                        raise RuntimeError(f"simulated GCS failure at step {_target}")
                    with open(local_path, "rb") as f_in:
                        blobs_f[gcs_uri] = f_in.read()

                s_fail = serverapp.FedLoRAStrategy(
                    num_training_rounds=None,
                    min_fit_clients=2,
                    min_evaluate_clients=2,
                    min_available_clients=2,
                    flwr_run_id=f"b26-direct-fail-{fail_step}",
                    gcs_bucket_prefix="gs://unit-test-bucket/checkpoints",
                    global_adapter_gcs_prefix="gs://unit-test-bucket/adapters/global/v1.0-federated",
                )
                s_fail._pending_round_artifacts[1] = _make_pending(
                    os.path.join(tmpdir, f"df-{fail_step}"), 1
                )
                with patch.object(
                    serverapp, "upload_file_to_gcs", side_effect=_fail_at_step
                ):
                    _, agg_f = s_fail.aggregate_evaluate(
                        1, [(cp1, pass_s1), (cp2, pass_s2)], []
                    )
                self.assertEqual(agg_f["verdict"], "REJECT")
                self.assertEqual(s_fail.last_global_verdict, "REJECT")
                _assert_no_promote_in_gcs(blobs_f)
                self.assertIn(
                    "gs://unit-test-bucket/checkpoints/round-1/consensus_verdict.json",
                    blobs_f,
                )

            # --- Subtest B: Server-driven commit mode (num_training_rounds=1) ---
            r1_uploads: list[tuple[str, bytes]] = []
            commit_uploads: list[tuple[str, bytes]] = []
            blobs_sd: dict[str, bytes] = {}
            active_log = r1_uploads

            def _rec_sd(local_path: str, gcs_uri: str) -> None:
                with open(local_path, "rb") as f_in:
                    raw = f_in.read()
                active_log.append((gcs_uri, raw))
                blobs_sd[gcs_uri] = raw

            strat_sd = serverapp.FedLoRAStrategy(
                num_training_rounds=1,
                min_fit_clients=2,
                min_evaluate_clients=2,
                min_available_clients=2,
                flwr_run_id="b26-sd",
                gcs_bucket_prefix="gs://unit-test-bucket/checkpoints",
                global_adapter_gcs_prefix="gs://unit-test-bucket/adapters/global/v1.0-federated",
                alias_publish_max_attempts=3,
                alias_publish_backoff_sec=0.0,
            )
            strat_sd._pending_round_artifacts[1] = _make_pending(
                os.path.join(tmpdir, "sd-ok"), 1
            )
            with patch.object(serverapp, "upload_file_to_gcs", side_effect=_rec_sd):
                _, agg_sd_r1 = strat_sd.aggregate_evaluate(
                    1, [(cp1, pass_s1), (cp2, pass_s2)], []
                )
            self.assertEqual(agg_sd_r1["verdict"], "PROMOTE")
            self.assertTrue(
                r1_uploads[0][0].endswith("/round-1/consensus_verdict.json")
                and json.loads(r1_uploads[0][1].decode("utf-8"))["verdict"]
                == "PENDING",
                "round-1 pre-write PENDING marker must be first",
            )
            self.assertTrue(
                r1_uploads[-1][0].endswith("/round-1/consensus_verdict.json")
                and json.loads(r1_uploads[-1][1].decode("utf-8"))["verdict"]
                == "PROMOTE",
                "round-1 PROMOTE consensus_verdict.json must be last in round 1",
            )
            self.assertFalse(
                any(
                    "/promoted/" in u or "/adapters/global/" in u for u, _ in r1_uploads
                ),
                "promoted/ aliases must be deferred until promote_commit",
            )

            active_log = commit_uploads
            with patch.object(serverapp, "upload_file_to_gcs", side_effect=_rec_sd):
                loss_sd_c, agg_sd_c = strat_sd.aggregate_evaluate(
                    2, [(cp1, confirm_s1), (cp2, confirm_s2)], []
                )
            self.assertEqual(loss_sd_c, 0.0)
            self.assertEqual(agg_sd_c["promotion_committed"], 1)
            self.assertEqual(agg_sd_c["alias_publish_status"], "published")
            self.assertEqual(agg_sd_c["alias_publish_attempts"], 1)
            c_pending_idx = [
                i
                for i, (u, raw) in enumerate(commit_uploads)
                if u.endswith("consensus_verdict.json")
                and json.loads(raw.decode("utf-8")).get("verdict") == "PENDING"
            ]
            c_promote_idx = [
                i
                for i, (u, raw) in enumerate(commit_uploads)
                if u.endswith("consensus_verdict.json")
                and json.loads(raw.decode("utf-8")).get("verdict") == "PROMOTE"
            ]
            c_non_verdict_idx = [
                i
                for i, (u, _) in enumerate(commit_uploads)
                if not u.endswith("consensus_verdict.json")
            ]
            self.assertEqual(len(c_pending_idx), 2)
            self.assertEqual(len(c_promote_idx), 2)
            self.assertLess(max(c_pending_idx), min(c_non_verdict_idx))
            self.assertGreater(min(c_promote_idx), max(c_non_verdict_idx))

            # Single transient blip during _publish_promoted_aliases recovers automatically on retry attempt 2
            blobs_retry: dict[str, bytes] = {}
            s_retry = serverapp.FedLoRAStrategy(
                num_training_rounds=1,
                min_fit_clients=2,
                min_evaluate_clients=2,
                min_available_clients=2,
                flwr_run_id="b28-sd-retry",
                gcs_bucket_prefix="gs://unit-test-bucket/checkpoints",
                global_adapter_gcs_prefix="gs://unit-test-bucket/adapters/global/v1.0-federated",
                alias_publish_max_attempts=3,
                alias_publish_backoff_sec=0.0,
            )
            s_retry._pending_round_artifacts[1] = _make_pending(
                os.path.join(tmpdir, "sd-retry"), 1
            )

            def _store_retry_ok(local_path: str, gcs_uri: str) -> None:
                with open(local_path, "rb") as f_in:
                    blobs_retry[gcs_uri] = f_in.read()

            with patch.object(
                serverapp, "upload_file_to_gcs", side_effect=_store_retry_ok
            ):
                s_retry.aggregate_evaluate(1, [(cp1, pass_s1), (cp2, pass_s2)], [])
            blip_calls = [0]

            def _single_blip(local_path: str, gcs_uri: str) -> None:
                blip_calls[0] += 1
                if blip_calls[0] == 4:
                    raise RuntimeError("transient GCS 503 blip")
                _store_retry_ok(local_path, gcs_uri)

            with patch.object(
                serverapp, "upload_file_to_gcs", side_effect=_single_blip
            ):
                loss_rt, agg_rt = s_retry.aggregate_evaluate(
                    2, [(cp1, confirm_s1), (cp2, confirm_s2)], []
                )
            self.assertEqual(loss_rt, 0.0)
            self.assertEqual(agg_rt["verdict"], "PROMOTE")
            self.assertEqual(agg_rt["promotion_committed"], 1)
            self.assertEqual(agg_rt["alias_publish_status"], "published")
            self.assertEqual(agg_rt["alias_publish_attempts"], 2)

            # Exhausted-retry mid-sequence failure inside _publish_promoted_aliases:
            # Edges already committed -> round stays PROMOTE (promotion_committed=1,
            # _round_verdicts[1]=="PROMOTE", round-1/ untouched), while alias_publish_status=="failed",
            # alias_publish_error is reported, metric + ERROR log are emitted, and touched alias
            # prefixes never retain PROMOTE!
            for fail_step in range(1, len(commit_uploads) + 1):
                blobs_cf: dict[str, bytes] = {}
                s_cf = serverapp.FedLoRAStrategy(
                    num_training_rounds=1,
                    min_fit_clients=2,
                    min_evaluate_clients=2,
                    min_available_clients=2,
                    flwr_run_id=f"b26-sd-cf-{fail_step}",
                    gcs_bucket_prefix="gs://unit-test-bucket/checkpoints",
                    global_adapter_gcs_prefix="gs://unit-test-bucket/adapters/global/v1.0-federated",
                    alias_publish_max_attempts=2,
                    alias_publish_backoff_sec=0.0,
                )
                s_cf._pending_round_artifacts[1] = _make_pending(
                    os.path.join(tmpdir, f"sd-cf-{fail_step}"), 1
                )

                def _store_ok(local_path: str, gcs_uri: str) -> None:
                    with open(local_path, "rb") as f_in:
                        blobs_cf[gcs_uri] = f_in.read()

                with patch.object(
                    serverapp, "upload_file_to_gcs", side_effect=_store_ok
                ):
                    _, agg_r1_cf = s_cf.aggregate_evaluate(
                        1, [(cp1, pass_s1), (cp2, pass_s2)], []
                    )
                self.assertEqual(agg_r1_cf["verdict"], "PROMOTE")

                attempt_step = [0]
                failures_left = [2]

                def _fail_commit(
                    local_path: str, gcs_uri: str, _target: int = fail_step
                ) -> None:
                    if failures_left[0] > 0:
                        attempt_step[0] += 1
                        if attempt_step[0] == _target:
                            failures_left[0] -= 1
                            attempt_step[0] = 0
                            raise RuntimeError(
                                f"simulated commit GCS failure {_target}"
                            )
                    with open(local_path, "rb") as f_in:
                        blobs_cf[gcs_uri] = f_in.read()

                metric_updates: list[dict] = []
                cloud_logs: list[dict] = []

                def _spy_metric(*args, **kwargs):
                    upd = kwargs.get("updates") or (args[0] if args else {})
                    metric_updates.append(dict(upd))
                    return {}

                def _spy_log(*args, **kwargs):
                    cloud_logs.append(dict(kwargs))
                    return ""

                with (
                    patch.object(
                        serverapp, "upload_file_to_gcs", side_effect=_fail_commit
                    ),
                    patch.object(
                        serverapp._obs, "update_metrics_state", side_effect=_spy_metric
                    ),
                    patch.object(
                        serverapp._obs, "emit_cloud_log", side_effect=_spy_log
                    ),
                ):
                    loss_cf, agg_cf = s_cf.aggregate_evaluate(
                        2, [(cp1, confirm_s1), (cp2, confirm_s2)], []
                    )
                # Round remains PROMOTE because edges already committed
                self.assertEqual(loss_cf, 0.0)
                self.assertEqual(agg_cf["promotion_committed"], 1)
                self.assertEqual(agg_cf["verdict"], "PROMOTE")
                self.assertEqual(s_cf._round_verdicts[1], "PROMOTE")
                self.assertEqual(s_cf.last_global_verdict, "PROMOTE")
                # Alias failure is surfaced separately via fields + metric + ERROR log
                self.assertEqual(agg_cf["alias_publish_status"], "failed")
                self.assertEqual(agg_cf["alias_publish_attempts"], 2)
                self.assertIn(
                    f"simulated commit GCS failure {fail_step}",
                    agg_cf.get("alias_publish_error", ""),
                )
                self.assertTrue(
                    any(
                        u.get("alias_publish_failures_delta") == 1
                        for u in metric_updates
                    ),
                    f"Expected alias_publish_failures_delta=1 in {metric_updates}",
                )
                self.assertTrue(
                    any(
                        lg.get("event_type") == "ALIAS_PUBLISH_FAILED"
                        and lg.get("severity") == "ERROR"
                        for lg in cloud_logs
                    ),
                    f"Expected ALIAS_PUBLISH_FAILED ERROR log in {cloud_logs}",
                )
                # round-1/ remains PROMOTE (never flipped to REJECT)
                r1_v_doc = json.loads(
                    blobs_cf[
                        "gs://unit-test-bucket/checkpoints/round-1/consensus_verdict.json"
                    ].decode("utf-8")
                )
                self.assertEqual(r1_v_doc["verdict"], "PROMOTE")
                # Touched alias prefixes (promoted/ and adapters/global/) must record ALIAS_PUBLISH_FAILED (never PROMOTE or PENDING)
                _assert_no_promote_in_gcs(
                    blobs_cf,
                    skip_prefixes=("/round-1/",),
                    expected_verdict="ALIAS_PUBLISH_FAILED",
                )

    def test_b26_multiround_trailing_reject_skipped_eval_and_promoted_alignment(self):
        """Verifies Batch 26 item (4): trailing REJECT & skipped aggregate_evaluate fail closed and keep GCS promoted/ aligned with final edge commit."""
        from flwr.common import EvaluateRes

        cp1, cp2 = MagicMock(), MagicMock()
        cp1.cid, cp2.cid = "cid-1", "cid-2"
        cm = MagicMock()
        cm.num_available.return_value = 2
        cm.sample.return_value = [cp1, cp2]

        pass_s1 = EvaluateRes(
            status=Status(code=Code.OK, message="ok"),
            loss=0.0,
            num_examples=10,
            metrics={"store_id": "1", "canary_pass": 1},
        )
        pass_s2 = EvaluateRes(
            status=Status(code=Code.OK, message="ok"),
            loss=0.0,
            num_examples=10,
            metrics={"store_id": "2", "canary_pass": 1},
        )
        fail_s2 = EvaluateRes(
            status=Status(code=Code.OK, message="ok"),
            loss=1.0,
            num_examples=10,
            metrics={"store_id": "2", "canary_pass": 0},
        )
        confirm_s1 = EvaluateRes(
            status=Status(code=Code.OK, message="ok"),
            loss=0.0,
            num_examples=10,
            metrics={"store_id": "1", "consensus_verdict": "PROMOTE", "status": "ok"},
        )
        confirm_s2 = EvaluateRes(
            status=Status(code=Code.OK, message="ok"),
            loss=0.0,
            num_examples=10,
            metrics={"store_id": "2", "consensus_verdict": "PROMOTE", "status": "ok"},
        )

        def _make_pending(tmpdir: str, rnum: int) -> dict:
            rdir = os.path.join(tmpdir, f"r{rnum}")
            os.makedirs(rdir, exist_ok=True)
            npz_p = os.path.join(rdir, "lora_b_aggregated.npz")
            npz_a = os.path.join(rdir, f"round-{rnum}-lora_b.npz")
            st_p = os.path.join(rdir, "adapter_model.safetensors")
            cfg_p = os.path.join(rdir, "adapter_config.json")
            meta_p = os.path.join(rdir, "metadata.json")
            for p, data in (
                (npz_p, f"npz-r{rnum}".encode()),
                (npz_a, f"npz-a-r{rnum}".encode()),
                (st_p, f"st-r{rnum}".encode()),
                (cfg_p, b'{"r":16}'),
            ):
                with open(p, "wb") as f_out:
                    f_out.write(data)
            meta_obj = {"round": rnum, "status": "staged_candidate_awaiting_canary"}
            with open(meta_p, "w", encoding="utf-8") as f_m:
                json.dump(meta_obj, f_m)
            return {
                "cand_ckpt_dir": rdir,
                "npz_primary": npz_p,
                "npz_alias": npz_a,
                "safetensors_path": st_p,
                "adapter_cfg_path": cfg_p,
                "metadata_path": meta_p,
                "metadata": meta_obj,
            }

        with tempfile.TemporaryDirectory() as tmpdir:
            # --- Subtest A: 2-round run where Round 1 PROMOTEs and Round 2 REJECTs ---
            blobs_a: dict[str, bytes] = {}

            def _up_a(local_path: str, gcs_uri: str) -> None:
                with open(local_path, "rb") as f_in:
                    blobs_a[gcs_uri] = f_in.read()

            strat_a = serverapp.FedLoRAStrategy(
                num_training_rounds=2,
                min_fit_clients=2,
                min_evaluate_clients=2,
                min_available_clients=2,
                flwr_run_id="b26-mr-reject",
                gcs_bucket_prefix="gs://unit-test-bucket/checkpoints",
                global_adapter_gcs_prefix="gs://unit-test-bucket/adapters/global/v1.0-federated",
            )
            strat_a._pending_round_artifacts[1] = _make_pending(
                os.path.join(tmpdir, "a1"), 1
            )
            strat_a._pending_round_artifacts[2] = _make_pending(
                os.path.join(tmpdir, "a2"), 2
            )
            with patch.object(serverapp, "upload_file_to_gcs", side_effect=_up_a):
                _, agg_a1 = strat_a.aggregate_evaluate(
                    1, [(cp1, pass_s1), (cp2, pass_s2)], []
                )
                self.assertEqual(agg_a1["verdict"], "PROMOTE")
                # Round 1 MUST NOT have written promoted/ or global alias!
                self.assertFalse(
                    any("/promoted/" in u or "/adapters/global/" in u for u in blobs_a)
                )
                _, agg_a2 = strat_a.aggregate_evaluate(
                    2, [(cp1, pass_s1), (cp2, fail_s2)], []
                )
                self.assertEqual(agg_a2["verdict"], "REJECT")
                commit_ins_a = strat_a.configure_evaluate(
                    3, ndarrays_to_parameters([np.ones((4, 4), dtype=np.float32)]), cm
                )
                self.assertEqual(
                    commit_ins_a[0][1].config["global_consensus_verdict"], "REJECT"
                )
                self.assertEqual(commit_ins_a[0][1].config["consensus_target_round"], 2)
                loss_a3, agg_a3 = strat_a.aggregate_evaluate(3, [], [])
                self.assertEqual(loss_a3, 1.0)
                self.assertEqual(agg_a3["promotion_committed"], 0)
                self.assertFalse(
                    any("/promoted/" in u or "/adapters/global/" in u for u in blobs_a),
                    f"GCS promoted/ must remain untouched after trailing REJECT: {list(blobs_a)}",
                )

            # --- Subtest B: 2-round run where Round 1 PROMOTEs and Round 2 aggregate_evaluate is SKIPPED ---
            blobs_b: dict[str, bytes] = {}

            def _up_b(local_path: str, gcs_uri: str) -> None:
                with open(local_path, "rb") as f_in:
                    blobs_b[gcs_uri] = f_in.read()

            strat_b = serverapp.FedLoRAStrategy(
                num_training_rounds=2,
                min_fit_clients=2,
                min_evaluate_clients=2,
                min_available_clients=2,
                flwr_run_id="b26-mr-skip",
                gcs_bucket_prefix="gs://unit-test-bucket/checkpoints",
                global_adapter_gcs_prefix="gs://unit-test-bucket/adapters/global/v1.0-federated",
            )
            strat_b._pending_round_artifacts[1] = _make_pending(
                os.path.join(tmpdir, "b1"), 1
            )
            with patch.object(serverapp, "upload_file_to_gcs", side_effect=_up_b):
                _, agg_b1 = strat_b.aggregate_evaluate(
                    1, [(cp1, pass_s1), (cp2, pass_s2)], []
                )
                self.assertEqual(agg_b1["verdict"], "PROMOTE")
                self.assertEqual(strat_b.last_global_verdict, "PROMOTE")
                # Round 2 aggregate_evaluate is SKIPPED (2 not in strat_b._round_verdicts)
                commit_ins_b = strat_b.configure_evaluate(
                    3, ndarrays_to_parameters([np.ones((4, 4), dtype=np.float32)]), cm
                )
                self.assertEqual(
                    commit_ins_b[0][1].config["global_consensus_verdict"],
                    "REJECT",
                    "Skipped Round 2 aggregate_evaluate must fail closed to REJECT",
                )
                self.assertEqual(commit_ins_b[0][1].config["stores_passed"], "")
                # Even if clients echo PROMOTE on round 3, aggregate_evaluate must fail closed
                loss_b3, agg_b3 = strat_b.aggregate_evaluate(
                    3, [(cp1, confirm_s1), (cp2, confirm_s2)], []
                )
                self.assertEqual(loss_b3, 1.0)
                self.assertEqual(agg_b3["promotion_committed"], 0)
                self.assertEqual(agg_b3["verdict"], "REJECT")
                self.assertFalse(
                    any("/promoted/" in u or "/adapters/global/" in u for u in blobs_b)
                )

            # --- Subtest C: 2-round run where Round 1 & Round 2 PROMOTE -> promoted/ published ONLY in Round 3 ---
            blobs_c: dict[str, bytes] = {}
            order_c: list[str] = []

            def _up_c(local_path: str, gcs_uri: str) -> None:
                order_c.append(gcs_uri)
                with open(local_path, "rb") as f_in:
                    blobs_c[gcs_uri] = f_in.read()

            strat_c = serverapp.FedLoRAStrategy(
                num_training_rounds=2,
                min_fit_clients=2,
                min_evaluate_clients=2,
                min_available_clients=2,
                flwr_run_id="b26-mr-ok",
                gcs_bucket_prefix="gs://unit-test-bucket/checkpoints",
                global_adapter_gcs_prefix="gs://unit-test-bucket/adapters/global/v1.0-federated",
            )
            strat_c._pending_round_artifacts[1] = _make_pending(
                os.path.join(tmpdir, "c1"), 1
            )
            strat_c._pending_round_artifacts[2] = _make_pending(
                os.path.join(tmpdir, "c2"), 2
            )
            with patch.object(serverapp, "upload_file_to_gcs", side_effect=_up_c):
                _, agg_c1 = strat_c.aggregate_evaluate(
                    1, [(cp1, pass_s1), (cp2, pass_s2)], []
                )
                self.assertEqual(agg_c1["verdict"], "PROMOTE")
                self.assertFalse(any("/promoted/" in u for u in blobs_c))
                _, agg_c2 = strat_c.aggregate_evaluate(
                    2, [(cp1, pass_s1), (cp2, pass_s2)], []
                )
                self.assertEqual(agg_c2["verdict"], "PROMOTE")
                self.assertFalse(any("/promoted/" in u for u in blobs_c))
                commit_ins_c = strat_c.configure_evaluate(
                    3, ndarrays_to_parameters([np.ones((4, 4), dtype=np.float32)]), cm
                )
                self.assertEqual(
                    commit_ins_c[0][1].config["global_consensus_verdict"], "PROMOTE"
                )
                self.assertEqual(commit_ins_c[0][1].config["consensus_target_round"], 2)
                order_c.clear()
                loss_c3, agg_c3 = strat_c.aggregate_evaluate(
                    3, [(cp1, confirm_s1), (cp2, confirm_s2)], []
                )
            self.assertEqual(loss_c3, 0.0)
            self.assertEqual(agg_c3["promotion_committed"], 1)
            self.assertEqual(agg_c3["verdict"], "PROMOTE")
            self.assertEqual(
                blobs_c[
                    "gs://unit-test-bucket/checkpoints/promoted/adapter_model.safetensors"
                ],
                b"st-r2",
            )
            self.assertEqual(
                blobs_c[
                    "gs://unit-test-bucket/adapters/global/v1.0-federated/adapter_model.safetensors"
                ],
                b"st-r2",
            )
            promoted_v = json.loads(
                blobs_c[
                    "gs://unit-test-bucket/checkpoints/promoted/consensus_verdict.json"
                ].decode("utf-8")
            )
            self.assertEqual(promoted_v["round"], 2)
            self.assertEqual(promoted_v["verdict"], "PROMOTE")
            self.assertTrue(
                order_c[-1].endswith("/consensus_verdict.json")
                and order_c[-2].endswith("/consensus_verdict.json")
            )

    def test_b26_canary_eval_store3_fallback_isolation(self):
        """Verifies canary_eval workstation PF & kubectl exec fallbacks resolve STORE<N>_* dynamically for store_id >= 3 without falling back to STORE1."""
        import canary_eval  # pylint: disable=g-import-not-at-top
        import requests as _req  # pylint: disable=g-import-not-at-top

        # 1. Port-forward fallback for store_id="3" uses STORE3_PF_PORT / 18083 / 18003, never STORE1
        attempted_urls: list[str] = []
        ok_resp = MagicMock()
        ok_resp.raise_for_status.return_value = None
        ok_resp.json.return_value = {
            "model": "m",
            "choices": [{"message": {"content": "store3-pf-ok"}}],
        }

        def _fake_post(url: str, **kwargs):
            attempted_urls.append(url)
            if ":19333/" in url:
                return ok_resp
            raise _req.ConnectionError(f"refused {url}")

        with (
            patch.dict(
                os.environ,
                {"STORE1_PF_PORT": "19111", "STORE3_PF_PORT": "19333"},
                clear=False,
            ),
            patch.object(canary_eval.requests, "post", side_effect=_fake_post),
        ):
            out = canary_eval.query_vllm_chat(
                "http://vllm-service:8000",
                "m",
                [{"role": "user", "content": "hi"}],
                store_id="3",
            )
        self.assertEqual(out, "store3-pf-ok")
        self.assertIn("http://127.0.0.1:19333/v1/chat/completions", attempted_urls)
        self.assertFalse(any("19111" in u or "18081" in u for u in attempted_urls))

        # 2. kubectl exec fallback for store_id="store-4" uses STORE4_CONTEXT (never STORE1_CONTEXT)
        exec_cmds: list[list[str]] = []
        fake_proc = MagicMock()
        fake_proc.returncode = 0
        fake_proc.stdout = json.dumps(
            {"model": "m", "choices": [{"message": {"content": "store4-exec-ok"}}]}
        )

        def _fake_run(cmd, **kwargs):
            exec_cmds.append(list(cmd))
            return fake_proc

        with (
            patch.dict(
                os.environ,
                {
                    "STORE1_CONTEXT": "ctx-store-1",
                    "STORE4_CONTEXT": "ctx-store-4",
                },
                clear=False,
            ),
            patch.object(
                canary_eval.requests,
                "post",
                side_effect=_req.ConnectionError("all http unreachable"),
            ),
            patch.object(canary_eval.subprocess, "run", side_effect=_fake_run),
        ):
            out4 = canary_eval.query_vllm_chat(
                "http://vllm-service:8000",
                "m",
                [{"role": "user", "content": "hi"}],
                store_id="store-4",
            )
        self.assertEqual(out4, "store4-exec-ok")
        self.assertEqual(len(exec_cmds), 1)
        self.assertIn("--context=ctx-store-4", exec_cmds[0])
        self.assertNotIn("--context=ctx-store-1", exec_cmds[0])

        # 3. Missing STORE3_CONTEXT fails closed (never falls back to STORE1_CONTEXT)
        env_no_s3 = {
            k: v
            for k, v in os.environ.items()
            if k not in ("STORE3_CONTEXT", "STORE3_PF_PORT")
        }
        env_no_s3["STORE1_CONTEXT"] = "ctx-store-1"
        with (
            patch.dict(os.environ, env_no_s3, clear=True),
            patch.object(
                canary_eval.requests,
                "post",
                side_effect=_req.ConnectionError("store3 unreachable"),
            ),
            patch.object(
                canary_eval.subprocess,
                "run",
                side_effect=AssertionError(
                    "kubectl exec must not fall back to STORE1_CONTEXT for store_id=3"
                ),
            ),
        ):
            with self.assertRaises(_req.ConnectionError):
                canary_eval.query_vllm_chat(
                    "http://vllm-service:8000",
                    "m",
                    [{"role": "user", "content": "hi"}],
                    store_id="3",
                )

        # 4. Default port arithmetic for store_id="3" (STORE3_PF_PORT unset) uses 18083/18003, never 18081/18001
        default_s3_urls: list[str] = []

        def _rec_s3_default(url: str, **kwargs):
            default_s3_urls.append(url)
            raise _req.ConnectionError(f"refused {url}")

        with (
            patch.dict(os.environ, env_no_s3, clear=True),
            patch.object(canary_eval.requests, "post", side_effect=_rec_s3_default),
        ):
            with self.assertRaises(_req.ConnectionError):
                canary_eval.query_vllm_chat(
                    "http://vllm-service:8000",
                    "m",
                    [{"role": "user", "content": "hi"}],
                    store_id="3",
                )
        self.assertIn("http://127.0.0.1:18083/v1/chat/completions", default_s3_urls)
        self.assertIn("http://127.0.0.1:18003/v1/chat/completions", default_s3_urls)
        self.assertFalse(any("18081" in u or "18001" in u for u in default_s3_urls))

        # 5. Unknown/non-numeric store_id ("global") attempts ZERO port-forward fallbacks and fails closed
        unknown_urls: list[str] = []

        def _rec_unknown(url: str, **kwargs):
            unknown_urls.append(url)
            raise _req.ConnectionError(f"refused {url}")

        with (
            patch.dict(
                os.environ,
                {"STORE1_PF_PORT": "18081", "STORE1_CONTEXT": "ctx-1"},
                clear=True,
            ),
            patch.object(canary_eval.requests, "post", side_effect=_rec_unknown),
        ):
            with self.assertRaises(_req.ConnectionError):
                canary_eval.query_vllm_chat(
                    "http://vllm-service:8000",
                    "m",
                    [{"role": "user", "content": "hi"}],
                    store_id="global",
                )
        self.assertEqual(unknown_urls, ["http://vllm-service:8000/v1/chat/completions"])

        # 6. URL-port override when store_id defaults to "1" routes 18082 URL to Store 2 PF/context
        s2_override_urls: list[str] = []

        def _rec_s2_override(url: str, **kwargs):
            s2_override_urls.append(url)
            raise _req.ConnectionError(f"refused {url}")

        exec_cmds_s2: list[list[str]] = []

        def _fake_run_s2(cmd, **kwargs):
            exec_cmds_s2.append(list(cmd))
            return fake_proc

        with (
            patch.dict(
                os.environ,
                {
                    "STORE1_PF_PORT": "18081",
                    "STORE2_PF_PORT": "19222",
                    "STORE1_CONTEXT": "ctx-store-1",
                    "STORE2_CONTEXT": "ctx-store-2",
                },
                clear=True,
            ),
            patch.object(canary_eval.requests, "post", side_effect=_rec_s2_override),
            patch.object(canary_eval.subprocess, "run", side_effect=_fake_run_s2),
        ):
            canary_eval.query_vllm_chat(
                "http://127.0.0.1:18082",
                "m",
                [{"role": "user", "content": "hi"}],
            )
        self.assertIn("http://127.0.0.1:19222/v1/chat/completions", s2_override_urls)
        self.assertFalse(any("18081" in u for u in s2_override_urls))
        self.assertIn("--context=ctx-store-2", exec_cmds_s2[0])

    def test_b28_prepopulated_bucket_no_stale_promote_with_new_weights(self):
        """Verifies Batch 28 item (2): on a pre-populated bucket (prior runA PROMOTE), mid-sequence failures never leave runB weights next to runA PROMOTE."""
        from flwr.common import EvaluateRes

        bucket = "gs://unit-test-bucket/checkpoints"
        global_prefix = "gs://unit-test-bucket/adapters/global/v1.0-federated"
        cp1, cp2 = MagicMock(), MagicMock()
        cp1.cid, cp2.cid = "cid-1", "cid-2"
        pass_pair = [
            (
                cp1,
                EvaluateRes(
                    status=Status(code=Code.OK, message="ok"),
                    loss=0.0,
                    num_examples=10,
                    metrics={"store_id": "1", "canary_pass": 1},
                ),
            ),
            (
                cp2,
                EvaluateRes(
                    status=Status(code=Code.OK, message="ok"),
                    loss=0.0,
                    num_examples=10,
                    metrics={"store_id": "2", "canary_pass": 1},
                ),
            ),
        ]
        confirm_pair = [
            (
                cp1,
                EvaluateRes(
                    status=Status(code=Code.OK, message="ok"),
                    loss=0.0,
                    num_examples=10,
                    metrics={
                        "store_id": "1",
                        "consensus_verdict": "PROMOTE",
                        "status": "ok",
                    },
                ),
            ),
            (
                cp2,
                EvaluateRes(
                    status=Status(code=Code.OK, message="ok"),
                    loss=0.0,
                    num_examples=10,
                    metrics={
                        "store_id": "2",
                        "consensus_verdict": "PROMOTE",
                        "status": "ok",
                    },
                ),
            ),
        ]

        def _make_pending(tmpdir: str, tag: str) -> dict:
            rdir = os.path.join(tmpdir, f"cand-{tag}")
            os.makedirs(rdir, exist_ok=True)
            paths = {}
            for key, fname, content in (
                ("npz_primary", "lora_b_aggregated.npz", f"npz-{tag}".encode()),
                ("npz_alias", "round-1-lora_b.npz", f"npz-a-{tag}".encode()),
                (
                    "safetensors_path",
                    "adapter_model.safetensors",
                    f"weights-{tag}".encode(),
                ),
                ("adapter_cfg_path", "adapter_config.json", b'{"r":16}'),
            ):
                p = os.path.join(rdir, fname)
                with open(p, "wb") as f_out:
                    f_out.write(content)
                paths[key] = p
            meta_path = os.path.join(rdir, "metadata.json")
            meta_obj = {
                "flwr_run_id": tag,
                "round": 1,
                "status": "staged_candidate_awaiting_canary",
            }
            with open(meta_path, "w", encoding="utf-8") as fm:
                json.dump(meta_obj, fm)
            paths.update(
                {
                    "cand_ckpt_dir": rdir,
                    "metadata_path": meta_path,
                    "metadata": meta_obj,
                }
            )
            return paths

        def _assert_no_cross_run_promote(
            blobs: dict[str, bytes], prefixes: tuple[str, ...], scenario: str
        ) -> None:
            for pfx in prefixes:
                v_uri = f"{pfx}/consensus_verdict.json"
                w_uri = f"{pfx}/adapter_model.safetensors"
                if v_uri not in blobs or w_uri not in blobs:
                    continue
                v_doc = json.loads(blobs[v_uri].decode("utf-8"))
                if v_doc.get("verdict") == "PROMOTE":
                    v_run = str(v_doc.get("flwr_run_id", ""))
                    expected_weights = f"weights-{v_run}".encode()
                    self.assertEqual(
                        blobs[w_uri],
                        expected_weights,
                        msg=(
                            f"[{scenario}] Split-brain at {pfx}: PROMOTE belongs to"
                            f" {v_run!r} but weights are {blobs[w_uri]!r}"
                        ),
                    )

        with tempfile.TemporaryDirectory() as tmpdir:
            # Seed baseline blobs with a complete promoted Run A
            seed_blobs: dict[str, bytes] = {}
            commit_len_probe: list[str] = []

            def _seed_up(local_path: str, gcs_uri: str) -> None:
                with open(local_path, "rb") as f_in:
                    seed_blobs[gcs_uri] = f_in.read()

            s_a = serverapp.FedLoRAStrategy(
                num_training_rounds=1,
                min_fit_clients=2,
                min_evaluate_clients=2,
                min_available_clients=2,
                flwr_run_id="runA",
                gcs_bucket_prefix=bucket,
                global_adapter_gcs_prefix=global_prefix,
                alias_publish_max_attempts=1,
                alias_publish_backoff_sec=0.0,
            )
            s_a._pending_round_artifacts[1] = _make_pending(tmpdir, "runA")
            with patch.object(serverapp, "upload_file_to_gcs", side_effect=_seed_up):
                s_a.aggregate_evaluate(1, pass_pair, [])

                def _seed_commit(local_path: str, gcs_uri: str) -> None:
                    commit_len_probe.append(gcs_uri)
                    _seed_up(local_path, gcs_uri)

                with patch.object(
                    serverapp, "upload_file_to_gcs", side_effect=_seed_commit
                ):
                    _, m_a = s_a.aggregate_evaluate(2, confirm_pair, [])
            self.assertEqual(m_a["promotion_committed"], 1)
            self.assertEqual(
                seed_blobs[f"{bucket}/promoted/adapter_model.safetensors"],
                b"weights-runA",
            )

            # 1 & 2. Server-driven commit mode (_publish_promoted_aliases) on pre-populated bucket:
            #    Sweep BOTH transient failure (cleanup succeeds) AND persistent outage (cleanup also fails)
            for mode_name in ("transient", "persistent_outage"):
                for fail_step in range(1, len(commit_len_probe) + 1):
                    blobs = dict(seed_blobs)
                    s_b = serverapp.FedLoRAStrategy(
                        num_training_rounds=1,
                        min_fit_clients=2,
                        min_evaluate_clients=2,
                        min_available_clients=2,
                        flwr_run_id="runB",
                        gcs_bucket_prefix=bucket,
                        global_adapter_gcs_prefix=global_prefix,
                        alias_publish_max_attempts=1,
                        alias_publish_backoff_sec=0.0,
                    )
                    s_b._pending_round_artifacts[1] = _make_pending(
                        os.path.join(tmpdir, f"sd-{mode_name}-{fail_step}"), "runB"
                    )

                    def _up_r1(local_path: str, gcs_uri: str) -> None:
                        with open(local_path, "rb") as f_in:
                            blobs[gcs_uri] = f_in.read()

                    with patch.object(
                        serverapp, "upload_file_to_gcs", side_effect=_up_r1
                    ):
                        s_b.aggregate_evaluate(1, pass_pair, [])

                    calls = [0]

                    def _up_fail(
                        local_path: str,
                        gcs_uri: str,
                        _step: int = fail_step,
                        _mode: str = mode_name,
                    ) -> None:
                        calls[0] += 1
                        if _mode == "transient" and calls[0] == _step:
                            raise RuntimeError(f"transient at {_step}")
                        if _mode == "persistent_outage" and calls[0] >= _step:
                            raise RuntimeError(f"outage from {_step}")
                        with open(local_path, "rb") as f_in:
                            blobs[gcs_uri] = f_in.read()

                    with patch.object(
                        serverapp, "upload_file_to_gcs", side_effect=_up_fail
                    ):
                        loss_b, m_b = s_b.aggregate_evaluate(2, confirm_pair, [])
                    self.assertEqual(loss_b, 0.0)
                    self.assertEqual(m_b["verdict"], "PROMOTE")
                    self.assertEqual(m_b["promotion_committed"], 1)
                    self.assertEqual(m_b["alias_publish_status"], "failed")
                    _assert_no_cross_run_promote(
                        blobs,
                        (f"{bucket}/promoted", global_prefix),
                        f"commit-{mode_name}-step{fail_step}",
                    )

            # 3 & 4. Legacy direct mode (num_training_rounds=None) on pre-populated bucket:
            #    Sweep BOTH transient failure AND persistent outage at every step
            direct_len_probe: list[str] = []
            s_probe = serverapp.FedLoRAStrategy(
                num_training_rounds=None,
                min_fit_clients=2,
                min_evaluate_clients=2,
                min_available_clients=2,
                flwr_run_id="runProbe",
                gcs_bucket_prefix=bucket,
                global_adapter_gcs_prefix=global_prefix,
            )
            s_probe._pending_round_artifacts[1] = _make_pending(
                os.path.join(tmpdir, "probe"), "runProbe"
            )
            with patch.object(
                serverapp,
                "upload_file_to_gcs",
                side_effect=lambda lp, u: direct_len_probe.append(u),
            ):
                s_probe.aggregate_evaluate(1, pass_pair, [])

            for mode_name in ("transient", "persistent_outage"):
                for fail_step in range(1, len(direct_len_probe) + 1):
                    blobs = dict(seed_blobs)
                    s_d = serverapp.FedLoRAStrategy(
                        num_training_rounds=None,
                        min_fit_clients=2,
                        min_evaluate_clients=2,
                        min_available_clients=2,
                        flwr_run_id="runB",
                        gcs_bucket_prefix=bucket,
                        global_adapter_gcs_prefix=global_prefix,
                    )
                    s_d._pending_round_artifacts[1] = _make_pending(
                        os.path.join(tmpdir, f"dir-{mode_name}-{fail_step}"), "runB"
                    )
                    calls = [0]

                    def _dir_fail(
                        local_path: str,
                        gcs_uri: str,
                        _step: int = fail_step,
                        _mode: str = mode_name,
                    ) -> None:
                        calls[0] += 1
                        if _mode == "transient" and calls[0] == _step:
                            raise RuntimeError(f"direct transient at {_step}")
                        if _mode == "persistent_outage" and calls[0] >= _step:
                            raise RuntimeError(f"direct outage from {_step}")
                        with open(local_path, "rb") as f_in:
                            blobs[gcs_uri] = f_in.read()

                    with patch.object(
                        serverapp, "upload_file_to_gcs", side_effect=_dir_fail
                    ):
                        _, m_d = s_d.aggregate_evaluate(1, pass_pair, [])
                    self.assertEqual(m_d["verdict"], "REJECT")
                    _assert_no_cross_run_promote(
                        blobs,
                        (f"{bucket}/round-1", f"{bucket}/promoted", global_prefix),
                        f"direct-{mode_name}-step{fail_step}",
                    )

    def test_b28_commit_store_matching_and_skipped_eval_fit_eval_guards(self):
        """Verifies Batch 28 items (3) & (4): exact round_passed matching, commit guards, and skipped-eval configure_fit/configure_evaluate reversion."""
        from flwr.common import EvaluateRes

        cp1, cp2, cp3, cp4 = MagicMock(), MagicMock(), MagicMock(), MagicMock()
        cp1.cid, cp2.cid, cp3.cid, cp4.cid = "cid-1", "cid-2", "cid-3", "cid-4"
        cm = MagicMock()
        cm.num_available.return_value = 2
        cm.sample.return_value = [cp1, cp2]

        def _pass(sid: str) -> EvaluateRes:
            return EvaluateRes(
                status=Status(code=Code.OK, message="ok"),
                loss=0.0,
                num_examples=10,
                metrics={"store_id": sid, "canary_pass": 1},
            )

        def _confirm(sid: str, verdict: str = "PROMOTE") -> EvaluateRes:
            return EvaluateRes(
                status=Status(code=Code.OK, message="ok"),
                loss=0.0 if verdict == "PROMOTE" else 1.0,
                num_examples=10,
                metrics={
                    "store_id": sid,
                    "consensus_verdict": verdict,
                    "status": "ok",
                },
            )

        # (a) Skipped Round-2 aggregate_evaluate in a 3-round run:
        #     configure_fit(3) MUST see prev_round_global_verdict="REJECT", revert dispatched
        #     parameters AND strat.current_global to _last_promoted_global;
        #     canary-stage configure_evaluate(3) MUST also see prev_round_global_verdict="REJECT".
        strat_skip = serverapp.FedLoRAStrategy(
            num_training_rounds=3,
            min_fit_clients=2,
            min_evaluate_clients=2,
            min_available_clients=2,
            flwr_run_id="b28-skip-fit",
            gcs_bucket_prefix="gs://unit-test-bucket/checkpoints",
        )
        strat_skip.current_global = [np.full((4, 4), 1.0, dtype=np.float32)]
        with patch.object(serverapp, "upload_file_to_gcs", return_value=None):
            _, agg_r1 = strat_skip.aggregate_evaluate(
                1, [(cp1, _pass("1")), (cp2, _pass("2"))], []
            )
        self.assertEqual(agg_r1["verdict"], "PROMOTE")
        self.assertEqual(strat_skip.last_global_verdict, "PROMOTE")
        self.assertEqual(strat_skip._last_promoted_round, 1)

        # Simulate Round 2 aggregate_fit mutating current_global, followed by skipped aggregate_evaluate(2)
        unevaluated_r2 = [np.full((4, 4), 9.0, dtype=np.float32)]
        strat_skip.current_global = [a.copy() for a in unevaluated_r2]

        fit_ins_r3 = strat_skip.configure_fit(
            3, ndarrays_to_parameters(unevaluated_r2), cm
        )
        self.assertEqual(len(fit_ins_r3), 2)
        self.assertEqual(fit_ins_r3[0][1].config["prev_round_global_verdict"], "REJECT")
        dispatched_r3_weights = parameters_to_ndarrays(fit_ins_r3[0][1].parameters)
        np.testing.assert_allclose(
            dispatched_r3_weights[0], np.full((4, 4), 1.0, dtype=np.float32)
        )
        np.testing.assert_allclose(
            strat_skip.current_global[0], np.full((4, 4), 1.0, dtype=np.float32)
        )

        # Simulate Round 3 aggregate_fit staging a candidate before canary_stage
        strat_skip._pending_round_artifacts[3] = {"metadata": {"round": 3}}
        canary_eval_r3 = strat_skip.configure_evaluate(
            3, ndarrays_to_parameters([np.full((4, 4), 8.0, dtype=np.float32)]), cm
        )
        self.assertEqual(
            canary_eval_r3[0][1].config["evaluation_phase"], "canary_stage"
        )
        self.assertEqual(
            canary_eval_r3[0][1].config["prev_round_global_verdict"], "REJECT"
        )

        # (b) commit verdict, commit_params, and committed_all pin _last_promoted_round == target_round
        #     AND _last_promoted_global is not None
        strat_cp = serverapp.FedLoRAStrategy(
            num_training_rounds=2,
            min_fit_clients=2,
            min_evaluate_clients=2,
            min_available_clients=2,
            flwr_run_id="b28-commit-params",
            gcs_bucket_prefix="gs://unit-test-bucket/checkpoints",
        )
        strat_cp._round_verdicts[2] = "PROMOTE"
        strat_cp._round_stores[2] = (["1", "2"], [])
        strat_cp._round_passed_cids[2] = {"cid-1": "1", "cid-2": "2"}
        strat_cp._last_promoted_round = 1  # stale: does not match target_round=2!
        strat_cp._last_promoted_global = [np.full((4, 4), 1.0, dtype=np.float32)]

        fallback_params = ndarrays_to_parameters(
            [np.full((4, 4), 7.0, dtype=np.float32)]
        )
        commit_ins_stale = strat_cp.configure_evaluate(3, fallback_params, cm)
        self.assertEqual(
            commit_ins_stale[0][1].config["global_consensus_verdict"], "REJECT"
        )
        np.testing.assert_allclose(
            parameters_to_ndarrays(commit_ins_stale[0][1].parameters)[0],
            np.full((4, 4), 7.0, dtype=np.float32),
        )
        # When clients follow the dispatched REJECT verdict (0 edges committed) -> REJECT
        loss_stale_rej, agg_stale_rej = strat_cp.aggregate_evaluate(
            3,
            [
                (cp1, _confirm("1", verdict="REJECT")),
                (cp2, _confirm("2", verdict="REJECT")),
            ],
            [],
        )
        self.assertEqual(loss_stale_rej, 1.0)
        self.assertEqual(agg_stale_rej["promotion_committed"], 0)
        self.assertEqual(agg_stale_rej["verdict"], "REJECT")
        self.assertEqual(agg_stale_rej["alias_publish_status"], "skipped")
        self.assertEqual(strat_cp._round_verdicts[2], "REJECT")

        # Direct aggregate_evaluate guard (kills M20): even if clients sent PROMOTE
        # confirmations, stale _last_promoted_round != target_round MUST block committed_all!
        strat_cp._round_verdicts[2] = "PROMOTE"
        strat_cp._last_promoted_round = 1
        strat_cp._commit_promote_dispatched[2] = True
        loss_stale_agg, agg_stale_agg = strat_cp.aggregate_evaluate(
            3,
            [(cp1, _confirm("1")), (cp2, _confirm("2"))],
            [],
        )
        self.assertEqual(loss_stale_agg, 1.0)
        self.assertEqual(agg_stale_agg["promotion_committed"], 0)
        self.assertEqual(agg_stale_agg["verdict"], "PARTIAL_COMMIT")
        self.assertEqual(agg_stale_agg["alias_publish_status"], "skipped")

        # Also verify _last_promoted_global is None gates verdict to REJECT even if round matches
        strat_cp._round_verdicts[2] = "PROMOTE"
        strat_cp._last_promoted_round = 2
        strat_cp._last_promoted_global = None
        commit_ins_none = strat_cp.configure_evaluate(3, fallback_params, cm)
        self.assertEqual(
            commit_ins_none[0][1].config["global_consensus_verdict"], "REJECT"
        )

        # Once _round_verdicts[2] == PROMOTE, _last_promoted_round == target_round (2),
        # and _last_promoted_global is not None, configure_evaluate dispatches PROMOTE + _last_promoted_global
        strat_cp._round_verdicts[2] = "PROMOTE"
        strat_cp._last_promoted_round = 2
        strat_cp._last_promoted_global = [np.full((4, 4), 1.0, dtype=np.float32)]
        commit_ins_fresh = strat_cp.configure_evaluate(3, fallback_params, cm)
        self.assertEqual(
            commit_ins_fresh[0][1].config["global_consensus_verdict"], "PROMOTE"
        )
        np.testing.assert_allclose(
            parameters_to_ndarrays(commit_ins_fresh[0][1].parameters)[0],
            np.full((4, 4), 1.0, dtype=np.float32),
        )

        # (c) committed_all requires unique_confirmed == set(round_passed) (no missing, no extra,
        #     no duplicates, all client consensus_verdict == PROMOTE); when >=1 edge already confirmed
        #     PROMOTE, incomplete commit records PARTIAL_COMMIT and never publishes promoted/
        def _make_strat_3_after_r1() -> serverapp.FedLoRAStrategy:
            s = serverapp.FedLoRAStrategy(
                num_training_rounds=1,
                min_fit_clients=2,
                min_evaluate_clients=2,
                min_available_clients=2,
                flwr_run_id="b28-exact-match",
                gcs_bucket_prefix="gs://unit-test-bucket/checkpoints",
                alias_publish_max_attempts=1,
                alias_publish_backoff_sec=0.0,
            )
            with patch.object(serverapp, "upload_file_to_gcs", return_value=None):
                _, agg_r1 = s.aggregate_evaluate(
                    1, [(cp1, _pass("1")), (cp2, _pass("2")), (cp3, _pass("3"))], []
                )
            self.assertEqual(agg_r1["verdict"], "PROMOTE")
            return s

        # Case 1: Store "3" unconfirmed (no reply after dispatch) even though len({"1","2"}) == 2 >= min_evaluate_clients=2
        s_miss = _make_strat_3_after_r1()
        uploaded: list[str] = []
        with patch.object(
            serverapp,
            "upload_file_to_gcs",
            side_effect=lambda lp, u: uploaded.append(u),
        ):
            _, m_miss = s_miss.aggregate_evaluate(
                2, [(cp1, _confirm("1")), (cp2, _confirm("2"))], []
            )
        self.assertEqual(m_miss["promotion_committed"], 0)
        self.assertEqual(m_miss["commit_indeterminate"], 1)
        self.assertEqual(m_miss["verdict"], "COMMIT_INDETERMINATE")
        self.assertEqual(m_miss["committed_stores"], "1,2")
        self.assertEqual(m_miss["unconfirmed_stores"], "3")
        self.assertEqual(m_miss["rejected_stores"], "")
        self.assertEqual(m_miss["alias_publish_status"], "skipped")
        self.assertEqual(s_miss._round_verdicts[1], "COMMIT_INDETERMINATE")
        self.assertEqual(s_miss.last_global_verdict, "COMMIT_INDETERMINATE")
        self.assertEqual(s_miss._last_promoted_round, 0)
        self.assertFalse(
            any("/promoted/" in u or "/adapters/global/" in u for u in uploaded)
        )

        # Case 2: Unexpected extra store "4" present alongside all 3 expected confirmations
        s_extra = _make_strat_3_after_r1()
        uploaded.clear()
        with patch.object(
            serverapp,
            "upload_file_to_gcs",
            side_effect=lambda lp, u: uploaded.append(u),
        ):
            _, m_extra = s_extra.aggregate_evaluate(
                2,
                [
                    (cp1, _confirm("1")),
                    (cp2, _confirm("2")),
                    (cp3, _confirm("3")),
                    (cp4, _confirm("4")),
                ],
                [],
            )
        self.assertEqual(m_extra["promotion_committed"], 0)
        self.assertEqual(m_extra["verdict"], "PARTIAL_COMMIT")
        self.assertEqual(m_extra["commit_status"], "unexpected_commit")
        self.assertEqual(m_extra["unexpected_commit"], 1)
        self.assertEqual(m_extra["unexpected_committed_stores"], "4")
        self.assertEqual(s_extra._round_verdicts[1], "PARTIAL_COMMIT")
        self.assertFalse(
            any("/promoted/" in u or "/adapters/global/" in u for u in uploaded)
        )

        # Case 3: Substituted unexpected store "4" instead of "3" (store "3" unconfirmed)
        s_sub = _make_strat_3_after_r1()
        uploaded.clear()
        with patch.object(
            serverapp,
            "upload_file_to_gcs",
            side_effect=lambda lp, u: uploaded.append(u),
        ):
            _, m_sub = s_sub.aggregate_evaluate(
                2,
                [(cp1, _confirm("1")), (cp2, _confirm("2")), (cp4, _confirm("4"))],
                [],
            )
        self.assertEqual(m_sub["promotion_committed"], 0)
        self.assertEqual(m_sub["verdict"], "COMMIT_INDETERMINATE")
        self.assertEqual(m_sub["unconfirmed_stores"], "3")
        self.assertEqual(s_sub._round_verdicts[1], "COMMIT_INDETERMINATE")
        self.assertFalse(
            any("/promoted/" in u or "/adapters/global/" in u for u in uploaded)
        )

        # Case 4: Duplicate store confirmation ("1" twice) alongside "2" and "3"
        s_dup = _make_strat_3_after_r1()
        uploaded.clear()
        with patch.object(
            serverapp,
            "upload_file_to_gcs",
            side_effect=lambda lp, u: uploaded.append(u),
        ):
            _, m_dup = s_dup.aggregate_evaluate(
                2,
                [
                    (cp1, _confirm("1")),
                    (cp4, _confirm("1")),
                    (cp2, _confirm("2")),
                    (cp3, _confirm("3")),
                ],
                [],
            )
        self.assertEqual(m_dup["promotion_committed"], 0)
        self.assertEqual(m_dup["verdict"], "PARTIAL_COMMIT")
        self.assertEqual(m_dup["commit_status"], "unexpected_commit")
        self.assertEqual(m_dup["unexpected_commit"], 1)
        self.assertEqual(m_dup["duplicate_committed_stores"], "1")
        self.assertEqual(s_dup._round_verdicts[1], "PARTIAL_COMMIT")
        self.assertFalse(
            any("/promoted/" in u or "/adapters/global/" in u for u in uploaded)
        )

        # Case 5: Store "3" explicitly reports consensus_verdict="REJECT" while "1" & "2" confirmed PROMOTE
        s_crej = _make_strat_3_after_r1()
        uploaded.clear()
        with patch.object(
            serverapp,
            "upload_file_to_gcs",
            side_effect=lambda lp, u: uploaded.append(u),
        ):
            _, m_crej = s_crej.aggregate_evaluate(
                2,
                [
                    (cp1, _confirm("1")),
                    (cp2, _confirm("2")),
                    (cp3, _confirm("3", verdict="REJECT")),
                ],
                [],
            )
        self.assertEqual(m_crej["promotion_committed"], 0)
        self.assertEqual(m_crej["verdict"], "PARTIAL_COMMIT")
        self.assertEqual(m_crej["rejected_stores"], "3")
        self.assertEqual(m_crej["unconfirmed_stores"], "")
        self.assertEqual(s_crej._round_verdicts[1], "PARTIAL_COMMIT")
        self.assertFalse(
            any("/promoted/" in u or "/adapters/global/" in u for u in uploaded)
        )

        # Case 5b (kills M10): All expected stores {"1", "2", "3"} confirm PROMOTE,
        # while non-expected store "4" explicitly reports REJECT -> committed_all MUST be False!
        s_extra_rej = _make_strat_3_after_r1()
        uploaded.clear()
        with patch.object(
            serverapp,
            "upload_file_to_gcs",
            side_effect=lambda lp, u: uploaded.append(u),
        ):
            _, m_extra_rej = s_extra_rej.aggregate_evaluate(
                2,
                [
                    (cp1, _confirm("1")),
                    (cp2, _confirm("2")),
                    (cp3, _confirm("3")),
                    (cp4, _confirm("4", verdict="REJECT")),
                ],
                [],
            )
        self.assertEqual(m_extra_rej["promotion_committed"], 0)
        self.assertEqual(m_extra_rej["verdict"], "PARTIAL_COMMIT")
        self.assertEqual(m_extra_rej["commit_status"], "unexpected_commit")
        self.assertEqual(m_extra_rej["rejected_stores"], "4")
        self.assertFalse(
            any("/promoted/" in u or "/adapters/global/" in u for u in uploaded)
        )

        # Case 6: Exact match {"1", "2", "3"} all reporting PROMOTE -> commits & publishes!
        s_ok = _make_strat_3_after_r1()
        uploaded.clear()
        with patch.object(
            serverapp,
            "upload_file_to_gcs",
            side_effect=lambda lp, u: uploaded.append(u),
        ):
            loss_ok, m_ok = s_ok.aggregate_evaluate(
                2,
                [(cp1, _confirm("1")), (cp2, _confirm("2")), (cp3, _confirm("3"))],
                [],
            )
        self.assertEqual(loss_ok, 0.0)
        self.assertEqual(m_ok["promotion_committed"], 1)
        self.assertEqual(m_ok["verdict"], "PROMOTE")
        self.assertEqual(m_ok["alias_publish_status"], "published")
        self.assertTrue(
            any(u.endswith("/promoted/consensus_verdict.json") for u in uploaded)
        )

        # (d) OpenMetrics alias_publish_failures_total counter increments monotonically and resets at Stage 1
        import observability as obs  # pylint: disable=g-import-not-at-top

        with tempfile.TemporaryDirectory() as obs_tmp:
            sf = os.path.join(obs_tmp, "m.json")
            pf = os.path.join(obs_tmp, "m.prom")
            obs.update_metrics_state(
                updates={"alias_publish_failures_delta": 1},
                store_id="global",
                cluster_name="central-aggregator",
                state_file=sf,
                prom_file=pf,
            )
            obs.update_metrics_state(
                updates={"alias_publish_failures_delta": 1},
                store_id="global",
                cluster_name="central-aggregator",
                state_file=sf,
                prom_file=pf,
            )
            with open(pf, "r", encoding="utf-8") as f_pt:
                prom_txt = f_pt.read()
            self.assertIn(
                'fed_lora_alias_publish_failures_total{scope="fleet-consensus",store_id="global",cluster_name="central-aggregator"} 2',
                prom_txt,
            )
            obs.reset_stage1_metrics(
                store_id="global",
                cluster_name="central-aggregator",
                state_file=sf,
                prom_file=pf,
            )
            with open(pf, "r", encoding="utf-8") as f_rt:
                reset_txt = f_rt.read()
            self.assertIn(
                'fed_lora_alias_publish_failures_total{scope="fleet-consensus",store_id="global",cluster_name="central-aggregator"} 0',
                reset_txt,
            )

    def test_b28_b2_commit_reject_revokes_round_n_and_s3_commit_only_counter(self):
        """Verifies B2 (commit-round REJECT revokes round-N metadata/canary/verdict with verdict last) and S-3 (fleet-consensus promotions counter increments only on promote_commit)."""
        import observability as obs  # pylint: disable=g-import-not-at-top
        from flwr.common import EvaluateRes

        bucket = "gs://unit-test-bucket/checkpoints"
        global_prefix = "gs://unit-test-bucket/adapters/global/v1.0-federated"
        cp1, cp2, cp3 = MagicMock(), MagicMock(), MagicMock()
        cp1.cid, cp2.cid, cp3.cid = "cid-1", "cid-2", "cid-3"

        def _pass(sid: str) -> EvaluateRes:
            return EvaluateRes(
                status=Status(code=Code.OK, message="ok"),
                loss=0.0,
                num_examples=10,
                metrics={"store_id": sid, "canary_pass": 1, "faithfulness_score": 4.6},
            )

        def _confirm(sid: str, verdict: str = "PROMOTE") -> EvaluateRes:
            return EvaluateRes(
                status=Status(code=Code.OK, message="ok"),
                loss=0.0 if verdict == "PROMOTE" else 1.0,
                num_examples=10,
                metrics={"store_id": sid, "consensus_verdict": verdict, "status": "ok"},
            )

        def _make_pending(tmpdir: str, rnum: int) -> dict:
            rdir = os.path.join(tmpdir, f"r{rnum}")
            os.makedirs(rdir, exist_ok=True)
            paths = {}
            for key, fname, content in (
                ("npz_primary", "lora_b_aggregated.npz", f"npz-{rnum}".encode()),
                ("npz_alias", f"round-{rnum}-lora_b.npz", f"npz-a-{rnum}".encode()),
                (
                    "safetensors_path",
                    "adapter_model.safetensors",
                    f"weights-{rnum}".encode(),
                ),
                ("adapter_cfg_path", "adapter_config.json", b'{"r":16}'),
            ):
                p = os.path.join(rdir, fname)
                with open(p, "wb") as f_out:
                    f_out.write(content)
                paths[key] = p
            meta_path = os.path.join(rdir, "metadata.json")
            meta = {"round": rnum, "status": "staged_candidate_awaiting_canary"}
            with open(meta_path, "w", encoding="utf-8") as fm:
                json.dump(meta, fm)
            paths.update(
                {"cand_ckpt_dir": rdir, "metadata_path": meta_path, "metadata": meta}
            )
            return paths

        # --- Part 1 (B2 + B30): Truthful commit classification (verdict written LAST):
        #     - >=1 unconfirmed dispatched edge -> COMMIT_INDETERMINATE (status=commit_indeterminate)
        #     - 0 unconfirmed, >=1 confirmed subset -> PARTIAL_COMMIT (status=partial_commit)
        #     - 0 confirmed AND 0 unconfirmed (all explicitly REJECT or pre-dispatch fail-closed) -> REJECT ---
        with tempfile.TemporaryDirectory() as tmpdir:
            # 1a. Incomplete commit scenarios with strict non-overlapping store lists
            incomplete_scenarios = [
                (
                    "edge_bare_exception_after_s1_confirmed",
                    [(cp1, _confirm("1"))],
                    [ValueError("store-2 reply lost / timeout")],
                    "COMMIT_INDETERMINATE",
                    "commit_indeterminate",
                    ["1"],
                    [],
                    ["2"],
                ),
                (
                    "all_edges_reply_lost_zero_confirmed",
                    [],
                    [
                        ValueError("store-1 reply lost after hot-swap"),
                        ValueError("store-2 reply lost after hot-swap"),
                    ],
                    "COMMIT_INDETERMINATE",
                    "commit_indeterminate",
                    [],
                    [],
                    ["1", "2"],
                ),
                (
                    "duplicate_confirmation_with_unconfirmed_store2",
                    [(cp1, _confirm("1")), (cp2, _confirm("1"))],
                    [],
                    "COMMIT_INDETERMINATE",
                    "commit_indeterminate",
                    ["1"],
                    [],
                    ["2"],
                ),
                (
                    "extra_unexpected_store_all_expected_replied",
                    [(cp1, _confirm("1")), (cp2, _confirm("2")), (cp3, _confirm("3"))],
                    [],
                    "PARTIAL_COMMIT",
                    "unexpected_commit",
                    ["1", "2", "3"],
                    [],
                    [],
                ),
                (
                    "client_verdict_mismatch_explicit_reject",
                    [(cp1, _confirm("1")), (cp2, _confirm("2", verdict="REJECT"))],
                    [],
                    "PARTIAL_COMMIT",
                    "partial_commit",
                    ["1"],
                    ["2"],
                    [],
                ),
                (
                    "tuple_non_ok_failure_attribution",
                    [(cp1, _confirm("1"))],
                    [
                        (
                            cp2,
                            EvaluateRes(
                                status=Status(
                                    code=Code.EVALUATE_NOT_IMPLEMENTED, message="err"
                                ),
                                loss=1.0,
                                num_examples=0,
                                metrics={},
                            ),
                        )
                    ],
                    "COMMIT_INDETERMINATE",
                    "commit_indeterminate",
                    ["1"],
                    [],
                    ["2"],
                ),
                (
                    "tuple_non_ok_unexpected_proxy_attribution",
                    [(cp1, _confirm("1")), (cp2, _confirm("2"))],
                    [
                        (
                            cp3,
                            EvaluateRes(
                                status=Status(
                                    code=Code.EVALUATE_NOT_IMPLEMENTED, message="err"
                                ),
                                loss=1.0,
                                num_examples=0,
                                metrics={},
                            ),
                        )
                    ],
                    "COMMIT_INDETERMINATE",
                    "commit_indeterminate",
                    ["1", "2"],
                    [],
                    ["cid-3"],
                ),
            ]
            for (
                scenario_name,
                commit_results,
                commit_failures,
                exp_verdict,
                exp_status,
                exp_committed,
                exp_rejected,
                exp_unconfirmed,
            ) in incomplete_scenarios:
                blobs: dict[str, bytes] = {}
                commit_upload_order: list[str] = []
                recording_commit = [False]

                def _upload(local_path: str, gcs_uri: str) -> None:
                    with open(local_path, "rb") as f_in:
                        blobs[gcs_uri] = f_in.read()
                    if recording_commit[0]:
                        commit_upload_order.append(gcs_uri)

                strat = serverapp.FedLoRAStrategy(
                    num_training_rounds=1,
                    min_fit_clients=2,
                    min_evaluate_clients=2,
                    min_available_clients=2,
                    flwr_run_id=f"b30-inc-{scenario_name}",
                    gcs_bucket_prefix=bucket,
                    global_adapter_gcs_prefix=global_prefix,
                    alias_publish_max_attempts=1,
                    alias_publish_backoff_sec=0.0,
                )
                strat._pending_round_artifacts[1] = _make_pending(
                    os.path.join(tmpdir, scenario_name), 1
                )
                with (
                    patch.object(serverapp, "upload_file_to_gcs", side_effect=_upload),
                    self.assertLogs(serverapp.logger, level="ERROR") as err_logs,
                ):
                    _, agg_r1 = strat.aggregate_evaluate(
                        1, [(cp1, _pass("1")), (cp2, _pass("2"))], []
                    )
                    self.assertEqual(agg_r1["verdict"], "PROMOTE")
                    recording_commit[0] = True
                    loss_c, agg_c = strat.aggregate_evaluate(
                        2, commit_results, commit_failures
                    )

                self.assertEqual(loss_c, 1.0, msg=scenario_name)
                self.assertEqual(agg_c["promotion_committed"], 0, msg=scenario_name)
                self.assertEqual(agg_c["verdict"], exp_verdict, msg=scenario_name)
                self.assertEqual(agg_c["commit_status"], exp_status, msg=scenario_name)
                self.assertEqual(
                    strat._round_verdicts[1], exp_verdict, msg=scenario_name
                )
                self.assertEqual(
                    strat.last_global_verdict, exp_verdict, msg=scenario_name
                )
                self.assertEqual(strat._last_promoted_round, 0, msg=scenario_name)
                # M22 check: never claim "0 edges committed" when unconfirmed stores exist
                joined_logs = "\n".join(err_logs.output)
                self.assertNotIn("0 edges committed", joined_logs, msg=scenario_name)
                if scenario_name == "all_edges_reply_lost_zero_confirmed":
                    self.assertIn("0 edges confirmed", joined_logs)
                    self.assertIn("2 unconfirmed", joined_logs)

                # Strict verdict-last update order on round-1/ (zero promoted/ uploads)
                self.assertEqual(
                    commit_upload_order,
                    [
                        f"{bucket}/round-1/metadata.json",
                        f"{bucket}/round-1/canary.json",
                        f"{bucket}/round-1/consensus_verdict.json",
                    ],
                    msg=f"[{scenario_name}] Unexpected commit order: {commit_upload_order}",
                )
                r1_meta = json.loads(
                    blobs[f"{bucket}/round-1/metadata.json"].decode("utf-8")
                )
                r1_can = json.loads(
                    blobs[f"{bucket}/round-1/canary.json"].decode("utf-8")
                )
                r1_verd = json.loads(
                    blobs[f"{bucket}/round-1/consensus_verdict.json"].decode("utf-8")
                )
                self.assertEqual(r1_meta["status"], exp_status, msg=scenario_name)
                self.assertEqual(
                    r1_meta["canary_verdict"], exp_verdict, msg=scenario_name
                )
                self.assertEqual(
                    r1_meta["committed_stores"], exp_committed, msg=scenario_name
                )
                self.assertEqual(
                    r1_meta["rejected_stores"], exp_rejected, msg=scenario_name
                )
                self.assertEqual(
                    r1_meta["unconfirmed_stores"], exp_unconfirmed, msg=scenario_name
                )
                self.assertNotIn("failed_stores", r1_meta, msg=scenario_name)
                self.assertFalse(r1_meta["promoted_aliases_updated"], msg=scenario_name)
                self.assertEqual(r1_can["verdict"], exp_verdict, msg=scenario_name)
                self.assertEqual(r1_can["status"], exp_status, msg=scenario_name)
                self.assertFalse(r1_can["all_passed"], msg=scenario_name)
                self.assertEqual(r1_verd["verdict"], exp_verdict, msg=scenario_name)
                self.assertEqual(r1_verd["status"], exp_status, msg=scenario_name)
                self.assertEqual(
                    r1_verd["committed_stores"], exp_committed, msg=scenario_name
                )
                self.assertEqual(
                    r1_verd["rejected_stores"], exp_rejected, msg=scenario_name
                )
                self.assertEqual(
                    r1_verd["unconfirmed_stores"], exp_unconfirmed, msg=scenario_name
                )
                self.assertNotIn("failed_stores", r1_verd, msg=scenario_name)
                self.assertFalse(r1_verd["all_passed"], msg=scenario_name)

            # 1b. Clean REJECT scenarios: 0 confirmed AND 0 unconfirmed (every dispatched edge explicitly
            #     replied REJECT, OR pre-dispatch fail-closed where PROMOTE was never dispatched)
            clean_reject_scenarios = [
                (
                    "all_edges_explicitly_rejected",
                    True,
                    [
                        (cp1, _confirm("1", verdict="REJECT")),
                        (cp2, _confirm("2", verdict="REJECT")),
                    ],
                    [],
                ),
                (
                    "pre_dispatch_fail_closed_zero_promote_sent",
                    False,
                    [(cp1, _confirm("1", verdict="REJECT"))],
                    [],
                ),
            ]
            for (
                scenario_name,
                promote_dispatched,
                commit_results,
                commit_failures,
            ) in clean_reject_scenarios:
                blobs_z: dict[str, bytes] = {}
                commit_order_z: list[str] = []
                rec_z = [False]

                def _upload_z(local_path: str, gcs_uri: str) -> None:
                    with open(local_path, "rb") as f_in:
                        blobs_z[gcs_uri] = f_in.read()
                    if rec_z[0]:
                        commit_order_z.append(gcs_uri)

                strat_z = serverapp.FedLoRAStrategy(
                    num_training_rounds=1,
                    min_fit_clients=2,
                    min_evaluate_clients=2,
                    min_available_clients=2,
                    flwr_run_id=f"b30-clean-rej-{scenario_name}",
                    gcs_bucket_prefix=bucket,
                    global_adapter_gcs_prefix=global_prefix,
                    alias_publish_max_attempts=1,
                    alias_publish_backoff_sec=0.0,
                )
                strat_z._pending_round_artifacts[1] = _make_pending(
                    os.path.join(tmpdir, f"zero-{scenario_name}"), 1
                )
                with patch.object(
                    serverapp, "upload_file_to_gcs", side_effect=_upload_z
                ):
                    _, agg_z1 = strat_z.aggregate_evaluate(
                        1, [(cp1, _pass("1")), (cp2, _pass("2"))], []
                    )
                    self.assertEqual(agg_z1["verdict"], "PROMOTE")
                    strat_z._commit_promote_dispatched[1] = promote_dispatched
                    rec_z[0] = True
                    loss_z, agg_z = strat_z.aggregate_evaluate(
                        2, commit_results, commit_failures
                    )

                self.assertEqual(loss_z, 1.0, msg=scenario_name)
                self.assertEqual(agg_z["promotion_committed"], 0, msg=scenario_name)
                self.assertEqual(agg_z["partial_commit"], 0, msg=scenario_name)
                self.assertEqual(agg_z["commit_indeterminate"], 0, msg=scenario_name)
                self.assertEqual(agg_z["verdict"], "REJECT", msg=scenario_name)
                self.assertEqual(
                    strat_z._round_verdicts[1], "REJECT", msg=scenario_name
                )
                self.assertEqual(
                    strat_z.last_global_verdict, "REJECT", msg=scenario_name
                )
                self.assertEqual(strat_z._last_promoted_round, 0, msg=scenario_name)
                self.assertEqual(
                    commit_order_z,
                    [
                        f"{bucket}/round-1/metadata.json",
                        f"{bucket}/round-1/canary.json",
                        f"{bucket}/round-1/consensus_verdict.json",
                    ],
                )
                r1_meta_z = json.loads(
                    blobs_z[f"{bucket}/round-1/metadata.json"].decode("utf-8")
                )
                r1_verd_z = json.loads(
                    blobs_z[f"{bucket}/round-1/consensus_verdict.json"].decode("utf-8")
                )
                self.assertEqual(r1_meta_z["status"], "commit_failed_rejected")
                self.assertEqual(r1_meta_z["canary_verdict"], "REJECT")
                self.assertEqual(r1_verd_z["verdict"], "REJECT")
                self.assertEqual(r1_verd_z["committed_stores"], [])
                self.assertEqual(r1_verd_z["unconfirmed_stores"], [])
                self.assertFalse(r1_verd_z["all_passed"])

        # --- Part 2 (S-3): fleet-consensus promotions counter counts actual commits only ---
        with tempfile.TemporaryDirectory() as tmpdir:
            # 2a. 3 passing training rounds + indeterminate commit (1 confirmed, 1 lost) ->
            #     0 PROMOTE, 0 REJECT, 0 PARTIAL_COMMIT, 1 COMMIT_INDETERMINATE, 1 indeterminate_commits_total
            sf_fail = os.path.join(tmpdir, "s3_fail.json")
            pf_fail = os.path.join(tmpdir, "s3_fail.prom")
            deltas_fail: list[dict] = []
            orig_update = obs.update_metrics_state

            def _spy_fail(*args, **kwargs):
                upd = kwargs.get("updates") or (args[0] if args else {})
                if "canary_promotions_delta" in upd:
                    deltas_fail.append(dict(upd["canary_promotions_delta"]))
                return orig_update(
                    updates=upd,
                    store_id=kwargs.get("store_id", "global"),
                    cluster_name=kwargs.get("cluster_name"),
                    state_file=sf_fail,
                    prom_file=pf_fail,
                )

            strat_3f = serverapp.FedLoRAStrategy(
                num_training_rounds=3,
                min_fit_clients=2,
                min_evaluate_clients=2,
                min_available_clients=2,
                flwr_run_id="s3-3r-indeterminate",
                gcs_bucket_prefix=bucket,
                global_adapter_gcs_prefix=global_prefix,
            )
            with (
                patch.object(serverapp, "upload_file_to_gcs", return_value=None),
                patch.object(
                    serverapp._obs, "update_metrics_state", side_effect=_spy_fail
                ),
            ):
                for rnum in (1, 2, 3):
                    strat_3f._pending_round_artifacts[rnum] = _make_pending(
                        os.path.join(tmpdir, f"s3f-r{rnum}"), rnum
                    )
                    strat_3f.aggregate_evaluate(
                        rnum, [(cp1, _pass("1")), (cp2, _pass("2"))], []
                    )
                self.assertEqual(
                    deltas_fail,
                    [],
                    "Canary-stage passes in commit mode must NOT increment fleet-consensus promotions counter",
                )
                strat_3f.aggregate_evaluate(
                    4, [(cp1, _confirm("1"))], [ValueError("store-2 lost")]
                )
            self.assertEqual(deltas_fail, [{"COMMIT_INDETERMINATE": 1}])
            with open(pf_fail, "r", encoding="utf-8") as f_pf:
                prom_fail = f_pf.read()
            self.assertIn(
                'fed_lora_canary_promotions_total{scope="fleet-consensus",store_id="global",cluster_name="central-aggregator",verdict="PROMOTE"} 0',
                prom_fail,
            )
            self.assertIn(
                'fed_lora_canary_promotions_total{scope="fleet-consensus",store_id="global",cluster_name="central-aggregator",verdict="REJECT"} 0',
                prom_fail,
            )
            self.assertIn(
                'fed_lora_canary_promotions_total{scope="fleet-consensus",store_id="global",cluster_name="central-aggregator",verdict="COMMIT_INDETERMINATE"} 1',
                prom_fail,
            )
            self.assertIn(
                'fed_lora_indeterminate_commits_total{scope="fleet-consensus",store_id="global",cluster_name="central-aggregator"} 1',
                prom_fail,
            )
            self.assertIn(
                'fed_lora_partial_commits_total{scope="fleet-consensus",store_id="global",cluster_name="central-aggregator"} 0',
                prom_fail,
            )

            # 2a-ii. 3 passing training rounds + zero-confirmation commit reject -> 0 PROMOTE, 1 REJECT, 0 PARTIAL_COMMIT
            sf_rej = os.path.join(tmpdir, "s3_rej.json")
            pf_rej = os.path.join(tmpdir, "s3_rej.prom")
            deltas_rej: list[dict] = []

            def _spy_rej(*args, **kwargs):
                upd = kwargs.get("updates") or (args[0] if args else {})
                if "canary_promotions_delta" in upd:
                    deltas_rej.append(dict(upd["canary_promotions_delta"]))
                return orig_update(
                    updates=upd,
                    store_id=kwargs.get("store_id", "global"),
                    cluster_name=kwargs.get("cluster_name"),
                    state_file=sf_rej,
                    prom_file=pf_rej,
                )

            strat_3r = serverapp.FedLoRAStrategy(
                num_training_rounds=3,
                min_fit_clients=2,
                min_evaluate_clients=2,
                min_available_clients=2,
                flwr_run_id="s3-3r-reject",
                gcs_bucket_prefix=bucket,
                global_adapter_gcs_prefix=global_prefix,
            )
            with (
                patch.object(serverapp, "upload_file_to_gcs", return_value=None),
                patch.object(
                    serverapp._obs, "update_metrics_state", side_effect=_spy_rej
                ),
            ):
                for rnum in (1, 2, 3):
                    strat_3r._pending_round_artifacts[rnum] = _make_pending(
                        os.path.join(tmpdir, f"s3r-r{rnum}"), rnum
                    )
                    strat_3r.aggregate_evaluate(
                        rnum, [(cp1, _pass("1")), (cp2, _pass("2"))], []
                    )
                self.assertEqual(deltas_rej, [])
                strat_3r.aggregate_evaluate(
                    4,
                    [
                        (cp1, _confirm("1", verdict="REJECT")),
                        (cp2, _confirm("2", verdict="REJECT")),
                    ],
                    [],
                )
            self.assertEqual(deltas_rej, [{"REJECT": 1}])
            with open(pf_rej, "r", encoding="utf-8") as f_pr:
                prom_rej = f_pr.read()
            self.assertIn(
                'fed_lora_canary_promotions_total{scope="fleet-consensus",store_id="global",cluster_name="central-aggregator",verdict="REJECT"} 1',
                prom_rej,
            )
            self.assertIn(
                'fed_lora_partial_commits_total{scope="fleet-consensus",store_id="global",cluster_name="central-aggregator"} 0',
                prom_rej,
            )

            # 2b. 3 passing training rounds + successful commit -> exactly 1 PROMOTE (not 3), 0 REJECT
            sf_ok = os.path.join(tmpdir, "s3_ok.json")
            pf_ok = os.path.join(tmpdir, "s3_ok.prom")
            deltas_ok: list[dict] = []

            def _spy_ok(*args, **kwargs):
                upd = kwargs.get("updates") or (args[0] if args else {})
                if "canary_promotions_delta" in upd:
                    deltas_ok.append(dict(upd["canary_promotions_delta"]))
                return orig_update(
                    updates=upd,
                    store_id=kwargs.get("store_id", "global"),
                    cluster_name=kwargs.get("cluster_name"),
                    state_file=sf_ok,
                    prom_file=pf_ok,
                )

            strat_3ok = serverapp.FedLoRAStrategy(
                num_training_rounds=3,
                min_fit_clients=2,
                min_evaluate_clients=2,
                min_available_clients=2,
                flwr_run_id="s3-3r-ok",
                gcs_bucket_prefix=bucket,
                global_adapter_gcs_prefix=global_prefix,
                alias_publish_max_attempts=1,
                alias_publish_backoff_sec=0.0,
            )
            with (
                patch.object(serverapp, "upload_file_to_gcs", return_value=None),
                patch.object(
                    serverapp._obs, "update_metrics_state", side_effect=_spy_ok
                ),
            ):
                for rnum in (1, 2, 3):
                    strat_3ok._pending_round_artifacts[rnum] = _make_pending(
                        os.path.join(tmpdir, f"s3ok-r{rnum}"), rnum
                    )
                    strat_3ok.aggregate_evaluate(
                        rnum, [(cp1, _pass("1")), (cp2, _pass("2"))], []
                    )
                self.assertEqual(deltas_ok, [])
                strat_3ok.aggregate_evaluate(
                    4, [(cp1, _confirm("1")), (cp2, _confirm("2"))], []
                )
            self.assertEqual(deltas_ok, [{"PROMOTE": 1}])
            with open(pf_ok, "r", encoding="utf-8") as f_po:
                prom_ok = f_po.read()
            self.assertIn(
                'fed_lora_canary_promotions_total{scope="fleet-consensus",store_id="global",cluster_name="central-aggregator",verdict="PROMOTE"} 1',
                prom_ok,
            )
            self.assertIn(
                'fed_lora_canary_promotions_total{scope="fleet-consensus",store_id="global",cluster_name="central-aggregator",verdict="REJECT"} 0',
                prom_ok,
            )

            # 2c. Legacy direct mode (num_training_rounds=None) still emits directly
            deltas_dir: list[dict] = []

            def _spy_dir(*args, **kwargs):
                upd = kwargs.get("updates") or (args[0] if args else {})
                if "canary_promotions_delta" in upd:
                    deltas_dir.append(dict(upd["canary_promotions_delta"]))
                return {}

            strat_dir = serverapp.FedLoRAStrategy(
                num_training_rounds=None,
                min_fit_clients=2,
                min_evaluate_clients=2,
                min_available_clients=2,
                flwr_run_id="s3-direct",
                gcs_bucket_prefix=bucket,
                global_adapter_gcs_prefix=global_prefix,
            )
            with (
                patch.object(serverapp, "upload_file_to_gcs", return_value=None),
                patch.object(
                    serverapp._obs, "update_metrics_state", side_effect=_spy_dir
                ),
            ):
                strat_dir.aggregate_evaluate(
                    1, [(cp1, _pass("1")), (cp2, _pass("2"))], []
                )
            self.assertEqual(deltas_dir, [{"PROMOTE": 1}])

    def test_b29_targeted_commit_dispatch_client_guard_and_partial_commit_lifecycle(
        self,
    ):
        """Verifies Batch 29/30 targeted promote_commit dispatch, client stores_passed guard (all 4 sources incl. N-1), SuperNode re-registration logging (N-2), round_timeout propagation (S-3), and truthful COMMIT_INDETERMINATE + PARTIAL_COMMIT lifecycles."""
        import observability as obs  # pylint: disable=g-import-not-at-top
        from flwr.common import EvaluateRes
        from flwr.server.client_manager import SimpleClientManager
        from flwr.server.client_proxy import ClientProxy

        bucket = "gs://unit-test-bucket/checkpoints"
        global_prefix = "gs://unit-test-bucket/adapters/global/v1.0-federated"

        def _make_proxy(cid: str) -> MagicMock:
            proxy = MagicMock(spec=ClientProxy)
            proxy.cid = cid
            return proxy

        def _pass(sid: str) -> EvaluateRes:
            return EvaluateRes(
                status=Status(code=Code.OK, message="ok"),
                loss=0.0,
                num_examples=10,
                metrics={"store_id": sid, "canary_pass": 1, "faithfulness_score": 4.7},
            )

        def _confirm(sid: str, verdict: str = "PROMOTE") -> EvaluateRes:
            return EvaluateRes(
                status=Status(code=Code.OK, message="ok"),
                loss=0.0 if verdict == "PROMOTE" else 1.0,
                num_examples=10,
                metrics={"store_id": sid, "consensus_verdict": verdict, "status": "ok"},
            )

        def _make_pending(tmpdir: str, rnum: int, tag: str) -> dict:
            rdir = os.path.join(tmpdir, f"pend-{tag}-r{rnum}")
            os.makedirs(rdir, exist_ok=True)
            paths = {}
            for key, fname, content in (
                ("npz_primary", "lora_b_aggregated.npz", f"npz-{tag}".encode()),
                ("npz_alias", f"round-{rnum}-lora_b.npz", f"npza-{tag}".encode()),
                (
                    "safetensors_path",
                    "adapter_model.safetensors",
                    f"weights-{tag}".encode(),
                ),
                ("adapter_cfg_path", "adapter_config.json", b'{"r":16}'),
            ):
                p = os.path.join(rdir, fname)
                with open(p, "wb") as f_out:
                    f_out.write(content)
                paths[key] = p
            meta_path = os.path.join(rdir, "metadata.json")
            meta = {"round": rnum, "status": "staged_candidate_awaiting_canary"}
            with open(meta_path, "w", encoding="utf-8") as fm:
                json.dump(meta, fm)
            paths.update(
                {"cand_ckpt_dir": rdir, "metadata_path": meta_path, "metadata": meta}
            )
            return paths

        with tempfile.TemporaryDirectory() as tmpdir:
            # --- 1. Extra Store 3 joining before promote_commit is excluded from PROMOTE dispatch ---
            # Also kills M5 (stale/poisoned _round_passed_cids entry for non-passed store "3")
            # and M6 (two online proxies mapped to the same passed store "1" -> only ONE dispatched).
            cm = SimpleClientManager()
            cp1, cp2, cp3 = (
                _make_proxy("node-1"),
                _make_proxy("node-2"),
                _make_proxy("node-3"),
            )
            cp1_dup = _make_proxy("node-1-dup")
            cm.register(cp1)
            cm.register(cp2)

            blobs: dict[str, bytes] = {}

            def _up(local_path: str, gcs_uri: str) -> None:
                with open(local_path, "rb") as f_in:
                    blobs[gcs_uri] = f_in.read()

            strat = serverapp.FedLoRAStrategy(
                num_training_rounds=1,
                min_fit_clients=2,
                min_evaluate_clients=2,
                min_available_clients=2,
                flwr_run_id="b29-extra-store3",
                gcs_bucket_prefix=bucket,
                global_adapter_gcs_prefix=global_prefix,
                alias_publish_max_attempts=1,
                alias_publish_backoff_sec=0.0,
            )
            strat.current_global = [np.full((4, 4), 2.5, dtype=np.float32)]
            strat._pending_round_artifacts[1] = _make_pending(tmpdir, 1, "extra3")
            with patch.object(serverapp, "upload_file_to_gcs", side_effect=_up):
                _, agg_r1 = strat.aggregate_evaluate(
                    1, [(cp1, _pass("1")), (cp2, _pass("2"))], []
                )
                self.assertEqual(agg_r1["verdict"], "PROMOTE")

                # Store 3 joins right before promote_commit, plus poisoned non-passed mapping
                # (M5 killer) and duplicate online proxy for Store 1 (M6 killer).
                cm.register(cp3)
                cm.register(cp1_dup)
                strat._round_passed_cids[1]["node-3"] = "3"
                strat._round_passed_cids[1]["node-1-dup"] = "1"
                commit_ins = strat.configure_evaluate(
                    2,
                    ndarrays_to_parameters([np.full((4, 4), 9.0, dtype=np.float32)]),
                    cm,
                )
                dispatched_cids = [p.cid for p, _ in commit_ins]
                self.assertEqual(len(dispatched_cids), 2)
                self.assertIn("node-2", dispatched_cids)
                self.assertNotIn("node-3", dispatched_cids)
                # Exactly one proxy for Store 1 was dispatched (never both node-1 and node-1-dup)
                store1_dispatched = [
                    c for c in dispatched_cids if c in ("node-1", "node-1-dup")
                ]
                self.assertEqual(len(store1_dispatched), 1)
                for _, ins in commit_ins:
                    self.assertEqual(ins.config["global_consensus_verdict"], "PROMOTE")
                    self.assertEqual(ins.config["stores_passed"], "1,2")
                    np.testing.assert_allclose(
                        parameters_to_ndarrays(ins.parameters)[0],
                        np.full((4, 4), 2.5, dtype=np.float32),
                    )
                loss_c, agg_c = strat.aggregate_evaluate(
                    2, [(cp1, _confirm("1")), (cp2, _confirm("2"))], []
                )
            self.assertEqual(loss_c, 0.0)
            self.assertEqual(agg_c["promotion_committed"], 1)
            self.assertEqual(agg_c["verdict"], "PROMOTE")
            self.assertIn(f"{bucket}/promoted/consensus_verdict.json", blobs)

            # --- 2. Pre-dispatch missing passed store & SuperNode re-registration (N-2) ---
            # Store 2 restarts and re-registers under a new node_id between canary and commit:
            # server MUST fail closed to REJECT before dispatch and log stale_passed_cids +
            # unmapped_online_cids + re-run remedy.
            cm_rereg = SimpleClientManager()
            cp2_restarted = _make_proxy("node-2-restarted")
            cm_rereg.register(cp1)
            cm_rereg.register(cp2_restarted)
            strat_drop = serverapp.FedLoRAStrategy(
                num_training_rounds=1,
                min_fit_clients=2,
                min_evaluate_clients=2,
                min_available_clients=2,
                flwr_run_id="b29-predispatch-rereg",
                gcs_bucket_prefix=bucket,
                global_adapter_gcs_prefix=global_prefix,
            )
            strat_drop.current_global = [np.full((4, 4), 3.0, dtype=np.float32)]
            strat_drop._pending_round_artifacts[1] = _make_pending(tmpdir, 1, "drop")
            with (
                patch.object(serverapp, "upload_file_to_gcs", return_value=None),
                self.assertLogs(serverapp.logger, level="ERROR") as rereg_logs,
            ):
                strat_drop.aggregate_evaluate(
                    1, [(cp1, _pass("1")), (cp2, _pass("2"))], []
                )
                drop_ins = strat_drop.configure_evaluate(
                    2,
                    ndarrays_to_parameters([np.full((4, 4), 8.0, dtype=np.float32)]),
                    cm_rereg,
                )
            self.assertEqual(len(drop_ins), 2)
            for _, ins in drop_ins:
                self.assertEqual(ins.config["global_consensus_verdict"], "REJECT")
            self.assertFalse(strat_drop._commit_promote_dispatched[1])
            joined_rereg = "\n".join(rereg_logs.output)
            self.assertIn("missing_stores=['2']", joined_rereg)
            self.assertIn("stale_passed_cids={'2': 'node-2'}", joined_rereg)
            self.assertIn("unmapped_online_cids=['node-2-restarted']", joined_rereg)
            self.assertIn("re-run the federation", joined_rereg)

            # --- 3. Client-side stores_passed guard across ALL 4 verdict sources (M1-M4 + N-1) ---
            s3_root = os.path.join(tmpdir, "store3-client")
            s3_local = os.path.join(s3_root, "store3-local-adapter")
            s3_global = os.path.join(s3_root, "store-fed-lora-round-1")
            s3_promoted = os.path.join(s3_root, "store-fed-lora-promoted")
            s3_candidate = os.path.join(s3_root, "store-fed-lora-candidate")
            for dpath in (s3_local, s3_global, s3_promoted, s3_candidate):
                os.makedirs(dpath, exist_ok=True)
            with open(
                os.path.join(s3_promoted, "adapter_model.safetensors"), "wb"
            ) as f_p:
                f_p.write(b"prior-committed-store3-weights")
            with open(
                os.path.join(s3_candidate, "adapter_model.safetensors"), "wb"
            ) as f_c:
                f_c.write(b"unapproved-candidate-weights")

            client_s3 = clientapp.FedLoRAClient(
                model=None,
                tokenizer=None,
                train_dataset=[1, 2],
                output_dir=s3_local,
                global_output_dir=s3_global,
                vllm_url="",
                store_id="3",
                mode="federated",
                flwr_run_id="b29-client-guard",
            )
            with patch.object(
                client_s3, "_promote_candidate_locally"
            ) as mock_promote_local:
                loss_s3, _, metrics_s3 = client_s3.evaluate(
                    [np.ones((4, 4), dtype=np.float32)],
                    {
                        "server_round": 2,
                        "consensus_target_round": 1,
                        "evaluation_phase": "promote_commit",
                        "promote_only": True,
                        "global_consensus_verdict": "PROMOTE",
                        "stores_passed": "1,2",
                        "stores_rejected": "",
                    },
                )
            self.assertEqual(loss_s3, 1.0)
            self.assertEqual(metrics_s3["consensus_verdict"], "REJECT")
            self.assertEqual(metrics_s3["consensus_source"], "store_not_in_passed_set")
            self.assertIn("rejected_store_not_in_passed_set", metrics_s3["status"])
            mock_promote_local.assert_not_called()
            self.assertFalse(
                os.path.exists(s3_candidate),
                "Unapproved candidate must be cleaned when store_id not in stores_passed",
            )
            with open(
                os.path.join(s3_promoted, "adapter_model.safetensors"), "rb"
            ) as f_s3pr:
                self.assertEqual(f_s3pr.read(), b"prior-committed-store3-weights")

            # Explicit config: empty stores_passed fails closed, AND non-empty stores_rejected
            # alongside PROMOTE fails closed even for a store in stores_passed (kills M2!)
            res_empty = clientapp.await_or_verify_global_consensus(
                server_round=1,
                local_canary_pass=1,
                config={
                    "global_consensus_verdict": "PROMOTE",
                    "stores_passed": "",
                },
                store_id="1",
            )
            self.assertEqual(res_empty["verdict"], "REJECT")
            self.assertEqual(res_empty["source"], "store_not_in_passed_set")

            res_nonempty_rej = clientapp.await_or_verify_global_consensus(
                server_round=1,
                local_canary_pass=1,
                config={
                    "global_consensus_verdict": "PROMOTE",
                    "stores_passed": "1,2",
                    "stores_rejected": "2",
                },
                store_id="1",
            )
            self.assertEqual(res_nonempty_rej["verdict"], "REJECT")
            self.assertEqual(res_nonempty_rej["source"], "store_not_in_passed_set")

            # consensus_verdict_path enforces store membership (kills M3!)
            vfile = os.path.join(tmpdir, "v_s12.json")
            with open(vfile, "w", encoding="utf-8") as vf:
                json.dump(
                    {
                        "flwr_run_id": "run-v",
                        "round": 1,
                        "verdict": "PROMOTE",
                        "stores_passed": ["1", "2"],
                        "stores_rejected": [],
                    },
                    vf,
                )
            res_path_s3 = clientapp.await_or_verify_global_consensus(
                server_round=1,
                local_canary_pass=1,
                config={"consensus_verdict_path": vfile},
                store_id="3",
                flwr_run_id="run-v",
            )
            self.assertEqual(res_path_s3["verdict"], "REJECT")
            self.assertEqual(res_path_s3["source"], "store_not_in_passed_set")

            # gcs_server_consensus enforces store membership (kills M4!)
            with patch.object(
                clientapp,
                "_try_download_json_from_gcs",
                return_value={
                    "flwr_run_id": "run-g",
                    "round": 1,
                    "verdict": "PROMOTE",
                    "stores_passed": ["1", "2"],
                    "stores_rejected": [],
                },
            ):
                res_gcs_s3 = clientapp.await_or_verify_global_consensus(
                    server_round=1,
                    local_canary_pass=1,
                    config={
                        "gcs_bucket_prefix": bucket,
                        "consensus_poll_timeout_sec": 0.1,
                    },
                    store_id="3",
                    vllm_url="http://vllm-gemma4:8000",
                    flwr_run_id="run-g",
                )
            self.assertEqual(res_gcs_s3["verdict"], "REJECT")
            self.assertEqual(res_gcs_s3["source"], "store_not_in_passed_set")

            # N-1: require-global-consensus=False (consensus_disabled) enforces
            # stores_passed/stores_rejected guard whenever those lists are supplied,
            # while preserving legacy unguarded opt-out when neither list is supplied.
            res_dis_s3 = clientapp.await_or_verify_global_consensus(
                server_round=1,
                local_canary_pass=1,
                config={
                    "require-global-consensus": False,
                    "stores_passed": "1,2",
                    "stores_rejected": "",
                },
                store_id="3",
            )
            self.assertEqual(res_dis_s3["verdict"], "REJECT")
            self.assertEqual(res_dis_s3["source"], "store_not_in_passed_set")

            res_dis_rej = clientapp.await_or_verify_global_consensus(
                server_round=1,
                local_canary_pass=1,
                config={
                    "require-global-consensus": False,
                    "stores_passed": "1,2",
                    "stores_rejected": "2",
                },
                store_id="1",
            )
            self.assertEqual(res_dis_rej["verdict"], "REJECT")
            self.assertEqual(res_dis_rej["source"], "store_not_in_passed_set")

            res_dis_legacy = clientapp.await_or_verify_global_consensus(
                server_round=1,
                local_canary_pass=1,
                config={"require-global-consensus": False},
                store_id="1",
            )
            self.assertEqual(res_dis_legacy["verdict"], "PROMOTE")
            self.assertEqual(res_dis_legacy["source"], "consensus_disabled")

            # --- 4a. COMMIT_INDETERMINATE lifecycle (Store 2 reply lost after Store 1 confirmed) ---
            # Kills M12, M13, M14, M16, M21, M26.
            blobs_ci: dict[str, bytes] = {
                f"{bucket}/promoted/adapter_model.safetensors": b"prior-run0-weights",
                f"{bucket}/promoted/consensus_verdict.json": json.dumps(
                    {"flwr_run_id": "run0", "round": 1, "verdict": "PROMOTE"}
                ).encode("utf-8"),
                f"{global_prefix}/adapter_model.safetensors": b"prior-run0-weights",
                f"{global_prefix}/consensus_verdict.json": json.dumps(
                    {"flwr_run_id": "run0", "round": 1, "verdict": "PROMOTE"}
                ).encode("utf-8"),
            }
            ci_logs: list[dict] = []
            sf_ci = os.path.join(tmpdir, "ci.json")
            pf_ci = os.path.join(tmpdir, "ci.prom")
            orig_obs_update = obs.update_metrics_state

            def _up_ci(local_path: str, gcs_uri: str) -> None:
                with open(local_path, "rb") as f_in:
                    blobs_ci[gcs_uri] = f_in.read()

            def _spy_ci_obs(*args, **kwargs):
                upd = kwargs.get("updates") or (args[0] if args else {})
                return orig_obs_update(
                    updates=upd,
                    store_id=kwargs.get("store_id", "global"),
                    cluster_name=kwargs.get("cluster_name"),
                    state_file=sf_ci,
                    prom_file=pf_ci,
                )

            strat_ci = serverapp.FedLoRAStrategy(
                num_training_rounds=1,
                min_fit_clients=2,
                min_evaluate_clients=2,
                min_available_clients=2,
                flwr_run_id="b30-indeterminate-lifecycle",
                gcs_bucket_prefix=bucket,
                global_adapter_gcs_prefix=global_prefix,
            )
            prev_weights = [np.full((4, 4), 0.5, dtype=np.float32)]
            r1_weights = [np.full((4, 4), 4.0, dtype=np.float32)]
            strat_ci._last_promoted_global = [a.copy() for a in prev_weights]
            strat_ci.current_global = [a.copy() for a in r1_weights]
            strat_ci._pending_round_artifacts[1] = _make_pending(tmpdir, 1, "ci")
            with (
                patch.object(serverapp, "upload_file_to_gcs", side_effect=_up_ci),
                patch.object(
                    serverapp._obs, "update_metrics_state", side_effect=_spy_ci_obs
                ),
                patch.object(
                    serverapp._obs,
                    "emit_cloud_log",
                    side_effect=lambda **kw: ci_logs.append(kw) or "",
                ),
            ):
                strat_ci.aggregate_evaluate(
                    1, [(cp1, _pass("1")), (cp2, _pass("2"))], []
                )
                self.assertEqual(strat_ci._last_promoted_round, 1)
                loss_ci, agg_ci = strat_ci.aggregate_evaluate(
                    2,
                    [(cp1, _confirm("1"))],
                    [ValueError("store-2 reply lost after hot-swap")],
                )
            self.assertEqual(loss_ci, 1.0)
            self.assertEqual(agg_ci["verdict"], "COMMIT_INDETERMINATE")
            self.assertEqual(agg_ci["commit_status"], "commit_indeterminate")
            self.assertEqual(agg_ci["commit_indeterminate"], 1)
            self.assertEqual(agg_ci["partial_commit"], 0)
            self.assertEqual(agg_ci["committed_stores"], "1")
            self.assertEqual(agg_ci["unconfirmed_stores"], "2")
            self.assertEqual(agg_ci["rejected_stores"], "")
            self.assertEqual(strat_ci._last_promoted_round, 0)  # kills M14!
            self.assertEqual(
                blobs_ci[f"{bucket}/promoted/adapter_model.safetensors"],
                b"prior-run0-weights",
            )
            self.assertEqual(
                json.loads(blobs_ci[f"{bucket}/promoted/consensus_verdict.json"])[
                    "flwr_run_id"
                ],
                "run0",
            )
            self.assertEqual(
                blobs_ci[f"{global_prefix}/adapter_model.safetensors"],
                b"prior-run0-weights",
            )
            self.assertTrue(
                any(
                    lg.get("event_type") == "PROMOTE_COMMIT_INDETERMINATE"
                    and lg.get("severity") == "ERROR"
                    and lg.get("metrics", {}).get("committed_stores") == ["1"]
                    and lg.get("metrics", {}).get("unconfirmed_stores") == ["2"]
                    and lg.get("metrics", {}).get("rejected_stores") == []
                    for lg in ci_logs
                ),
                f"Expected PROMOTE_COMMIT_INDETERMINATE ERROR log in {ci_logs}",
            )
            with open(pf_ci, "r", encoding="utf-8") as f_ci:
                prom_ci = f_ci.read()
            self.assertIn('verdict="COMMIT_INDETERMINATE"} 1', prom_ci)
            self.assertIn('verdict="PARTIAL_COMMIT"} 0', prom_ci)
            self.assertIn('verdict="REJECT"} 0', prom_ci)
            self.assertIn(
                'fed_lora_indeterminate_commits_total{scope="fleet-consensus",store_id="global",cluster_name="central-aggregator"} 1',
                prom_ci,
            )
            self.assertIn(
                'fed_lora_partial_commits_total{scope="fleet-consensus",store_id="global",cluster_name="central-aggregator"} 0',
                prom_ci,
            )
            obs.reset_stage1_metrics(
                store_id="global",
                cluster_name="central-aggregator",
                state_file=sf_ci,
                prom_file=pf_ci,
            )
            with open(pf_ci, "r", encoding="utf-8") as f_ci2:
                self.assertIn(
                    'fed_lora_indeterminate_commits_total{scope="fleet-consensus",store_id="global",cluster_name="central-aggregator"} 0',
                    f_ci2.read(),
                )

            # Next-round fail-closed behavior after COMMIT_INDETERMINATE
            strat_ci.num_training_rounds = 2
            strat_ci.current_global = [np.full((4, 4), 4.0, dtype=np.float32)]
            cm_next = SimpleClientManager()
            cm_next.register(cp1)
            cm_next.register(cp2)
            fit_ci_next = strat_ci.configure_fit(
                2,
                ndarrays_to_parameters([np.full((4, 4), 4.0, dtype=np.float32)]),
                cm_next,
            )
            self.assertEqual(
                fit_ci_next[0][1].config["prev_round_global_verdict"], "REJECT"
            )
            strat_ci._pending_round_artifacts[2] = _make_pending(tmpdir, 2, "ci2")
            eval_ci_next = strat_ci.configure_evaluate(
                2,
                ndarrays_to_parameters([np.full((4, 4), 4.0, dtype=np.float32)]),
                cm_next,
            )
            self.assertEqual(
                eval_ci_next[0][1].config["prev_round_global_verdict"], "REJECT"
            )

            # --- 4b. PARTIAL_COMMIT lifecycle (Store 1 confirms PROMOTE, Store 2 explicitly replies REJECT) ---
            # Kills M9, M12, M13, M14, M16, M17!
            blobs_pc: dict[str, bytes] = {
                f"{bucket}/promoted/adapter_model.safetensors": b"prior-run0-weights",
                f"{bucket}/promoted/consensus_verdict.json": json.dumps(
                    {"flwr_run_id": "run0", "round": 1, "verdict": "PROMOTE"}
                ).encode("utf-8"),
                f"{global_prefix}/adapter_model.safetensors": b"prior-run0-weights",
                f"{global_prefix}/consensus_verdict.json": json.dumps(
                    {"flwr_run_id": "run0", "round": 1, "verdict": "PROMOTE"}
                ).encode("utf-8"),
            }
            pc_logs: list[dict] = []
            sf_pc = os.path.join(tmpdir, "pc.json")
            pf_pc = os.path.join(tmpdir, "pc.prom")

            def _up_pc(local_path: str, gcs_uri: str) -> None:
                with open(local_path, "rb") as f_in:
                    blobs_pc[gcs_uri] = f_in.read()

            def _spy_pc_obs(*args, **kwargs):
                upd = kwargs.get("updates") or (args[0] if args else {})
                return orig_obs_update(
                    updates=upd,
                    store_id=kwargs.get("store_id", "global"),
                    cluster_name=kwargs.get("cluster_name"),
                    state_file=sf_pc,
                    prom_file=pf_pc,
                )

            strat_pc = serverapp.FedLoRAStrategy(
                num_training_rounds=1,
                min_fit_clients=2,
                min_evaluate_clients=2,
                min_available_clients=2,
                flwr_run_id="b30-partial-lifecycle",
                gcs_bucket_prefix=bucket,
                global_adapter_gcs_prefix=global_prefix,
            )
            strat_pc._last_promoted_global = [a.copy() for a in prev_weights]
            strat_pc.current_global = [a.copy() for a in r1_weights]
            strat_pc._pending_round_artifacts[1] = _make_pending(tmpdir, 1, "pc")
            with (
                patch.object(serverapp, "upload_file_to_gcs", side_effect=_up_pc),
                patch.object(
                    serverapp._obs, "update_metrics_state", side_effect=_spy_pc_obs
                ),
                patch.object(
                    serverapp._obs,
                    "emit_cloud_log",
                    side_effect=lambda **kw: pc_logs.append(kw) or "",
                ),
            ):
                strat_pc.aggregate_evaluate(
                    1, [(cp1, _pass("1")), (cp2, _pass("2"))], []
                )
                loss_pc, agg_pc = strat_pc.aggregate_evaluate(
                    2,
                    [(cp1, _confirm("1")), (cp2, _confirm("2", verdict="REJECT"))],
                    [],
                )
            self.assertEqual(loss_pc, 1.0)
            self.assertEqual(agg_pc["verdict"], "PARTIAL_COMMIT")
            self.assertEqual(agg_pc["commit_status"], "partial_commit")
            self.assertEqual(agg_pc["partial_commit"], 1)
            self.assertEqual(agg_pc["commit_indeterminate"], 0)
            self.assertEqual(agg_pc["committed_stores"], "1")
            self.assertEqual(agg_pc["rejected_stores"], "2")
            self.assertEqual(agg_pc["unconfirmed_stores"], "")
            self.assertEqual(strat_pc._last_promoted_round, 0)  # kills M14!
            self.assertEqual(
                blobs_pc[f"{bucket}/promoted/adapter_model.safetensors"],
                b"prior-run0-weights",
            )
            self.assertTrue(
                any(
                    lg.get("event_type") == "PROMOTE_PARTIAL_COMMIT"
                    and lg.get("severity") == "ERROR"
                    and lg.get("metrics", {}).get("committed_stores") == ["1"]
                    and lg.get("metrics", {}).get("rejected_stores") == ["2"]
                    and lg.get("metrics", {}).get("unconfirmed_stores") == []
                    for lg in pc_logs
                ),
                f"Expected PROMOTE_PARTIAL_COMMIT ERROR log in {pc_logs}",
            )
            with open(pf_pc, "r", encoding="utf-8") as f_pc:
                prom_pc = f_pc.read()
            self.assertIn('verdict="PARTIAL_COMMIT"} 1', prom_pc)
            self.assertIn('verdict="COMMIT_INDETERMINATE"} 0', prom_pc)
            self.assertIn('verdict="REJECT"} 0', prom_pc)
            self.assertIn(
                'fed_lora_partial_commits_total{scope="fleet-consensus",store_id="global",cluster_name="central-aggregator"} 1',
                prom_pc,
            )  # kills M17!
            self.assertIn(
                'fed_lora_indeterminate_commits_total{scope="fleet-consensus",store_id="global",cluster_name="central-aggregator"} 0',
                prom_pc,
            )
            obs.reset_stage1_metrics(
                store_id="global",
                cluster_name="central-aggregator",
                state_file=sf_pc,
                prom_file=pf_pc,
            )
            with open(pf_pc, "r", encoding="utf-8") as f_pc2:
                self.assertIn(
                    'fed_lora_partial_commits_total{scope="fleet-consensus",store_id="global",cluster_name="central-aggregator"} 0',
                    f_pc2.read(),
                )

            # Next-round fail-closed behavior after PARTIAL_COMMIT (kills M12, M13!)
            strat_pc.num_training_rounds = 2
            strat_pc.current_global = [np.full((4, 4), 4.0, dtype=np.float32)]
            fit_next = strat_pc.configure_fit(
                2,
                ndarrays_to_parameters([np.full((4, 4), 4.0, dtype=np.float32)]),
                cm_next,
            )
            self.assertEqual(
                fit_next[0][1].config["prev_round_global_verdict"], "REJECT"
            )
            np.testing.assert_allclose(
                parameters_to_ndarrays(fit_next[0][1].parameters)[0],
                np.full((4, 4), 0.5, dtype=np.float32),
            )
            np.testing.assert_allclose(
                strat_pc.current_global[0], np.full((4, 4), 0.5, dtype=np.float32)
            )
            strat_pc._pending_round_artifacts[2] = _make_pending(tmpdir, 2, "pc2")
            eval_next = strat_pc.configure_evaluate(
                2,
                ndarrays_to_parameters([np.full((4, 4), 4.0, dtype=np.float32)]),
                cm_next,
            )
            self.assertEqual(
                eval_next[0][1].config["prev_round_global_verdict"], "REJECT"
            )

            # --- 5. S-3: server_fn propagates round-timeout-sec to ServerConfig (kills M23!) ---
            with patch.object(
                serverapp,
                "make_zero_lora_b_arrays",
                return_value=[np.zeros((4, 4), dtype=np.float32)],
            ):
                ctx_def = MagicMock()
                ctx_def.run_id = 101
                ctx_def.run_config = {"mode": "federated", "num-server-rounds": 2}
                comp_def = serverapp.server_fn(ctx_def)
                self.assertEqual(comp_def.config.num_rounds, 3)
                self.assertEqual(comp_def.config.round_timeout, 600.0)

                ctx_custom = MagicMock()
                ctx_custom.run_id = 102
                ctx_custom.run_config = {
                    "mode": "federated",
                    "num-server-rounds": 1,
                    "round-timeout-sec": 180.0,
                }
                comp_custom = serverapp.server_fn(ctx_custom)
                self.assertEqual(comp_custom.config.num_rounds, 2)
                self.assertEqual(comp_custom.config.round_timeout, 180.0)

                ctx_none = MagicMock()
                ctx_none.run_id = 103
                ctx_none.run_config = {
                    "mode": "local-sft",
                    "round-timeout-sec": "none",
                }
                comp_none = serverapp.server_fn(ctx_none)
                self.assertEqual(comp_none.config.num_rounds, 1)
                self.assertIsNone(comp_none.config.round_timeout)

                ctx_sft_def = MagicMock()
                ctx_sft_def.run_id = 104
                ctx_sft_def.run_config = {"mode": "local-sft"}
                comp_sft_def = serverapp.server_fn(ctx_sft_def)
                self.assertEqual(comp_sft_def.config.round_timeout, 600.0)

    def test_b29_randomized_state_machine_invariants(self):
        """Deterministic 300-case randomized state-machine & fault-injection suite verifying invariants I1-I4 across rounds, stores, joins, drops, SuperNode re-registration, canary failures/duplicates, reply-loss-after-hot-swap, and GCS faults."""
        import logging
        import random
        import shutil

        from flwr.common import EvaluateRes, FitRes
        from flwr.server.client_manager import SimpleClientManager
        from flwr.server.client_proxy import ClientProxy

        bucket = "gs://unit-test-bucket/checkpoints"
        global_prefix = "gs://unit-test-bucket/adapters/global/v1.0-federated"
        num_cases = 300

        def _make_proxy(cid: str) -> MagicMock:
            p = MagicMock(spec=ClientProxy)
            p.cid = cid
            return p

        shared_init_params = ndarrays_to_parameters(
            [np.zeros((4, 4), dtype=np.float32)]
        )
        outcome_counts = {
            "PROMOTE_published": 0,
            "PROMOTE_alias_failed": 0,
            "COMMIT_INDETERMINATE": 0,
            "PARTIAL_COMMIT": 0,
            "UNEXPECTED_COMMIT": 0,
            "REJECT": 0,
            "extra_store_joined": 0,
            "reregister_before_commit": 0,
            "canary_failure_or_dup": 0,
            "fit_timeout_one_store": 0,
            "fit_timeout_all_stores": 0,
            "reply_lost_after_hot_swap": 0,
            "gcs_fault_active": 0,
        }

        import contextlib

        @contextlib.contextmanager
        def _quiet_logs():
            prev_level = logging.root.manager.disable
            logging.disable(logging.CRITICAL)
            try:
                yield
            finally:
                logging.disable(prev_level)

        with (
            _quiet_logs(),
            tempfile.TemporaryDirectory() as root_tmp,
            patch.object(clientapp.gc, "collect", return_value=0),
            patch.object(clientapp.torch.cuda, "empty_cache", return_value=None),
            patch.object(
                serverapp,
                "make_zero_lora_b_arrays",
                return_value=[np.zeros((4, 4), dtype=np.float32)],
            ),
        ):
            for seed in range(num_cases):
                rng = random.Random(30000 + seed)
                case_dir = os.path.join(root_tmp, f"case-{seed}")
                os.makedirs(case_dir, exist_ok=True)
                run_id = f"sm-run-{seed}"

                num_training_rounds = rng.choice([1, 2, 3])
                num_initial_stores = rng.choice([2, 3])
                initial_sids = [str(i + 1) for i in range(num_initial_stores)]
                extra_sid = str(num_initial_stores + 1)

                extra_joins = rng.random() < 0.35
                drop_before_commit = rng.choice(
                    [
                        "none",
                        "none",
                        "none",
                        "none",
                        "none",
                        "one",
                        "reregister",
                        "all",
                    ]
                )
                commit_fault = rng.choice(
                    [
                        "none",
                        "none",
                        "none",
                        "none",
                        "none",
                        "fail_after_hot_swap",
                        "all_fail_after_hot_swap",
                        "round_timeout_commit",
                        "fail_before_second",
                        "client_rejects_second",
                        "all_clients_reject",
                        "duplicate_first",
                        "rogue_extra_promote_eval",
                    ]
                )
                gcs_fault = rng.choice(
                    [
                        "none",
                        "none",
                        "none",
                        "transient_canary",
                        "permanent_canary",
                        "transient_commit",
                        "permanent_commit",
                        "permanent_commit",
                    ]
                )
                fail_step_k = rng.randint(1, 13)

                # Pre-populated GCS bucket with prior run0 promoted adapter
                prior_bytes = b"prior-run0-weights"
                prior_verdict_bytes = json.dumps(
                    {
                        "flwr_run_id": "run0",
                        "round": 1,
                        "verdict": "PROMOTE",
                        "all_passed": True,
                        "stores_passed": initial_sids,
                        "stores_rejected": [],
                    }
                ).encode("utf-8")
                prior_meta_bytes = json.dumps(
                    {
                        "flwr_run_id": "run0",
                        "round": 1,
                        "status": "promoted",
                        "canary_verdict": "PROMOTE",
                    }
                ).encode("utf-8")
                blobs: dict[str, bytes] = {
                    f"{bucket}/promoted/adapter_model.safetensors": prior_bytes,
                    f"{bucket}/promoted/metadata.json": prior_meta_bytes,
                    f"{bucket}/promoted/consensus_verdict.json": prior_verdict_bytes,
                    f"{global_prefix}/adapter_model.safetensors": prior_bytes,
                    f"{global_prefix}/metadata.json": prior_meta_bytes,
                    f"{global_prefix}/consensus_verdict.json": prior_verdict_bytes,
                }
                for _pre_r in range(1, num_training_rounds + 1):
                    blobs[f"{bucket}/round-{_pre_r}/metadata.json"] = prior_meta_bytes
                commit_upload_seq: list[tuple[str, bytes]] = []
                last_uploaded_verdict_by_uri: dict[str, dict] = {
                    f"{bucket}/promoted/consensus_verdict.json": json.loads(
                        prior_verdict_bytes.decode("utf-8")
                    ),
                    f"{global_prefix}/consensus_verdict.json": json.loads(
                        prior_verdict_bytes.decode("utf-8")
                    ),
                }
                touched_alias_in_commit: set[str] = set()
                in_commit_phase = [False]
                gcs_call_counter = [0]
                gcs_failed_during_commit = [False]
                current_canary_round = [0]
                canary_gcs_failed_rounds: set[int] = set()

                def _mock_gcs_upload(local_path: str, gcs_uri: str) -> None:
                    gcs_call_counter[0] += 1
                    phase_is_commit = in_commit_phase[0]
                    if (
                        not phase_is_commit
                        and gcs_fault == "transient_canary"
                        and gcs_call_counter[0] == fail_step_k
                    ):
                        canary_gcs_failed_rounds.add(current_canary_round[0])
                        raise RuntimeError(
                            f"transient canary gcs fault k={fail_step_k}"
                        )
                    if (
                        not phase_is_commit
                        and gcs_fault == "permanent_canary"
                        and gcs_call_counter[0] >= fail_step_k
                    ):
                        canary_gcs_failed_rounds.add(current_canary_round[0])
                        raise RuntimeError(
                            f"permanent canary gcs fault k={fail_step_k}"
                        )
                    if (
                        phase_is_commit
                        and gcs_fault == "transient_commit"
                        and gcs_call_counter[0] == fail_step_k
                    ):
                        gcs_failed_during_commit[0] = True
                        raise RuntimeError(
                            f"transient commit gcs fault k={fail_step_k}"
                        )
                    if (
                        phase_is_commit
                        and gcs_fault == "permanent_commit"
                        and gcs_call_counter[0] >= fail_step_k
                    ):
                        gcs_failed_during_commit[0] = True
                        raise RuntimeError(
                            f"permanent commit gcs fault k={fail_step_k}"
                        )
                    with open(local_path, "rb") as f_in:
                        raw = f_in.read()
                    blobs[gcs_uri] = raw
                    if gcs_uri.endswith("/consensus_verdict.json"):
                        last_uploaded_verdict_by_uri[gcs_uri] = json.loads(
                            raw.decode("utf-8")
                        )
                    if phase_is_commit:
                        commit_upload_seq.append((gcs_uri, raw))
                        for pref in (f"{bucket}/promoted", global_prefix):
                            if gcs_uri.startswith(f"{pref}/"):
                                touched_alias_in_commit.add(pref)

                # Build real SimpleClientManager and edge client environments (initial + extra)
                cm = SimpleClientManager()
                proxies: dict[str, MagicMock] = {}
                cid_to_sid: dict[str, str] = {}
                clients: dict[str, clientapp.FedLoRAClient] = {}
                edge_dirs: dict[str, dict[str, str]] = {}
                vllm_active: dict[str, bytes] = {}
                edge_hot_swapped: set[str] = set()
                edge_rejected_commit: set[str] = set()

                for sid in initial_sids + [extra_sid]:
                    p = _make_proxy(f"node-{seed}-{sid}")
                    proxies[sid] = p
                    cid_to_sid[p.cid] = sid
                    sroot = os.path.join(case_dir, f"store-{sid}")
                    dirs = {
                        "local": os.path.join(sroot, f"store{sid}-local-adapter"),
                        "global": os.path.join(sroot, "store-fed-lora-round-1"),
                        "promoted": os.path.join(sroot, "store-fed-lora-promoted"),
                        "candidate": os.path.join(sroot, "store-fed-lora-candidate"),
                    }
                    edge_dirs[sid] = dirs
                    for k_d in ("local", "global", "promoted"):
                        os.makedirs(dirs[k_d], exist_ok=True)
                    with open(
                        os.path.join(dirs["promoted"], "adapter_model.safetensors"),
                        "wb",
                    ) as f_pr:
                        f_pr.write(prior_bytes)
                    with open(
                        os.path.join(dirs["global"], "adapter_model.safetensors"), "wb"
                    ) as f_gl:
                        f_gl.write(prior_bytes)
                    vllm_active[sid] = prior_bytes
                    clients[sid] = clientapp.FedLoRAClient(
                        model=None,
                        tokenizer=None,
                        train_dataset=[1, 2],
                        output_dir=dirs["local"],
                        global_output_dir=dirs["global"],
                        vllm_url="",
                        store_id=sid,
                        mode="federated",
                        flwr_run_id=run_id,
                    )
                    if sid in initial_sids:
                        cm.register(p)

                def _fast_write_adapter(
                    *,
                    model,
                    tokenizer,
                    parameters,
                    target_dir,
                    local_output_dir,
                    store_id,
                    effective_alpha,
                    aggregation_mode,
                    base_model,
                    lora_r,
                    lora_dropout,
                    gcs_template_uri=None,
                ) -> None:
                    os.makedirs(target_dir, exist_ok=True)
                    marker_val = float(parameters[0].flat[0]) if parameters else 0.0
                    payload = f"{run_id}-w{marker_val:.1f}".encode("utf-8")
                    with open(
                        os.path.join(target_dir, "adapter_model.safetensors"), "wb"
                    ) as fw:
                        fw.write(payload)
                    with open(
                        os.path.join(target_dir, "adapter_config.json"),
                        "w",
                        encoding="utf-8",
                    ) as fc:
                        json.dump({"lora_alpha": effective_alpha}, fc)

                canary_promo_deltas: list[dict] = []
                commit_promo_deltas: list[dict] = []
                partial_commits_deltas: list[int] = []
                indeterminate_commits_deltas: list[int] = []
                fit_incomplete_deltas: list[int] = []

                def _spy_obs(*args, **kwargs):
                    if kwargs.get("store_id") != "global":
                        return {}
                    upd = kwargs.get("updates") or (args[0] if args else {})
                    if "canary_promotions_delta" in upd:
                        if in_commit_phase[0]:
                            commit_promo_deltas.append(
                                dict(upd["canary_promotions_delta"])
                            )
                        else:
                            canary_promo_deltas.append(
                                dict(upd["canary_promotions_delta"])
                            )
                    if in_commit_phase[0] and "partial_commits_delta" in upd:
                        partial_commits_deltas.append(int(upd["partial_commits_delta"]))
                    if in_commit_phase[0] and "indeterminate_commits_delta" in upd:
                        indeterminate_commits_deltas.append(
                            int(upd["indeterminate_commits_delta"])
                        )
                    if "fit_cohort_incomplete_delta" in upd:
                        fit_incomplete_deltas.append(
                            int(upd["fit_cohort_incomplete_delta"])
                        )
                    return {}

                strat = serverapp.FedLoRAStrategy(
                    num_training_rounds=num_training_rounds,
                    min_fit_clients=2,
                    min_evaluate_clients=2,
                    min_available_clients=2,
                    flwr_run_id=run_id,
                    gcs_bucket_prefix=bucket,
                    global_adapter_gcs_prefix=global_prefix,
                    alias_publish_max_attempts=2,
                    alias_publish_backoff_sec=0.0,
                    initial_parameters=shared_init_params,
                )

                round_weight_bytes: dict[int, bytes] = {}
                had_canary_fault_this_seed = False
                fit_failed_rounds_model: set[int] = set()
                had_fit_timeout_one = False
                had_fit_timeout_all = False
                with (
                    patch.object(
                        serverapp, "upload_file_to_gcs", side_effect=_mock_gcs_upload
                    ),
                    patch.object(
                        serverapp._obs, "update_metrics_state", side_effect=_spy_obs
                    ),
                    patch.object(serverapp._obs, "emit_cloud_log", return_value=""),
                    patch.object(
                        clientapp,
                        "_write_adapter_directory",
                        side_effect=_fast_write_adapter,
                    ),
                ):
                    # --- Training + Canary-Stage rounds 1..num_training_rounds ---
                    for rnum in range(1, num_training_rounds + 1):
                        current_canary_round[0] = rnum
                        r_val = float(rnum)
                        w_arr = [np.full((4, 4), r_val, dtype=np.float32)]
                        w_bytes = f"{run_id}-w{r_val:.1f}".encode("utf-8")
                        round_weight_bytes[rnum] = w_bytes

                        fit_ins_list = strat.configure_fit(
                            rnum, ndarrays_to_parameters(w_arr), cm
                        )
                        fit_fault_roll = rng.random()
                        if fit_fault_roll < 0.07:
                            # S-6: fit_timeout_one_store — 1 store fails/times out in aggregate_fit
                            had_fit_timeout_one = True
                            fit_failed_rounds_model.add(rnum)
                            prev_g_snap = [a.copy() for a in strat.current_global]
                            partial_fit_res = [
                                (
                                    fit_ins_list[0][0],
                                    FitRes(
                                        status=Status(code=Code.OK, message="ok"),
                                        parameters=ndarrays_to_parameters(w_arr),
                                        num_examples=10,
                                        metrics={
                                            "store_id": cid_to_sid[
                                                fit_ins_list[0][0].cid
                                            ],
                                            "train_loss": 0.4,
                                        },
                                    ),
                                )
                            ]
                            agg_p, agg_m = strat.aggregate_fit(
                                rnum,
                                partial_fit_res,
                                [ValueError(f"fit_timeout_one_store r{rnum}")],
                            )
                            self.assertIsNone(agg_p)
                            self.assertEqual(agg_m["verdict"], "REJECT")
                            self.assertEqual(agg_m["status"], "fit_cohort_incomplete")
                            self.assertNotIn(rnum, strat._pending_round_artifacts)
                            np.testing.assert_allclose(
                                strat.current_global[0], prev_g_snap[0]
                            )
                            # S-7: canary MUST NOT run on the previous global adapter!
                            self.assertEqual(
                                strat.configure_evaluate(
                                    rnum, ndarrays_to_parameters(prev_g_snap), cm
                                ),
                                [],
                            )
                            continue
                        if fit_fault_roll < 0.13:
                            # S-7: fit_timeout_all_stores — all stores time out (0 results)
                            had_fit_timeout_all = True
                            fit_failed_rounds_model.add(rnum)
                            prev_g_snap = [a.copy() for a in strat.current_global]
                            agg_p, agg_m = strat.aggregate_fit(
                                rnum,
                                [],
                                [
                                    ValueError(f"fit_timeout_all_stores s{i}")
                                    for i in range(len(fit_ins_list))
                                ],
                            )
                            self.assertIsNone(agg_p)
                            self.assertEqual(agg_m["verdict"], "REJECT")
                            self.assertEqual(agg_m["status"], "fit_cohort_incomplete")
                            self.assertNotIn(rnum, strat._pending_round_artifacts)
                            self.assertEqual(
                                strat.configure_evaluate(
                                    rnum, ndarrays_to_parameters(prev_g_snap), cm
                                ),
                                [],
                            )
                            continue

                        strat.current_global = [a.copy() for a in w_arr]

                        rdir = os.path.join(case_dir, f"pend-r{rnum}")
                        os.makedirs(rdir, exist_ok=True)
                        st_path = os.path.join(rdir, "adapter_model.safetensors")
                        cfg_path = os.path.join(rdir, "adapter_config.json")
                        npz_p = os.path.join(rdir, "lora_b_aggregated.npz")
                        npz_a = os.path.join(rdir, f"round-{rnum}-lora_b.npz")
                        meta_path = os.path.join(rdir, "metadata.json")
                        for fp, data in (
                            (st_path, w_bytes),
                            (cfg_path, b'{"r":16}'),
                            (npz_p, w_bytes),
                            (npz_a, w_bytes),
                        ):
                            with open(fp, "wb") as fo:
                                fo.write(data)
                        meta_obj = {
                            "round": rnum,
                            "status": "staged_candidate_awaiting_canary",
                        }
                        with open(meta_path, "w", encoding="utf-8") as fm:
                            json.dump(meta_obj, fm)
                        strat._pending_round_artifacts[rnum] = {
                            "cand_ckpt_dir": rdir,
                            "npz_primary": npz_p,
                            "npz_alias": npz_a,
                            "safetensors_path": st_path,
                            "adapter_cfg_path": cfg_path,
                            "metadata_path": meta_path,
                            "metadata": meta_obj,
                        }

                        # Occasionally skip aggregate_evaluate on a round
                        if rng.random() < 0.06:
                            continue

                        eval_ins_list = strat.configure_evaluate(
                            rnum, ndarrays_to_parameters(w_arr), cm
                        )
                        canary_results = []
                        canary_failures = []
                        canary_fail_idx = (
                            rng.randint(0, len(eval_ins_list) - 1)
                            if rng.random() < 0.18
                            else -1
                        )
                        canary_has_rpc_fail = rng.random() < 0.10
                        canary_has_dup_proxy = rng.random() < 0.08
                        for idx_c, (proxy, eval_ins) in enumerate(eval_ins_list):
                            sid = cid_to_sid[proxy.cid]
                            # Run real client canary_stage staging
                            clients[sid].evaluate(
                                parameters_to_ndarrays(eval_ins.parameters),
                                {
                                    **dict(eval_ins.config),
                                    "server_round": rnum,
                                    "canary_gate": False,
                                },
                            )
                            c_pass = 0 if idx_c == canary_fail_idx else 1
                            canary_results.append(
                                (
                                    proxy,
                                    EvaluateRes(
                                        status=Status(code=Code.OK, message="ok"),
                                        loss=0.0 if c_pass == 1 else 1.0,
                                        num_examples=10,
                                        metrics={
                                            "store_id": sid,
                                            "canary_pass": c_pass,
                                            "faithfulness_score": 4.5,
                                        },
                                    ),
                                )
                            )
                        if canary_has_rpc_fail:
                            had_canary_fault_this_seed = True
                            canary_failures.append(
                                ValueError(f"canary rpc timeout r{rnum}")
                            )
                        if canary_has_dup_proxy:
                            had_canary_fault_this_seed = True
                            dup_p = _make_proxy(f"dup-{seed}-r{rnum}")
                            canary_results.append(
                                (
                                    dup_p,
                                    EvaluateRes(
                                        status=Status(code=Code.OK, message="ok"),
                                        loss=0.0,
                                        num_examples=10,
                                        metrics={
                                            "store_id": initial_sids[0],
                                            "canary_pass": 1,
                                            "faithfulness_score": 4.5,
                                        },
                                    ),
                                )
                            )
                        _, agg_can = strat.aggregate_evaluate(
                            rnum, canary_results, canary_failures
                        )
                        if canary_has_rpc_fail or canary_has_dup_proxy:
                            self.assertEqual(
                                agg_can["verdict"],
                                "REJECT",
                                f"[seed={seed}] Canary RPC failure/duplicate must fail closed to REJECT",
                            )
                            self.assertEqual(
                                strat._round_passed_cids.get(rnum, {}),
                                {},
                                f"[seed={seed}] Failed canary round must not populate _round_passed_cids",
                            )

                    # --- Final promote_commit round ---
                    in_commit_phase[0] = True
                    gcs_call_counter[0] = 0
                    commit_round = num_training_rounds + 1
                    self.assertEqual(
                        strat.configure_fit(
                            commit_round,
                            ndarrays_to_parameters(
                                [np.zeros((4, 4), dtype=np.float32)]
                            ),
                            cm,
                        ),
                        [],
                    )
                    if extra_joins:
                        cm.register(proxies[extra_sid])
                    if drop_before_commit == "one":
                        cm.unregister(proxies[initial_sids[-1]])
                    elif drop_before_commit == "reregister":
                        rereg_sid = initial_sids[-1]
                        cm.unregister(proxies[rereg_sid])
                        p_rereg = _make_proxy(f"node-{seed}-{rereg_sid}-restarted")
                        cid_to_sid[p_rereg.cid] = rereg_sid
                        cm.register(p_rereg)
                    elif drop_before_commit == "all":
                        for p_rem in list(cm.all().values()):
                            cm.unregister(p_rem)

                    target_round = num_training_rounds
                    canary_verdict_before_commit = str(
                        strat._round_verdicts.get(target_round, "REJECT")
                    ).upper()
                    passed_for_target = set(
                        strat._round_stores.get(target_round, ([], []))[0]
                    )

                    commit_ins_list = strat.configure_evaluate(
                        commit_round,
                        ndarrays_to_parameters(
                            [np.full((4, 4), 99.0, dtype=np.float32)]
                        ),
                        cm,
                    )
                    promote_dispatched = bool(
                        commit_ins_list
                        and any(
                            ins.config.get("global_consensus_verdict") == "PROMOTE"
                            for _, ins in commit_ins_list
                        )
                    )
                    # SuperNode re-registration before commit MUST fail closed pre-dispatch!
                    if drop_before_commit in ("one", "reregister", "all"):
                        self.assertFalse(
                            promote_dispatched,
                            f"[seed={seed}] drop_before_commit={drop_before_commit} must fail closed before PROMOTE dispatch",
                        )

                    if promote_dispatched:
                        for p_disp, _ in commit_ins_list:
                            self.assertNotEqual(
                                p_disp.cid,
                                proxies[extra_sid].cid,
                                f"[seed={seed}] Extra store {extra_sid} must never be sampled for PROMOTE",
                            )
                        # Defense-in-depth: even if extra store directly received that PROMOTE config,
                        # client guard must reject it, clean candidate, and keep prior adapter
                        os.makedirs(edge_dirs[extra_sid]["candidate"], exist_ok=True)
                        with open(
                            os.path.join(
                                edge_dirs[extra_sid]["candidate"],
                                "adapter_model.safetensors",
                            ),
                            "wb",
                        ) as f_ex:
                            f_ex.write(b"stale-extra-candidate")
                        _, _, extra_m = clients[extra_sid].evaluate(
                            parameters_to_ndarrays(commit_ins_list[0][1].parameters),
                            dict(commit_ins_list[0][1].config),
                        )
                        self.assertEqual(extra_m["consensus_verdict"], "REJECT")
                        self.assertEqual(
                            extra_m["consensus_source"], "store_not_in_passed_set"
                        )
                        edge_rejected_commit.add(extra_sid)

                    commit_results = []
                    commit_failures = []
                    model_confirmed: set[str] = set()
                    model_rejected: set[str] = set()
                    model_unconfirmed: set[str] = set()
                    model_lost_after_swap: set[str] = set()
                    model_dup_or_extra = False

                    if commit_ins_list:
                        for idx_c, (proxy, eval_ins) in enumerate(commit_ins_list):
                            sid = cid_to_sid[proxy.cid]
                            is_promote_cmd = (
                                eval_ins.config.get("global_consensus_verdict")
                                == "PROMOTE"
                            )
                            if (
                                is_promote_cmd
                                and commit_fault == "fail_before_second"
                                and idx_c == 1
                            ):
                                commit_failures.append(
                                    RuntimeError(f"store-{sid} crashed before evaluate")
                                )
                                model_unconfirmed.add(sid)
                                continue
                            if (
                                is_promote_cmd
                                and commit_fault == "round_timeout_commit"
                                and idx_c == 1
                            ):
                                commit_failures.append(
                                    ValueError(f"store-{sid} round_timeout TTL expired")
                                )
                                model_unconfirmed.add(sid)
                                continue
                            if is_promote_cmd and (
                                (commit_fault == "client_rejects_second" and idx_c == 1)
                                or commit_fault == "all_clients_reject"
                            ):
                                cfg_rej = dict(eval_ins.config)
                                cfg_rej["global_consensus_verdict"] = "REJECT"
                                loss_e, n_e, m_e = clients[sid].evaluate(
                                    parameters_to_ndarrays(eval_ins.parameters), cfg_rej
                                )
                                edge_rejected_commit.add(sid)
                                model_rejected.add(sid)
                                commit_results.append(
                                    (
                                        proxy,
                                        EvaluateRes(
                                            status=Status(code=Code.OK, message="ok"),
                                            loss=loss_e,
                                            num_examples=n_e,
                                            metrics=m_e,
                                        ),
                                    )
                                )
                                continue

                            # Execute REAL client evaluate() (hot-swaps local adapter if PROMOTE!)
                            loss_e, n_e, m_e = clients[sid].evaluate(
                                parameters_to_ndarrays(eval_ins.parameters),
                                dict(eval_ins.config),
                            )
                            if m_e.get("consensus_verdict") == "PROMOTE":
                                edge_hot_swapped.add(sid)
                                with open(
                                    os.path.join(
                                        edge_dirs[sid]["promoted"],
                                        "adapter_model.safetensors",
                                    ),
                                    "rb",
                                ) as f_act:
                                    vllm_active[sid] = f_act.read()
                            else:
                                edge_rejected_commit.add(sid)

                            # S-1 realistic Flower 1.36 reply-loss AFTER hot-swap!
                            if is_promote_cmd and (
                                (commit_fault == "fail_after_hot_swap" and idx_c == 1)
                                or commit_fault == "all_fail_after_hot_swap"
                            ):
                                commit_failures.append(
                                    ValueError(
                                        f"REPLY_MESSAGE_UNAVAILABLE store-{sid} after hot-swap"
                                    )
                                )
                                model_unconfirmed.add(sid)
                                model_lost_after_swap.add(sid)
                                continue

                            if m_e.get("consensus_verdict") == "PROMOTE":
                                model_confirmed.add(sid)
                            else:
                                model_rejected.add(sid)
                            ev_res = EvaluateRes(
                                status=Status(code=Code.OK, message="ok"),
                                loss=loss_e,
                                num_examples=n_e,
                                metrics=m_e,
                            )
                            commit_results.append((proxy, ev_res))
                            if (
                                is_promote_cmd
                                and commit_fault == "duplicate_first"
                                and idx_c == 0
                            ):
                                model_dup_or_extra = True
                                commit_results.append((proxies[extra_sid], ev_res))

                        if (
                            promote_dispatched
                            and commit_fault == "rogue_extra_promote_eval"
                            and edge_hot_swapped
                        ):
                            model_dup_or_extra = True
                            edge_hot_swapped.add(extra_sid)
                            model_confirmed.add(extra_sid)
                            with open(
                                os.path.join(
                                    edge_dirs[extra_sid]["promoted"],
                                    "adapter_model.safetensors",
                                ),
                                "wb",
                            ) as f_rg:
                                f_rg.write(round_weight_bytes[target_round])
                            vllm_active[extra_sid] = round_weight_bytes[target_round]
                            commit_results.append(
                                (
                                    proxies[extra_sid],
                                    EvaluateRes(
                                        status=Status(code=Code.OK, message="ok"),
                                        loss=0.0,
                                        num_examples=10,
                                        metrics={
                                            "store_id": extra_sid,
                                            "consensus_verdict": "PROMOTE",
                                            "status": "rogue",
                                        },
                                    ),
                                )
                            )

                        loss_commit, agg_commit = strat.aggregate_evaluate(
                            commit_round, commit_results, commit_failures
                        )
                    else:
                        # Zero clients online -> configure_evaluate already finalized fail-closed
                        loss_commit = 1.0
                        agg_commit = {
                            "verdict": strat._round_verdicts.get(
                                target_round, "REJECT"
                            ),
                            "commit_status": (
                                "commit_failed_rejected"
                                if canary_verdict_before_commit == "PROMOTE"
                                else (
                                    "fit_cohort_incomplete"
                                    if target_round in fit_failed_rounds_model
                                    else "rejected"
                                )
                            ),
                            "promotion_committed": 0,
                            "partial_commit": 0,
                            "commit_indeterminate": 0,
                            "committed_stores": "",
                            "rejected_stores": "",
                            "unconfirmed_stores": "",
                            "alias_publish_status": "skipped",
                        }

                # ================= GROUND-TRUTH EXPECTED VERDICT =================
                if (
                    promote_dispatched
                    and not commit_failures
                    and not model_dup_or_extra
                    and not model_rejected
                    and model_confirmed == passed_for_target
                    and len(passed_for_target) >= 2
                ):
                    expected_verdict = "PROMOTE"
                    expected_status = "committed"
                elif promote_dispatched and (model_unconfirmed or commit_failures):
                    expected_verdict = "COMMIT_INDETERMINATE"
                    expected_status = "commit_indeterminate"
                elif promote_dispatched and model_confirmed:
                    expected_verdict = "PARTIAL_COMMIT"
                    if passed_for_target.issubset(model_confirmed) and (
                        model_dup_or_extra or model_rejected
                    ):
                        expected_status = "unexpected_commit"
                    else:
                        expected_status = "partial_commit"
                else:
                    expected_verdict = "REJECT"
                    expected_status = (
                        "commit_failed_rejected"
                        if canary_verdict_before_commit == "PROMOTE"
                        else (
                            "fit_cohort_incomplete"
                            if target_round in fit_failed_rounds_model
                            else "rejected"
                        )
                    )

                # ================= INVARIANT ASSERTIONS (I1 - I4) =================
                committed_all = agg_commit["promotion_committed"] == 1
                self.assertEqual(committed_all, expected_verdict == "PROMOTE")
                expected_w = round_weight_bytes[target_round]

                # I1: promoted/ and adapters/global/ change ONLY when committed_all,
                #     and when published hold exact target adapter with PROMOTE verdict written LAST.
                #     Under alias publish failure, BOTH touched AND untouched prefixes are strictly verified.
                if committed_all:
                    self.assertEqual(
                        edge_hot_swapped,
                        passed_for_target,
                        f"[seed={seed}] I1: committed_all requires exact passed store hot-swap",
                    )
                    if agg_commit["alias_publish_status"] == "published":
                        for pref in (f"{bucket}/promoted", global_prefix):
                            self.assertEqual(
                                blobs[f"{pref}/adapter_model.safetensors"],
                                expected_w,
                                f"[seed={seed}] I1: {pref} weights mismatch",
                            )
                            v_doc = json.loads(
                                blobs[f"{pref}/consensus_verdict.json"].decode("utf-8")
                            )
                            self.assertEqual(v_doc["verdict"], "PROMOTE")
                            self.assertEqual(v_doc["flwr_run_id"], run_id)
                        # Verify PROMOTE consensus_verdict.json was written strictly LAST
                        final_two = [u for u, _ in commit_upload_seq[-2:]]
                        self.assertEqual(
                            set(final_two),
                            {
                                f"{bucket}/promoted/consensus_verdict.json",
                                f"{global_prefix}/consensus_verdict.json",
                            },
                            f"[seed={seed}] I1: alias verdicts must be written last: {final_two}",
                        )
                    else:
                        for pref in (f"{bucket}/promoted", global_prefix):
                            v_doc = json.loads(
                                blobs[f"{pref}/consensus_verdict.json"].decode("utf-8")
                            )
                            if pref not in touched_alias_in_commit:
                                # Untouched prefix MUST remain completely on prior run0
                                self.assertEqual(
                                    blobs[f"{pref}/adapter_model.safetensors"],
                                    prior_bytes,
                                )
                                self.assertEqual(v_doc["flwr_run_id"], "run0")
                                self.assertEqual(v_doc["verdict"], "PROMOTE")
                            else:
                                # Touched prefix MUST belong to current run_id (never cross-run mix!)
                                self.assertEqual(
                                    v_doc["flwr_run_id"],
                                    run_id,
                                    f"[seed={seed}] I1: touched {pref} mixed with stale run0 verdict",
                                )
                                if (
                                    blobs[f"{pref}/adapter_model.safetensors"]
                                    == prior_bytes
                                ):
                                    if gcs_fault != "permanent_commit":
                                        self.assertEqual(
                                            v_doc["verdict"], "ALIAS_PUBLISH_FAILED"
                                        )
                                    else:
                                        self.assertIn(
                                            v_doc["verdict"],
                                            ("PENDING", "ALIAS_PUBLISH_FAILED"),
                                        )
                                else:
                                    self.assertEqual(
                                        blobs[f"{pref}/adapter_model.safetensors"],
                                        expected_w,
                                    )
                                    if v_doc["verdict"] == "PROMOTE":
                                        self.assertEqual(
                                            gcs_fault,
                                            "permanent_commit",
                                            f"[seed={seed}] I1: transient failure should have rolled back {pref}",
                                        )
                                    else:
                                        self.assertIn(
                                            v_doc["verdict"],
                                            ("PENDING", "ALIAS_PUBLISH_FAILED"),
                                        )
                else:
                    for pref in (f"{bucket}/promoted", global_prefix):
                        self.assertEqual(
                            blobs[f"{pref}/adapter_model.safetensors"],
                            prior_bytes,
                            f"[seed={seed}] I1: {pref} weights mutated without committed_all",
                        )
                        v_doc = json.loads(
                            blobs[f"{pref}/consensus_verdict.json"].decode("utf-8")
                        )
                        self.assertEqual(v_doc["flwr_run_id"], "run0")
                        self.assertEqual(v_doc["verdict"], "PROMOTE")

                # I2: Truthful recording — exact 4-state verdict, exact non-overlapping store lists,
                #     zero assertNotEqual weakenings, and exact GCS state check even under GCS faults.
                self.assertEqual(
                    agg_commit["verdict"],
                    expected_verdict,
                    f"[seed={seed}] I2: verdict mismatch got={agg_commit['verdict']} want={expected_verdict}",
                )
                self.assertEqual(agg_commit["commit_status"], expected_status)
                self.assertEqual(
                    strat._round_verdicts.get(target_round, "REJECT"),
                    expected_verdict,
                )
                self.assertEqual(
                    agg_commit["committed_stores"],
                    ",".join(sorted(model_confirmed)),
                )
                self.assertEqual(
                    agg_commit["rejected_stores"],
                    ",".join(sorted(model_rejected)),
                )
                self.assertEqual(
                    agg_commit["unconfirmed_stores"],
                    ",".join(sorted(model_unconfirmed)),
                )
                # S-1 truthfulness: NEVER record REJECT while any edge hot-swapped,
                # and NEVER mislabel a lost-after-hot-swap edge as rejected!
                if edge_hot_swapped and not committed_all:
                    self.assertIn(
                        agg_commit["verdict"],
                        ("PARTIAL_COMMIT", "COMMIT_INDETERMINATE"),
                        f"[seed={seed}] I2/S-1: hot-swapped edges {edge_hot_swapped} recorded as {agg_commit['verdict']}!",
                    )
                    for lost_sid in model_lost_after_swap:
                        self.assertIn(lost_sid, model_unconfirmed)
                        self.assertNotIn(lost_sid, model_rejected)

                r_target_verdict_uri = (
                    f"{bucket}/round-{target_round}/consensus_verdict.json"
                )
                if r_target_verdict_uri in blobs:
                    rt_doc = json.loads(blobs[r_target_verdict_uri].decode("utf-8"))
                    # Under ANY GCS fault, verify exact equality with the last successfully uploaded JSON
                    self.assertEqual(
                        rt_doc,
                        last_uploaded_verdict_by_uri[r_target_verdict_uri],
                    )
                    if not gcs_failed_during_commit[0]:
                        if expected_verdict == "PROMOTE":
                            self.assertEqual(rt_doc["verdict"], "PROMOTE")
                            self.assertTrue(rt_doc["all_passed"])
                        elif expected_verdict == "COMMIT_INDETERMINATE":
                            self.assertEqual(rt_doc["verdict"], "COMMIT_INDETERMINATE")
                            self.assertEqual(rt_doc["status"], "commit_indeterminate")
                            self.assertEqual(
                                rt_doc["committed_stores"], sorted(model_confirmed)
                            )
                            self.assertEqual(
                                rt_doc["rejected_stores"], sorted(model_rejected)
                            )
                            self.assertEqual(
                                rt_doc["unconfirmed_stores"], sorted(model_unconfirmed)
                            )
                            self.assertNotIn("failed_stores", rt_doc)
                            self.assertFalse(rt_doc["promoted_aliases_updated"])
                        elif expected_verdict == "PARTIAL_COMMIT":
                            self.assertEqual(rt_doc["verdict"], "PARTIAL_COMMIT")
                            self.assertEqual(rt_doc["status"], expected_status)
                            self.assertEqual(
                                rt_doc["committed_stores"], sorted(model_confirmed)
                            )
                            self.assertEqual(
                                rt_doc["rejected_stores"], sorted(model_rejected)
                            )
                            self.assertEqual(rt_doc["unconfirmed_stores"], [])
                            self.assertNotIn("failed_stores", rt_doc)
                            self.assertFalse(rt_doc["promoted_aliases_updated"])
                        else:
                            # expected_verdict == "REJECT"
                            if (
                                target_round in canary_gcs_failed_rounds
                                and gcs_fault == "permanent_canary"
                            ):
                                self.assertIn(rt_doc["verdict"], ("REJECT", "PENDING"))
                            else:
                                self.assertEqual(
                                    rt_doc["verdict"],
                                    "REJECT",
                                    f"[seed={seed}] I2: expected exact REJECT in round-{target_round}",
                                )
                                if target_round in fit_failed_rounds_model:
                                    self.assertEqual(
                                        rt_doc["status"], "fit_cohort_incomplete"
                                    )
                                    self.assertEqual(rt_doc["stores_rejected"], [])
                                    if target_round not in canary_gcs_failed_rounds:
                                        rt_meta = json.loads(
                                            blobs[
                                                f"{bucket}/round-{target_round}/metadata.json"
                                            ].decode("utf-8")
                                        )
                                        self.assertEqual(
                                            rt_meta["status"], "fit_cohort_incomplete"
                                        )
                                        self.assertEqual(
                                            rt_meta["canary_verdict"], "REJECT"
                                        )
                                        self.assertEqual(rt_meta["flwr_run_id"], run_id)
                            self.assertFalse(rt_doc["all_passed"])
                            self.assertNotIn("failed_stores", rt_doc)

                # I3: Committed adapters on edges are NEVER deleted; candidate slots cleaned on reject.
                for sid in initial_sids + [extra_sid]:
                    p_file = os.path.join(
                        edge_dirs[sid]["promoted"], "adapter_model.safetensors"
                    )
                    self.assertTrue(
                        os.path.exists(p_file),
                        f"[seed={seed}] I3: store-{sid} committed adapter deleted!",
                    )
                    with open(p_file, "rb") as f_pf:
                        actual_edge_w = f_pf.read()
                    if sid in edge_hot_swapped:
                        self.assertEqual(actual_edge_w, expected_w)
                        self.assertEqual(vllm_active[sid], expected_w)
                    else:
                        self.assertEqual(actual_edge_w, prior_bytes)
                        self.assertEqual(vllm_active[sid], prior_bytes)
                    if sid in edge_rejected_commit:
                        self.assertFalse(
                            os.path.exists(edge_dirs[sid]["candidate"]),
                            f"[seed={seed}] I3: store-{sid} candidate not cleaned on reject",
                        )

                # I4: Promotions, partial_commits, and commit_indeterminate counters emit ONLY on commit!
                self.assertEqual(
                    canary_promo_deltas,
                    [],
                    f"[seed={seed}] I4: canary_stage incremented promotions counter: {canary_promo_deltas}",
                )
                self.assertEqual(
                    commit_promo_deltas,
                    [{expected_verdict: 1}],
                    f"[seed={seed}] I4: commit counter mismatch: got={commit_promo_deltas} want=[{{{expected_verdict!r}: 1}}]",
                )
                self.assertEqual(
                    partial_commits_deltas,
                    [1] if expected_verdict == "PARTIAL_COMMIT" else [],
                    f"[seed={seed}] I4: partial_commits_delta mismatch",
                )
                self.assertEqual(
                    indeterminate_commits_deltas,
                    [1] if expected_verdict == "COMMIT_INDETERMINATE" else [],
                    f"[seed={seed}] I4: indeterminate_commits_delta mismatch",
                )
                self.assertEqual(
                    fit_incomplete_deltas,
                    [1] * len(fit_failed_rounds_model),
                    f"[seed={seed}] I4: fit_cohort_incomplete_delta mismatch",
                )

                if (
                    expected_verdict == "PROMOTE"
                    and agg_commit["alias_publish_status"] == "published"
                ):
                    outcome_counts["PROMOTE_published"] += 1
                elif expected_verdict == "PROMOTE":
                    outcome_counts["PROMOTE_alias_failed"] += 1
                elif expected_verdict == "COMMIT_INDETERMINATE":
                    outcome_counts["COMMIT_INDETERMINATE"] += 1
                elif expected_verdict == "PARTIAL_COMMIT":
                    if expected_status == "unexpected_commit":
                        outcome_counts["UNEXPECTED_COMMIT"] += 1
                    else:
                        outcome_counts["PARTIAL_COMMIT"] += 1
                else:
                    outcome_counts["REJECT"] += 1
                if extra_joins:
                    outcome_counts["extra_store_joined"] += 1
                if drop_before_commit == "reregister":
                    outcome_counts["reregister_before_commit"] += 1
                if had_canary_fault_this_seed:
                    outcome_counts["canary_failure_or_dup"] += 1
                if had_fit_timeout_one:
                    outcome_counts["fit_timeout_one_store"] += 1
                if had_fit_timeout_all:
                    outcome_counts["fit_timeout_all_stores"] += 1
                if model_lost_after_swap:
                    outcome_counts["reply_lost_after_hot_swap"] += 1
                if gcs_fault != "none":
                    outcome_counts["gcs_fault_active"] += 1
                shutil.rmtree(case_dir, ignore_errors=True)

        # Ensure EVERY outcome class and realistic fault mode was genuinely exercised
        self.assertGreaterEqual(outcome_counts["PROMOTE_published"], 10)
        self.assertGreaterEqual(outcome_counts["PROMOTE_alias_failed"], 5)
        self.assertGreaterEqual(outcome_counts["COMMIT_INDETERMINATE"], 15)
        self.assertGreaterEqual(outcome_counts["PARTIAL_COMMIT"], 5)
        self.assertGreaterEqual(outcome_counts["UNEXPECTED_COMMIT"], 5)
        self.assertGreaterEqual(outcome_counts["REJECT"], 50)
        self.assertGreaterEqual(outcome_counts["extra_store_joined"], 50)
        self.assertGreaterEqual(outcome_counts["reregister_before_commit"], 20)
        self.assertGreaterEqual(outcome_counts["canary_failure_or_dup"], 30)
        self.assertGreaterEqual(outcome_counts["fit_timeout_one_store"], 15)
        self.assertGreaterEqual(outcome_counts["fit_timeout_all_stores"], 15)
        self.assertGreaterEqual(outcome_counts["reply_lost_after_hot_swap"], 8)
        self.assertGreaterEqual(outcome_counts["gcs_fault_active"], 100)
        print(f"[B32-StateMachine] {num_cases} cases OK: {outcome_counts}")

    def test_b32_fit_cohort_fail_closed_and_unexpected_commit_status(self):
        """Verifies Batch 32 S-6/S-7 (aggregate_fit fail-closed on failures, partial cohort by store_id, or 0 results; canary skipped on unstaged round; fed_lora_fit_cohort_incomplete_total + FIT_COHORT_INCOMPLETE log), N-5 (fed_lora_indeterminate_commits_total), and N-6 (unexpected_commit status)."""
        import observability as obs  # pylint: disable=g-import-not-at-top
        from flwr.common import EvaluateRes, FitRes
        from flwr.server.client_manager import SimpleClientManager
        from flwr.server.client_proxy import ClientProxy

        bucket = "gs://unit-test-bucket/checkpoints"
        global_prefix = "gs://unit-test-bucket/adapters/global/v1.0-federated"

        def _make_proxy(cid: str) -> MagicMock:
            p = MagicMock(spec=ClientProxy)
            p.cid = cid
            return p

        def _fit_ok(sid: str, val: float = 2.0) -> FitRes:
            return FitRes(
                status=Status(code=Code.OK, message="ok"),
                parameters=ndarrays_to_parameters(
                    [np.full((4, 4), val, dtype=np.float32)]
                ),
                num_examples=10,
                metrics={"store_id": sid, "train_loss": 0.35},
            )

        def _pass(sid: str) -> EvaluateRes:
            return EvaluateRes(
                status=Status(code=Code.OK, message="ok"),
                loss=0.0,
                num_examples=10,
                metrics={"store_id": sid, "canary_pass": 1, "faithfulness_score": 4.7},
            )

        def _confirm(sid: str, verdict: str = "PROMOTE") -> EvaluateRes:
            return EvaluateRes(
                status=Status(code=Code.OK, message="ok"),
                loss=0.0 if verdict == "PROMOTE" else 1.0,
                num_examples=10,
                metrics={"store_id": sid, "consensus_verdict": verdict, "status": "ok"},
            )

        with tempfile.TemporaryDirectory() as tmpdir:
            cm = SimpleClientManager()
            cp1, cp2, cp3 = (
                _make_proxy("node-1"),
                _make_proxy("node-2"),
                _make_proxy("node-3"),
            )
            cm.register(cp1)
            cm.register(cp2)
            sf = os.path.join(tmpdir, "b32.json")
            pf = os.path.join(tmpdir, "b32.prom")
            orig_upd = obs.update_metrics_state
            logs_b32: list[dict] = []
            blobs: dict[str, bytes] = {
                f"{bucket}/promoted/adapter_model.safetensors": b"prior-w",
                f"{bucket}/promoted/consensus_verdict.json": json.dumps(
                    {"flwr_run_id": "run0", "round": 1, "verdict": "PROMOTE"}
                ).encode("utf-8"),
                f"{bucket}/round-1/metadata.json": json.dumps(
                    {
                        "flwr_run_id": "run0",
                        "round": 1,
                        "status": "promoted",
                        "canary_verdict": "PROMOTE",
                    }
                ).encode("utf-8"),
            }
            upload_order: list[str] = []

            def _up(lp: str, uri: str) -> None:
                upload_order.append(uri)
                with open(lp, "rb") as f_in:
                    blobs[uri] = f_in.read()

            def _spy_obs(*args, **kwargs):
                upd = kwargs.get("updates") or (args[0] if args else {})
                return orig_upd(
                    updates=upd,
                    store_id=kwargs.get("store_id", "global"),
                    cluster_name=kwargs.get("cluster_name"),
                    state_file=sf,
                    prom_file=pf,
                )

            # --- 1. S-6: Partial fit cohort with 1 failure -> fail-closed, no merge, no staging,
            #        canary skipped, metric + FIT_COHORT_INCOMPLETE ERROR log emitted ---
            strat = serverapp.FedLoRAStrategy(
                num_training_rounds=1,
                min_fit_clients=2,
                min_evaluate_clients=2,
                min_available_clients=2,
                flwr_run_id="b32-fit-partial",
                gcs_bucket_prefix=bucket,
                global_adapter_gcs_prefix=global_prefix,
            )
            prev_w = [np.full((4, 4), 0.25, dtype=np.float32)]
            strat._last_promoted_global = [a.copy() for a in prev_w]
            strat.current_global = [a.copy() for a in prev_w]
            strat._proxy_to_store["node-2"] = "2"

            with (
                patch.object(serverapp, "upload_file_to_gcs", side_effect=_up),
                patch.object(
                    serverapp._obs, "update_metrics_state", side_effect=_spy_obs
                ),
                patch.object(
                    serverapp._obs,
                    "emit_cloud_log",
                    side_effect=lambda **kw: logs_b32.append(kw) or "",
                ),
            ):
                strat.configure_fit(1, ndarrays_to_parameters(prev_w), cm)
                agg_p, agg_m = strat.aggregate_fit(
                    1,
                    [(cp1, _fit_ok("1", val=5.0))],
                    [ValueError("store-2 fit timeout")],
                )
                self.assertIsNone(agg_p)
                self.assertEqual(agg_m["verdict"], "REJECT")
                self.assertEqual(agg_m["status"], "fit_cohort_incomplete")
                self.assertEqual(agg_m["fit_cohort_incomplete"], 1)
                self.assertEqual(agg_m["stores_returned"], "1")
                self.assertEqual(agg_m["stores_missing"], "2")
                self.assertNotIn(1, strat._pending_round_artifacts)
                np.testing.assert_allclose(strat.current_global[0], prev_w[0])
                # S-8b + N-8: strict metadata -> canary -> verdict upload order
                # immediately after fit failure, overwriting stale run0 promoted metadata,
                # with stores_rejected=[] (canary-only semantics).
                self.assertEqual(
                    upload_order,
                    [
                        f"{bucket}/round-1/metadata.json",
                        f"{bucket}/round-1/canary.json",
                        f"{bucket}/round-1/consensus_verdict.json",
                    ],
                )
                m_doc_fit = json.loads(
                    blobs[f"{bucket}/round-1/metadata.json"].decode("utf-8")
                )
                self.assertEqual(m_doc_fit["flwr_run_id"], "b32-fit-partial")
                self.assertEqual(m_doc_fit["status"], "fit_cohort_incomplete")
                self.assertEqual(m_doc_fit["canary_verdict"], "REJECT")
                self.assertEqual(m_doc_fit["fit_stores_returned"], ["1"])
                self.assertEqual(m_doc_fit["fit_stores_missing"], ["2"])
                self.assertFalse(m_doc_fit["promoted_aliases_updated"])
                c_doc_fit = json.loads(
                    blobs[f"{bucket}/round-1/canary.json"].decode("utf-8")
                )
                self.assertEqual(c_doc_fit["stores_rejected"], [])
                self.assertEqual(c_doc_fit["fit_stores_returned"], ["1"])
                self.assertEqual(c_doc_fit["fit_stores_missing"], ["2"])
                v_doc_fit = json.loads(
                    blobs[f"{bucket}/round-1/consensus_verdict.json"].decode("utf-8")
                )
                self.assertEqual(v_doc_fit["verdict"], "REJECT")
                self.assertEqual(v_doc_fit["status"], "fit_cohort_incomplete")
                self.assertEqual(v_doc_fit["stores_rejected"], [])
                self.assertEqual(v_doc_fit["fit_stores_returned"], ["1"])
                self.assertEqual(v_doc_fit["fit_stores_missing"], ["2"])
                self.assertFalse(v_doc_fit["all_passed"])

                # Canary configure_evaluate MUST return [] (S-7: never run canary on old global)
                self.assertEqual(
                    strat.configure_evaluate(1, ndarrays_to_parameters(prev_w), cm), []
                )
                # Defense-in-depth: even if aggregate_evaluate were invoked directly, still REJECT!
                _, agg_can_direct = strat.aggregate_evaluate(
                    1, [(cp1, _pass("1")), (cp2, _pass("2"))], []
                )
                self.assertEqual(agg_can_direct["verdict"], "REJECT")
                self.assertIn("fit_cohort_incomplete", agg_can_direct["publish_error"])

                # Final promote_commit round dispatches REJECT and preserves fit_cohort_incomplete
                commit_ins = strat.configure_evaluate(
                    2, ndarrays_to_parameters(prev_w), cm
                )
                for _, ins in commit_ins:
                    self.assertEqual(ins.config["global_consensus_verdict"], "REJECT")
                _, agg_c = strat.aggregate_evaluate(
                    2,
                    [
                        (cp1, _confirm("1", verdict="REJECT")),
                        (cp2, _confirm("2", verdict="REJECT")),
                    ],
                    [],
                )
                self.assertEqual(agg_c["verdict"], "REJECT")
                self.assertEqual(agg_c["commit_status"], "fit_cohort_incomplete")

            v_doc = json.loads(
                blobs[f"{bucket}/round-1/consensus_verdict.json"].decode("utf-8")
            )
            self.assertEqual(v_doc["verdict"], "REJECT")
            self.assertEqual(v_doc["status"], "fit_cohort_incomplete")
            self.assertEqual(v_doc["stores_rejected"], [])
            self.assertEqual(v_doc["fit_stores_returned"], ["1"])
            self.assertEqual(v_doc["fit_stores_missing"], ["2"])
            self.assertFalse(v_doc["all_passed"])
            m_doc_after = json.loads(
                blobs[f"{bucket}/round-1/metadata.json"].decode("utf-8")
            )
            self.assertEqual(m_doc_after["status"], "fit_cohort_incomplete")
            self.assertEqual(m_doc_after["canary_verdict"], "REJECT")
            self.assertEqual(
                blobs[f"{bucket}/promoted/adapter_model.safetensors"], b"prior-w"
            )
            self.assertTrue(
                any(
                    lg.get("event_type") == "FIT_COHORT_INCOMPLETE"
                    and lg.get("severity") == "ERROR"
                    and lg.get("metrics", {}).get("stores_returned") == ["1"]
                    and lg.get("metrics", {}).get("stores_missing") == ["2"]
                    for lg in logs_b32
                ),
                f"Expected FIT_COHORT_INCOMPLETE ERROR log in {logs_b32}",
            )
            with open(pf, "r", encoding="utf-8") as f_pf:
                prom_txt = f_pf.read()
            self.assertIn(
                'fed_lora_fit_cohort_incomplete_total{scope="fleet-consensus",store_id="global",cluster_name="central-aggregator"} 1',
                prom_txt,
            )
            self.assertIn(
                'fed_lora_indeterminate_commits_total{scope="fleet-consensus",store_id="global",cluster_name="central-aggregator"} 0',
                prom_txt,
            )
            obs.reset_stage1_metrics(
                store_id="global",
                cluster_name="central-aggregator",
                state_file=sf,
                prom_file=pf,
            )
            with open(pf, "r", encoding="utf-8") as f_pf2:
                self.assertIn(
                    'fed_lora_fit_cohort_incomplete_total{scope="fleet-consensus",store_id="global",cluster_name="central-aggregator"} 0',
                    f_pf2.read(),
                )

            # --- 2. S-6: Partial cohort WITHOUT failures (fewer unique store_ids than min_fit_clients,
            #        AND duplicate store_id from 2 distinct node_ids) ---
            strat_dup = serverapp.FedLoRAStrategy(
                num_training_rounds=1,
                min_fit_clients=2,
                min_evaluate_clients=2,
                min_available_clients=2,
                flwr_run_id="b32-fit-dup-sid",
                gcs_bucket_prefix=bucket,
                global_adapter_gcs_prefix=global_prefix,
            )
            with patch.object(serverapp, "upload_file_to_gcs", return_value=None):
                # 1 unique store replies with 0 failures and 0 duplicates (< min_fit_clients=2) -> kills M27!
                p_one, m_one = strat_dup.aggregate_fit(
                    1,
                    [(cp1, _fit_ok("1"))],
                    [],
                )
                self.assertIsNone(p_one)
                self.assertEqual(m_one["status"], "fit_cohort_incomplete")
                self.assertEqual(m_one["verdict"], "REJECT")
                # Without configure_fit (so _fit_dispatched_rounds is empty), _fit_failed_rounds ALONE
                # must skip canary_stage configure_evaluate -> kills M29!
                self.assertEqual(
                    strat_dup.configure_evaluate(1, ndarrays_to_parameters(prev_w), cm),
                    [],
                )

                # 2 proxies both claiming store_id="1", 0 failures -> 1 unique store < 2 -> REJECT!
                p_dup, m_dup = strat_dup.aggregate_fit(
                    1,
                    [(cp1, _fit_ok("1")), (cp2, _fit_ok("1"))],
                    [],
                )
                self.assertIsNone(p_dup)
                self.assertEqual(m_dup["status"], "fit_cohort_incomplete")
                self.assertEqual(m_dup["verdict"], "REJECT")

                # 2 unique stores succeed, PLUS 1 failure from a 3rd client -> failures > 0 -> REJECT!
                strat_fail_extra = serverapp.FedLoRAStrategy(
                    num_training_rounds=1,
                    min_fit_clients=2,
                    min_evaluate_clients=2,
                    min_available_clients=2,
                    flwr_run_id="b32-fit-extra-fail",
                    gcs_bucket_prefix=bucket,
                    global_adapter_gcs_prefix=global_prefix,
                )
                p_ef, m_ef = strat_fail_extra.aggregate_fit(
                    1,
                    [(cp1, _fit_ok("1")), (cp2, _fit_ok("2"))],
                    [ValueError("store-3 fit timeout")],
                )
                self.assertIsNone(p_ef)
                self.assertEqual(m_ef["status"], "fit_cohort_incomplete")
                self.assertEqual(m_ef["verdict"], "REJECT")

            # --- 3. S-7 / S-8b / N-8: no_candidate_staged skips canary AND writes
            #        round-1 metadata -> canary -> verdict (strict order), plus direct
            #        aggregate_evaluate defense-in-depth (kills M32) ---
            strat_zero = serverapp.FedLoRAStrategy(
                num_training_rounds=1,
                min_fit_clients=2,
                min_evaluate_clients=2,
                min_available_clients=2,
                flwr_run_id="b32-fit-zero",
                gcs_bucket_prefix=bucket,
                global_adapter_gcs_prefix=global_prefix,
            )
            blobs_nc: dict[str, bytes] = {
                f"{bucket}/round-1/metadata.json": json.dumps(
                    {"flwr_run_id": "run0", "round": 1, "status": "promoted"}
                ).encode("utf-8")
            }
            nc_order: list[str] = []

            def _up_nc(lp: str, u: str) -> None:
                nc_order.append(u)
                with open(lp, "rb") as f_nc:
                    blobs_nc[u] = f_nc.read()

            with patch.object(serverapp, "upload_file_to_gcs", side_effect=_up_nc):
                strat_zero.configure_fit(1, ndarrays_to_parameters(prev_w), cm)
                # Without aggregate_fit staging a candidate, configure_evaluate returns []
                # and overwrites round-1 metadata -> canary -> verdict with no_candidate_staged.
                self.assertEqual(
                    strat_zero.configure_evaluate(
                        1, ndarrays_to_parameters(prev_w), cm
                    ),
                    [],
                )
            self.assertEqual(
                nc_order,
                [
                    f"{bucket}/round-1/metadata.json",
                    f"{bucket}/round-1/canary.json",
                    f"{bucket}/round-1/consensus_verdict.json",
                ],
            )
            nc_meta = json.loads(
                blobs_nc[f"{bucket}/round-1/metadata.json"].decode("utf-8")
            )
            self.assertEqual(nc_meta["status"], "no_candidate_staged")
            self.assertEqual(nc_meta["canary_verdict"], "REJECT")
            self.assertEqual(nc_meta["flwr_run_id"], "b32-fit-zero")
            nc_verd = json.loads(
                blobs_nc[f"{bucket}/round-1/consensus_verdict.json"].decode("utf-8")
            )
            self.assertEqual(nc_verd["verdict"], "REJECT")
            self.assertEqual(nc_verd["status"], "no_candidate_staged")
            self.assertEqual(nc_verd["stores_rejected"], [])
            # Defense-in-depth (kills M32): direct aggregate_evaluate without prior
            # configure_evaluate still forces REJECT / no_candidate_staged.
            strat_no_cand_direct = serverapp.FedLoRAStrategy(
                num_training_rounds=1,
                min_fit_clients=2,
                min_evaluate_clients=2,
                min_available_clients=2,
                flwr_run_id="b32-no-cand-direct",
                gcs_bucket_prefix=bucket,
                global_adapter_gcs_prefix=global_prefix,
            )
            with patch.object(serverapp, "upload_file_to_gcs", return_value=None):
                strat_no_cand_direct.configure_fit(
                    1, ndarrays_to_parameters(prev_w), cm
                )
                _, agg_no_cand = strat_no_cand_direct.aggregate_evaluate(
                    1, [(cp1, _pass("1")), (cp2, _pass("2"))], []
                )
                self.assertEqual(agg_no_cand["verdict"], "REJECT")
                self.assertEqual(agg_no_cand["publish_error"], "no_candidate_staged")

            # --- 4. N-10: Zero-sampled-client configure_fit leaves the exact same
            #        fail-closed trail as any other fit failure (FIT_COHORT_INCOMPLETE
            #        ERROR log, counter increment, metadata -> canary -> verdict) ---
            from flwr.server.client_manager import ClientManager

            empty_cm = MagicMock(spec=ClientManager)
            empty_cm.num_available.return_value = 0
            empty_cm.sample.return_value = []
            sf_n10 = os.path.join(tmpdir, "n10.json")
            pf_n10 = os.path.join(tmpdir, "n10.prom")
            n10_logs: list[dict] = []
            n10_order: list[str] = []
            n10_blobs: dict[str, bytes] = {
                f"{bucket}/round-1/metadata.json": json.dumps(
                    {"flwr_run_id": "run0", "round": 1, "status": "promoted"}
                ).encode("utf-8")
            }

            def _up_n10(lp: str, u: str) -> None:
                n10_order.append(u)
                with open(lp, "rb") as f_n:
                    n10_blobs[u] = f_n.read()

            def _spy_n10(*args, **kwargs):
                upd = kwargs.get("updates") or (args[0] if args else {})
                return orig_upd(
                    updates=upd,
                    store_id=kwargs.get("store_id", "global"),
                    cluster_name=kwargs.get("cluster_name"),
                    state_file=sf_n10,
                    prom_file=pf_n10,
                )

            strat_n10 = serverapp.FedLoRAStrategy(
                num_training_rounds=1,
                min_fit_clients=2,
                min_evaluate_clients=2,
                min_available_clients=2,
                flwr_run_id="b33-zero-sample",
                gcs_bucket_prefix=bucket,
                global_adapter_gcs_prefix=global_prefix,
            )
            with (
                patch.object(serverapp, "upload_file_to_gcs", side_effect=_up_n10),
                patch.object(
                    serverapp._obs, "update_metrics_state", side_effect=_spy_n10
                ),
                patch.object(
                    serverapp._obs,
                    "emit_cloud_log",
                    side_effect=lambda **kw: n10_logs.append(kw) or "",
                ),
            ):
                fit_ins_zero = strat_n10.configure_fit(
                    1, ndarrays_to_parameters(prev_w), empty_cm
                )
                self.assertEqual(fit_ins_zero, [])
                # Subsequent configure_evaluate returns [] without double-incrementing counter
                self.assertEqual(
                    strat_n10.configure_evaluate(1, ndarrays_to_parameters(prev_w), cm),
                    [],
                )
            self.assertEqual(
                n10_order,
                [
                    f"{bucket}/round-1/metadata.json",
                    f"{bucket}/round-1/canary.json",
                    f"{bucket}/round-1/consensus_verdict.json",
                ],
            )
            n10_meta = json.loads(
                n10_blobs[f"{bucket}/round-1/metadata.json"].decode("utf-8")
            )
            self.assertEqual(n10_meta["flwr_run_id"], "b33-zero-sample")
            self.assertEqual(n10_meta["status"], "fit_cohort_incomplete")
            self.assertEqual(n10_meta["canary_verdict"], "REJECT")
            self.assertFalse(n10_meta["promoted_aliases_updated"])
            n10_verd = json.loads(
                n10_blobs[f"{bucket}/round-1/consensus_verdict.json"].decode("utf-8")
            )
            self.assertEqual(n10_verd["verdict"], "REJECT")
            self.assertEqual(n10_verd["status"], "fit_cohort_incomplete")
            self.assertEqual(n10_verd["stores_rejected"], [])
            self.assertEqual(n10_verd["fit_stores_returned"], [])
            self.assertEqual(n10_verd["fit_stores_missing"], [])
            self.assertFalse(n10_verd["all_passed"])
            self.assertTrue(
                any(
                    lg.get("event_type") == "FIT_COHORT_INCOMPLETE"
                    and lg.get("severity") == "ERROR"
                    for lg in n10_logs
                ),
                f"Expected FIT_COHORT_INCOMPLETE ERROR log on zero-client fit: {n10_logs}",
            )
            with open(pf_n10, "r", encoding="utf-8") as f_n10p:
                self.assertIn(
                    'fed_lora_fit_cohort_incomplete_total{scope="fleet-consensus",store_id="global",cluster_name="central-aggregator"} 1',
                    f_n10p.read(),
                )

            # --- 5. N-6: All expected stores confirmed + unexpected/duplicate PROMOTE -> status="unexpected_commit" ---
            strat_unexp = serverapp.FedLoRAStrategy(
                num_training_rounds=1,
                min_fit_clients=2,
                min_evaluate_clients=2,
                min_available_clients=2,
                flwr_run_id="b32-unexpected-commit",
                gcs_bucket_prefix=bucket,
                global_adapter_gcs_prefix=global_prefix,
            )
            unexp_logs: list[dict] = []
            blobs_u: dict[str, bytes] = {}

            def _up_u(lp: str, u: str) -> None:
                with open(lp, "rb") as f_u:
                    blobs_u[u] = f_u.read()

            with (
                patch.object(serverapp, "upload_file_to_gcs", side_effect=_up_u),
                patch.object(
                    serverapp._obs,
                    "emit_cloud_log",
                    side_effect=lambda **kw: unexp_logs.append(kw) or "",
                ),
            ):
                strat_unexp.aggregate_evaluate(
                    1, [(cp1, _pass("1")), (cp2, _pass("2"))], []
                )
                loss_u, agg_u = strat_unexp.aggregate_evaluate(
                    2,
                    [(cp1, _confirm("1")), (cp2, _confirm("2")), (cp3, _confirm("3"))],
                    [],
                )
            self.assertEqual(loss_u, 1.0)
            self.assertEqual(agg_u["verdict"], "PARTIAL_COMMIT")
            self.assertEqual(agg_u["commit_status"], "unexpected_commit")
            self.assertEqual(agg_u["unexpected_commit"], 1)
            self.assertEqual(agg_u["unexpected_committed_stores"], "3")
            u_doc = json.loads(
                blobs_u[f"{bucket}/round-1/consensus_verdict.json"].decode("utf-8")
            )
            self.assertEqual(u_doc["verdict"], "PARTIAL_COMMIT")
            self.assertEqual(u_doc["status"], "unexpected_commit")
            self.assertEqual(u_doc["committed_stores"], ["1", "2", "3"])
            self.assertEqual(u_doc["expected_stores"], ["1", "2"])
            self.assertEqual(u_doc["unexpected_committed_stores"], ["3"])
            self.assertFalse(u_doc["promoted_aliases_updated"])
            self.assertTrue(
                any(
                    lg.get("event_type") == "PROMOTE_PARTIAL_COMMIT"
                    and lg.get("extra_labels", {}).get("commit_status")
                    == "unexpected_commit"
                    and lg.get("metrics", {}).get("unexpected_committed_stores")
                    == ["3"]
                    for lg in unexp_logs
                ),
                f"Expected PROMOTE_PARTIAL_COMMIT with commit_status=unexpected_commit in {unexp_logs}",
            )


if __name__ == "__main__":
    unittest.main()
