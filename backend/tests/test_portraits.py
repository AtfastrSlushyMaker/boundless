from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import select

from app.db.models import Campaign, Character, PortraitJob
from app.db.session import SessionLocal
from app.services.image_provider import (
    ComfyUIImageProvider,
    importance_for,
    mature_portrait_allowed,
    portrait_file,
    portrait_prompt,
    stable_seed,
    store_portrait,
    validate_endpoint,
    workflow_for,
)
from app.services.portrait_jobs import profile_dict
from app.services.post_turn import needs_mature_visual
from tests.conftest import new_campaign


def character(**attributes):
    return SimpleNamespace(id=uuid4(), name="Aria", role="Companion", attributes=attributes)


def campaign(family="dark_fantasy"):
    return SimpleNamespace(theme_profile={"family": family, "accent_family": "iron red"})


def profile():
    return SimpleNamespace(checkpoint="portrait.safetensors", width=768, height=1024,
                           steps=28, cfg=6.5, sampler="dpmpp_2m", scheduler="karras")


def test_provider_disabled_defaults_and_endpoint_validation():
    assert profile_dict(None)["provider"] == "none"
    assert profile_dict(None)["enabled"] is False
    assert validate_endpoint("http://100.64.0.23:8188/") == "http://100.64.0.23:8188"
    for unsafe in ("file:///tmp/a", "http://user:pass@localhost:8188", "http://localhost:8188/view"):
        with pytest.raises(ValueError):
            validate_endpoint(unsafe)


def test_prompt_uses_canonical_visual_identity_and_campaign_mood():
    person = character(visual_identity={"hair": "long black hair", "eyes": "amber",
                                         "features": ["scar through left eyebrow"]},
                       current_appearance="black ceremonial robes")
    positive, negative = portrait_prompt(person, campaign())
    assert "long black hair" in positive
    assert "scar through left eyebrow" in positive
    assert "black ceremonial robes" in positive
    assert "aged oil painting" in positive
    assert "nudity" in negative
    assert importance_for(person) == "COMPANION"
    assert stable_seed(person.id) == stable_seed(person.id)


def test_workflow_is_reproducible_and_configurable():
    result = workflow_for(profile(), "hero portrait", "watermark", 42, "job-42")
    assert result["1"]["inputs"]["ckpt_name"] == "portrait.safetensors"
    assert result["2"]["inputs"]["text"] == "hero portrait"
    assert result["5"]["inputs"]["seed"] == 42
    assert result["4"]["inputs"]["height"] == 1024
    assert result["7"]["class_type"] == "SaveImage"
    assert result["7"]["inputs"]["filename_prefix"] == "BoundlessPortrait_job-42"


def test_local_storage_rejects_invalid_bytes_and_path_traversal(tmp_path, monkeypatch):
    from app.services.image_provider import settings
    monkeypatch.setattr(settings, "portrait_storage_dir", str(tmp_path))
    campaign_id, character_id, portrait_id = uuid4(), uuid4(), uuid4()
    with pytest.raises(ValueError):
        store_portrait(b"not an image", campaign_id, character_id, portrait_id)
    relative = store_portrait(b"\x89PNG\r\n\x1a\nvalid", campaign_id, character_id, portrait_id)
    assert portrait_file(relative).read_bytes().startswith(b"\x89PNG")
    with pytest.raises(ValueError):
        portrait_file("../../secrets/key.pem")


@pytest.mark.asyncio
async def test_comfy_client_health_queue_and_generation(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/system_stats":
            return httpx.Response(200, json={"devices": [{"name": "NVIDIA GeForce RTX 4070 Ti"}]})
        if request.url.path == "/object_info/CheckpointLoaderSimple":
            return httpx.Response(200, json={"CheckpointLoaderSimple": {"input": {"required": {
                "ckpt_name": [["portrait.safetensors"]]}}}})
        if request.url.path == "/queue":
            return httpx.Response(200, json={"queue_running": [], "queue_pending": []})
        if request.url.path == "/prompt":
            return httpx.Response(200, json={"prompt_id": "job-123"})
        if request.url.path == "/history/job-123":
            return httpx.Response(200, json={"job-123": {"status": {"completed": True},
                "outputs": {"7": {"images": [{"filename": "a.png", "subfolder": "", "type": "output"}]}}}})
        if request.url.path == "/view":
            return httpx.Response(200, content=b"\x89PNG\r\n\x1a\nportrait")
        return httpx.Response(404)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda *args, **kwargs: real_client(
        transport=httpx.MockTransport(handler), base_url="http://comfy.local", **{
            key: value for key, value in kwargs.items() if key != "base_url"}))
    provider = ComfyUIImageProvider("http://comfy.local")
    assert (await provider.health_check())["models"] == ["portrait.safetensors"]
    job_id = await provider.generate(workflow_for(profile(), "portrait", "bad", 7))
    assert job_id == "job-123"
    assert (await provider.result(job_id)).startswith(b"\x89PNG")


