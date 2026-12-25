import logging
import secrets
import wave
from concurrent.futures import ThreadPoolExecutor, as_completed
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.db.models import F

import providers
from apps.billing import service as billing
from apps.studio import ai
from apps.studio.models import Scene, Video, VideoStatus
from apps.studio.styles import ASPECT_SIZES, style_guide
from providers.media import local_path, public_url, video_dir

from . import assemble

log = logging.getLogger("postlume.worker")
MAX_SFX = 12
STEP_PROGRESS = {
    "planning": (2, 10), "references": (10, 18), "keyframes": (18, 45),
    "voice": (45, 60), "clips": (60, 85), "assembling": (85, 99),
}


def set_progress(video, step, fraction=0.0):
    lo, hi = STEP_PROGRESS[step]
    Video.objects.filter(pk=video.pk).update(status=step, progress=int(lo + (hi - lo) * fraction))


def _story_raw(story):
    return {"title": story.title, "logline": story.logline, "hook": story.hook, "script": story.script,
            "characters": story.characters, "estimatedSeconds": story.estimated_seconds}


class NeedsApproval(Exception):
    """The next step costs more than the user has approved."""


def spend(video, usd):
    """Record provider cost the moment it happens, so limits hold even if the step fails half way."""
    if not usd:
        return
    amount = Decimal(str(round(usd, 4)))
    Video.objects.filter(pk=video.pk).update(cost_usd=F("cost_usd") + amount)
    billing.add_cost(video.charge_key, usd)


def _parallel(items, work, done):
    """Run provider calls side by side. Finished results are always saved; the first error stops the rest."""
    first = None
    with ThreadPoolExecutor(max_workers=max(1, settings.RENDER_PARALLEL)) as pool:
        futures = {pool.submit(work, item): item for item in items}
        for f in as_completed(futures):
            if f.cancelled():
                continue
            try:
                done(futures[f], f.result())
            except Exception as e:
                first = first or e
                for other in futures:
                    other.cancel()
    if first:
        raise first


def planning(video, scene=None):
    """Scenario, then the director's shot list."""
    if video.scenes.exists():
        return 0.0
    story, brief = video.story, video.story.brief
    guide, raw = style_guide(brief.style_preset, brief.custom_style), _story_raw(story)
    brief_raw = {**brief.raw, "aspectRatio": video.aspect_ratio}
    if not video.scenario:
        video.scenario, cost = ai.write_scenario(raw, brief_raw)
        video.save(update_fields=["scenario", "updated_at"])
        spend(video, cost)
    shots, cost = ai.direct_shots(video.scenario, raw, brief_raw, guide)
    with transaction.atomic():
        video.style_guide = guide
        video.save(update_fields=["style_guide", "updated_at"])
        Scene.objects.bulk_create([
            Scene(video=video, idx=i, lines=s["lines"], narration=" ".join(x["text"] for x in s["lines"]),
                  duration_ms=int(s["seconds"] * 1000), shot=s["shot"], camera=s["camera"], characters=s["characters"],
                  image_prompt=s["image"], motion_prompt=s["motion"], sfx_prompt=s["sfx"])
            for i, s in enumerate(shots)
        ])
    return cost


def references(video, scene=None):
    """Character sheets keep characters consistent across scenes. Lite skips them to stay cheap."""
    if video.tier == "lite":
        return 0.0
    refs = dict(video.references or {})
    chars = refs.setdefault("characters", {})
    for other in Video.objects.filter(project=video.project).exclude(pk=video.pk).order_by("-id"):
        for name, ref in ((other.references or {}).get("characters") or {}).items():
            chars.setdefault(name, ref)
    out_dir = video_dir(video.id) / "refs"
    out_dir.mkdir(exist_ok=True)
    cost = 0.0
    main = video.story.characters[:6]
    for i, c in enumerate(main):
        if c["name"] in chars:
            continue
        prompt = (f"{video.style_guide}. Character reference sheet of {c['name']}: {c['visualDescription']}. "
                  "Full body, front view, neutral pose, plain light background, no text.")
        res = providers.image().generate(prompt, 1024, 1024, out_dir / f"char_{i}_{secrets.token_hex(3)}.png")
        chars[c["name"]] = {"url": public_url(res.path), "remote": res.remote_url}
        cost += res.cost_usd
        video.references = refs
        video.save(update_fields=["references", "updated_at"])
        set_progress(video, "references", (i + 1) / max(1, len(main)))
    return cost


