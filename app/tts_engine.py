from __future__ import annotations

import asyncio
import random
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any
import httpx


class ErrorAction(str, Enum):
    RETRY_ROTATE = "retry_rotate"
    COOLDOWN_ROTATE = "cooldown_rotate"
    DEAD_KEY = "dead_key"
    PERMANENT_FAIL = "permanent_fail"


@dataclass
class ClassifiedError:
    action: ErrorAction
    code: str


def classify_error(status_code: int | None, text: str) -> ClassifiedError:
    clean = (text or "").strip()
    if not clean or len(clean) < 2:
        return ClassifiedError(ErrorAction.PERMANENT_FAIL, "EMPTY_TEXT")
    if status_code in (401, 402, 403):
        return ClassifiedError(ErrorAction.DEAD_KEY, f"HTTP_{status_code}")
    if status_code == 429:
        return ClassifiedError(ErrorAction.COOLDOWN_ROTATE, "HTTP_429")
    if status_code in (400, 422):
        return ClassifiedError(ErrorAction.PERMANENT_FAIL, f"HTTP_{status_code}")
    return ClassifiedError(ErrorAction.RETRY_ROTATE, f"HTTP_{status_code or 'NET'}")


def split_script_into_chunks(text: str, max_chars: int = 450, max_chunks: int = 50) -> list[str]:
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    if not cleaned:
        return []

    sentences = re.split(r"(?<=[.!?।])\s+", cleaned)
    chunks: list[str] = []
    current = ""

    for sent in sentences:
        sent = sent.strip()
        if not sent:
            continue
        if len(current) + len(sent) + 1 <= max_chars:
            current = f"{current} {sent}".strip()
        else:
            if current:
                chunks.append(current)
            if len(sent) <= max_chars:
                current = sent
            else:
                for i in range(0, len(sent), max_chars):
                    chunks.append(sent[i : i + max_chars].strip())
                current = ""

    if current:
        chunks.append(current)

    return chunks[:max_chunks]


class TTSEngine:
    def __init__(self, tts_api_url: str, db, brand_name: str = "Team Dora") -> None:
        self.tts_api_url = tts_api_url
        self.db = db
        self.brand_name = brand_name

    async def synthesize_raw(
        self,
        *,
        api_key: str,
        provider_voice_id: str,
        text: str,
        quality: str = "high",
        timeout: float = 45.0,
    ) -> tuple[bool, int | None, bytes | None, str]:
        bitrate = 192 if quality == "high" else 128
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "text": text,
            "reference_id": provider_voice_id,
            "format": "mp3",
            "mp3_bitrate": bitrate,
        }
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                res = await client.post(self.tts_api_url, headers=headers, json=payload)
                if res.status_code == 200 and res.content:
                    return True, 200, res.content, ""
                return False, res.status_code, None, (res.text or "")[:180]
        except Exception as exc:
            return False, None, None, str(exc)[:180]

    async def probe_key_alive(self, api_key: str, sample_voice_id: str) -> bool:
        """Lightweight probe used strictly by the 24h Zombie Test."""
        ok, status, data, _ = await self.synthesize_raw(
            api_key=api_key,
            provider_voice_id=sample_voice_id,
            text="Hi.",
            quality="standard",
            timeout=20.0,
        )
        return bool(ok and status == 200 and data)

    async def process_chunk_tier1_tier2(
        self,
        *,
        chunk: dict[str, Any],
        worker_id: str,
        provider_voice_id: str,
        quality: str,
        out_path: Path,
        workers_per_key: int = 3,
        cooldown_minutes: int = 15,
        tier1_retries: int = 3,
    ) -> str:
        chunk_id = chunk["id"]
        attempt = int(chunk.get("attempt_count") or 0)
        max_retries = int(chunk.get("max_retries") or 3)
        text = chunk.get("text_content") or ""

        if not text.strip():
            await self.db.update_chunk(
                chunk_id,
                {"status": "failed", "last_error_code": "EMPTY_TEXT", "locked_by": None},
            )
            return "terminal_fail"

        for i in range(tier1_retries):
            key_row = await self.db.acquire_api_key(workers_per_key=workers_per_key)
            if not key_row:
                await asyncio.sleep(1.0 + random.uniform(0.1, 0.4))
                continue

            key_id = key_row["id"]
            secret_key = key_row["secret_key"]
            success = False
            outcome = "ok"
            err_code: str | None = None

            try:
                ok, status_code, audio_bytes, _ = await self.synthesize_raw(
                    api_key=secret_key,
                    provider_voice_id=provider_voice_id,
                    text=text,
                    quality=quality,
                )
                if ok and audio_bytes:
                    success = True
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                    out_path.write_bytes(audio_bytes)
                    await self.db.update_chunk(
                        chunk_id,
                        {
                            "status": "done",
                            "locked_by": None,
                            "lease_expires_at": None,
                            "last_error_code": None,
                        },
                    )
                    return "done"

                info = classify_error(status_code, text)
                err_code = info.code

                if info.action == ErrorAction.DEAD_KEY:
                    outcome = "dead"
                    continue

                if info.action == ErrorAction.COOLDOWN_ROTATE:
                    outcome = "cooldown"
                    await asyncio.sleep(0.5 + random.uniform(0.1, 0.4))
                    continue

                if info.action == ErrorAction.PERMANENT_FAIL:
                    await self.db.update_chunk(
                        chunk_id,
                        {
                            "status": "failed",
                            "last_error_code": info.code,
                            "locked_by": None,
                            "lease_expires_at": None,
                        },
                    )
                    return "terminal_fail"

                await asyncio.sleep(min(6.0, (0.6 * (2 ** i)) + random.uniform(0.05, 0.35)))
            finally:
                await self.db.release_api_key(
                    key_id,
                    success=success,
                    outcome=outcome,
                    cooldown_minutes=cooldown_minutes,
                    error_code=err_code,
                )

        next_attempt = attempt + 1
        if next_attempt < max_retries:
            retry_after = (datetime.now(timezone.utc) + timedelta(seconds=20 * next_attempt)).isoformat()
            await self.db.update_chunk(
                chunk_id,
                {
                    "status": "pending_retry",
                    "attempt_count": next_attempt,
                    "locked_by": None,
                    "lease_expires_at": retry_after,
                    "last_error_code": "TIER1_EXHAUSTED",
                },
            )
            return "pending_retry"

        await self.db.update_chunk(
            chunk_id,
            {
                "status": "failed",
                "attempt_count": next_attempt,
                "locked_by": None,
                "lease_expires_at": None,
                "last_error_code": "MAX_RETRIES_EXHAUSTED",
            },
        )
        return "terminal_fail"

    def stitch_and_strip_metadata(
        self,
        chunk_files: list[Path],
        output_mp3: Path,
        title: str,
        quality: str = "high",
    ) -> None:
        list_file = output_mp3.parent / "concat_list.txt"
        lines = [f"file '{p.resolve().as_posix()}'" for p in chunk_files if p.exists()]
        list_file.write_text("\n".join(lines), encoding="utf-8")

        bitrate = "192k" if quality == "high" else "128k"
        cmd = [
            "ffmpeg",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(list_file),
            "-map_metadata",
            "-1",
            "-metadata",
            f"title={title}",
            "-metadata",
            f"artist={self.brand_name}",
            "-metadata",
            f"album={self.brand_name} Audio Studio",
            "-c:a",
            "libmp3lame",
            "-b:a",
            bitrate,
            str(output_mp3),
        ]
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=180)
