"""使用固定版本 BGE 小型中文模型在 CPU 上编码检索向量。"""

from __future__ import annotations

import argparse
import os
from collections.abc import Sequence
from hashlib import file_digest
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import numpy as np


MODEL_ID = "Xenova/bge-small-zh-v1.5"
MODEL_REVISION = "75c43b069aac4d136ba6bc1122f995fedcfd2781"
_MODEL_FILE = "onnx/model_quantized.onnx"
_TOKENIZER_FILE = "tokenizer.json"
_SHA256 = {
    _MODEL_FILE: "15b717c382bcb518ba457b93ea6850ede7f4f1cd8937454aa06972366cd19bcc",
    _TOKENIZER_FILE: "48cea5d44424912a6fd1ea647bf4fe50b55ab8b1e5879c3275f80e339e8fae26",
}
_QUERY_PREFIX = "为这个句子生成表示以用于检索相关文章："
_DIMENSION = 512
_MAX_LENGTH = 512
_BATCH_SIZE = 16


def default_model_dir() -> Path:
    cache = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".cache")
    return cache / "Arbiter" / "m5-bge-small-zh-v1.5"


def _verify_files(model_dir: Path) -> None:
    for relative_path, expected in _SHA256.items():
        file_path = model_dir / relative_path
        with file_path.open("rb") as stream:
            digest = file_digest(stream, "sha256").hexdigest()
        if digest != expected:
            raise ValueError(f"向量模型文件校验失败 {file_path}")


class BGEEncoder:
    """使用 CLS 向量和 L2 归一化，对查询添加 BGE 检索前缀。"""

    def __init__(self, model_dir: Path) -> None:
        import onnxruntime
        from tokenizers import Tokenizer

        _verify_files(model_dir)
        self.artifact_hashes = dict(_SHA256)
        self.runtime_version = onnxruntime.__version__
        self._tokenizer = Tokenizer.from_file(str(model_dir / _TOKENIZER_FILE))
        self._tokenizer.enable_truncation(max_length=_MAX_LENGTH)
        self._tokenizer.enable_padding()
        options = onnxruntime.SessionOptions()
        options.intra_op_num_threads = 2
        self._session = onnxruntime.InferenceSession(
            str(model_dir / _MODEL_FILE),
            sess_options=options,
            providers=["CPUExecutionProvider"],
        )

    def encode(self, texts: Sequence[str], *, query: bool = False) -> np.ndarray:
        import numpy as np

        inputs = [(_QUERY_PREFIX + text if query else text) for text in texts]
        vectors = np.empty((len(inputs), _DIMENSION), dtype=np.float32)
        for start in range(0, len(inputs), _BATCH_SIZE):
            batch = self._tokenizer.encode_batch(inputs[start:start + _BATCH_SIZE])
            feeds = {
                "input_ids": np.array([item.ids for item in batch], dtype=np.int64),
                "attention_mask": np.array([item.attention_mask for item in batch], dtype=np.int64),
                "token_type_ids": np.array([item.type_ids for item in batch], dtype=np.int64),
            }
            (hidden,) = self._session.run(["last_hidden_state"], feeds)
            pooled = hidden[:, 0, :]
            vectors[start:start + len(batch)] = pooled / np.linalg.norm(pooled, axis=1, keepdims=True)
        return vectors


def main() -> int:
    from huggingface_hub import snapshot_download

    parser = argparse.ArgumentParser(description="下载并校验固定版本的 BGE ONNX 模型")
    parser.add_argument("--model-dir", type=Path, default=default_model_dir())
    args = parser.parse_args()
    snapshot_download(
        MODEL_ID, revision=MODEL_REVISION, local_dir=args.model_dir, allow_patterns=list(_SHA256)
    )
    _verify_files(args.model_dir)
    print(args.model_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
