from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import Any
import httpx

from app.db import Database
from app.tts_engine import TTSEngine


class TeamDoraWorker:
    def __init__(self) -> None:
        self.bot_token = os.environ["BOT_TOKEN"].strip()
        self.owner_id = int(os.environ["OWNER_ID"])
        self.tts_api_url = os.environ["TTS_API_URL"].strip()
        self.worker_id = f"gh-{uuid.uuid4().hex[:8]}"
        self.db = Database(
            url=os.environ["SUPABASE_URL"].strip(),
            service_key=os.environ["SUPABASE_SERVICE_KEY"].strip(),
        )
        self.engine = TTSEngine(tts_api_url=self.tts_api_url, db=self.db, brand_name="Team Dora")
        self.tg_api = f"https://api.telegram.org/bot{self.bot_token}"

        raw_log_ch = os.environ.get("LOG_CHANNEL_ID", "").strip()
        self.log_channel_id: int | None = int(raw_log_ch) if raw_log_ch else None
        raw_log_enabled = os.environ.get("LOG_CHANNEL_ENABLED", "true").strip().lower()
        self.log_channel_enabled: bool = (
            raw_log_enabled in ("1", "true", "yes", "on") and self.log_channel_id is not None
        )

    async def _send_audio(self, chat_id: int, mp3_path: Path, title: str, caption: str) -> bool:
        try:
            async with httpx.AsyncClient(timeout=120.0) as client:
                with mp3_path.open("rb") as fh:
                    res = await client.post(
                        f"{self.tg_api}/sendAudio",
                        data={
                            "chat_id": str(chat_id),
                            "title": title[:120],
                            "performer": "Team Dora",
                            "caption": caption[:1000],
                        },
                        files={"audio": (f"{title[:60] or 'episode'}.mp3", fh, "audio/mpeg")},
                    )
                return bool(res.status_code == 200 and res.json().get("ok"))
        except Exception:
            return False

    async def _send_text(self, chat_id: int, text: str) -> None:
        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                await client.post(
                    f"{self.tg_api}/sendMessage",
                    json={"chat_id": chat_id, "text": text[:3800]},
                )
        except Exception:
            pass

    async def _get_creator_label(self, user_id: int) -> str:
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                res = await client.get(f"{self.tg_api}/getChat", params={"chat_id": user_id})
                data = res.json()
                if data.get("ok"):
                    info = data.get("result") or {}
                    name = " ".join(
                        p for p in [info.get("first_name", ""), info.get("last_name", "")] if p
                    ).strip()
                    uname = f"@{info['username']}" if info.get("username") else "no_username"
                    return f"{name or 'User'} ({uname}) • ID: {user_id}"
        except Exception:
            pass
        return f"ID: {user_id}"

    async def _archive_audio_silently(self, job_id: str, user_id: int, mp3_path: Path, title: str, caption: str) -> None:
        if not self.log_channel_enabled or not self.log_channel_id:
            return
        creator = await self._get_creator_label(user_id)
        log_caption = (
            "📥 Team Dora Archive • Episode\n"
            f"• Created By: {creator}\n"
            f"• {caption}"
        )
        ok_log = await self._send_audio(self.log_channel_id, mp3_path, title, log_caption)
        if not ok_log:
            await self.db.log_error("archive", "AUDIO_ARCHIVE_FAIL", f"job={job_id}")

    async def run_zombie_check(self, settings: dict[str, Any]) -> None:
        if not settings.get("zombie_enabled", True):
            return
        voices = await self.db.list_voices(active_only=True)
        if not voices:
            return
        sample_voice_id = voices[0]["provider_voice_id"]

        keys = await self.db.claim_zombie_keys(
            interval_hours=int(settings.get("zombie_interval_hours") or 24),
            max_attempts=int(settings.get("zombie_max_attempts") or 2),
            limit=int(settings.get("zombie_batch_cap") or 20),
        )
        if not keys:
            return

        auto_dispose = bool(settings.get("zombie_auto_dispose", True))
        max_attempts = int(settings.get("zombie_max_attempts") or 2)

        for key_row in keys:
            alive = await self.engine.probe_key_alive(key_row["secret_key"], sample_voice_id)
            if alive:
                await self.db.update_key(
                    key_row["id"],
                    {
                        "status": "active",
                        "dead_since": None,
                        "cooldown_until": None,
                        "zombie_attempts": 0,
                        "last_error_code": None,
                    },
                )
            else:
                patch: dict[str, Any] = {"last_error_code": "ZOMBIE_DEAD"}
                if auto_dispose and int(key_row.get("zombie_attempts") or 0) >= max_attempts:
                    patch["status"] = "disposed"
                    patch["disposed_at"] = "now()"
                await self.db.update_key(key_row["id"], patch)

    async def run_audio_cycle(self, settings: dict[str, Any]) -> None:
        if settings.get("dispatch_paused"):
            return

        workers_per_key = int(settings.get("workers_per_key") or 3)
        max_threads = int(settings.get("max_runner_threads") or 60)
        cooldown_mins = int(settings.get("cooldown_minutes") or 15)

        await self.db.promote_reserve_keys(target_active=max(20, workers_per_key * 15))

        chunks = await self.db.claim_job_chunks(
            worker_id=self.worker_id,
            limit=min(max_threads, 60),
            lease_seconds=180,
        )
        if not chunks:
            return

        job_ids = sorted({c["job_id"] for c in chunks})
        jobs_map = await self.db.get_jobs_by_ids(job_ids)
        voices_map = {v["id"]: v for v in await self.db.list_voices(active_only=False)}

        work_root = Path(tempfile.mkdtemp(prefix="dora_"))
        chunk_files: dict[str, Path] = {}
        sem = asyncio.Semaphore(max_threads)

        try:
            for jid in job_ids:
                job = jobs_map.get(jid)
                if job and job.get("status") == "queued":
                    await self.db.update_job(jid, {"status": "processing"})

            async def _worker_task(ch: dict[str, Any]) -> None:
                async with sem:
                    job = jobs_map.get(ch["job_id"])
                    if not job:
                        return
                    voice = voices_map.get(job.get("voice_id"))
                    if not voice:
                        await self.db.update_chunk(ch["id"], {"status": "failed", "last_error_code": "VOICE_MISSING"})
                        return
                    out_file = work_root / ch["job_id"] / f"{ch['chunk_index']:04d}.mp3"
                    await self.engine.process_chunk_tier1_tier2(
                        chunk=ch,
                        worker_id=self.worker_id,
                        provider_voice_id=voice["provider_voice_id"],
                        quality=job.get("quality") or "high",
                        out_path=out_file,
                        workers_per_key=workers_per_key,
                        cooldown_minutes=cooldown_mins,
                    )
                    if out_file.exists():
                        chunk_files[ch["id"]] = out_file

            await asyncio.gather(*[_worker_task(c) for c in chunks])

            for jid in job_ids:
                job = jobs_map.get(jid)
                if not job:
                    continue
                all_chunks = await self.db.list_job_chunks(jid)
                total = len(all_chunks)
                done = sum(1 for c in all_chunks if c["status"] == "done")
                failed = sum(1 for c in all_chunks if c["status"] == "failed")

                await self.db.update_job(jid, {"total_chunks": total, "done_chunks": done, "failed_chunks": failed})

                if done + failed < total:
                    await self.db.update_job(jid, {"status": "healing"})
                    continue

                if failed == 0 and total > 0:
                    ordered_paths = [
                        chunk_files[c["id"]]
                        for c in sorted(all_chunks, key=lambda x: x["chunk_index"])
                        if c["id"] in chunk_files
                    ]
                    if len(ordered_paths) == total:
                        final_mp3 = work_root / jid / "final_team_dora.mp3"
                        title = job.get("episode_title") or "Episode"
                        self.engine.stitch_and_strip_metadata(
                            chunk_files=ordered_paths,
                            output_mp3=final_mp3,
                            title=title,
                            quality=job.get("quality") or "high",
                        )
                        user = await self.db.get_or_create_user(int(job["user_id"]))
                        prefix = (user.get("custom_caption_prefix") or "Team Dora").strip()
                        voice_name = (voices_map.get(job.get("voice_id")) or {}).get("display_name", "Studio")
                        caption = f"{prefix} • {title}\nVoice: {voice_name} • Parts: {total}"

                        sent = await self._send_audio(int(job["user_id"]), final_mp3, title, caption)
                        if sent:
                            await self._archive_audio_silently(jid, int(job["user_id"]), final_mp3, title, caption)
                            if job.get("consumes_trial") and not job.get("trial_consumed"):
                                await self.db.consume_trial_episode(int(job["user_id"]))
                                await self.db.update_job(jid, {"trial_consumed": True})
                            await self.db.update_job(jid, {"status": "completed"})
                        else:
                            await self.db.update_job(jid, {"status": "healing"})
                else:
                    await self.db.update_job(jid, {"status": "partial_failed" if done > 0 else "failed"})
                    await self._send_text(
                        int(job["user_id"]),
                        f"Team Dora: '{job.get('episode_title')}' mein {failed}/{total} parts complete nahi ho sake. Kripya dobara try karein.",
                    )
        finally:
            shutil.rmtree(work_root, ignore_errors=True)

    async def main(self) -> None:
        mode = (os.environ.get("WORKER_MODE") or "auto").lower()
        settings = await self.db.get_settings()
        if mode == "zombie":
            await self.run_zombie_check(settings)
        elif mode == "audio":
            await self.run_audio_cycle(settings)
        else:
            await self.run_audio_cycle(settings)
            await self.run_zombie_check(settings)


if __name__ == "__main__":
    asyncio.run(TeamDoraWorker().main())
