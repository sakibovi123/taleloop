import math
import time

from django.conf import settings
from django.db import transaction
from django.db.models import Max
from rest_framework.exceptions import PermissionDenied, Throttled, ValidationError

from apps.billing import service as billing
from apps.billing.models import Action
from pipeline import jobs

from . import ai
from .models import Brief, ChatMessage, Project, Story, Video, VideoStatus

ACTIVE = [s for s in VideoStatus.values
          if s not in (VideoStatus.READY, VideoStatus.FAILED, VideoStatus.STORYBOARD)]
RUNNING = [s for s in ACTIVE if s != VideoStatus.WAITING]


def save_story(project, brief, data, source, episode=1, synopsis=""):
    data = data if isinstance(data, dict) else data.model_dump()
    version = (project.stories.aggregate(v=Max("version"))["v"] or 0) + 1
    return Story.objects.create(
        project=project, brief=brief, version=version, episode=episode, synopsis=synopsis or data.get("synopsis", ""),
        title=data["title"][:200], logline=data["logline"], hook=data["hook"], script=data["script"],
        characters=data["characters"], estimated_seconds=int(data.get("estimatedSeconds") or 0), source=source,
    )


def create_brief(project, brief):
    b = Brief.objects.create(
        project=project, style_preset=brief.stylePreset, custom_style=brief.customStyle or "", idea=brief.idea,
        genre=brief.genre, aspect_ratio=brief.aspectRatio, target_seconds=brief.targetSeconds,
        language=brief.language, voice_id=brief.voiceId or "", music_mood=brief.musicMood or "",
        narration=brief.narration, raw=brief.model_dump(),
    )
    project.style_preset = brief.stylePreset
    project.save(update_fields=["style_preset", "updated_at"])
    return b


def latest_stories(project):
    latest = {}
    for s in project.stories.order_by("version"):
        latest[s.episode] = s
    return latest


def check_plan(org, tier, seconds):
    if tier not in billing.CREDITS_PER_10S:
        raise ValidationError({"tier": "Must be lite, standard or premium."})
    if not billing.enabled():
        return
    plan = billing.subscription_for(org).plan_info
    if tier not in plan["tiers"]:
        raise PermissionDenied(f"The {plan['name']} plan doesn't include the {tier} tier.")
    if seconds > plan["max_seconds"]:
        raise PermissionDenied(f"The {plan['name']} plan allows videos up to {plan['max_seconds']} seconds.")


def approve(story):
    if story.status != "approved":
        story.project.stories.filter(episode=story.episode).exclude(pk=story.pk).update(status="draft")
        story.status = "approved"
        story.save(update_fields=["status"])


def render_credits(tier, seconds, model=""):
    """Credits to render `seconds` of video. A picked AI model is priced from its live rate; if it has left the
    catalog since, it's charged like premium so we never undercharge."""
    if model:
        from .video_models import credits_for_key

        return credits_for_key(model, seconds) or billing.video_credits("premium", seconds)
    return billing.video_credits(tier, seconds)


def video_credits(v, seconds=None):
    from .video_models import public_key

    if v.approved_usd is None:  # still a storyboard: animation is charged separately, once approved
        return billing.video_credits("lite", v.story.brief.target_seconds if seconds is None else seconds)
    seconds = v.story.brief.target_seconds if seconds is None else seconds
    return render_credits(v.tier, seconds, public_key(v.model) if v.model else "")


def create_video(org, user, story, tier, aspect=None, voice_id=None, music_mood=None, captions=True, wait=False,
                 key=None, model=None):
    seconds = story.brief.target_seconds
    with transaction.atomic():
        approve(story)
        v = Video.objects.create(
            project=story.project, story=story, created_by=user, tier=tier, aspect_ratio=aspect or story.brief.aspect_ratio,
            model=model["endpoint"] if model else "",
            voice_id=voice_id or story.brief.voice_id or "af_heart",
            music_mood=music_mood or story.brief.music_mood or "none", captions=captions,
            status=VideoStatus.WAITING if wait else VideoStatus.QUEUED,
        )
        key = key or f"{'episode' if wait else 'video'}:{v.id}"
        label = f"Episode {story.episode}, " if wait else ""
        quality = "Still-image" if tier == "lite" else "Storyboard for"
        billing.charge(org, Action.VIDEO_RENDER, billing.video_credits("lite", seconds), key,
                       video_id=v.id, story_id=story.id, note=f"{label}{quality} video, {seconds}s"[:255])
        v.charge_key = key
        v.save(update_fields=["charge_key"])
        if not wait:
            jobs.enqueue(v, "planning", charge_key=key)
    return v


