import os
import json

import numpy as np

HF_TOKEN = os.environ.get("HF_TOKEN")
EMBEDDING_DIM = int(os.environ.get("SPEAKER_EMBEDDING_DIM", "512"))

_diarization_pipeline = None
_embedding_inference = None


def _patch_numpy():
    """Restore aliases removed in NumPy 2.0 that pyannote.audio 3.1.x still references."""
    _aliases = {
        "NaN": np.nan,
        "NAN": np.nan,
        "Inf": np.inf,
        "INF": np.inf,
        "Infinity": np.inf,
        "PINF": np.inf,
        "NINF": -np.inf,
        "PZERO": 0.0,
        "NZERO": -0.0,
    }
    for name, value in _aliases.items():
        if not hasattr(np, name):
            setattr(np, name, value)


def _get_diarization_pipeline():
    global _diarization_pipeline
    if _diarization_pipeline is None:
        _patch_numpy()
        import torch
        from pyannote.audio import Pipeline as PyannotePipeline
        print("Loading pyannote/speaker-diarization-3.1 ...")
        _diarization_pipeline = PyannotePipeline.from_pretrained(
            "pyannote/speaker-diarization-3.1",
            use_auth_token=HF_TOKEN,
        )
        device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
        _diarization_pipeline.to(device)
        print(f"Diarization pipeline loaded on {device}.")
    return _diarization_pipeline


def _get_embedding_inference():
    global _embedding_inference
    if _embedding_inference is None:
        import torch
        from pyannote.audio import Model, Inference
        print("Loading pyannote/embedding model ...")
        model = Model.from_pretrained(
            "pyannote/embedding",
            use_auth_token=HF_TOKEN,
        )
        device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
        inference = Inference(model, window="whole")
        inference.to(device)
        _embedding_inference = inference
        print("Embedding model loaded.")
    return _embedding_inference


def _speaker_kwargs() -> dict:
    """
    Build keyword args for the pyannote pipeline call from env vars.

    PYANNOTE_NUM_SPEAKERS   – exact speaker count (overrides min/max)
    PYANNOTE_MIN_SPEAKERS   – lower bound
    PYANNOTE_MAX_SPEAKERS   – upper bound
    PYANNOTE_CLUSTER_THRESHOLD – agglomerative clustering cutoff (default ~0.7053).
                                  raise → fewer speakers, lower → more speakers
    """
    kwargs = {}
    num = os.environ.get("PYANNOTE_NUM_SPEAKERS")
    if num:
        kwargs["num_speakers"] = int(num)
    else:
        mn = os.environ.get("PYANNOTE_MIN_SPEAKERS")
        mx = os.environ.get("PYANNOTE_MAX_SPEAKERS")
        if mn:
            kwargs["min_speakers"] = int(mn)
        if mx:
            kwargs["max_speakers"] = int(mx)
    return kwargs


def diarize(audio_path: str) -> list:
    """
    Run speaker diarization and extract per-segment speaker embeddings.

    Returns a list of dicts:
      {
        "speaker_label": "SPEAKER_00",
        "start": float,   # seconds
        "end": float,     # seconds
        "embedding": list[float]   # EMBEDDING_DIM floats
      }
    """
    pipeline = _get_diarization_pipeline()
    inference = _get_embedding_inference()

    # Override clustering threshold if set — the single most impactful knob
    # for getting the speaker count right when num_speakers is unknown.
    cluster_threshold = 0.72
    if cluster_threshold:
        pipeline.clustering.threshold = float(cluster_threshold)
        print(f"  clustering.threshold overridden → {float(cluster_threshold)}")

    kwargs = _speaker_kwargs()
    if kwargs:
        print(f"  speaker hints: {kwargs}")

    print(f">_ Diarizing: {audio_path}")
    diarization = pipeline(audio_path, **kwargs)

    from pyannote.core import Segment

    audio_file = {"audio": audio_path, "uri": os.path.splitext(os.path.basename(audio_path))[0]}
    segments = []

    for turn, _, speaker in diarization.itertracks(yield_label=True):
        # Skip very short turns — too short for a reliable embedding
        if turn.end - turn.start < 0.5:
            continue
        segment = Segment(turn.start, turn.end)
        try:
            embedding = inference.crop(audio_file, segment)
        except Exception as exc:
            print(f"  WARNING: embedding failed for {speaker} [{turn.start:.2f}-{turn.end:.2f}]: {exc}")
            continue

        emb_list = embedding.squeeze().tolist()
        if isinstance(emb_list, float):
            emb_list = [emb_list]

        segments.append({
            "speaker_label": speaker,
            "start": round(turn.start, 3),
            "end": round(turn.end, 3),
            "embedding": emb_list,
        })
        print(f"  {speaker}: {turn.start:.1f}s – {turn.end:.1f}s")

    print(f"Diarization complete: {len(segments)} segment(s).")
    return segments


def run(shared_dir: str, video_name: str) -> None:
    video_stem = os.path.splitext(video_name)[0]
    audio_path = os.path.join(shared_dir, "ffmpegout0", video_stem, f"{video_stem}.wav")
    out_dir = os.path.join(shared_dir, "diarizationout", video_stem)
    os.makedirs(out_dir, exist_ok=True)
    out_path = os.path.join(out_dir, "segments.json")

    if not os.path.isfile(audio_path):
        raise RuntimeError(f"Full audio not found: '{audio_path}'")

    segments = diarize(audio_path)

    with open(out_path, "w") as f:
        json.dump(segments, f, indent=2)
    print(f"Diarization saved → '{out_path}'")
