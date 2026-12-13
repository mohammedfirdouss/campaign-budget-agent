"""Creative inspection: one structured, timestamped description per media file.

Videos are sampled with ffmpeg (2 fps for the first 6 s, where openings are
judged, then 1 fps) and sent as labelled frames; images are sent whole.
Descriptions are cached through llm.call_json, so each asset is described
once and reused by every case that references it. Audio is not analysed
(the API takes no audio); on-screen text is.
"""
from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path

from . import llm
from .llm import S, I, N, arr, nullable, obj

from . import paths

SYSTEM = (
    "You catalogue advertising creatives for a media-buying team. Describe only what is visible. "
    "Be literal and specific: name products, colours, people, actions, camera angle (front-on, side-on, "
    "overhead), setting, and every piece of on-screen text verbatim. Give video times in seconds from the "
    "start of the file and image positions as percent of height from the top. Do not guess at audio."
)

VIDEO_SCHEMA = obj({
    "summary": S,
    "duration_s": N,
    "scenes": arr(obj({
        "start_s": N, "end_s": N, "visual": S, "camera_angle": S, "people": S,
        "product_visible": S, "on_screen_text": S,
    })),
    "key_moments": arr(obj({"t_s": N, "what": S})),
    "cta_or_app_ui_shown": S,
})

IMAGE_SCHEMA = obj({
    "summary": S,
    "regions": arr(obj({"from_top_pct": I, "to_top_pct": I, "contents": S})),
    "on_screen_text": arr(obj({"text": S, "from_top_pct": I})),
    "product_visible": S,
    "people": S,
    "setting": S,
    "layout_notes": S,
})


def _duration(p: Path) -> float:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(p)],
                         capture_output=True, text=True, check=True).stdout.strip()
    return float(out)


def _frames(p: Path, tmp: Path) -> list[tuple[float, Path]]:
    dur = _duration(p)
    times, t = [], 0.0
    while t < dur - 0.05:
        times.append(round(t, 2))
        t += 0.5 if t < 6 else 1.0
    out = []
    for i, ts in enumerate(times):
        f = tmp / f"f{i:03d}.jpg"
        subprocess.run(["ffmpeg", "-v", "error", "-ss", str(ts), "-i", str(p), "-frames:v", "1",
                        "-vf", "scale=448:-2", "-q:v", "5", str(f), "-y"], check=True)
        if f.exists():
            out.append((ts, f))
    return out


def describe(media_path: str, offline: bool = False) -> dict | None:
    """media_path is relative to dataset/ (as stored in ads.media_path)."""
    if not media_path:
        return None
    p = paths.dataset() / media_path
    if not p.exists():
        return {"missing": True, "media_path": media_path}
    if p.suffix.lower() == ".mp4":
        with tempfile.TemporaryDirectory() as td:
            frames = _frames(p, Path(td))
            content = [{"type": "text", "text": f"Video file {p.name}, duration {_duration(p):.2f} s. "
                                                f"{len(frames)} frames follow, each labelled with its time."}]
            for ts, f in frames:
                content.append({"type": "text", "text": f"t={ts:.1f}s"})
                content.append(llm.image_block(f, "image/jpeg"))
            content.append({"type": "text", "text": "Describe this video creative as structured JSON. Scenes must "
                                                    "tile the whole duration with accurate start/end seconds."})
            d = llm.call_json("media_describe", SYSTEM, content, VIDEO_SCHEMA, effort="high",
                              case_id=media_path, offline=offline)
        d["kind"] = "video"
    else:
        content = [llm.image_block(p), {"type": "text", "text": f"Image file {p.name}. Describe this image "
                                                                 "creative as structured JSON."}]
        d = llm.call_json("media_describe", SYSTEM, content, IMAGE_SCHEMA, effort="high",
                          case_id=media_path, offline=offline)
        d["kind"] = "image"
    d["media_path"] = media_path
    return d


def compact(d: dict | None, window_ms: tuple[int, int] | None = None) -> str:
    """Short text rendering for prompts. With a window, marks scenes that played."""
    if d is None:
        return "No attached media (text-only ad)."
    if d.get("missing"):
        return f"Media file {d['media_path']} is missing."
    if d["kind"] == "image":
        regs = "; ".join(f"{r['from_top_pct']}-{r['to_top_pct']}% from top: {r['contents']}" for r in d["regions"])
        txt = "; ".join(f"\"{t['text']}\" at {t['from_top_pct']}%" for t in d["on_screen_text"]) or "none"
        return (f"IMAGE {d['media_path']}: {d['summary']} | product: {d['product_visible']} | people: {d['people']} "
                f"| setting: {d['setting']} | regions: {regs} | text: {txt} | layout: {d['layout_notes']}")
    lines = [f"VIDEO {d['media_path']} ({d['duration_s']:.1f}s): {d['summary']}"]
    for sc in d["scenes"]:
        tag = ""
        if window_ms:
            a, b = window_ms[0] / 1000, window_ms[1] / 1000
            tag = " [PLAYED]" if sc["end_s"] > a and sc["start_s"] < b else " [not played]"
        lines.append(f"  {sc['start_s']:.1f}-{sc['end_s']:.1f}s{tag}: {sc['visual']} | angle: {sc['camera_angle']} "
                     f"| people: {sc['people']} | product: {sc['product_visible']} | text: {sc['on_screen_text']}")
    if d.get("key_moments"):
        lines.append("  key moments: " + "; ".join(f"{m['t_s']:.1f}s {m['what']}" for m in d["key_moments"]))
    lines.append(f"  CTA/app UI: {d['cta_or_app_ui_shown']}")
    return "\n".join(lines)


def all_media_paths(store) -> list[str]:
    return sorted({a["media_path"] for a in store.ads.values() if a["media_path"]})


if __name__ == "__main__":
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    print(json.dumps(describe(sys.argv[1]), indent=1))
