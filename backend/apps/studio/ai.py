import json
import re

from rest_framework.exceptions import ValidationError

import providers

from . import skills
from .schemas import DirectorReply, ScenePlan, Scenario, SeriesOutline, StoryOut
from .styles import GENRES, MUSIC_MOODS, STYLE_PRESETS, VOICES

BLOCKED_TERMS = [
    "spider-man", "spiderman", "batman", "superman", "mickey mouse", "elsa", "pikachu", "harry potter",
    "darth vader", "iron man", "shrek", "sonic the hedgehog", "mario",
]
SAFETY_RULES = (
    "Safety rules: only original characters, never copyrighted or trademarked characters (a style like 'movie-like' "
    "is fine, a named franchise character is not). No real people in harmful, sexual or defamatory situations. "
    "No sexual content involving minors under any circumstances. Keep violence non-graphic."
)


def moderate(text):
    lowered = text.lower()
    hit = next((t for t in BLOCKED_TERMS if re.search(rf"\b{re.escape(t)}\b", lowered)), None)
    if hit:
        raise ValidationError({
            "error": "moderation",
            "detail": f"'{hit}' is a copyrighted character. Describe an original character instead.",
        })


DIRECTOR_SYSTEM = f"""You are the Postlume director, a friendly creative partner who helps creators plan short story videos.
Collect: style preset, the story idea, genre, target platform/aspect ratio, length in seconds, narration voice and music mood.
Style presets: {json.dumps({k: v["label"] for k, v in STYLE_PRESETS.items()})}
Genres: {", ".join(GENRES)}. Aspect ratios: 9:16 (Reels/Shorts/TikTok), 16:9 (YouTube), 1:1.
Lengths: 15 to 180 seconds. Voices: {json.dumps(VOICES)}. Music moods: {", ".join(MUSIC_MOODS)}.
Ask a short clarifying question only when something important (mainly the idea) is missing; otherwise pick sensible
defaults (9:16, 30 seconds, af_heart, a fitting mood) and propose a complete brief right away.
Whenever you have enough to propose or update the brief, include it in "brief"; otherwise set "brief" to null.
Keep "reply" under 80 words and tell the user they can confirm the brief or ask for changes.
If the user names copyrighted or franchise characters, do not stop or ask them for alternatives: invent original
characters with new names and new designs that only share a broad archetype (e.g. "a reckless fire-wielding young
mage" vs "an ancient, calm warlord"), never the franchise's names, signature outfits, symbols or powers by name.
Propose the full brief with them in "idea" right away and say in one short sentence that you swapped in originals.
The video has narration and background music only; there are no sound effects. If asked for sound effects, say so
briefly and choose a fitting music mood instead (e.g. "epic" for fights).
{SAFETY_RULES}
Respond only with JSON matching the schema."""

CASTING = (
    "Give every character a voiceId that fits their age and gender, a different one for each where possible, from: "
    + json.dumps(VOICES)
)
STORY_SYSTEM = f"""{skills.load("storytelling")}

# This task: write one complete short story video.
The storytelling mode is "storytelling" in the brief. Speaking speed is about 2.6 words per second, so the script length must match the target duration.
Create at most 5 original characters. Each visualDescription must be a precise, reusable visual description
(age, build, hair, clothing, colors, distinctive features) so every scene can draw the same character.
{CASTING}
{SAFETY_RULES}
Respond only with JSON matching the schema."""

SCENARIO_SYSTEM = f"""{skills.load("scenario")}

{SAFETY_RULES}
Respond only with JSON matching the schema."""

SHOTS_SYSTEM = f"""{skills.load("director")}

{SAFETY_RULES}
Respond only with JSON matching the schema."""


def director_reply(project, history, style_preset="", on_text=None):
    messages = [{"role": m.role, "content": m.content.get("text", "")} for m in history]
    system = DIRECTOR_SYSTEM
    if style_preset:
        system += f"\nThe user picked the '{style_preset}' preset in the style picker; use it unless they say otherwise."
    return providers.llm().structured("chat", system, messages, DirectorReply, hint={"stylePreset": style_preset},
                                      on_text=on_text)


def write_story(brief_raw, previous=None, instruction="", on_text=None):
    content = f"Creative brief:\n{json.dumps(brief_raw, indent=2)}"
    if previous:
        content += f"\n\nCurrent story:\n{json.dumps(previous, indent=2)}\n\nRevise it: {instruction}"
    hint = {"brief": brief_raw, "story": previous, "instruction": instruction}
    return providers.llm().structured("story", STORY_SYSTEM, [{"role": "user", "content": content}], StoryOut,
                                      hint=hint, on_text=on_text)


