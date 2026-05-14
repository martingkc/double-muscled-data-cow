import os
import json
import base64
import glob as _glob
from pathlib import Path
from openai import OpenAI

from .tools import get_currentscene, update_speaker_name

_SHARED          = Path(os.environ.get("SHARED_DIR", "/app/shared"))
_TRANSCRIPT_BASE = _SHARED / "deepspeechout"
_KEYFRAME_BASE   = _SHARED / "objectdetectorout"

_LLM_BASE_URL = os.environ.get("LLM_BASE_URL", "http://host.docker.internal:1234/v1")
_LLM_MODEL    = os.environ.get("LLM_MODEL", "gemma-4")

# ---------------------------------------------------------------------------
# OpenAI tool schema exposed to the LLM
# ---------------------------------------------------------------------------

_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "update_speaker_name",
            "description": (
                "Call this when you can infer a speaker's real name from the conversation "
                "(e.g. someone addresses them by name, they introduce themselves, or context "
                "makes it unambiguous). This renames the tag in all transcript files and in "
                "the voice registry so future recordings recognise the same person."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "speaker_tag": {
                        "type": "string",
                        "description": "The current tag exactly as it appears in the transcript, e.g. 'SPEAKER_00' or 'speaker_1'",
                    },
                    "resolved_name": {
                        "type": "string",
                        "description": "The real first name (or full name) of the speaker",
                    },
                },
                "required": ["speaker_tag", "resolved_name"],
            },
        },
    }
]


def _scene_count(name_of_video: str) -> int:
    pattern = str(_TRANSCRIPT_BASE / name_of_video / f"{name_of_video}*.txt")
    return len(_glob.glob(pattern))


def _load_full_transcript(name_of_video: str) -> str:
    """Read all per-scene .txt files in order and join them into one string."""
    pattern = str(_TRANSCRIPT_BASE / name_of_video / f"{name_of_video}_*.txt")
    paths = sorted(_glob.glob(pattern), key=lambda p: int(Path(p).stem.rsplit("_", 1)[-1]))
    parts = []
    for p in paths:
        with open(p, encoding="utf-8") as f:
            text = f.read().strip()
        if text:
            parts.append(text)
    return "\n".join(parts)


