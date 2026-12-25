import shutil
import tempfile
from decimal import Decimal
from pathlib import Path
from unittest import mock

from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings
from rest_framework.test import APIClient

from apps.studio import ai, quotes, services, skills
from apps.studio.models import Scene, Video
from apps.studio.schemas import ScenePlanItem
from pipeline import jobs, steps
from providers.base import VideoResult
from providers.fake import FakeVideo
from providers.media import media_duration, run_ffmpeg

TMP_MEDIA = tempfile.mkdtemp(prefix="postlume-skills-test-")
CHARS = [{"name": "Mira Vale", "role": "hero", "visualDescription": "red coat", "voiceId": "af_sky"},
         {"name": "Pip", "role": "friend", "visualDescription": "blue creature"}]


def shot(**kw):
    return ScenePlanItem(**{"lines": [], "durationSeconds": 4, "shot": "", "camera": "handheld", "characters": [],
                            "imagePrompt": "x", "motionPrompt": "Mira runs up the stairs and throws the door open", **kw})


class SkillUnitTests(SimpleTestCase):
    def test_every_skill_reaches_its_prompt(self):
        from apps.studio.agent import system_prompt

        for name, prompt in (("storytelling", ai.EPISODE_SYSTEM), ("storytelling", ai.STORY_SYSTEM),
                             ("scenario", ai.SCENARIO_SYSTEM), ("director", ai.SHOTS_SYSTEM),
                             ("content_creator", system_prompt())):
            self.assertIn(skills.load(name), prompt)
        for on in (True, False):
            with override_settings(CREDITS_ENABLED=on):
                self.assertNotIn("<<", system_prompt())

    def test_script_becomes_speaker_lines_without_losing_words(self):
        script = ("NARRATOR: Night fell.\nMIRA: Who's there? Show yourself!\n**Pip**: Only me.\nTime: it was late.\n"
                  + "One two three four five six seven eight nine ten. Eleven twelve thirteen fourteen fifteen sixteen "
                    "seventeen eighteen nineteen twenty.")
        lines = ai.script_lines(script, CHARS)
        self.assertEqual([x["speaker"] for x in lines], ["NARRATOR", "Mira Vale", "Pip", *["NARRATOR"] * 3])
        self.assertEqual(lines[3]["text"], "Time: it was late.")
        self.assertTrue(all(len(x["text"].split()) <= ai.MAX_LINE_WORDS for x in lines))

    def test_every_line_is_placed_once_in_order(self):
        # The model skipped line 2, repeated 1 and put 4 before 3.
        shots = [shot(lines=[1]), shot(lines=[4, 1]), shot(lines=[3])]
        self.assertEqual(ai.place_lines(4, shots), [0, 0, 2, 2])

    def test_slideshow_shot_lists_are_rejected(self):
        slow = [shot(camera="Slow push in", durationSeconds=9, motionPrompt="Jack blinks", characters=["Nobody"])] * 4
        notes = " ".join(ai.shot_problems(slow, CHARS, 60))
        for expected in ("static or slow push", "longer than 8", "too slow", "without a clear action", "Nobody"):
            self.assertIn(expected, notes)
        self.assertEqual(ai.shot_problems([shot()] * 13, CHARS, 60), [])
        talk = [{"speaker": "Pip", "text": "word " * 15}] * 2
        self.assertIn("spoken words", ai.shot_problems([shot(lines=[1, 2]), *[shot()] * 12], CHARS, 60, talk)[0])

    def test_director_is_asked_to_revise_once(self):
        scenario = {"lines": [{"speaker": "Pip", "text": "Run!"}], "scenes": []}
        bad = mock.Mock(scenes=[shot(camera="static", lines=[1])] * 3, model_dump_json=lambda: "{}")
        good = mock.Mock(scenes=[shot(lines=[1], characters=["Pip"])] * 4)
        llm = mock.Mock()
        llm.structured.side_effect = [(bad, 0.1), (good, 0.1)]
        with mock.patch("providers.llm", return_value=llm):
            shots, cost = ai.direct_shots(scenario, {"characters": CHARS},
                                          {"targetSeconds": 15, "aspectRatio": "9:16"}, "2D anime")
        self.assertEqual((llm.structured.call_count, cost, len(shots)), (2, 0.2, 4))
        self.assertTrue(shots[0]["image"].startswith("2D anime. Pip: blue creature."))
        self.assertEqual([len(s["lines"]) for s in shots], [1, 0, 0, 0])


@override_settings(SIGNUP_ENABLED=True, MEDIA_ROOT=TMP_MEDIA, TASKS_EAGER=True, FAKE_LLM_STREAM_SECONDS=0,
                   CREDITS_ENABLED=False, FAKE_AGENT_TIER="standard", DEFAULT_SPENDING_LIMIT_USD=15)
class ApprovalFlowTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TMP_MEDIA, ignore_errors=True)

    def setUp(self):
        cache.clear()  # message rate limits
        self.c = APIClient()
        self.c.post("/api/v1/auth/register", {"email": "a@example.com", "password": "s3cret-pass!"}, format="json")
        self.p = self.c.post("/api/v1/projects", {}, format="json").json()

    def say(self, text):
        r = self.c.post(f"/api/v1/projects/{self.p['id']}/messages", {"text": text}, format="json")
        self.assertEqual(r.status_code, 202, r.content)
        self.assertEqual(r.json()["task"]["status"], "done", r.json())
        return r.json()["task"]["result"]["assistantMessage"]

    def last(self):
        return self.c.get(f"/api/v1/projects/{self.p['id']}").json()["messages"][-1]

    def video(self):
        return Video.objects.select_related("story__brief", "project").get(project_id=self.p["id"])

    def agent(self):
        from apps.accounts.models import Membership
        from apps.studio.agent import Agent
        from apps.studio.models import Project

        m = Membership.objects.get(user__email="a@example.com")
        return Agent(Project.objects.get(pk=self.p["id"]), m, m.user)

    def call(self, name, **args):
        return self.agent().call(name, args, mock.Mock(), 50)

    def storyboard(self):
        self.say("A mystery where characters talk, 1 episode, 15 seconds")
        self.say("Looks good, write it")
        self.say("Yes, make the storyboard")
        with mock.patch.object(FakeVideo, "animate", side_effect=AssertionError("animated without approval")):
            jobs.drain()
        v = self.video()
        self.assertEqual(v.status, "storyboard", v.error)
        return v

    def test_plan_must_be_approved_in_a_later_message(self):
        self.say("A mystery, 1 episode, 15 seconds")
        out = self.call("write_episodes")
        self.assertFalse(out["ok"])
        self.assertIn("hasn't approved", out["error"])

    def test_storyboard_stops_with_prices_and_voices(self):
        v = self.storyboard()
        self.assertTrue(v.scenario["scenes"])
        self.assertFalse(v.scenes.filter(keyframe_url="").exists() or v.scenes.filter(audio_url="").exists())
        self.assertGreater(len({x["speaker"] for s in v.scenes.all() for x in s.lines}), 1)
        self.assertIsNone(v.approved_usd)
        text = self.last()["text"]
        self.assertIn("Nothing more is spent until you approve", text)
        self.assertIn(f"${v.quote['options'][0]['usd']:.2f}", text)
        data = self.c.get(f"/api/v1/videos/{v.id}").json()
        self.assertEqual(data["quote"]["shots"], v.scenes.count())

    def test_same_turn_approval_is_refused(self):
        v = self.storyboard()
        v.quote["turn"] = quotes.turn(v.project)
        v.save()
        out = self.call("approve_animation", episode=1, model=v.quote["options"][0]["model"])
        self.assertFalse(out["ok"])
        self.assertEqual(self.video().status, "storyboard")

    def test_approve_in_chat_then_ready(self):
        v = self.storyboard()
        option = next(o for o in v.quote["options"] if o.get("recommended"))
        with mock.patch.object(FakeVideo, "animate", autospec=True, side_effect=FakeVideo.animate) as animate:
            self.say(f"Animate with {option['name']} please")
            jobs.drain()
        self.assertEqual(animate.call_count, v.scenes.count())
        v = self.video()
        self.assertEqual(v.status, "ready", v.error)
        self.assertGreaterEqual(float(v.approved_usd), option["usd"])

    def test_buttons_check_the_price_and_the_limit(self):
        v = self.storyboard()
        o, url = v.quote["options"][0], f"/api/v1/videos/{v.id}/approve"
        self.assertEqual(self.c.post(url, {"model": o["model"]}, format="json").status_code, 400)
        r = self.c.post(url, {"model": o["model"], "usd": o["usd"] / 2}, format="json")
        self.assertIn("price has changed", r.json()["detail"])
        self.assertTrue(self.call("set_spending_limit", usd=0.5)["ok"])
        r = self.c.post(url, {"model": o["model"], "usd": o["usd"]}, format="json")
        self.assertIn("spending limit", r.json()["detail"])
        self.assertEqual(self.video().status, "storyboard")
        self.call("set_spending_limit", usd=50)
        self.assertEqual(self.c.post(url, {"model": o["model"], "usd": o["usd"]}, format="json").status_code, 202)
        self.assertEqual(self.c.post(url, {"model": o["model"], "usd": o["usd"]}, format="json").status_code, 400)

    def test_animation_never_passes_the_approved_amount(self):
        v = self.storyboard()
        services.approve_animation(v.project.organization, v, v.quote["options"][0]["model"])
        Video.objects.filter(pk=v.pk).update(cost_usd=Decimal("9"))
        with mock.patch.object(FakeVideo, "animate", side_effect=AssertionError("over budget")):
            jobs.drain()
        self.assertEqual(self.video().status, "storyboard")

    def test_unknown_price_never_starts(self):
        v = self.storyboard()
        with mock.patch("apps.studio.quotes._clip_price", return_value=None):
            r = self.c.post(f"/api/v1/videos/{v.id}/approve",
                            {"model": v.quote["options"][0]["model"], "usd": 999}, format="json")
        self.assertEqual(r.status_code, 400)

    def test_test_clip_is_reused_and_returns_to_the_storyboard(self):
        v = self.storyboard()
        o = v.quote["options"][0]

        def animate(self_, image, remote, prompt, seconds, tier, dest, model=None):
            run_ffmpeg(["-f", "lavfi", "-i", "color=c=red:s=64x64:d=1", str(dest)])
            return VideoResult(path=Path(dest), cost_usd=0.35)

        with mock.patch.object(FakeVideo, "animate", animate):
            self.c.post(f"/api/v1/videos/{v.id}/approve", {"action": "test", "model": o["model"]}, format="json")
            jobs.drain()
        v = self.video()
        self.assertEqual(v.status, "storyboard")
        self.assertEqual(v.scenes.exclude(clip_url="").count(), 1)
        self.assertIn("test clip is ready", self.last()["text"])
        same = next(x for x in v.quote["options"] if x["model"] == o["model"])
        self.assertLess(same["usd"], o["usd"])

    def test_failed_test_clip_keeps_the_storyboard(self):
        v = self.storyboard()
        with mock.patch.object(FakeVideo, "animate", side_effect=RuntimeError("boom")):
            self.c.post(f"/api/v1/videos/{v.id}/approve",
                        {"action": "test", "model": v.quote["options"][0]["model"]}, format="json")
            jobs.drain()
        self.assertEqual(self.video().status, "storyboard")
        self.assertIn("didn't work", self.last()["text"])

    def test_storyboard_edits_stay_unanimated(self):
        v = self.storyboard()
        old = v.scenes.get(idx=0).keyframe_url
        a = self.agent()
        self.assertTrue(a.call("edit_scene", {"episode": 1, "scene": 1, "imagePrompt": "a green door"}, mock.Mock(), 5)["ok"])
        a.flush_edits()
        jobs.drain()
        v = self.video()
        self.assertEqual(v.status, "storyboard")
        self.assertNotEqual(v.scenes.get(idx=0).keyframe_url, old)

    def test_music_change_on_a_storyboard_keeps_waiting(self):
        v = self.storyboard()
        for body in ({"musicMood": "epic"}, {"voiceId": "bm_george"}):
            self.assertEqual(self.c.patch(f"/api/v1/videos/{v.id}", body, format="json").status_code, 202)
            jobs.drain()
            self.assertEqual(self.video().status, "storyboard")

    def test_stills_only_finishes_without_animation(self):
        v = self.storyboard()
        with mock.patch.object(FakeVideo, "animate", side_effect=AssertionError("animated")):
            self.c.post(f"/api/v1/videos/{v.id}/approve", {"action": "stills"}, format="json")
            jobs.drain()
            self.assertEqual(self.video().status, "ready")
            a = self.agent()  # later caption edits must not start animating the stills
            a.call("edit_caption", {"episode": 1, "scene": 1, "text": "Hello"}, mock.Mock(), 5)
            a.flush_edits()
            jobs.drain()
        self.assertEqual(self.video().status, "ready")

    def test_failed_clip_keeps_the_finished_ones(self):
        v = self.storyboard()
        services.approve_animation(v.project.organization, v, v.quote["options"][0]["model"])
        first = v.scenes.first().pk

        def animate(self_, image, remote, prompt, seconds, tier, dest, model=None):
            if f"clip_0_" not in str(dest):
                raise RuntimeError("boom")
            Path(dest).write_bytes(b"x")
            return VideoResult(path=Path(dest), cost_usd=0.01)

        v = self.video()
        with mock.patch.object(FakeVideo, "animate", animate), self.assertRaises(RuntimeError):
            steps.clips(v)
        self.assertTrue(Scene.objects.get(pk=first).clip_url)
        self.assertEqual(self.video().cost_usd, Decimal("0.0100"))

    def test_short_clips_are_never_looped(self):
        from pipeline.assemble import render_segment
        from providers.media import public_url, video_dir

        v = self.storyboard()
        s, d = v.scenes.first(), video_dir(v.id)
        run_ffmpeg(["-f", "lavfi", "-i", "color=c=red:s=64x64:d=0.5:r=10", "-f", "lavfi", "-i",
                    "color=c=blue:s=64x64:d=0.5:r=10", "-filter_complex", "[0][1]concat=n=2:v=1:a=0", str(d / "c.mp4")])
        s.clip_url, s.duration_ms = public_url(d / "c.mp4"), 4000
        work = d / "w"
        work.mkdir()
        out = render_segment(s, 64, 64, work, captions=False)
        self.assertAlmostEqual(media_duration(out), 4, delta=0.15)
        from PIL import Image

        run_ffmpeg(["-ss", "3", "-i", str(out), "-frames:v", "1", str(work / "f.png")])
        r, _, b = Image.open(work / "f.png").convert("RGB").getpixel((32, 32))
        self.assertGreater(b, r)  # still on the last frame, not back at the red start
