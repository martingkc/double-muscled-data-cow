import os
import json
from whisperx.diarize import DiarizationPipeline, assign_word_speakers

import numpy as np

HF_TOKEN = os.environ.get("HF_TOKEN")
WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "base")

_whisperx_model = None
_align_models: dict = {}


# ---------------------------------------------------------------------------
# NumPy 2.0 shim — pyannote 3.1.x still references removed aliases
# ---------------------------------------------------------------------------

def _patch_numpy() -> None:
    _aliases = {
        "NaN": np.nan, "NAN": np.nan,
        "Inf": np.inf, "INF": np.inf, "Infinity": np.inf,
        "PINF": np.inf, "NINF": -np.inf,
        "PZERO": 0.0, "NZERO": -0.0,
    }
    for name, value in _aliases.items():
        if not hasattr(np, name):
            setattr(np, name, value)


# ---------------------------------------------------------------------------
# Lazy-loaded models
# ---------------------------------------------------------------------------

def _get_whisperx_model():
    global _whisperx_model
    if _whisperx_model is None:
        import torch
        import whisperx
        device = "cuda" if torch.cuda.is_available() else "cpu"
        compute_type = "float16" if device == "cuda" else "int8"
        print(f"Loading WhisperX model '{WHISPER_MODEL}' on {device} ({compute_type}) ...")
        _whisperx_model = whisperx.load_model(WHISPER_MODEL, device, compute_type=compute_type)
        print("WhisperX model loaded.")
    return _whisperx_model


def _get_align_model(language_code: str):
    if language_code not in _align_models:
        import torch
        import whisperx
        device = "cuda" if torch.cuda.is_available() else "cpu"
        print(f"Loading alignment model for language '{language_code}' ...")
        model_a, metadata = whisperx.load_align_model(language_code=language_code, device=device)
        _align_models[language_code] = (model_a, metadata)
        print("Alignment model loaded.")
    return _align_models[language_code]


# ---------------------------------------------------------------------------
# Speaker kwargs from env vars (same as diarization stage)
# ---------------------------------------------------------------------------

def _speaker_kwargs() -> dict:
    kwargs: dict = {}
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


# ---------------------------------------------------------------------------
# Embedding extraction (reuses pyannote/embedding, same as diarization stage)
# ---------------------------------------------------------------------------

_embedding_inference = None


def _get_embedding_inference():
    global _embedding_inference
    if _embedding_inference is None:
        _patch_numpy()
        import torch
        from pyannote.audio import Model, Inference
        print("Loading pyannote/embedding model ...")
        # wespeaker ResNet34 trained on VoxCeleb — significantly more robust for
        # cross-session speaker verification than pyannote/embedding (256-dim output)
        _embedding_model_id = os.environ.get(
            "SPEAKER_EMBEDDING_MODEL", "pyannote/wespeaker-voxceleb-resnet34-LM"
        )
        model = Model.from_pretrained(_embedding_model_id, use_auth_token=HF_TOKEN)
        device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
        inference = Inference(model, window="whole")
        inference.to(device)
        _embedding_inference = inference
        print("Embedding model loaded.")
    return _embedding_inference


def _extract_embeddings(audio_path: str, diarize_df) -> list:
    """
    For each speaker turn in diarize_df, extract a 512-dim embedding.

    Uses soundfile to load audio (avoids torchaudio.io.AudioDecoder which is
    absent from the CPU-only torchaudio wheel) and passes waveform tensors
    directly to pyannote Inference instead of using inference.crop().
    """
    import torch
    import soundfile as sf

    inference = _get_embedding_inference()

    # Load the full waveform once — shape (samples, channels)
    data, sample_rate = sf.read(audio_path, dtype="float32", always_2d=True)
    # pyannote expects (channels, samples)
    full_waveform = torch.tensor(data.T)

    segments = []
    for _, row in diarize_df.iterrows():
        start, end, speaker = float(row["start"]), float(row["end"]), str(row["speaker"])
        if end - start < 1.5:
            continue

        start_frame = int(start * sample_rate)
        end_frame = int(end * sample_rate)
        segment_waveform = full_waveform[:, start_frame:end_frame]

        if segment_waveform.shape[1] == 0:
            continue

        try:
            emb = inference({"waveform": segment_waveform, "sample_rate": sample_rate})
            emb_list = emb.squeeze().tolist()
            if isinstance(emb_list, float):
                emb_list = [emb_list]
        except Exception as exc:
            print(f"  WARNING: embedding failed for {speaker} [{start:.2f}-{end:.2f}]: {exc}")
            continue

        segments.append({
            "speaker_label": speaker,
            "start": round(start, 3),
            "end": round(end, 3),
            "embedding": emb_list,
        })
    return segments


# ---------------------------------------------------------------------------
# Scene-level text aggregation
# ---------------------------------------------------------------------------