def start_render(org, user, story, tier, **kwargs):
    check_plan(org, tier, story.brief.target_seconds)
    running = Video.objects.filter(project__organization=org, status__in=RUNNING).count()
    if running >= settings.MAX_CONCURRENT_RENDERS_PER_ORG:
        raise Throttled(detail=f"Up to {settings.MAX_CONCURRENT_RENDERS_PER_ORG} renders can run at once.")
    return create_video(org, user, story, tier, **kwargs)


def kick(org_id):
    """Start waiting episode renders while the org has free render slots."""
    with transaction.atomic():
        running = Video.objects.filter(project__organization_id=org_id, status__in=RUNNING).count()
        slots = settings.MAX_CONCURRENT_RENDERS_PER_ORG - running
        if slots <= 0:
            return
        waiting = Video.objects.filter(project__organization_id=org_id, status=VideoStatus.WAITING)
        for v in waiting.order_by("created_at", "id")[:slots]:
            if Video.objects.filter(pk=v.pk, status=VideoStatus.WAITING).update(status=VideoStatus.QUEUED, progress=0):
                jobs.enqueue(v, "planning", charge_key=v.charge_key)


def set_narration(scene, text):
    """New words for a shot; it keeps its speaker when only one person talks in it."""
    speakers = {x["speaker"] for x in scene.lines or []}
    scene.narration, scene.audio_url, scene.words, scene.caption_text = text, "", [], ""
    scene.lines = [{"speaker": speakers.pop() if len(speakers) == 1 else ai.NARRATOR, "text": text}]
    scene.trim_start_ms = scene.trim_end_ms = 0


def approve_animation(org, v, key, usd=None):
    """Start paid animation at a price the user has seen. Every limit is re-checked here."""
    from . import quotes, video_models

    if v.status != VideoStatus.STORYBOARD:
        raise ValidationError({"detail": "This episode has no storyboard waiting for approval."})
    option = next((o for o in (v.quote or {}).get("options", []) if o["model"] == key), None)
    picked = video_models.endpoint(key) if option else None
    if not picked:
        raise ValidationError({"detail": "Get a price for that model first."})
    now = quotes.price(quotes.unanimated(v, picked["endpoint"]), picked["endpoint"])
    quoted = option["usd"] if usd is None else min(float(usd), option["usd"])
    if now is None or now > quoted * 1.02 + 0.01:
        v.quote = quotes.build(v, picked["endpoint"])
        v.save(update_fields=["quote", "updated_at"])
        raise ValidationError({"detail": "The price has changed. Check the new price and approve it again."})
    limit, total = quotes.limit(v.project), float(v.cost_usd) + now
    if total > limit:
        raise ValidationError({"detail": f"This video would cost ${total:.2f} in total, over your ${limit:.2f} spending "
                                         "limit. Pick a cheaper model or raise the limit in the chat."})
    charge_key = f"animate:{v.id}:{time.time_ns()}"
    with transaction.atomic():
        if not Video.objects.filter(pk=v.pk, status=VideoStatus.STORYBOARD).update(
                status=VideoStatus.QUEUED, model=picked["endpoint"], charge_key=charge_key, error="",
                approved_usd=round(float(v.cost_usd) + now * quotes.MARGIN, 4)):
            raise ValidationError({"detail": "This episode is already being animated."})
        billing.charge(org, Action.VIDEO_RENDER, _usd_credits(now), charge_key, video_id=v.id,
                       note=f"Animate episode {v.story.episode} with {picked['name']}"[:255])
        jobs.enqueue(v, "clips", charge_key=charge_key)
    return {"name": picked["name"], "usd": now, "credits": _usd_credits(now) if billing.enabled() else 0}


