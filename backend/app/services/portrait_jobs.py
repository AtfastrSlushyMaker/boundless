"""Durable, optional portrait queue. Never runs inside a story transaction."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Campaign, Character, ImageProfile, PortraitJob
from app.db.session import SessionLocal
from app.services.image_provider import (
    ComfyUIImageProvider,
    horde_result,
    importance_for,
    portrait_file,
    portrait_prompt,
    request_horde,
    stable_seed,
    store_portrait,
    workflow_for,
)
from app.services.portrait_focus import FULL_BODY_DEFAULT, face_focus, image_aspect

logger = logging.getLogger(__name__)


async def image_profile(session: AsyncSession) -> ImageProfile | None:
    return await session.scalar(select(ImageProfile).order_by(ImageProfile.updated_at.desc()).limit(1))


def profile_dict(profile: ImageProfile | None) -> dict:
    if profile is None:
        return {"provider": "none", "enabled": False, "base_url": "", "checkpoint": "",
                "workflow": "boundless_portrait_v1", "width": 768, "height": 1024, "steps": 28,
                "cfg": 6.5, "sampler": "dpmpp_2m", "scheduler": "karras",
                "auto_recurring": True, "auto_major": True, "auto_companion": True, "auto_minor": False,
                "allow_mature": False}
    return {key: getattr(profile, key) for key in (
        "provider", "enabled", "base_url", "checkpoint", "workflow", "width", "height",
        "steps", "cfg", "sampler", "scheduler", "auto_recurring", "auto_major",
        "auto_companion", "auto_minor", "allow_mature")}


async def enqueue_portrait(session: AsyncSession, campaign: Campaign, character: Character,
                           *, new_identity_seed: bool = False) -> PortraitJob:
    profile = await image_profile(session)
    if not profile or not profile.enabled or profile.provider not in {"comfyui", "ai_horde"}:
        raise ValueError("Choose and enable an automatic portrait provider in Settings first.")
    if profile.provider == "comfyui" and (not profile.base_url or not profile.checkpoint):
        raise ValueError("Select a ComfyUI endpoint and checkpoint in Settings.")
    existing = await session.scalar(select(PortraitJob).where(
        PortraitJob.character_id == character.id,
        PortraitJob.status.in_(["QUEUED", "GENERATING"])).limit(1))
    if existing:
        return existing
    positive, negative = portrait_prompt(
        character, campaign, allow_mature=bool(getattr(profile, "allow_mature", False)),
        checkpoint=profile.checkpoint if profile.provider == "comfyui" else "")
    previous_seed = (character.attributes or {}).get("portrait_seed")
    from app.services.image_provider import new_seed
    seed = new_seed() if new_identity_seed else previous_seed if isinstance(previous_seed, int) else stable_seed(character.id)
    job = PortraitJob(campaign_id=campaign.id, branch_id=character.branch_id,
                      character_id=character.id, provider=profile.provider, status="QUEUED",
                      metadata_json={"prompt": positive, "negative_prompt": negative, "seed": seed, "framing": "full_body",
                                     "checkpoint": profile.checkpoint, "workflow": profile.workflow,
                                     # Full-body figures need a tall canvas; SDXL is trained on 832x1216.
                                     "width": max(profile.width, 832) if profile.height <= 1216 else profile.width,
                                     "height": max(profile.height, 1216), "steps": profile.steps,
                                     "cfg": profile.cfg, "sampler": profile.sampler, "scheduler": profile.scheduler},
                      next_attempt_at=datetime.now(UTC))
    session.add(job)
    await session.flush()
    character.attributes = {**(character.attributes or {}), "avatar_job": str(job.id), "portrait_seed": seed}
    return job


async def queue_automatic_portraits(session: AsyncSession, campaign: Campaign, branch_id: UUID) -> None:
    profile = await image_profile(session)
    if not profile or not profile.enabled or profile.provider not in {"comfyui", "ai_horde"}:
        return
    enabled = {"RECURRING": profile.auto_recurring, "MAJOR": profile.auto_major,
               "COMPANION": profile.auto_companion, "MINOR": profile.auto_minor}
    people = (await session.scalars(select(Character).where(
        Character.campaign_id == campaign.id, Character.branch_id == branch_id,
        Character.visibility == "PLAYER_KNOWN"))).all()
    changed = False
    for person in people:
        if person.name == campaign.protagonist_name or (person.attributes or {}).get("avatar_url"):
            continue
        previous = await session.scalar(select(PortraitJob.id).where(
            PortraitJob.character_id == person.id).limit(1))
        if previous:
            continue
        importance = importance_for(person)
        if not enabled.get(importance, False):
            continue
        try:
            await enqueue_portrait(session, campaign, person)
            changed = True
        except ValueError:
            logger.warning("Automatic portrait skipped because image settings are incomplete")
            break
    if changed:
        await session.commit()


async def process_one_portrait() -> None:
    async with SessionLocal() as session:
        now = datetime.now(UTC)
        job = await session.scalar(select(PortraitJob).where(
            PortraitJob.status.in_(["QUEUED", "GENERATING"]),
            PortraitJob.next_attempt_at <= now).order_by(PortraitJob.created_at).limit(1))
        if not job:
            return
        profile = await image_profile(session)
        if not profile or not profile.enabled or profile.provider != job.provider:
            job.next_attempt_at = now + timedelta(minutes=2)
            await session.commit()
            return
        character = await session.get(Character, job.character_id)
        if not character:
            job.status = "CANCELLED"
            await session.commit()
            return
        started_at = (job.metadata_json or {}).get("started_at")
        try:
            started = datetime.fromisoformat(started_at) if isinstance(started_at, str) else job.created_at
        except ValueError:
            started = job.created_at
        if started.tzinfo is None:
            started = started.replace(tzinfo=UTC)
        if job.status == "GENERATING" and now - started > timedelta(minutes=20):
            job.status = "FAILED"
            job.error = "Portrait generation timed out. Retry from the character panel."
            attributes = dict(character.attributes or {})
            attributes.pop("avatar_job", None)
            character.attributes = attributes
            await session.commit()
            return
        try:
            if job.status == "QUEUED":
                if job.provider == "comfyui":
                    client = ComfyUIImageProvider(profile.base_url)
                    meta = job.metadata_json
                    sized = SimpleNamespace(**{key: getattr(profile, key) for key in (
                        "checkpoint", "steps", "cfg", "sampler", "scheduler")},
                        width=int(meta.get("width") or profile.width), height=int(meta.get("height") or profile.height))
                    job.remote_job_id = await client.generate(workflow_for(
                        sized, meta["prompt"], meta["negative_prompt"], meta["seed"],
                        f"{job.id}_{job.attempts}"))
                else:
                    job.remote_job_id = await request_horde(job.metadata_json["prompt"])
                job.status = "GENERATING"
                job.error = ""
                job.metadata_json = {**(job.metadata_json or {}), "started_at": now.isoformat()}
                job.next_attempt_at = now + timedelta(seconds=5)
            else:
                image = await (ComfyUIImageProvider(profile.base_url).result(job.remote_job_id)
                               if job.provider == "comfyui" else horde_result(job.remote_job_id))
                if image is None:
                    job.next_attempt_at = now + timedelta(seconds=8)
                else:
                    job.image_path = store_portrait(image, job.campaign_id, job.character_id, job.id)
                    job.status = "COMPLETE"
                    attributes = dict(character.attributes or {})
                    attributes["avatar_url"] = f"/api/portraits/{job.id}"
                    attributes["portrait_seed"] = job.metadata_json["seed"]
                    attributes["portrait_framing"] = job.metadata_json.get("framing", "upper_body")
                    attributes["portrait_focus"] = await asyncio.to_thread(focus_for, image, attributes["portrait_framing"])
                    attributes.pop("avatar_job", None)
                    character.attributes = attributes
            await session.commit()
        except (httpx.HTTPError, ValueError, OSError, KeyError) as exc:
            job.attempts += 1
            job.error = str(exc)[:500]
            if job.status == "QUEUED" and job.attempts < 5:
                job.next_attempt_at = now + timedelta(seconds=min(300, 30 * 2**(job.attempts - 1)))
            elif job.status == "GENERATING" and isinstance(exc, httpx.HTTPError):
                job.next_attempt_at = now + timedelta(seconds=60)
            else:
                job.status = "FAILED"
                attributes = dict(character.attributes or {})
                attributes.pop("avatar_job", None)
                character.attributes = attributes
            await session.commit()
            logger.warning("Portrait job %s: %s", job.id, type(exc).__name__)


def focus_for(image: bytes, framing: str) -> dict | None:
    """Face position for thumbnails; full-length portraits fall back to a standing figure's head."""
    focus = face_focus(image)
    if focus is None and framing == "full_body":
        focus = dict(FULL_BODY_DEFAULT)
    if focus is not None:
        focus["aspect"] = image_aspect(image) or 832 / 1216
    return focus


async def backfill_focus() -> None:
    """Portraits made before face detection get a focus once, so older thumbnails crop too."""
    async with SessionLocal() as session:
        jobs = (await session.scalars(select(PortraitJob).where(PortraitJob.status == "COMPLETE"))).all()
        for job in jobs:
            character = await session.get(Character, job.character_id)
            attributes = dict(character.attributes or {}) if character else {}
            if not character or attributes.get("avatar_url") != f"/api/portraits/{job.id}" or "portrait_focus" in attributes:
                continue
            try:
                image = portrait_file(job.image_path).read_bytes()
            except (ValueError, OSError):
                continue
            attributes["portrait_focus"] = await asyncio.to_thread(focus_for, image, attributes.get("portrait_framing", "upper_body"))
            character.attributes = attributes
        await session.commit()


async def portrait_worker() -> None:
    try:
        await backfill_focus()
    except Exception:
        logger.exception("Portrait focus backfill failed")
    while True:
        try:
            await process_one_portrait()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Portrait worker tick failed")
        await asyncio.sleep(5)
