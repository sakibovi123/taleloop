"""Real prices for animating a storyboard, worked out from its actual shots before any money is spent."""

import logging

from django.conf import settings

from providers.base import ProviderError

from . import video_models
from .models import ChatMessage

log = logging.getLogger(__name__)
OPTIONS = 5
MARGIN = 1.05  # approved limit = what's spent + the quoted price + 5% for rounding


def turn(project):
    """The user's latest message. Approval must come in a later one than the message that showed the price."""
    return ChatMessage.objects.filter(project=project, role="user").order_by("-id").values_list("id", flat=True).first() or 0


def unanimated(video, model=None):
    """Shots that still need a clip. A clip from a different model than the one chosen is made again."""
    model = video.model if model is None else model
    return [s for s in video.scenes.all()
            if not s.still and (not s.clip_url or (s.clip_model and s.clip_model != model))]


def _clip_price(model, seconds):
    if settings.VIDEO_PROVIDER == "fal":
        from apps.generate import fal_api, shots
        from providers.fal import pick_duration

        info = fal_api.model_info(model)
        want = pick_duration(info, seconds)
        usd, _exact = fal_api.estimate(info, {"duration": shots.duration_value(info, want)} if want else {})
        return usd
    rate = next((m["usdPerSecond"] for m in video_models.catalog() if m["endpoint"] == model), None)
    return None if rate is None else rate * (5 if seconds <= 5.5 else 10)


def price(scenes, model):
    """USD to animate these shots, or None when the price can't be read (then nothing may start)."""
    total = 0.0
    try:
        for s in scenes:
            usd = _clip_price(model, s.duration_ms / 1000) if model else None
            if not usd:
                return None
            total += usd
    except ProviderError as e:
        log.warning("no price for %s: %s", model, e)
        return None
    return round(total, 2)


def limit(project):
    return float((project.series or {}).get("limitUsd") or settings.DEFAULT_SPENDING_LIMIT_USD)


def storyboard_usd(seconds):
    """Rough cost of planning, images and voices for one episode."""
    from .ai import SECONDS_PER_SHOT

    shots = min(45, max(3, round(seconds / SECONDS_PER_SHOT)))
    return round(0.25 + (shots + 3) * settings.COST_ESTIMATES["image_ref"] + 0.1, 2)


def test_scene(video):
    """A short shot with a character in it says the most about a model for the least money."""
    todo = [s for s in video.scenes.all() if not s.still]
    return min(todo, key=lambda s: (not s.characters, s.duration_ms), default=None)


def build(video, extra=""):
    """Price every sensible model for this storyboard, cheapest first."""
    catalog = {m["endpoint"]: m for m in video_models.catalog()}
    ranked = sorted(catalog.values(), key=lambda m: m["usdPerSecond"])
    wanted = [extra, video.model, settings.FAL_VIDEO_MODEL_STANDARD, *[m["endpoint"] for m in ranked[:2]],
              settings.FAL_VIDEO_MODEL_PREMIUM, *[m["endpoint"] for m in ranked[2:]]]
    sample, options = test_scene(video), []
    for endpoint in dict.fromkeys(w for w in wanted if w in catalog):
        if len(options) == OPTIONS:
            break
        usd = price(unanimated(video, endpoint), endpoint)
        if usd is None:
            continue
        m = catalog[endpoint]
        options.append({"model": m["key"], "name": m["name"], "about": m["blurb"], "usd": usd,
                        "testClipUsd": price([sample], endpoint) if sample else None,
                        **({"recommended": True} if endpoint == settings.FAL_VIDEO_MODEL_STANDARD else {})})
    options.sort(key=lambda o: o["usd"])
    old = video.quote or {}
    return {"turn": turn(video.project), "shots": len(unanimated(video)), "options": options,
            "spentUsd": round(float(video.cost_usd), 2), "limitUsd": limit(video.project),
            "testScene": sample.idx + 1 if sample else None,
            **{k: old[k] for k in ("testModel", "testClipScene") if k in old}}
