"""Lumen's skills: plain-language instructions for each stage of making a video. Edit the .md files to change how it works.

storytelling     writes the plan's characters, outline and scripts
scenario         turns a script into scenes with places and actions
content_creator  runs the conversation: asks, plans, prices, waits for approval
director         turns scenes into shots
"""

from functools import lru_cache
from pathlib import Path

NAMES = ("storytelling", "scenario", "content_creator", "director")


@lru_cache
def load(name):
    if name not in NAMES:
        raise ValueError(f"Unknown skill {name!r}")
    return (Path(__file__).parent / f"{name}.md").read_text(encoding="utf-8").strip()