NARRATOR = "NARRATOR"
SPEAKER = re.compile(r"^\s*\**([^\W\d_][\w .'’-]{0,40}?)\**\s*:\s*(.+)$")
MAX_LINE_WORDS = 18
MAX_SHOT_WORDS = 22  # about 8 seconds of speech
SECONDS_PER_SHOT = 4.5
SLOW_CAMERA = re.compile(r"\b(static|locked|still|slow (push|zoom|dolly|pull|pan|tilt)|push[- ]in|none)\b", re.I)


def script_lines(script, characters):
    """Split a script into numbered lines [{"speaker", "text"}], each short enough for one shot."""
    names = {NARRATOR.lower(): NARRATOR}
    for c in characters:
        names.setdefault(c["name"].lower(), c["name"])
        names.setdefault(c["name"].split()[0].lower(), c["name"])
    out = []
    for row in script.splitlines():
        m = SPEAKER.match(row)
        known = names.get(m.group(1).strip().lower()) if m else None
        speaker, text = (known, m.group(2)) if known else (NARRATOR, row)
        chunk = ""
        for sentence in re.findall(r"[^.!?…]+[.!?…]*[\"”’']*\s*", text) or [text]:
            if chunk and len(f"{chunk} {sentence}".split()) > MAX_LINE_WORDS:
                out.append({"speaker": speaker, "text": chunk.strip()})
                chunk = ""
            chunk += sentence
        if chunk.strip():
            out.append({"speaker": speaker, "text": chunk.strip()})
    return out


def write_scenario(story_raw, brief_raw):
    lines = script_lines(story_raw["script"], story_raw["characters"])
    numbered = "\n".join(f"{i}. {x['speaker']}: {x['text']}" for i, x in enumerate(lines, 1))
    content = (f"Title: {story_raw['title']}\nGenre: {brief_raw['genre']}\nTarget length: {brief_raw['targetSeconds']} "
               f"seconds\nCharacters: {json.dumps(story_raw['characters'])}\n\nScript lines:\n{numbered}")
    out, cost = providers.llm().structured("scenes", SCENARIO_SYSTEM, [{"role": "user", "content": content}], Scenario,
                                           hint={"lines": lines, "story": story_raw})
    return {"lines": lines, **out.model_dump()}, cost


def place_lines(count, shots):
    """Which shot speaks each line. The model proposes; this guarantees every line is used once and in order."""
    placed, last = [], 0
    for n in range(1, count + 1):
        last = max(last, next((i for i, s in enumerate(shots) if n in s.lines), last))
        placed.append(last)
    return placed


def shot_problems(shots, characters, seconds, lines=()):
    """Checks that a shot list won't play like a slideshow. Returns notes the director can act on."""
    notes = []
    names = {c["name"] for c in characters}
    slow = [i for i, s in enumerate(shots, 1) if SLOW_CAMERA.search(s.camera)]
    if len(slow) > max(1, len(shots) * 0.4):
        notes.append(f"{len(slow)} of {len(shots)} shots have a static or slow push camera (shots {slow}). Vary them.")
    long = [i for i, s in enumerate(shots, 1) if s.durationSeconds > 8]
    if long:
        notes.append(f"Shots {long} are longer than 8 seconds. Split them.")
    placed = place_lines(len(lines), shots)
    talky = [i + 1 for i in range(len(shots))
             if sum(len(x["text"].split()) for x, at in zip(lines, placed) if at == i) > MAX_SHOT_WORDS]
    if talky:
        notes.append(f"Shots {talky} hold more than {MAX_SHOT_WORDS} spoken words. Spread those lines over more shots.")
    if len(shots) < seconds / 7:
        notes.append(f"Only {len(shots)} shots for {seconds} seconds is too slow. Use about {round(seconds / SECONDS_PER_SHOT)}.")
    weak = [i for i, s in enumerate(shots, 1) if len(s.motionPrompt.split()) < 8]
    if len(weak) > len(shots) * 0.2:
        notes.append(f"Shots {weak} have motion prompts without a clear action. Say who does what and what changes.")
    unknown = sorted({n for s in shots for n in s.characters if n not in names})
    if unknown:
        notes.append(f"Use exact character names; these don't exist: {', '.join(unknown)}.")
    return notes