def _scenes(video, scene):
    return [scene] if scene else list(video.scenes.all())


def keyframes(video, scene=None):
    w, h = ASPECT_SIZES[video.aspect_ratio]
    chars = (video.references or {}).get("characters", {})
    todo, saved = [s for s in _scenes(video, scene) if not s.keyframe_url], []

    def draw(s):
        refs = [chars[c]["remote"] for c in s.characters if c in chars and chars[c].get("remote")]
        dest = video_dir(video.id) / f"key_{s.idx}_{secrets.token_hex(3)}.png"
        return providers.image().generate(s.image_prompt, w, h, dest, reference_urls=refs)

    def save(s, res):
        s.keyframe_url, s.keyframe_remote_url = public_url(res.path), res.remote_url
        s.save(update_fields=["keyframe_url", "keyframe_remote_url"])
        spend(video, res.cost_usd)
        saved.append(s)
        set_progress(video, "keyframes", len(saved) / len(todo))

    _parallel(todo, draw, save)
    return 0.0


def _animate(video, scenes, model):
    saved = []

    def shoot(s):
        return providers.video().animate(
            local_path(s.keyframe_url), s.keyframe_remote_url, s.motion_prompt, s.duration_ms / 1000, video.tier,
            video_dir(video.id) / f"clip_{s.idx}_{secrets.token_hex(3)}.mp4", model=model or None)

    def save(s, res):
        if res.path:
            s.clip_url, s.clip_model = public_url(res.path), model
            s.save(update_fields=["clip_url", "clip_model"])
        spend(video, res.cost_usd)
        saved.append(s)
        set_progress(video, "clips", len(saved) / len(scenes))

    _parallel(scenes, shoot, save)


def clips(video, scene=None):
    """Paid animation. Runs only within the price the user approved, whatever path led here."""
    if video.tier == "lite":
        return 0.0
    from apps.studio import quotes

    todo = [s for s in quotes.unanimated(video) if scene is None or s.pk == scene.pk]
    if not todo:
        return 0.0
    if video.approved_usd is None:
        raise NeedsApproval
    video.refresh_from_db(fields=["cost_usd"])
    usd = quotes.price(todo, video.model)
    if usd is None or float(video.cost_usd) + usd > float(video.approved_usd) + 0.005:
        raise NeedsApproval
    _animate(video, todo, video.model)
    return 0.0


def testclip(video, scene=None):
    """One approved sample clip; it's reused if the same model animates the rest."""
    _animate(video, [scene], (video.quote or {}).get("testModel") or video.model)
    return 0.0


def cast(video):
    """Voice for each speaker: the character's own, or the next unused one."""
    from apps.studio.styles import VOICES

    known = [v["id"] for v in VOICES]
    voices, narrator = {}, video.voice_id or "af_heart"
    free = [v for v in known if v != narrator]
    for c in video.story.characters:
        pick = c.get("voiceId")
        if pick not in known:
            pick = next((v for v in free if v not in voices.values()), free[0])
        voices[c["name"]] = pick
    return voices, narrator