class Orchestrator:
    """
    Lightweight meeting-scene analyser.

    Per segment it extracts:
      - scene description (visual, from keyframes)
      - context (what is happening)
      - per-speaker summaries (what each speaker says / does)

    If the LLM can infer a speaker's real name it calls update_speaker_name,
    which rewrites the transcript .txt files and renames the Milvus entry.
    """

    def __init__(self, model: str = _LLM_MODEL):
        print(f"[Orchestrator] model='{model}'  LLM='{_LLM_BASE_URL}'")
        self.model = model
        self.client = OpenAI(base_url=_LLM_BASE_URL, api_key="lm-studio")

    # ------------------------------------------------------------------
    # Low-level chat helpers
    # ------------------------------------------------------------------

    def _build_content(self, prompt: str, image_paths: list[str]) -> list[dict]:
        content: list[dict] = [{"type": "text", "text": prompt}]
        for p in image_paths:
            with open(p, "rb") as f:
                b64 = base64.b64encode(f.read()).decode()
            ext = Path(p).suffix.lstrip(".").lower()
            mime = f"image/{ext}" if ext in ("jpg", "jpeg", "png", "webp", "gif") else "image/jpeg"
            content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
        return content

    def _call_with_tools(
        self,
        prompt: str,
        image_paths: list[str],
        video_name: str,
        speaker_map: dict,
    ) -> tuple[dict, dict]:
        """
        Send the prompt (+ images) to the LLM with the update_speaker_name tool available.
        Runs the tool-call loop until the model returns a final JSON reply.

        Returns (updated_speaker_map, segment_entry).
        """
        messages = [
            {
                "role": "user",
                "content": self._build_content(prompt, image_paths),
            }
        ]

        while True:
            response = self.client.chat.completions.create(
                model=self.model,
                messages=messages,
                tools=_TOOLS,
                tool_choice="auto",
            )
            msg = response.choices[0].message

            # --- tool calls ---
            if msg.tool_calls:
                messages.append(msg)
                for tc in msg.tool_calls:
                    args = json.loads(tc.function.arguments)
                    tag  = args.get("speaker_tag", "")
                    name = args.get("resolved_name", "")
                    print(f"  [tool] update_speaker_name({tag!r} → {name!r})")
                    result_str = update_speaker_name(video_name, tag, name)
                    # Update local map so subsequent scenes benefit immediately
                    if tag and name:
                        speaker_map[tag] = name
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": result_str,
                    })
                continue  # let the model produce its final reply

            # --- final text reply ---
            raw = (msg.content or "").strip()
            print(f"\n[LLM RAW REPLY]\n{raw}\n[END]\n", flush=True)

            # Strip reasoning delimiter used by some models
            if "<channel|>" in raw:
                raw = raw.split("<channel|>", 1)[1].strip()
            # Strip markdown fences
            if raw.startswith("```"):
                raw = raw.split("\n", 1)[1]
                raw = raw.rsplit("```", 1)[0].strip()

            try:
                entry = json.loads(raw)
            except json.JSONDecodeError:
                entry = {"parse_error": True, "_raw": raw}

            return speaker_map, entry

    # ------------------------------------------------------------------
    # Upfront name resolution from the full transcript
    # ------------------------------------------------------------------

    def _resolve_names_from_full_transcript(
        self, video_name: str, full_transcript: str
    ) -> dict[str, str]:
        """
        Send the entire transcript to the LLM once and ask it to call
        update_speaker_name for every speaker whose real name can be inferred.
        Returns the populated speaker_map.
        """
        prompt = f"""You are analysing a transcript from a wearable camera recording.
The transcript contains speaker tags like [SPEAKER_00], [SPEAKER_01], [speaker_1], etc.

FULL TRANSCRIPT:
\"\"\"{full_transcript}\"\"\"

TASK:
Read the entire transcript and identify the real name of every speaker you can.
A name can be inferred when:
  - someone is directly addressed by name ("Hey John, …")
  - someone introduces themselves ("I'm Alice")
  - someone is referred to in the third person and the context makes it clear which tag they map to

For EVERY speaker whose real name you can determine with confidence, call update_speaker_name.
Do NOT guess — only call the tool when the name is clearly stated in the transcript.
After all tool calls, reply with a single JSON object listing what you resolved:

{{
  "resolved": {{
    "SPEAKER_00": "real name or null",
    "SPEAKER_01": "real name or null"
  }}
}}"""

        speaker_map: dict[str, str] = {}
        messages = [{"role": "user", "content": prompt}]

        while True:
            response = self.client.chat.completions.create(
                model=self.model,
                messages=messages,
                tools=_TOOLS,
                tool_choice="auto",
            )
            msg = response.choices[0].message

            if msg.tool_calls:
                messages.append(msg)
                for tc in msg.tool_calls:
                    args = json.loads(tc.function.arguments)
                    tag  = args.get("speaker_tag", "")
                    name = args.get("resolved_name", "")
                    print(f"  [name-resolution] {tag!r} → {name!r}")
                    result_str = update_speaker_name(video_name, tag, name)
                    if tag and name:
                        speaker_map[tag] = name
                    messages.append({"role": "tool", "tool_call_id": tc.id, "content": result_str})
                continue

            # Final reply — parse resolved map from it but we already have speaker_map
            raw = (msg.content or "").strip()
            if raw.startswith("```"):
                raw = raw.split("\n", 1)[1].rsplit("```", 1)[0].strip()
            try:
                data = json.loads(raw)
                for tag, name in data.get("resolved", {}).items():
                    if name and tag not in speaker_map:
                        speaker_map[tag] = name
            except json.JSONDecodeError:
                pass
            return speaker_map

    # ------------------------------------------------------------------
    # Per-scene analysis
    # ------------------------------------------------------------------

    def _analyse_scene(
        self,
        video_name: str,
        scene_number: int,
        transcript: str,
        keyframes: list[str],
        speaker_map: dict,
        context_so_far: str,
    ) -> tuple[dict, dict]:
        """
        Analyse one scene. Returns (updated_speaker_map, segment_entry).

        segment_entry schema:
          {
            "segment_number": int,
            "scene_description": str,   # visual description (from images)
            "context": str,             # what is happening
            "speakers": [
              {"tag": str, "name": str|null, "summary": str}
            ]
          }
        """
        known = (
            "\n".join(f"  {tag} → {name}" for tag, name in speaker_map.items())
            if speaker_map else "  (none resolved yet)"
        )
        frame_note = (
            f"{len(keyframes)} keyframe(s) from this segment are attached."
            if keyframes else "No images available for this segment."
        )

        prompt = f"""You are analysing a segment from a first-person wearable camera recording.

CONTEXT SO FAR:
{context_so_far or '(this is the first segment)'}

KNOWN SPEAKER NAMES:
{known}

SEGMENT {scene_number} TRANSCRIPT:
\"\"\"{transcript}\"\"\"

VISUAL CONTEXT: {frame_note}

INSTRUCTIONS:
1. If you can identify a speaker's real name from the conversation (someone is addressed by name, introduces themselves, or the context makes it clear), call update_speaker_name BEFORE returning your JSON.
2. Return a single JSON object — no markdown fences, no extra text:

{{
  "segment_number": {scene_number},
  "scene_description": "one sentence visual description of the scene (use images; null if no images)",
  "context": "one sentence: what is happening in this segment",
  "speakers": [
    {{
      "tag": "SPEAKER_00",
      "name": "real name if known, otherwise null",
      "summary": "what this speaker says or does in this segment"
    }}
  ]
}}"""

        return self._call_with_tools(prompt, keyframes, video_name, speaker_map)

    # ------------------------------------------------------------------
    # Final aggregation
    # ------------------------------------------------------------------

    def _final_aggregation(self, speaker_map: dict, full_transcript: str) -> str:
        """Ask the model for a brief narrative summary only — everything else is injected directly."""
        known = (
            "\n".join(f"  {tag} → {name}" for tag, name in speaker_map.items())
            if speaker_map else "  (none resolved)"
        )
        prompt = f"""You have analysed a recording. Write a 3-5 sentence narrative summary of what happened.

RESOLVED SPEAKERS:
{known}

FULL TRANSCRIPT:
\"\"\"{full_transcript}\"\"\"

Return ONLY the plain-text summary — no JSON, no markdown."""

        raw = self.client.chat.completions.create(
            model=self.model,
            messages=[{"role": "user", "content": prompt}],
        ).choices[0].message.content or ""
        return raw.strip()

    # ------------------------------------------------------------------
    # Main entry point
    # ------------------------------------------------------------------

    def analyse_video(self, name_of_video: str, output_path: str | None = None) -> dict:
        total_scenes = _scene_count(name_of_video)
        if total_scenes == 0:
            raise ValueError(f"No scenes found for video '{name_of_video}'.")

        evolution_dir = _SHARED / f"{name_of_video}_evolution"
        evolution_dir.mkdir(parents=True, exist_ok=True)

        print(f"[Orchestrator] '{name_of_video}' — {total_scenes} scene(s).")

        # Load the full transcript once — injected directly into output, never reconstructed by model
        full_transcript = _load_full_transcript(name_of_video)

        # Single upfront pass: give the model the entire transcript and let it resolve names
        print("[Orchestrator] Resolving speaker names from full transcript ...")
        speaker_map = self._resolve_names_from_full_transcript(name_of_video, full_transcript)
        print(f"[Orchestrator] Resolved: {speaker_map}")

        context_so_far: str = ""
        segments: list[dict] = []

        for scene_num in range(total_scenes):
            print(f"  → Scene {scene_num}/{total_scenes - 1} ...", end=" ", flush=True)
            try:
                scene = get_currentscene(name_of_video, scene_num)
            except FileNotFoundError as e:
                print(f"SKIP ({e})")
                continue

            speaker_map, entry = self._analyse_scene(
                name_of_video,
                scene_num,
                scene["transcript"],
                scene["keyframes"],
                speaker_map,
                context_so_far,
            )
            context_so_far = entry.get("context", context_so_far)
            segments.append(entry)

            snapshot = {
                "video": name_of_video,
                "segments_processed": scene_num + 1,
                "speaker_map": speaker_map,
                "segments": segments,
            }
            snap_path = evolution_dir / f"segment_{scene_num:04d}.json"
            with open(snap_path, "w", encoding="utf-8") as f:
                json.dump(snapshot, f, indent=2, ensure_ascii=False)
            print("done.")

        print("[Orchestrator] Final aggregation ...")
        brief_summary = self._final_aggregation(speaker_map, full_transcript)

        metadata = {
            "video": name_of_video,
            "total_segments": total_scenes,
            "speaker_map": speaker_map,
            "brief_summary": brief_summary,
            "full_transcript": full_transcript,   # injected directly — not from model
            "segments": segments,
        }

        if output_path is None:
            output_path = str(_SHARED / f"{name_of_video}_metadata.json")
        with open(output_path, "w", encoding="utf-8") as f:
            json.dump(metadata, f, indent=2, ensure_ascii=False)

        print(f"[Orchestrator] Done → {output_path}")
        return metadata


if __name__ == "__main__":
    import sys
    if len(sys.argv) < 2:
        print("Usage: python agent.py <name_of_video>")
        sys.exit(1)
    orch = Orchestrator()
    print(json.dumps(orch.analyse_video(sys.argv[1]), indent=2))
