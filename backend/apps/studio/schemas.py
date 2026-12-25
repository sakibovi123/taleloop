from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator

StylePreset = Literal["animated_3d", "cartoon", "anime_2d", "anime_action", "cinematic", "storybook", "comic", "documentary", "custom"]


class CreativeBrief(BaseModel):
    stylePreset: StylePreset
    customStyle: Optional[str] = Field(default=None, max_length=500)
    idea: str = Field(min_length=3, max_length=2000)
    genre: str
    aspectRatio: Literal["9:16", "16:9", "1:1"]
    targetSeconds: int = Field(ge=15, le=180)
    language: str = "en"
    narration: bool = True
    storytelling: Literal["narrator", "dialogue", "mixed"] = "narrator"
    voiceId: Optional[str] = None
    musicMood: Optional[str] = None


class DirectorReply(BaseModel):
    reply: str
    brief: Optional[CreativeBrief] = None


class Character(BaseModel):
    name: str
    role: str
    visualDescription: str
    voiceId: Optional[str] = None


class StoryOut(BaseModel):
    title: str
    logline: str
    hook: str
    characters: list[Character] = Field(max_length=5)
    script: str
    estimatedSeconds: int


class ScenarioScene(BaseModel):
    location: str
    timeOfDay: str
    characters: list[str]
    action: str
    emotion: str
    lines: list[int]


class Scenario(BaseModel):
    scenes: list[ScenarioScene] = Field(min_length=1, max_length=20)


class ScenePlanItem(BaseModel):
    lines: list[int]
    durationSeconds: float = Field(ge=2, le=10)
    shot: str
    camera: str
    characters: list[str]
    imagePrompt: str
    motionPrompt: str
    soundEffect: str = ""

    @field_validator("durationSeconds", mode="before")
    @classmethod
    def _clamp(cls, v):
        """Only an estimate (the voiceover sets the real length), so being slightly off mustn't reject the plan."""
        return min(10, max(2, v)) if isinstance(v, (int, float)) else v


class ScenePlan(BaseModel):
    scenes: list[ScenePlanItem] = Field(min_length=2, max_length=50)


class EpisodeOutline(BaseModel):
    title: str
    synopsis: str


class SeriesOutline(BaseModel):
    title: str
    logline: str
    characters: list[Character] = Field(max_length=6)
    episodes: list[EpisodeOutline] = Field(min_length=1, max_length=20)