@pytest.mark.asyncio
async def test_offline_comfy_client(monkeypatch):
    def offline(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline")
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda *args, **kwargs: real_client(
        transport=httpx.MockTransport(offline), **kwargs))
    with pytest.raises(httpx.ConnectError):
        await ComfyUIImageProvider("http://comfy.local").health_check()


@pytest.mark.asyncio
async def test_comfy_failure_and_missing_output(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/history/failed":
            return httpx.Response(200, json={"failed": {"status": {"status_str": "error"}}})
        if request.url.path == "/history/empty":
            return httpx.Response(200, json={"empty": {"status": {"completed": True}, "outputs": {}}})
        return httpx.Response(404)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda *args, **kwargs: real_client(
        transport=httpx.MockTransport(handler), **kwargs))
    provider = ComfyUIImageProvider("http://comfy.local")
    with pytest.raises(ValueError, match="failed portrait workflow"):
        await provider.result("failed")
    with pytest.raises(ValueError, match="without an image"):
        await provider.result("empty")


@pytest.mark.asyncio
async def test_comfy_timeout(monkeypatch):
    def timeout(_: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("server timed out")

    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda *args, **kwargs: real_client(
        transport=httpx.MockTransport(timeout), **kwargs))
    with pytest.raises(httpx.ReadTimeout):
        await ComfyUIImageProvider("http://comfy.local").generate({})


@pytest.mark.asyncio
async def test_recurring_portrait_retries_offline_then_completes(client, scripted, monkeypatch, tmp_path):
    from app.services import portrait_jobs
    from app.services.image_provider import settings

    world = await new_campaign(client, "I am Ada, an adult cartographer in a fantasy port.")
    campaign_id, branch_id = UUID(world["id"]), UUID(world["branch"]["id"])
    image_profile = SimpleNamespace(provider="comfyui", enabled=True, base_url="http://comfy.local",
        checkpoint="portrait.safetensors", workflow="boundless_portrait_v1", width=768, height=1024,
        steps=28, cfg=6.5, sampler="dpmpp_2m", scheduler="karras", auto_recurring=True,
        auto_major=False, auto_companion=False, auto_minor=False)

    async def configured(_session):
        return image_profile

    monkeypatch.setattr(portrait_jobs, "image_profile", configured)
    monkeypatch.setattr(settings, "portrait_storage_dir", str(tmp_path))

    async with SessionLocal() as session:
        campaign = await session.get(Campaign, campaign_id)
        recurring = Character(campaign_id=campaign_id, branch_id=branch_id, name="Mara",
                              role="Map seller", importance="RECURRING", visibility="PLAYER_KNOWN",
                              attributes={"visual_identity": {"hair": "silver braid"}})
        minor = Character(campaign_id=campaign_id, branch_id=branch_id, name="Passerby",
                          role="Traveller", importance="MINOR", visibility="PLAYER_KNOWN")
        session.add_all([recurring, minor])
        await session.commit()
        await portrait_jobs.queue_automatic_portraits(session, campaign, branch_id)
        jobs = (await session.scalars(select(PortraitJob).where(PortraitJob.campaign_id == campaign_id))).all()
        assert len(jobs) == 1
        assert jobs[0].character_id == recurring.id
        assert jobs[0].status == "QUEUED"
        assert "silver braid" in jobs[0].metadata_json["prompt"]
        job_id = jobs[0].id
        jobs[0].created_at = datetime.now(UTC) - timedelta(minutes=30)
        await session.commit()

    class FakeComfy:
        offline = True

        def __init__(self, _base_url):
            pass

        async def generate(self, workflow):
            assert workflow["7"]["inputs"]["filename_prefix"] == (
                f"BoundlessPortrait_{job_id}_{1 if not self.offline else 0}")
            if self.offline:
                raise httpx.ConnectError("offline")
            return "remote-job"

        async def result(self, prompt_id):
            assert prompt_id == "remote-job"
            return b"\x89PNG\r\n\x1a\nportrait"

    monkeypatch.setattr(portrait_jobs, "ComfyUIImageProvider", FakeComfy)
    await portrait_jobs.process_one_portrait()
    async with SessionLocal() as session:
        job = await session.get(PortraitJob, job_id)
        assert job.status == "QUEUED" and job.attempts == 1
        job.next_attempt_at = datetime.now(UTC)
        await session.commit()

    FakeComfy.offline = False
    await portrait_jobs.process_one_portrait()
    async with SessionLocal() as session:
        job = await session.get(PortraitJob, job_id)
        assert job.status == "GENERATING" and job.metadata_json["started_at"]
        job.next_attempt_at = datetime.now(UTC)
        await session.commit()
    await portrait_jobs.process_one_portrait()
    async with SessionLocal() as session:
        job = await session.get(PortraitJob, job_id)
        person = await session.get(Character, job.character_id)
        assert job.status == "COMPLETE"
        assert (tmp_path / job.image_path).is_file()
        assert person.attributes["avatar_url"] == f"/api/portraits/{job.id}"
        assert "avatar_job" not in person.attributes


