
"""CPU reranking for a locally provisioned multilingual mMARCO ONNX model."""

from functools import lru_cache
from pathlib import Path
from threading import Lock

import numpy as np
import onnxruntime as ort
from tokenizers import Tokenizer

_model_lock = Lock()


@lru_cache(maxsize=1)
def _load(model_dir: str) -> tuple[Tokenizer, ort.InferenceSession]:
    path = Path(model_dir)
    tokenizer = Tokenizer.from_file(str(path / "tokenizer.json"))
    tokenizer.enable_padding(pad_id=1, pad_token="<pad>")
    tokenizer.enable_truncation(max_length=384, strategy="only_second")
    options = ort.SessionOptions()
    options.intra_op_num_threads = 4
    options.inter_op_num_threads = 1
    session = ort.InferenceSession(
        str(path / "model_quint8_avx2.onnx"),
        sess_options=options,
        providers=["CPUExecutionProvider"],
    )
    return tokenizer, session


def rank_candidates(query: str, passages: list[str], model_dir: str) -> list[int]:
    """Return passage indices in descending model order."""
    if not passages:
        return []
    with _model_lock:
        tokenizer, session = _load(model_dir)
    encoded = tokenizer.encode_batch([(query, passage) for passage in passages])
    inputs = {
        "input_ids": np.asarray([item.ids for item in encoded], dtype=np.int64),
        "attention_mask": np.asarray([item.attention_mask for item in encoded], dtype=np.int64),
        "token_type_ids": np.asarray([item.type_ids for item in encoded], dtype=np.int64),
    }
    values = session.run(None, {item.name: inputs[item.name] for item in session.get_inputs()})[0].flatten()
    if len(values) != len(passages) or not np.isfinite(values).all():
        raise ValueError("Local reranker returned invalid scores")
    return sorted(range(len(passages)), key=lambda index: -values[index])
