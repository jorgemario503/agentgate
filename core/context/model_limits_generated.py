"""GENERATED — do not edit by hand.

Produced by ``scripts/refresh_model_limits.py`` from the provider's model
catalog (``metadata.context_length``), and reviewed like any other change.

Why a generated file and not a request-path lookup
--------------------------------------------------
The context-budget gate runs before every inference call. A network call there
would add latency and a failure mode to the hot path, and would make "which
window did we enforce, and where did it come from?" unauditable. The catalog is
consulted deliberately by the refresh script, whose output is a reviewed diff.

Verified limitations of this data (see the M1 decision-resolution report):
  * Only ``context_length`` is imported. The catalog also publishes
    ``max_tokens``, but it equals ``context_length`` in every entry that has
    both, so it is a duplicate — never an output limit.
  * Chat-tagged models all publish ``context_length`` today; non-chat entries
    (image, video, speech, embedding) often do not, and are absent here.
  * A model missing from this table resolves to nothing at the catalog layer.
    That is intentional: the resolver raises rather than guessing.

Run ``.venv/bin/python scripts/refresh_model_limits.py`` to see the diff.
"""

from __future__ import annotations

#: ISO-8601 UTC timestamp of the import, or "" when never refreshed.
GENERATED_AT = "2026-12-05T01:28:06+00:00"

#: Catalog source endpoint, recorded for provenance.
SOURCE = "https://api.deepinfra.com/v1/openai/models"

#: model id -> context window in tokens (``metadata.context_length``).
DEEPINFRA_LIMITS: dict[str, int] = {
    'ByteDance/Seed-2.0-code': 256000,
    'ByteDance/Seed-2.0-pro': 256000,
    'MiniMaxAI/MiniMax-M3': 524288,
    'Qwen/Qwen2.5-72B-Instruct': 32768,
    'Qwen/Qwen3-14B': 40960,
    'Qwen/Qwen3-235B-A22B-Instruct-2507': 262144,
    'Qwen/Qwen3-30B-A3B': 40960,
    'Qwen/Qwen3-32B': 40960,
    'Qwen/Qwen3-Coder-480B-A35B-Instruct-Turbo': 262144,
    'Qwen/Qwen3-Next-80B-A3B-Instruct': 262144,
    'Qwen/Qwen3-VL-235B-A22B-Instruct': 262144,
    'Qwen/Qwen3-VL-30B-A3B-Instruct': 262144,
    'Qwen/Qwen3.5-27B': 262144,
    'Qwen/Qwen3.5-35B-A3B': 262144,
    'Qwen/Qwen3.5-397B-A17B': 262144,
    'Qwen/Qwen3.5-9B': 262144,
    'Qwen/Qwen3.6-27B': 262144,
    'Qwen/Qwen3.6-35B-A3B': 262144,
    'Qwen/Qwen3.7-Max': 256000,
    'Qwen/Qwen3.8-27B': 262144,
    'Qwen/Qwen3.8-Flash': 1000000,
    'Qwen/Qwen3.8-Max': 256000,
    'Qwen/Qwen4-Max': 1000000,
    'RadixArk/DaisyRose-27B': 262144,
    'XiaomiMiMo/MiMo-V2.6-Flash': 1048576,
    'XiaomiMiMo/MiMo-V2.6-Pro': 1048576,
    'anthropic/claude-fable-5': 1000000,
    'anthropic/claude-haiku-4-5': 200000,
    'anthropic/claude-opus-4-7': 1000000,
    'anthropic/claude-opus-4-8': 1000000,
    'anthropic/claude-opus-5': 1000000,
    'anthropic/claude-opus-5-5': 1000000,
    'anthropic/claude-sonnet-4-6': 1000000,
    'anthropic/claude-sonnet-5': 1000000,
    'anthropic/claude-sonnet-5-5': 1000000,
    'deepseek-ai/DeepSeek-R1-0528': 163840,
    'deepseek-ai/DeepSeek-V3': 163840,
    'deepseek-ai/DeepSeek-V3.1': 163840,
    'deepseek-ai/DeepSeek-V3.2': 163840,
    'deepseek-ai/DeepSeek-V4-Flash': 1048576,
    'deepseek-ai/DeepSeek-V4-Flash-0731': 1048576,
    'deepseek-ai/DeepSeek-V4-Flash-Vision-Exp': 1048576,
    'deepseek-ai/DeepSeek-V4-Pro': 1048576,
    'deepseek-ai/DeepSeek-V4-Pro-0813': 1048576,
    'deepseek-ai/DeepSeek-V4.1-Flash': 1048576,
    'deepseek-ai/DeepSeek-V4.1-Flash-1017': 1048576,
    'google/gemini-2.5-flash': 1000000,
    'google/gemini-2.5-pro': 1000000,
    'google/gemini-3.1-flash-lite': 1000000,
    'google/gemini-3.1-pro': 1000000,
    'google/gemini-3.5-flash': 1000000,
    'google/gemini-3.7-flash': 1000000,
    'google/gemma-3-12b-it': 131072,
    'google/gemma-3-27b-it': 131072,
    'google/gemma-3-4b-it': 131072,
    'google/gemma-4-26B-A4B-it': 262144,
    'google/gemma-4-31B-it': 262144,
    'google/gemma-4-31B-it-Ultra': 131072,
    'google/gemma-4-31B-it-turbo': 262144,
    'inclusionAI/Ling-3.0-flash': 131072,
    'inclusionAI/Ling-3.0-flash-VL': 131072,
    'inclusionAI/LingSante-3.1-air-VL': 131072,
    'meta-llama/Llama-3.3-70B-Instruct-Turbo': 131072,
    'meta-llama/Llama-4-Scout-17B-16E-Instruct': 327680,
    'meta-llama/Llama-Guard-4-12B': 163840,
    'meta-llama/Meta-Llama-3.1-8B-Instruct-Turbo': 131072,
    'meta-models/Muse-Glimmer-30B': 131072,
    'mistralai/Mistral-Nemo-Instruct-2407': 131072,
    'mistralai/Mistral-Small-24B-Instruct-2501': 32768,
    'mistralai/Mistral-Small-3.2-24B-Instruct-2506': 128000,
    'moonshotai/Kimi-K2.6': 262144,
    'moonshotai/Kimi-K3': 1048576,
    'moonshotai/Kimi-K3.1-Pro': 1048576,
    'nvidia/NVIDIA-Nemotron-3-Super-120B-A12B': 262144,
    'nvidia/NVIDIA-Nemotron-3-Ultra-550B-A55B': 262144,
    'nvidia/NVIDIA-Nemotron-3.5-Lightning': 262144,
    'nvidia/NVIDIA-Nemotron-3.5-Super-VL': 262144,
    'openai/gpt-oss-120b': 131072,
    'openai/gpt-oss-120b-Ultra': 131072,
    'openai/gpt-oss-20b': 131072,
    'tencent/Hy4': 1048576,
    'tencent/Hy4-flash': 1048576,
    'thinkingmachines/Inkling-2-Mini': 1048576,
    'thinkingmachines/Inkling-2-Small': 1048576,
    'thinkingmachines/Inkling-Small': 524288,
    'zai-org/GLM-4.6': 202752,
    'zai-org/GLM-4.7': 202752,
    'zai-org/GLM-5.2': 1048576,
    'zai-org/GLM-5.3': 1048576,
    'zai-org/GLM-5.3-Flash': 1048576,
}
