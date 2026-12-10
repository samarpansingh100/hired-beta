"""Optional local neural semantic ranker for resume-to-role/job relevance.

The model is a pretrained sentence-transformer bi-encoder. It produces dense
embeddings; cosine similarity is a relevance signal, never a hiring probability.
Model weights are fetched only by the explicit ``--download`` setup command.
"""

import argparse
import os
from pathlib import Path
import re
import threading

MODEL_ID = "sentence-transformers/all-MiniLM-L6-v2"
MODEL_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "Hired" / "models" / "all-MiniLM-L6-v2"
_MODEL = None
_MODEL_LOCK = threading.Lock()


def resume_profile(info):
    """Build a bounded, PII-free text profile from structured evidence."""
    sections = []
    if info.skills.skills:
        sections.append("Skills: " + ", ".join(info.skills.skills[:100]))
    if info.projects:
        sections.append("Projects: " + ". ".join(info.projects[:20]))
    if info.work_experience:
        entries = []
        for item in info.work_experience[:15]:
            entries.append(" ".join(filter(None, [item.title, *item.description[:8]])))
        sections.append("Experience: " + ". ".join(entries))
    if info.education:
        sections.append("Education: " + ". ".join(
            " ".join(filter(None, [item.degree, item.field_of_study]))
            for item in info.education[:8]
        ))
    if info.certifications:
        sections.append("Certifications: " + ", ".join(info.certifications[:20]))
    return "\n".join(sections)[:12000]


def _chunks(text, max_chars=850, max_chunks=10):
    text = re.sub(r"\s+", " ", str(text)).strip()
    if not text:
        return [""]
    parts = re.split(r"(?<=[.!?])\s+|\s*\|\s*", text)
    chunks = []
    current = ""
    for part in parts:
        while len(part) > max_chars:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(part[:max_chars])
            part = part[max_chars:]
        if current and len(current) + len(part) + 1 > max_chars:
            chunks.append(current)
            current = part
        else:
            current = (current + " " + part).strip()
    if current:
        chunks.append(current)
    return chunks[:max_chunks] or [""]


class LocalSemanticRanker:
    """CPU-only local neural embedding model with bounded chunking."""

    def __init__(self, model):
        self.model = model

    def similarities(self, query, candidates):
        """Return cosine similarities between a query profile and candidate texts."""
        if not query.strip() or not candidates:
            return [0.0] * len(candidates)
        groups = [_chunks(query)] + [_chunks(candidate) for candidate in candidates]
        flat = [chunk for group in groups for chunk in group]
        vectors = self.model.encode(
            flat,
            batch_size=16,
            show_progress_bar=False,
            convert_to_numpy=True,
            normalize_embeddings=True,
        )
        import numpy as np

        means = []
        offset = 0
        for group in groups:
            vector = np.asarray(vectors[offset:offset + len(group)], dtype=np.float32).mean(axis=0)
            norm = float(np.linalg.norm(vector))
            means.append(vector / norm if norm else vector)
            offset += len(group)
        return [float(np.dot(means[0], vector)) for vector in means[1:]]


def get_ranker(wait=True):
    """Return the ready local model; optionally wait for its first load."""
    global _MODEL
    if not MODEL_DIR.is_dir():
        return None
    if not wait:
        return _MODEL
    with _MODEL_LOCK:
        if _MODEL is not None:
            return _MODEL
        try:
            from sentence_transformers import SentenceTransformer

            model = SentenceTransformer(str(MODEL_DIR), device="cpu", local_files_only=True)
            _MODEL = LocalSemanticRanker(model)
            return _MODEL
        except Exception:
            return None


def download_model():
    """Explicit one-time model download; never receives resume data."""
    from sentence_transformers import SentenceTransformer

    MODEL_DIR.parent.mkdir(parents=True, exist_ok=True)
    model = SentenceTransformer(MODEL_ID, device="cpu", trust_remote_code=False)
    model.save(str(MODEL_DIR))
    return MODEL_DIR


def main():
    parser = argparse.ArgumentParser(description="Prepare H!red's optional local semantic model")
    parser.add_argument("--download", action="store_true", help="Download model weights to the local H!red model folder")
    args = parser.parse_args()
    if not args.download:
        parser.error("Use --download to explicitly fetch the model weights.")
    print(f"Downloading {MODEL_ID} to {MODEL_DIR}. Resume files are not used by this command.")
    print(f"Model installed at {download_model()}")


if __name__ == "__main__":
    main()
