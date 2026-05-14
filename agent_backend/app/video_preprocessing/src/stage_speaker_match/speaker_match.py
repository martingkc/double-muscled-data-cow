import os
import json

import numpy as np
from pymilvus import (
    connections,
    Collection,
    CollectionSchema,
    FieldSchema,
    DataType,
    utility,
)

COLLECTION_NAME = "speaker_register"
EMBEDDING_DIM = int(os.environ.get("SPEAKER_EMBEDDING_DIM", "256"))
MATCH_THRESHOLD = 0.5
# How many individual embeddings to store per new speaker registration.
# More = better cross-session coverage, at the cost of more Milvus space.
MAX_ENROLL_SEGMENTS = int(os.environ.get("SPEAKER_MAX_ENROLL_SEGMENTS", "5"))


def _connect():
    if not connections.has_connection("default"):
        host = os.environ.get("MILVUS_HOST", "localhost")
        port = int(os.environ.get("MILVUS_PORT", "19530"))
        connections.connect(alias="default", host=host, port=port)


def _ensure_collection() -> Collection:
    """Create the speaker_register collection if it doesn't exist, then load it."""
    if not utility.has_collection(COLLECTION_NAME):
        fields = [
            FieldSchema(name="id", dtype=DataType.INT64, is_primary=True, auto_id=True),
            FieldSchema(name="speaker_id", dtype=DataType.VARCHAR, max_length=128),
            FieldSchema(name="embedding", dtype=DataType.FLOAT_VECTOR, dim=EMBEDDING_DIM),
        ]
        schema = CollectionSchema(fields, description="Named speaker voice register")
        col = Collection(name=COLLECTION_NAME, schema=schema)
        col.create_index(
            field_name="embedding",
            index_params={"index_type": "FLAT", "metric_type": "COSINE", "params": {}},
        )
        print(f"Created Milvus collection '{COLLECTION_NAME}'.")
    else:
        col = Collection(COLLECTION_NAME)

    col.load()
    return col


def _normalise(v: np.ndarray) -> np.ndarray:
    norm = np.linalg.norm(v)
    return v / norm if norm > 0 else v


def _match_one(embedding: list, col: Collection) -> tuple[str, float]:
    """Return (speaker_id, cosine_score) for nearest neighbour, or (None, 0.0) if no match."""
    results = col.search(
        data=[embedding],
        anns_field="embedding",
        param={"metric_type": "COSINE", "params": {}},
        limit=1,
        output_fields=["speaker_id"],
    )
    if results and results[0] and results[0][0].score >= MATCH_THRESHOLD:
        hit = results[0][0]
        return hit.entity.get("speaker_id", None), float(hit.score)
    return None, 0.0


def _next_speaker_id(col: Collection) -> str:
    """Return the next auto-incremented speaker_<n> ID."""
    try:
        rows = col.query(expr='speaker_id like "speaker_%"', output_fields=["speaker_id"])
    except Exception:
        rows = []
    max_n = 0
    for r in rows:
        sid = r.get("speaker_id", "")
        if sid.startswith("speaker_"):
            try:
                max_n = max(max_n, int(sid[len("speaker_"):]))
            except ValueError:
                pass
    return f"speaker_{max_n + 1}"


def _register_new_speaker(dur_embs: list[tuple[float, np.ndarray]], col: Collection) -> str:
    """
    Insert up to MAX_ENROLL_SEGMENTS individual embeddings for an unrecognised speaker.
    Picks the longest segments first — longer turns yield more reliable embeddings.
    """
    speaker_id = _next_speaker_id(col)
    top = sorted(dur_embs, key=lambda x: x[0], reverse=True)[:MAX_ENROLL_SEGMENTS]
    rows = [
        {"speaker_id": speaker_id, "embedding": emb.tolist()}
        for _, emb in top
    ]
    col.insert(rows)
    col.flush()
    print(f"  Registered new speaker → {speaker_id} ({len(rows)} embedding(s))")
    return speaker_id


def run(shared_dir: str, video_name: str) -> None:
    video_stem = os.path.splitext(video_name)[0]
    in_path = os.path.join(shared_dir, "diarizationout", video_stem, "segments.json")
    out_dir = os.path.join(shared_dir, "speakermatchout", video_stem)
    os.makedirs(out_dir, exist_ok=True)
    out_path = os.path.join(out_dir, "segments.json")

    if not os.path.isfile(in_path):
        raise RuntimeError(f"Diarization output not found: '{in_path}'")

    with open(in_path) as f:
        segments = json.load(f)

    _connect()
    col = _ensure_collection()

    label_embeddings: dict[str, list[tuple[float, np.ndarray]]] = {}
    for seg in segments:
        label = seg["speaker_label"]
        duration = seg["end"] - seg["start"]
        label_embeddings.setdefault(label, []).append(
            (duration, _normalise(np.array(seg["embedding"], dtype=np.float32)))
        )

    label_to_match: dict[str, tuple[str, float]] = {}
    for label, dur_embs in label_embeddings.items():
        norm_embeddings = [emb for _, emb in dur_embs]
        mean_emb = _normalise(np.mean(norm_embeddings, axis=0))
        matched_id, score = _match_one(mean_emb.tolist(), col)
        if matched_id is None:
            matched_id = _register_new_speaker(dur_embs, col)
        label_to_match[label] = (matched_id, score)
        print(f"  {label} → {matched_id} (score={score:.3f})")

    matched_segments = [
        {
            "speaker_label": seg["speaker_label"],
            "speaker_id": label_to_match[seg["speaker_label"]][0],
            "match_score": label_to_match[seg["speaker_label"]][1],
            "start": seg["start"],
            "end": seg["end"],
        }
        for seg in segments
    ]

    with open(out_path, "w") as f:
        json.dump(matched_segments, f, indent=2)
    print(f"Speaker matches saved → '{out_path}'")

    # Rewrite transcript files replacing pyannote labels with matched speaker IDs
    transcript_dir = os.path.join(shared_dir, "deepspeechout", video_stem)
    if os.path.isdir(transcript_dir):
        for fname in sorted(os.listdir(transcript_dir)):
            if not fname.endswith(".txt"):
                continue
            fpath = os.path.join(transcript_dir, fname)
            with open(fpath) as f:
                content = f.read()
            updated = content
            for label, (matched_id, _) in label_to_match.items():
                updated = updated.replace(f"[{label}]", f"[{matched_id}]")
            if updated != content:
                with open(fpath, "w") as f:
                    f.write(updated)
        print(f"Transcript speaker tags updated in '{transcript_dir}'")