def _usd_credits(usd):
    return max(1, math.ceil(usd / settings.USD_PER_CREDIT))


def finish_with_stills(v):
    """Finish without paying for more animation: shots without a clip stay still images."""
    if v.status != VideoStatus.STORYBOARD:
        raise ValidationError({"detail": "This episode has no storyboard waiting."})
    with transaction.atomic():
        v.scenes.filter(clip_url="").update(still=True)
        Video.objects.filter(pk=v.pk).update(status=VideoStatus.QUEUED, error="")
        jobs.enqueue(v, "assembling", charge_key=v.charge_key)


def test_clip(org, v, key, scene=None):
    """Animate one shot so the user can judge a model before paying for the whole episode."""
    from . import quotes, video_models

    if v.status != VideoStatus.STORYBOARD:
        raise ValidationError({"detail": "This episode has no storyboard waiting."})
    option = next((o for o in (v.quote or {}).get("options", []) if o["model"] == key), None)
    picked = video_models.endpoint(key) if option else None
    scene = scene or quotes.test_scene(v)
    if not picked or not scene:
        raise ValidationError({"detail": "Get a price for that model first."})
    usd = quotes.price([scene], picked["endpoint"])
    if usd is None:
        raise ValidationError({"detail": "The price for that model isn't available right now."})
    if float(v.cost_usd) + usd > quotes.limit(v.project):
        raise ValidationError({"detail": "A test clip would go over your spending limit."})
    charge_key = f"test:{v.id}:{time.time_ns()}"
    with transaction.atomic():
        v.quote = {**v.quote, "testModel": picked["endpoint"], "testClipScene": scene.idx + 1}
        if not Video.objects.filter(pk=v.pk, status=VideoStatus.STORYBOARD).update(status=VideoStatus.QUEUED,
                                                                                   quote=v.quote):
            raise ValidationError({"detail": "This episode is already being animated."})
        billing.charge(org, Action.VIDEO_RENDER, _usd_credits(usd), charge_key, video_id=v.id, note="Test clip")
        jobs.enqueue(v, "testclip", scene=scene, chain=False, charge_key=charge_key)
    return {"name": picked["name"], "usd": usd, "scene": scene.idx + 1}


def on_storyboard(video_id, test=False, error=""):
    """The render stopped before paid animation: price it from the real shots and ask in the chat."""
    from . import quotes

    v = Video.objects.select_related("project", "story__brief").get(pk=video_id)
    v.quote = quotes.build(v, v.model)
    v.status, v.progress, v.error = VideoStatus.STORYBOARD, 60, ""
    v.save(update_fields=["quote", "status", "progress", "error", "updated_at"])
    kick(v.project.organization_id)
    if not v.project.series:
        return
    n, q = v.story.episode, v.quote
    if test and error:
        intro = f"The test clip for episode {n} didn't work: {error[:160]}."
    elif test:
        intro = f"The test clip is ready: it's shot {q.get('testClipScene')} in episode {n}'s storyboard. Is this the look you want?"
    else:
        intro = (f"Episode {n}'s storyboard is ready: {v.scenes.count()} shots with voices. Look through it on the right "
                 "and tell me what to change.")
    if not q["options"]:
        _say(v.project, f"{intro}\n\nI couldn't read the animation prices just now, so nothing will start. Ask me for the "
                        "price again in a few minutes.", ["Check the price again"])
        return
    rows = "\n".join(f"- **{o['name']}**: ${o['usd']:.2f}{' (recommended)' if o.get('recommended') else ''}"
                     for o in q["options"])
    best = next((o for o in q["options"] if o.get("recommended")), q["options"][0])
    first = [] if test and not error else [f"Make a test clip with {best['name']}"]
    _say(v.project, f"{intro}\n\nNothing more is spent until you approve. Animating all {q['shots']} shots costs:\n{rows}"
                    f"\n\nSo far this episode has cost ${q['spentUsd']:.2f}. Your limit per video is ${q['limitUsd']:.2f}."
                    + (f" A test clip first costs about ${best['testClipUsd']:.2f}." if first and best["testClipUsd"] else ""),
         [*first, f"Animate with {best['name']} for ${best['usd']:.2f}", "Change a shot"])