def test_visual_identity_is_stable_and_mature_detail_needs_a_confirmed_adult():
    from app.services.visual_identity import confirmed_adult, looks_minor, merge_visual

    visual = merge_visual({}, {"apparent_age": "late thirties", "hair": "cropped gray hair", "clothing": "dark coat",
                               "adult": True, "body": "bare shoulders marked with old scars"})
    assert visual["body"] and confirmed_adult(visual)
    visual = merge_visual(visual, {"hair": "long red hair", "clothing": "gray temple robe"})
    assert visual["hair"] == "cropped gray hair" and visual["clothing"] == "gray temple robe"
    minor = merge_visual({}, {"apparent_age": "about 12", "hair": "messy brown", "adult": True, "body": "anything"})
    assert "body" not in minor and minor["adult"] is False and not confirmed_adult(minor)
    unknown = merge_visual({}, {"apparent_age": "unclear", "adult": True, "body": "undressed"})
    assert "body" not in unknown and not confirmed_adult(unknown)
    assert confirmed_adult({"apparent_age": "25-year-old"})
    assert not looks_minor({"apparent_age": "25-year-old"})
    assert not confirmed_adult({"apparent_age": "16-year-old"})
    assert looks_minor({}, SimpleNamespace(name="Neri", role="16-year-old traveller"))


def test_mature_portraits_are_opt_in_and_never_for_minors():
    adult = character(visual_identity={"apparent_age": "early forties", "adult": True, "body": "undressed to the waist",
                                       "hair": "black braid"})
    positive, negative = portrait_prompt(adult, campaign())
    assert "undressed" not in positive and "nudity" in negative
    positive, negative = portrait_prompt(adult, campaign(), allow_mature=True)
    assert "undressed to the waist" in positive and "nudity" not in negative
    assert "shoes visible" not in positive and "standing pose" not in positive
    nude_adult = character(visual_identity={"apparent_age": "early forties", "body": "nude",
                                            "clothing": "old dark coat"}, current_appearance="naked")
    positive, _ = portrait_prompt(nude_adult, campaign(), allow_mature=True)
    assert "unobscured adult nudity" in positive and "old dark coat" not in positive
    positive, negative = portrait_prompt(nude_adult, campaign())
    assert "naked" not in positive and "nudity" in negative
    child = character(visual_identity={"apparent_age": "about 12", "adult": True, "body": "undressed",
                                       "clothing": "lingerie"})
    child.role = "street kid"
    positive, negative = portrait_prompt(child, campaign(), allow_mature=True)
    assert "undressed" not in positive and "lingerie" not in positive
    assert "nudity" in negative and "sexual content" in negative
    assert mature_portrait_allowed(adult, True)
    assert not mature_portrait_allowed(child, True)
    assert not mature_portrait_allowed(adult, False)
    missing_flag = character(visual_identity={"apparent_age": "early thirties", "body": "undressed to the waist"})
    assert mature_portrait_allowed(missing_flag, True)
    positive, negative = portrait_prompt(missing_flag, campaign(), allow_mature=True)
    assert "adult subject, undressed to the waist" in positive and "nudity" not in negative
    uncertain = character(visual_identity={"apparent_age": "unknown", "body": "undressed"})
    assert not mature_portrait_allowed(uncertain, True)
    conflicting_age = character(visual_identity={"apparent_age": "early thirties", "body": "nude"},
                                current_appearance="16-year-old")
    assert not mature_portrait_allowed(conflicting_age, True)
    conflicting_age.attributes["current_appearance"] = {"description": "16-year-old"}
    assert not mature_portrait_allowed(conflicting_age, True)


