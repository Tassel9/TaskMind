"""Offline BGE embedding worker. One UTF-8 JSON request and response per line."""

from __future__ import annotations

import argparse
import json
import os
import sys
from contextlib import redirect_stdout
from pathlib import Path

SNAPSHOT_ID = "7999e1d3359715c523056ef9478215996d62a620"
QUERY_PREFIX = "为这个句子生成表示以用于检索相关文章："


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--packages", type=Path, required=True)
    args = parser.parse_args()
    if not args.packages.is_dir():
        parser.error("--packages must point to the isolated dependencies directory")

    snapshot = (
        Path.home()
        / ".cache/huggingface/hub/models--BAAI--bge-small-zh-v1.5/snapshots"
        / SNAPSHOT_ID
    )
    if not (snapshot / "model.safetensors").is_file():
        parser.error(f"Missing local BGE safetensors snapshot {SNAPSHOT_ID}")
    os.environ.update(
        HF_HUB_OFFLINE="1",
        TRANSFORMERS_OFFLINE="1",
        HF_HUB_DISABLE_TELEMETRY="1",
        TOKENIZERS_PARALLELISM="false",
    )
    sys.path.insert(0, str(args.packages.resolve()))

    # Do not let optional library diagnostics corrupt the response stream.
    output = sys.stdout.buffer
    with redirect_stdout(sys.stderr):
        import torch
        from transformers import AutoModel, AutoTokenizer

        torch.set_num_threads(4)
        tokenizer = AutoTokenizer.from_pretrained(
            snapshot, local_files_only=True, trust_remote_code=False
        )
        model = AutoModel.from_pretrained(
            snapshot,
            local_files_only=True,
            trust_remote_code=False,
            use_safetensors=True,
        ).eval()
        with torch.inference_mode():
            for line in sys.stdin.buffer:
                request = json.loads(line.decode("utf-8"))
                texts = request["texts"]
                query = request["query"]
                if not (
                    isinstance(query, bool)
                    and isinstance(texts, list)
                    and all(isinstance(t, str) for t in texts)
                ):
                    raise ValueError(
                        "Expected a list of strings and a boolean query flag"
                    )
                vectors = []
                for offset in range(0, len(texts), 16):
                    batch = texts[offset : offset + 16]
                    if query:
                        batch = [QUERY_PREFIX + text for text in batch]
                    tokens = tokenizer(
                        batch,
                        padding=True,
                        truncation=True,
                        max_length=512,
                        return_tensors="pt",
                    )
                    cls = model(**tokens).last_hidden_state[:, 0, :]
                    vectors.extend(torch.nn.functional.normalize(cls, dim=1).tolist())
                result = json.dumps(vectors, allow_nan=False, separators=(",", ":"))
                output.write(result.encode("utf-8") + b"\n")
                output.flush()


if __name__ == "__main__":
    main()
