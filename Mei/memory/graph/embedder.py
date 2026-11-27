import os
from sentence_transformers import SentenceTransformer
from ...core.config import get_config
from typing import Optional

_model = None
_load_error: Optional[str] = None

def get_embedder() -> SentenceTransformer:
    global _model, _load_error
    if _model is None:
        if _load_error is not None:
            # Don't retry (and re-print) a failed load on every call.
            raise RuntimeError(_load_error)
        name = get_config().kuzu.embedding_model
        # Mei is fully local: load only from the local Hugging Face cache. Without
        # this, every cold start contacted huggingface.co (the 2026-10-25 "embedder
        # hang" was that call). sentence-transformers passes local_files_only to the
        # config, model and tokenizer loads, so no process-wide offline variables are
        # needed (those would also leak into every program Mei launches).
        allow_download = os.environ.get("MEI_ALLOW_MODEL_DOWNLOAD") == "1"
        try:
            _model = SentenceTransformer(name, device="cpu", local_files_only=not allow_download)
        except Exception as e:
            _load_error = (f"could not load embedding model '{name}' from the local cache "
                           f"({type(e).__name__}: {e}). To download it once, run Mei with "
                           f"MEI_ALLOW_MODEL_DOWNLOAD=1 set.")
            print(f"[Embedder] {_load_error}")
            raise
    return _model

def embed(text: str)-> list:
    """Returns a 384 dim normalized float list. Never raises."""
    try:
        return get_embedder().encode(text, normalize_embeddings=True).tolist()
    except Exception as e:
        if _load_error is None:
            print(f"[Embedder] Failed: {e}")
        return [0.0]*384

    

