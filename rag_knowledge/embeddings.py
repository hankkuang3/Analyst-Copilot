import hashlib
import re

import numpy as np

EMBEDDING_DIMENSION = 768
_TOKEN_PATTERN = re.compile(r"[a-zA-Z0-9_]+|[\u4e00-\u9fff]+")


def _tokens(text: str) -> list[str]:
    tokens: list[str] = []
    for match in _TOKEN_PATTERN.findall(text.lower()):
        if match.isascii():
            tokens.append(match)
        elif len(match) == 1:
            tokens.append(match)
        else:
            tokens.extend(match[index : index + 2] for index in range(len(match) - 1))
    return tokens


def embed_text(text: str) -> list[float]:
    """Create a deterministic, local feature-hashing embedding for prototype use."""
    vector = np.zeros(EMBEDDING_DIMENSION, dtype=np.float32)
    for token in _tokens(text):
        digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
        value = int.from_bytes(digest, byteorder="big")
        index = value % EMBEDDING_DIMENSION
        vector[index] += 1.0 if value & (1 << 8) else -1.0

    norm = float(np.linalg.norm(vector))
    if norm:
        vector /= norm
    return vector.tolist()


def embed_texts(texts: list[str]) -> list[list[float]]:
    return [embed_text(text) for text in texts]
