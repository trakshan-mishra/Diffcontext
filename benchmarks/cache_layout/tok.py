"""
tok.py — tokenizers for the prefix-reuse measurement.

Prefix caching works on the model's token ids, so the exact measurement
needs the serving model's tokenizer. Specs accepted by load_tokenizer():

  chars                 code points as "tokens" (no dependency). Reuse
                        FRACTIONS track a real BPE tokenizer closely, because
                        two prompts share a token prefix up to roughly the
                        pre-token containing their first differing
                        character; absolute token counts are estimated as
                        chars / 4.
  tekken                Mistral Tekken (Devstral, Codestral, Mistral NeMo),
                        loaded from the file bundled in `mistral-common`
                        (pip install mistral-common). No network needed.
  hf:<tokenizer.json>   any Hugging Face tokenizer file, via `tokenizers`
                        (e.g. a Qwen2.5-Coder tokenizer.json you downloaded).
  tiktoken:<encoding>   a tiktoken encoding such as o200k_base.

Each tokenizer exposes encode(text) -> list of ints, `name`, `block_size`
(the KV-cache block granularity in these units: vLLM's default block is
16 tokens, i.e. ~64 characters for the chars proxy) and `chars_per_unit`
(1 for chars, used only to label estimates).
"""

import os
from typing import Callable, List


class Tokenizer:
    def __init__(self, name: str, encode: Callable[[str], List[int]],
                 block_size: int, exact: bool):
        self.name = name
        self._encode = encode
        self.block_size = block_size
        self.exact = exact

    def encode(self, text: str) -> List[int]:
        return self._encode(text)


VLLM_BLOCK_TOKENS = 16
CHARS_PER_TOKEN_EST = 4


def load_tokenizer(spec: str) -> Tokenizer:
    if spec == "chars":
        return Tokenizer("chars (proxy)", lambda t: [ord(c) for c in t],
                         VLLM_BLOCK_TOKENS * CHARS_PER_TOKEN_EST, exact=False)

    if spec == "tekken":
        import mistral_common
        from mistral_common.tokens.tokenizers.tekken import Tekkenizer

        path = os.path.join(os.path.dirname(mistral_common.__file__),
                            "data", "tekken_240911.json")
        tk = Tekkenizer.from_file(path)
        return Tokenizer("mistral tekken_240911",
                         lambda t: tk.encode(t, bos=False, eos=False),
                         VLLM_BLOCK_TOKENS, exact=True)

    if spec.startswith("hf:"):
        from tokenizers import Tokenizer as HFTokenizer

        hf = HFTokenizer.from_file(spec[3:])
        return Tokenizer(f"hf {os.path.basename(spec[3:])}",
                         lambda t: hf.encode(t, add_special_tokens=False).ids,
                         VLLM_BLOCK_TOKENS, exact=True)

    if spec.startswith("tiktoken:"):
        import tiktoken

        enc = tiktoken.get_encoding(spec.split(":", 1)[1])
        return Tokenizer(f"tiktoken {enc.name}",
                         lambda t: enc.encode(t, disallowed_special=()),
                         VLLM_BLOCK_TOKENS, exact=True)

    raise ValueError(f"unknown tokenizer spec {spec!r}")