def test_existing_appearance_gets_mature_description_before_automatic_portrait():
    settings = SimpleNamespace(enabled=True, allow_mature=True, auto_recurring=False,
                               auto_major=False, auto_companion=True, auto_minor=False)
    person = character(visual_identity={"apparent_age": "early thirties", "hair": "black", "eyes": "amber"})
    assert needs_mature_visual(person, settings, True)
    assert not needs_mature_visual(person, settings, False)
    person.attributes["avatar_job"] = "queued"
    assert not needs_mature_visual(person, settings, True)
    person.attributes = {"portrait_seed": 17}
    assert not needs_mature_visual(person, settings, True)


@pytest.mark.asyncio
async def test_mature_visual_description_asks_for_story_supported_detail():
    from app.services.visual_identity import describe_character

    class CaptureModel:
        messages = None

        async def complete_json(self, messages, **_options):
            self.messages = messages
            return '{"apparent_age":"thirties","adult":true,"body":""}'

    model = CaptureModel()
    await describe_character(model, name="Aria", role="Companion", facts=[], excerpts=[], tone="fantasy")
    assert "do not soften" not in model.messages[0]["content"]
    await describe_character(model, name="Aria", role="Companion", facts=[], excerpts=[], tone="fantasy",
                             mature_detail=True)
    assert "do not soften" in model.messages[0]["content"]
    assert "under 18 or of uncertain age" in model.messages[0]["content"]


def test_player_appearance_text_is_used_but_never_sexualizes_minors():
    adult = character(appearance="tall woman, bare shoulders, silver rings", visual_identity={"apparent_age": "early thirties"})
    positive, _ = portrait_prompt(adult, campaign())
    assert "bare shoulders, silver rings" in positive and "full-body" in positive
    child = character(appearance="small boy, naked, muddy knees", visual_identity={"apparent_age": "about 10"})
    positive, negative = portrait_prompt(child, campaign(), allow_mature=True)
    assert "naked" not in positive and "muddy knees" in positive and "nudity" in negative


def test_comfy_error_names_the_failing_node():
    from app.services.image_provider import comfy_error

    status = {"status_str": "error", "completed": False, "messages": [
        ["execution_start", {}],
        ["execution_error", {"node_type": "CheckpointLoaderSimple",
                             "exception_message": "Error while deserializing header: header too large\n"}]]}
    message = comfy_error(status)
    assert "CheckpointLoaderSimple" in message and "header too large" in message and "re-download" in message
    assert comfy_error({"messages": []}) == "ComfyUI reported a failed portrait workflow."


def test_comfyui_loopback_reaches_docker_host(monkeypatch):
    from app.core.config import settings
    from app.services.image_provider import ComfyUIImageProvider

    monkeypatch.setattr(settings, "host_loopback_alias", "host.docker.internal")
    assert ComfyUIImageProvider("http://127.0.0.1:8188/").base_url == "http://host.docker.internal:8188"
    assert ComfyUIImageProvider("http://localhost:8188").base_url == "http://host.docker.internal:8188"
    assert ComfyUIImageProvider("http://100.97.107.5:8188").base_url == "http://100.97.107.5:8188"
    monkeypatch.setattr(settings, "host_loopback_alias", "")
    assert ComfyUIImageProvider("http://127.0.0.1:8188").base_url == "http://127.0.0.1:8188"


def test_prompt_leads_with_identity_and_suits_the_checkpoint():
    person = SimpleNamespace(id=uuid4(), name="the woman on the lane", role="former lamplighter", attributes={
        "gender": "female", "visual_identity": {"apparent_age": "maybe forty", "hair": "shorn close to scalp, gray",
                                                "eyes": "watchful", "build": "solid"}})
    positive, negative = portrait_prompt(person, campaign(), checkpoint="ponyDiffusionV6XL.safetensors")
    assert positive.startswith("score_9, score_8_up, score_7_up, rating_safe, solo, adult woman, maybe forty")
    assert "shorn close to scalp, gray hair" in positive and "watchful eyes" in positive
    assert positive.index("watchful eyes") < positive.index("full-body portrait")
    assert "the woman on the lane" not in positive
    assert negative.startswith("score_4") and "rating_explicit" in negative
    plain, _ = portrait_prompt(person, campaign(), checkpoint="juggernautXL.safetensors")
    assert plain.startswith("solo, adult woman")
    pony = SimpleNamespace(**{**vars(profile()), "checkpoint": "ponyDiffusionV6XL.safetensors"})
    workflow = workflow_for(pony, "a", "b", 1)
    assert workflow["8"]["inputs"]["stop_at_clip_layer"] == -2 and workflow["2"]["inputs"]["clip"] == ["8", 0]
    assert "8" not in workflow_for(profile(), "a", "b", 1)
