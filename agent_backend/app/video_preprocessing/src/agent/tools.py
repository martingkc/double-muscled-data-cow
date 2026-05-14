import os
import glob

# Inside Docker the shared volume is mounted at /app/shared.
# On the host (development) it lives at ../local-shared relative to this file.
_SHARED = os.environ.get(
    "SHARED_DIR",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "local-shared"),
)
_BASE            = _SHARED
_TRANSCRIPT_BASE = os.path.join(_BASE, "deepspeechout")
_KEYFRAME_BASE   = os.path.join(_BASE, "objectdetectorout")


<<<<<<< HEAD
def update_speaker_name(video_name: str, speaker_tag: str, resolved_name: str) -> str:
    """
    Replace every occurrence of [speaker_tag] with [resolved_name] in all
    transcript .txt files for the video, and rename the entry in the Milvus
    speaker_register collection so future videos recognise the same voice.

    Returns a short status string for the LLM tool-result message.
    """
    # 1. Rewrite .txt files
    transcript_dir = os.path.join(_TRANSCRIPT_BASE, video_name)
    updated_files = 0
    if os.path.isdir(transcript_dir):
        for fname in sorted(os.listdir(transcript_dir)):
            if not fname.endswith(".txt"):
                continue
            fpath = os.path.join(transcript_dir, fname)
            with open(fpath, encoding="utf-8") as f:
                content = f.read()
            new_content = content.replace(f"[{speaker_tag}]", f"[{resolved_name}]")
            if new_content != content:
                with open(fpath, "w", encoding="utf-8") as f:
                    f.write(new_content)
                updated_files += 1

    # 2. Rename in Milvus speaker_register
    milvus_ok = _rename_in_registry(speaker_tag, resolved_name)

    return (
        f"Updated {updated_files} transcript file(s). "
        f"Milvus registry {'updated' if milvus_ok else 'update skipped (not available)'}."
    )


def _rename_in_registry(old_id: str, new_id: str) -> bool:
    """Rename a speaker entry in the Milvus speaker_register collection."""
    try:
        from pymilvus import connections, Collection, utility
        if not connections.has_connection("default"):
            connections.connect(
                alias="default",
                host=os.environ.get("MILVUS_HOST", "localhost"),
                port=int(os.environ.get("MILVUS_PORT", "19530")),
            )
        if not utility.has_collection("speaker_register"):
            return False
        col = Collection("speaker_register")
        col.load()
        rows = col.query(expr=f'speaker_id == "{old_id}"', output_fields=["id", "embedding"])
        if not rows:
            return False
        pk = rows[0]["id"]
        embedding = rows[0]["embedding"]
        col.delete(f"id == {pk}")
        col.insert([{"speaker_id": new_id, "embedding": embedding}])
        col.flush()
        return True
    except Exception as exc:
        print(f"WARNING: Milvus rename failed: {exc}")
        return False


=======
>>>>>>> 680aada54f6f435510fc78ce21ce42f01e909143
def get_current_scene_transcript(name_of_video: str, scene_number: int) -> str:
    """Return the transcript text for the given video and scene number.

    File layout: local-shared/deepspeechout/<name_of_video>/<name_of_video>_<scene_number>.txt
    Returns the transcript string, or raises FileNotFoundError if missing.
    """
    path = os.path.join(
        _TRANSCRIPT_BASE,
        name_of_video,
        f"{name_of_video}_{scene_number}.txt",
    )
    if not os.path.isfile(path):
        raise FileNotFoundError(f"Transcript not found: {path}")
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def get_current_scene_keyframes(name_of_video: str, scene_number: int) -> list[str]:
    """Return a sorted list of absolute paths to keyframe JPGs for the given scene.

    File layout: local-shared/objectdetectorout/<name_of_video>/<name_of_video>_<scene_number>/frame-XXXX.jpg
    Returns a list of file paths (may be empty if no frames exist yet).
    """
    scene_dir = os.path.join(
        _KEYFRAME_BASE,
        name_of_video,
        f"{name_of_video}_{scene_number}",
    )
    if not os.path.isdir(scene_dir):
        raise FileNotFoundError(f"Keyframe directory not found: {scene_dir}")
    frames = sorted(glob.glob(os.path.join(scene_dir, "*.jpg")))
    return frames


def get_currentscene(name_of_video: str, scene_number: int) -> dict:
    """Return both the transcript and keyframe paths for the given scene.

    Returns a dict:
    {
        "transcript": <str>,          # full transcript text
        "keyframes":  [<str>, ...],   # sorted list of absolute keyframe JPG paths
    }
    Raises FileNotFoundError if either resource is missing.
    """
    return {
        "transcript": get_current_scene_transcript(name_of_video, scene_number),
        "keyframes":  get_current_scene_keyframes(name_of_video, scene_number),
    }