def _parse_hms(ts: str) -> float:
    h, m, s = ts.split(":")
    return int(h) * 3600 + int(m) * 60 + int(s)


def _words_in_window(words: list, start: float, end: float) -> list:
    return [w for w in words if w.get("start", 0.0) >= start - 0.1 and w.get("end", 0.0) <= end + 0.1]


def _speaker_turns(words: list) -> list[tuple[str, str]]:
    """
    Collapse a word list into consecutive speaker turns.
    Returns [(speaker_label, text), ...].
    """
    turns = []
    current_speaker = None
    current_words = []
    for w in words:
        spk = w.get("speaker", "unknown")
        text = w.get("word", "").strip()
        if spk != current_speaker:
            if current_words:
                turns.append((current_speaker, " ".join(current_words)))
            current_speaker = spk
            current_words = [text] if text else []
        else:
            if text:
                current_words.append(text)
    if current_words:
        turns.append((current_speaker, " ".join(current_words)))
    return turns


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def run(shared_dir: str, video_name: str) -> None:
    _patch_numpy()
    import torch
    import whisperx

    video_stem = os.path.splitext(video_name)[0]
    audio_path = os.path.join(shared_dir, "ffmpegout0", video_stem, f"{video_stem}.wav")
    librosa_txt = os.path.join(shared_dir, "lobrosa_out", video_stem, f"{video_stem}.txt")
    diarization_out_dir = os.path.join(shared_dir, "diarizationout", video_stem)
    deepspeech_out_dir = os.path.join(shared_dir, "deepspeechout", video_stem)

    if not os.path.isfile(audio_path):
        raise RuntimeError(f"Full audio not found: '{audio_path}'")
    if not os.path.isfile(librosa_txt):
        raise RuntimeError(f"Librosa scene file not found: '{librosa_txt}'")

    os.makedirs(diarization_out_dir, exist_ok=True)
    os.makedirs(deepspeech_out_dir, exist_ok=True)

    device = "cuda" if torch.cuda.is_available() else "cpu"

    # 1. Transcribe
    print(f">_ WhisperX transcribing: {audio_path}")
    audio = whisperx.load_audio(audio_path)
    model = _get_whisperx_model()
    result = model.transcribe(audio, batch_size=4 if device == "cuda" else 1)
    language = result.get("language", "en")
    print(f"  Detected language: {language}")

    # 2. Word-level alignment
    print(">_ WhisperX aligning words ...")
    model_a, metadata = _get_align_model(language)
    result = whisperx.align(result["segments"], model_a, metadata, audio, device,
                            return_char_alignments=False)

    # 3. Diarize
    cluster_threshold = 0.75
    speaker_kw = _speaker_kwargs()
    if speaker_kw:
        print(f"  Speaker hints: {speaker_kw}")
    print(">_ WhisperX diarizing ...")
    diarize_pipeline = DiarizationPipeline(token=HF_TOKEN, device=device)
    if cluster_threshold:
        diarize_pipeline.model.clustering.threshold = float(cluster_threshold)
        print(f"  clustering.threshold → {float(cluster_threshold)}")
    diarize_segments = diarize_pipeline(audio_path, **speaker_kw)

    # 4. Assign speakers to words
    result = assign_word_speakers(diarize_segments, result)

    # Flatten all words with speaker labels
    all_words = []
    for seg in result.get("segments", []):
        for w in seg.get("words", []):
            if "speaker" not in w and "speaker" in seg:
                w["speaker"] = seg["speaker"]
            all_words.append(w)

    # 5. Extract speaker embeddings → write diarizationout for speaker_match stage
    print(">_ Extracting speaker embeddings ...")
    embedding_segments = _extract_embeddings(audio_path, diarize_segments)
    with open(os.path.join(diarization_out_dir, "segments.json"), "w") as f:
        json.dump(embedding_segments, f, indent=2)
    print(f"  Diarization segments saved → '{diarization_out_dir}/segments.json'")

    # 6. Write per-scene transcript files (compatible with downstream stages)
    with open(librosa_txt) as f:
        scenes = [line.strip() for line in f if line.strip()]

    for idx, scene in enumerate(scenes):
        parts = scene.split()
        start_s = _parse_hms(parts[0])
        end_s = _parse_hms(parts[1])

        window_words = _words_in_window(all_words, start_s, end_s)
        turns = _speaker_turns(window_words)
        lines = [f"[{spk}]: {txt}" for spk, txt in turns if txt]

        out_path = os.path.join(deepspeech_out_dir, f"{video_stem}_{idx}.txt")
        with open(out_path, "w") as f:
            f.write("\n".join(lines) + ("\n" if lines else ""))

        if lines:
            print(f"  Scene {idx} [{scene}] → {lines[0][:80]}")

    print(f"WhisperX stage complete. Transcripts → '{deepspeech_out_dir}'")
