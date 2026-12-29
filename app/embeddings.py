"""Turn a company's business description into a vector for similarity search."""

import os
from collections.abc import Callable
from pathlib import Path

# Multilingual, because about a quarter of descriptions are in Malay. Measured on this feed,
# the English-only BAAI/bge-small-en-v1.5 rarely matched a Malay description to English ones
# that mean the same thing. Same 384 dimensions, CPU-friendly. See DESIGN.md.
MODEL_NAME = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
DIMENSIONS = 384

Embed = Callable[[str], list[float]]

# fastembed's default cache is the system temp folder, which is wiped on reboot.
CACHE_DIR = os.environ.get("FASTEMBED_CACHE_PATH", str(Path.home() / ".cache" / "fastembed"))


def embedding_text(name: str | None, nature_of_business: str | None, industry: str | None) -> str | None:
    """What we embed for a company: its description, or failing that its industry and name.

    None if we know nothing at all; such a company is stored, just without a vector.
    """
    if nature_of_business:
        return nature_of_business
    fallback = " ".join(part for part in (industry, name) if part)
    return fallback or None


class Embedder:
    """Loads the model once (slow, and downloads it on first use), then embeds one text per call."""

    def __init__(self, model_name: str = MODEL_NAME) -> None:
        from fastembed import TextEmbedding  # imported here so tests with a fake embedder stay fast

        self._model = TextEmbedding(model_name, cache_dir=CACHE_DIR)

    def __call__(self, text: str) -> list[float]:
        (vector,) = self._model.embed([text])
        return vector.tolist()