def direct_shots(scenario, story_raw, brief_raw, guide):
    """The shot list, revised once if it fails the checks. Returns ready-to-save shots with complete image prompts."""
    seconds, lines, chars = brief_raw["targetSeconds"], scenario["lines"], story_raw["characters"]
    target = min(45, max(3, round(seconds / SECONDS_PER_SHOT)))
    numbered = "\n".join(f"{i}. {x['speaker']}: {x['text']}" for i, x in enumerate(lines, 1))
    messages = [{"role": "user", "content": (
        f"Style: {guide}\nFormat: {brief_raw['aspectRatio']}\nTarget length: {seconds} seconds, so about {target} shots "
        f"(never more than 50).\nCharacters: {json.dumps(chars)}\n\nScenario:\n{json.dumps(scenario['scenes'])}\n\n"
        f"Script lines:\n{numbered}")}]
    hint = {"scenario": scenario, "story": story_raw}
    plan, cost = providers.llm().structured("scenes", SHOTS_SYSTEM, messages, ScenePlan, hint=hint)
    notes = shot_problems(plan.scenes, chars, seconds, lines)
    if notes:
        messages += [{"role": "assistant", "content": plan.model_dump_json()},
                     {"role": "user", "content": "Revise the full shot list. Problems:\n- " + "\n- ".join(notes)}]
        better, extra = providers.llm().structured("scenes", SHOTS_SYSTEM, messages, ScenePlan, hint=hint)
        cost += extra
        if len(shot_problems(better.scenes, chars, seconds, lines)) <= len(notes):
            plan = better
    looks = {c["name"]: c["visualDescription"] for c in chars}
    placed, shots = place_lines(len(lines), plan.scenes), []
    for i, s in enumerate(plan.scenes):
        present = [n for n in s.characters if n in looks]
        who = " ".join(f"{n}: {looks[n]}." for n in present)
        shots.append({
            "lines": [lines[n] for n, at in enumerate(placed) if at == i], "seconds": s.durationSeconds, "shot": s.shot,
            "camera": s.camera[:120], "characters": present, "sfx": s.soundEffect.strip()[:300],
            "image": " ".join(x for x in [f"{guide}." if guide else "", who, s.imagePrompt.strip(), "No text."] if x),
            "motion": f"{s.motionPrompt.strip()} Camera: {s.camera.strip()}.",
        })
    return shots, cost


SERIES_SYSTEM = f"""{skills.load("storytelling")}

# This task: act as showrunner and plan an episodic short-video series. Plan only; don't write scripts yet.
Plan exactly the requested number of episodes. Each episode is a complete short video with its own hook and a
cliffhanger or payoff that makes viewers want the next one; together they form one arc with a real ending.
Create at most 6 original characters (people or creatures only, never places or objects) shared by every episode.
Each visualDescription must be precise and reusable
(age, build, hair, clothing, colors, distinctive features) so every episode draws the same character.
{CASTING}
Each synopsis is 2 to 4 sentences describing what happens in that episode. Episode titles are short and evocative,
without the word "Episode" or a number.
{SAFETY_RULES}
Respond only with JSON matching the schema."""

EPISODE_SYSTEM = f"""{skills.load("storytelling")}

# This task: write the script for one episode of a series. End on a cliffhanger, or the payoff if it's the last episode.
Speaking speed is about 2.6 words per second. The script MUST be within 10% of the target word count; a longer
script won't fit the episode. Use the series characters exactly as given (same names, visualDescription and voiceId); do not invent new main characters.
{SAFETY_RULES}
Respond only with JSON matching the schema."""


def series_outline(brief_raw, series, on_text=None):
    content = (f"Creative brief:\n{json.dumps(brief_raw, indent=2)}\n\nSeries title idea: {series.get('title', '')}\n"
               f"Episodes: {series['episodeCount']}, each about {series['episodeSeconds']} seconds.\n"
               f"Premise: {series.get('premise') or brief_raw['idea']}")
    hint = {"brief": brief_raw, "series": series}
    return providers.llm().structured("story", SERIES_SYSTEM, [{"role": "user", "content": content}], SeriesOutline,
                                      hint=hint, on_text=on_text)


def write_episode(brief_raw, outline, number, previous=None, instruction=""):
    ep = outline["episodes"][number - 1]
    content = (
        f"Series: {outline['title']} - {outline['logline']}\nCharacters: {json.dumps(outline['characters'])}\n"
        f"Episode outlines: {json.dumps(outline['episodes'])}\n\nWrite episode {number} of {len(outline['episodes'])}: "
        f"{ep['title']} - {ep['synopsis']}\nStorytelling mode: {brief_raw.get('storytelling', 'narrator')}. Style: {brief_raw['stylePreset']}, genre: {brief_raw['genre']}, "
        f"target length: {brief_raw['targetSeconds']} seconds, so about {int(brief_raw['targetSeconds'] * 2.6)} words."
    )
    if previous:
        content += f"\n\nCurrent draft:\n{json.dumps(previous, indent=2)}\n\nRevise it: {instruction}"
    hint = {"brief": {**brief_raw, "idea": f"{ep['title']}: {ep['synopsis']}"}, "story": previous,
            "instruction": instruction, "episode": number, "characters": outline["characters"]}
    return providers.llm().structured("story", EPISODE_SYSTEM, [{"role": "user", "content": content}], StoryOut,
                                      hint=hint)