def _join(parts, dest, gap=0.18):
    """Join the takes of one shot into one file and shift their word timings to match."""
    words, at, frames = [], 0.0, []
    for i, (path, res) in enumerate(parts):
        with wave.open(str(path)) as w:
            params, data = w.getparams(), w.readframes(w.getnframes())
        words += [{**x, "start": round(x["start"] + at, 3), "end": round(x["end"] + at, 3)} for x in res.words]
        frames.append(data)
        at += params.nframes / params.framerate
        if i < len(parts) - 1:
            quiet = int(gap * params.framerate)
            frames.append(b"\x00" * quiet * params.nchannels * params.sampwidth)
            at += quiet / params.framerate
    with wave.open(str(dest), "wb") as w:
        w.setnchannels(params.nchannels)
        w.setsampwidth(params.sampwidth)
        w.setframerate(params.framerate)
        w.writeframes(b"".join(frames))
    return words, at


def _silence(dest, seconds):
    with wave.open(str(dest), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(44100)
        w.writeframes(b"\x00\x00" * int(44100 * seconds))


def voice(video, scene=None):
    """Record every line in its speaker's voice, plus planned sound effects. This sets each shot's real length."""
    todo, saved = [s for s in _scenes(video, scene) if not s.audio_url], []
    spoken = video.story.brief.narration
    voices, narrator = cast(video)

    def record(s):
        base = video_dir(video.id) / f"voice_{s.idx}_{secrets.token_hex(3)}"
        dest, cost = base.with_suffix(".wav"), 0.0
        lines = s.lines or ([{"speaker": "", "text": s.narration}] if s.narration.strip() else [])
        if not lines:
            _silence(dest, s.duration_ms / 1000)
            return dest, [], s.duration_ms, 0.0
        if not spoken:
            from providers.fake import FakeTts

            res = FakeTts().speak(s.narration, "", dest)
            return dest, res.words, s.duration_ms, 0.0
        parts = []
        for i, line in enumerate(lines):
            path = base.with_name(f"{base.name}_{i}.wav")
            res = providers.tts().speak(line["text"], voices.get(line["speaker"], narrator), path)
            parts.append((path, res))
            cost += res.cost_usd
        words, seconds = _join(parts, dest)
        for path, _ in parts:
            path.unlink(missing_ok=True)
        return dest, words, max(2000, int(seconds * 1000) + 250), cost

    def save(s, out):
        path, s.words, s.duration_ms, cost = out
        s.audio_url = public_url(path)
        s.save(update_fields=["audio_url", "words", "duration_ms"])
        spend(video, cost)
        saved.append(s)
        set_progress(video, "voice", len(saved) / len(todo))

    _parallel(todo, record, save)
    _sound_effects(video, scene)
    return 0.0


def _sound_effects(video, scene):
    todo = [s for s in _scenes(video, scene) if s.sfx_prompt and not s.sfx_url][:MAX_SFX]

    def make(s):
        dest = video_dir(video.id) / f"sfx_{s.idx}_{secrets.token_hex(3)}.wav"
        return providers.sfx().generate(s.sfx_prompt, s.duration_ms / 1000, dest)

    def save(s, out):
        s.sfx_url = public_url(out[0])
        s.save(update_fields=["sfx_url"])
        spend(video, out[1])

    try:
        _parallel(todo, make, save)
    except Exception as e:  # a missing sound effect shouldn't fail the video
        log.warning("sound effects failed for video %s: %s", video.pk, e)


def assembling(video, scene=None):
    set_progress(video, "assembling", 0.05)
    if video.tier != "lite":
        video.scenes.filter(clip_url="").update(still=True)
    result = assemble.render(video, on_progress=lambda f: set_progress(video, "assembling", f))
    Video.objects.filter(pk=video.pk).update(
        status=VideoStatus.READY, progress=100, output_url=result["output_url"],
        thumbnail_url=result["thumbnail_url"], duration_ms=result["duration_ms"], error="",
    )
    return 0.0


STEPS = {
    "planning": planning, "references": references, "keyframes": keyframes,
    "voice": voice, "clips": clips, "testclip": testclip, "assembling": assembling,
}
