# Memory estimate: deepseek-v4-flash-0731

Generated 2026-09-24 14:32 UTC

Status: ok

## Memory configuration

| Key | Value |
|---|---|
| tool | memory-estimate |
| model | deepseek-v4-flash-0731 |
| gpu | NVIDIA H200 PCIe x4 (TP4) |
| weight dtype | FP8 |
| kv dtype | FP8 (e4m3) |
| mem fraction | 0.8 |
| overhead | 2 GiB/GPU |
| max context | 131,072 |

## Model structure

| Key | Value |
|---|---|
| model_type | deepseek_v4 |
| parameters | 290.9B |
| weights | 271.0 GiB @ FP8 |
| attention | MQA + sparse attention (CSA/HCA) |
| kv formula | (head_dim 512 + rope) x kv_heads 1 x 1 B |
| kv per token | 21.5 KiB @ FP8 (e4m3) |
| kv per layer | 0.5 KiB |
| layers | 43 sliding (win=128) |
| config source | /tmp/hf-mb/hub/models--deepseek-ai--DeepSeek-V4-Flash-0731/snapshots/7872f01b1d1fe23eabc4c98b48bffcef5a386062/config.json |
| MTP layers (checkpoint) | 1 |

## Deployment scenarios

| Key | Value |
|---|---|
| NVIDIA H200 PCIe x4 TP1 | NVIDIA H200 PCIe: DOES NOT FIT (weights exceed usable VRAM) |
| NVIDIA H200 PCIe x4 TP2 | 2xNVIDIA H200 PCIe: DOES NOT FIT (weights exceed usable VRAM) |
| NVIDIA H200 PCIe x4 TP4 | 4xNVIDIA H200 PCIe: fits · KV pool 2.10M tokens · 16 concurrent x 128k-ctx requests |

## Capacity grid

Concurrent requests by context length (cell = max concurrent N-token requests; blank = does not fit):

| Deployment | KV pool (tokens) | 4k | 8k | 16k | 32k | 64k | 128k |
|---|---|---|---|---|---|---|---|
| NVIDIA H200 PCIe x4 TP1 | - | - | - | - | - | - | - |
| NVIDIA H200 PCIe x4 TP2 | - | - | - | - | - | - | - |
| NVIDIA H200 PCIe x4 TP4 | 2.10M | 512 | 256 | 128 | 64 | 32 | 16 |

## Warnings & notes

- MTP module (1 layer(s)) not counted in weights; add its KV via --speculative when enabled
- weights (271.0 GiB/GPU) exceed usable VRAM (110.8 GiB/GPU) — no room for KV cache
- weights (135.5 GiB/GPU) exceed usable VRAM (110.8 GiB/GPU) — no room for KV cache

## Notes

- KV per-token cost is the conservative paged-pool footprint: every token in every KV layer. Sliding-window reuse and sparse selection only free memory at runtime.
- Weights use the checkpoint's actual parameter count (all MoE experts are resident even though only a few route per token).
- Activation/CUDA-graph overhead is the `overhead` knob above; calibrate against a live server's reported KV pool when available.