def reassemble(org, v, from_voice=False):
    key = f"reassemble:{v.id}:{int(time.time() * 1000)}"
    billing.charge(org, Action.VIDEO_REASSEMBLE, billing.REASSEMBLE_CREDITS, key, video_id=v.id, note="Re-assemble")
    with transaction.atomic():
        if from_voice:
            v.scenes.update(audio_url="", words=[])
        Video.objects.filter(pk=v.pk).update(status=VideoStatus.QUEUED, progress=80, error="")
        # A storyboard goes back to waiting for approval; it must not be assembled without its animation.
        waiting = v.status == VideoStatus.STORYBOARD
        step = "voice" if from_voice else "clips" if waiting else "assembling"
        jobs.enqueue(v, step, chain=step != "assembling", charge_key=key)
    v.refresh_from_db()
    return v


def episode_videos(project):
    """Latest video per episode number."""
    latest = {}
    for v in project.videos.select_related("story").order_by("created_at", "id"):
        latest[v.story.episode] = v
    return latest


def _say(project, text, suggestions=None):
    msg = ChatMessage.objects.create(project=project, role="assistant",
                                     content={"text": text, "suggestions": suggestions or []})
    Project.objects.filter(pk=project.pk).update(updated_at=msg.created_at)


def on_render_finished(video_id, charge_key, ok, error=""):
    """Called by the worker when a render chain ends. Starts queued episodes and reports back in the chat."""
    v = Video.objects.select_related("project", "story").filter(pk=video_id).first()
    if not v:
        return
    kick(v.project.organization_id)
    p = v.project
    if not p.series:
        return
    n = v.story.episode
    total = p.series.get("episodeCount") or 1
    if charge_key.startswith("edit:"):
        if ok:
            _say(p, f"Done. Episode {n} is updated with your edits.", ["Download episode", "Make another change"])
        else:
            _say(p, f"I couldn't apply the edits to episode {n}: {error[:200]}. Your credits were refunded.",
                 [f"Retry episode {n}"])
        return
    if not charge_key.startswith(("episode:", "retry:", "animate:")):
        return
    if not ok:
        _say(p, f"Episode {n} failed to render ({error[:160]}). Your credits for it were refunded.",
             [f"Retry episode {n}"])
    latest = episode_videos(p)
    pending = [e for e, x in latest.items() if x.status in ACTIVE or x.status == VideoStatus.STORYBOARD]
    if p.render_mode == "one_by_one" and ok:
        rendered = {e for e, x in latest.items() if x.status == VideoStatus.READY}
        nxt = next((e for e in range(1, total + 1) if e not in latest), None)
        if nxt:
            _say(p, f"Episode {n} is ready. Watch it on the right. Tell me anything you'd like to change, "
                    f"or I can start episode {nxt}.", [f"Start episode {nxt}", "Make the rest all at once"])
        elif len(rendered) == total and not pending:
            _say(p, f"That's the whole series: all {total} episodes are ready. Ask me for any edits.",
                 ["Change the music", "Edit a scene"])
    elif ok and not pending:
        ready = sorted(e for e, x in latest.items() if x.status == VideoStatus.READY)
        failed = sorted(e for e, x in latest.items() if x.status == VideoStatus.FAILED)
        text = f"All done: {len(ready)} of {total} episodes are ready."
        if failed:
            text += f" Episode{'s' if len(failed) > 1 else ''} {', '.join(map(str, failed))} failed and were refunded."
        _say(p, text + " Watch them on the right and tell me any edits, like \"cut scene 2 of episode 1\".",
             ["Change the music", "Edit a scene"])
