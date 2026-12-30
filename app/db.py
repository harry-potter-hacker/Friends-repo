from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
import httpx


class Database:
    def __init__(self, url: str, service_key: str) -> None:
        self.base_url = url.rstrip("/")
        self.rest_url = f"{self.base_url}/rest/v1"
        self.rpc_url = f"{self.base_url}/rest/v1/rpc"
        self.headers = {
            "apikey": service_key,
            "Authorization": f"Bearer {service_key}",
            "Content-Type": "application/json",
            "Prefer": "return=representation",
        }

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any | None = None,
        prefer: str | None = None,
        timeout: float = 25.0,
    ) -> Any:
        headers = dict(self.headers)
        if prefer:
            headers["Prefer"] = prefer
        async with httpx.AsyncClient(timeout=timeout) as client:
            res = await client.request(method, path, params=params, json=json, headers=headers)
            res.raise_for_status()
            if not res.content:
                return None
            return res.json()

    async def _rpc(self, fn_name: str, payload: dict[str, Any] | None = None) -> Any:
        return await self._request("POST", f"{self.rpc_url}/{fn_name}", json=payload or {})

    # --- Settings (with auto-revert for expired timed Free Pass) ---
    async def get_settings(self) -> dict[str, Any]:
        rows = await self._request("GET", f"{self.rest_url}/bot_settings", params={"id": "eq.1", "select": "*"})
        row = rows[0] if rows else {"id": 1, "access_mode": "paid"}
        free_until = row.get("free_pass_until")
        if row.get("access_mode") == "free_all" and free_until:
            exp_dt = datetime.fromisoformat(free_until.replace("Z", "+00:00"))
            if exp_dt <= datetime.now(timezone.utc):
                await self.update_settings({"access_mode": "paid", "free_pass_until": None})
                row["access_mode"] = "paid"
                row["free_pass_until"] = None
        return row

    async def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        patch = {**patch, "updated_at": datetime.now(timezone.utc).isoformat()}
        rows = await self._request("PATCH", f"{self.rest_url}/bot_settings", params={"id": "eq.1"}, json=patch)
        return rows[0] if rows else {}

    # --- Users & Grants ---
    async def get_or_create_user(self, user_id: int) -> dict[str, Any]:
        rows = await self._request(
            "GET", f"{self.rest_url}/bot_users", params={"user_id": f"eq.{user_id}", "select": "*"}
        )
        if rows:
            return rows[0]
        created = await self._request(
            "POST",
            f"{self.rest_url}/bot_users",
            json={"user_id": user_id},
            prefer="resolution=merge-duplicates,return=representation",
        )
        return created[0] if created else {"user_id": user_id}

    async def update_user(self, user_id: int, patch: dict[str, Any]) -> dict[str, Any]:
        await self.get_or_create_user(user_id)
        patch = {**patch, "updated_at": datetime.now(timezone.utc).isoformat()}
        rows = await self._request(
            "PATCH", f"{self.rest_url}/bot_users", params={"user_id": f"eq.{user_id}"}, json=patch
        )
        return rows[0] if rows else {}

    async def get_user_voice_grants(self, user_id: int) -> list[str]:
        rows = await self._request(
            "GET",
            f"{self.rest_url}/user_voice_grants",
            params={"user_id": f"eq.{user_id}", "select": "voice_id"},
        )
        return [r["voice_id"] for r in (rows or [])]

    async def set_user_voice_grants(self, user_id: int, voice_ids: list[str]) -> None:
        await self.get_or_create_user(user_id)
        await self._request("DELETE", f"{self.rest_url}/user_voice_grants", params={"user_id": f"eq.{user_id}"})
        if voice_ids:
            payload = [{"user_id": user_id, "voice_id": vid} for vid in voice_ids]
            await self._request(
                "POST",
                f"{self.rest_url}/user_voice_grants",
                json=payload,
                prefer="resolution=merge-duplicates,return=minimal",
            )
        await self.update_user(user_id, {"voice_slot_cap": len(voice_ids)})

    # --- Voices ---
    async def list_voices(self, active_only: bool = True) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"select": "*", "order": "created_at.asc"}
        if active_only:
            params["is_active"] = "eq.true"
        return (await self._request("GET", f"{self.rest_url}/voices", params=params)) or []

    async def add_voice(self, display_name: str, provider_voice_id: str, tier: str = "paid", tone: str = "Studio") -> dict[str, Any]:
        rows = await self._request(
            "POST",
            f"{self.rest_url}/voices",
            json={
                "display_name": display_name,
                "provider_voice_id": provider_voice_id,
                "tier": tier,
                "tone": tone,
                "is_active": True,
            },
        )
        return rows[0] if rows else {}

    async def toggle_voice(self, voice_id: str, is_active: bool) -> None:
        await self._request("PATCH", f"{self.rest_url}/voices", params={"id": f"eq.{voice_id}"}, json={"is_active": is_active})

    # --- API Keys & Atomic RPCs ---
    async def bulk_add_api_keys(self, keys: list[str], status: str = "reserve") -> int:
        clean = [k.strip() for k in keys if k and k.strip()]
        if not clean:
            return 0
        payload = [{"secret_key": k, "status": status} for k in clean]
        rows = await self._request(
            "POST",
            f"{self.rest_url}/api_keys",
            json=payload,
            prefer="resolution=ignore-duplicates,return=representation",
        )
        return len(rows or [])

    async def get_key_pool_stats(self) -> dict[str, int]:
        rows = (await self._request("GET", f"{self.rest_url}/api_keys", params={"select": "status"})) or []
        counts = {"active": 0, "reserve": 0, "cooldown": 0, "dead": 0, "disposed": 0}
        for r in rows:
            st = r.get("status", "reserve")
            counts[st] = counts.get(st, 0) + 1
        return counts

    async def promote_reserve_keys(self, target_active: int = 50) -> None:
        await self._rpc("promote_reserve_keys", {"p_target_active": target_active})

    async def acquire_api_key(self, workers_per_key: int = 3) -> dict[str, Any] | None:
        rows = await self._rpc("acquire_api_key", {"p_workers_per_key": workers_per_key})
        return rows[0] if rows else None

    async def release_api_key(
        self,
        key_id: str,
        *,
        success: bool,
        outcome: str = "ok",
        cooldown_minutes: int = 15,
        error_code: str | None = None,
    ) -> None:
        await self._rpc(
            "release_api_key",
            {
                "p_key_id": key_id,
                "p_success": success,
                "p_outcome": outcome,
                "p_cooldown_minutes": cooldown_minutes,
                "p_error_code": error_code,
            },
        )

    async def claim_zombie_keys(self, interval_hours: int = 24, max_attempts: int = 2, limit: int = 20) -> list[dict[str, Any]]:
        rows = await self._rpc(
            "claim_zombie_keys",
            {"p_interval_hours": interval_hours, "p_max_attempts": max_attempts, "p_limit": limit},
        )
        return rows or []

    async def update_key(self, key_id: str, patch: dict[str, Any]) -> None:
        clean_patch = {k: (datetime.now(timezone.utc).isoformat() if v == "now()" else v) for k, v in patch.items()}
        await self._request("PATCH", f"{self.rest_url}/api_keys", params={"id": f"eq.{key_id}"}, json=clean_patch)

    # --- Jobs & Chunks ---
    async def create_job_with_chunks(
        self,
        *,
        user_id: int,
        episode_title: str,
        voice_id: str,
        quality: str,
        chunks: list[str],
        consumes_trial: bool = False,
    ) -> dict[str, Any]:
        job_rows = await self._request(
            "POST",
            f"{self.rest_url}/tts_jobs",
            json={
                "user_id": user_id,
                "episode_title": episode_title,
                "voice_id": voice_id,
                "quality": quality,
                "status": "queued",
                "total_chunks": len(chunks),
                "consumes_trial": consumes_trial,
            },
        )
        job = job_rows[0]
        chunk_rows = [
            {"job_id": job["id"], "chunk_index": idx, "text_content": txt, "status": "pending"}
            for idx, txt in enumerate(chunks)
        ]
        if chunk_rows:
            await self._request(
                "POST",
                f"{self.rest_url}/tts_job_chunks",
                json=chunk_rows,
                prefer="return=minimal",
            )
        return job

    async def claim_job_chunks(self, worker_id: str, limit: int = 12, lease_seconds: int = 180) -> list[dict[str, Any]]:
        rows = await self._rpc(
            "claim_job_chunks",
            {"p_worker_id": worker_id, "p_limit": limit, "p_lease_seconds": lease_seconds},
        )
        return rows or []

    async def list_job_chunks(self, job_id: str) -> list[dict[str, Any]]:
        return (
            await self._request(
                "GET",
                f"{self.rest_url}/tts_job_chunks",
                params={"job_id": f"eq.{job_id}", "select": "*", "order": "chunk_index.asc"},
            )
        ) or []

    async def update_chunk(self, chunk_id: str, patch: dict[str, Any]) -> None:
        patch = {**patch, "updated_at": datetime.now(timezone.utc).isoformat()}
        await self._request("PATCH", f"{self.rest_url}/tts_job_chunks", params={"id": f"eq.{chunk_id}"}, json=patch)

    async def get_jobs_by_ids(self, job_ids: list[str]) -> dict[str, dict[str, Any]]:
        if not job_ids:
            return {}
        in_filter = ",".join(job_ids)
        rows = (
            await self._request(
                "GET", f"{self.rest_url}/tts_jobs", params={"id": f"in.({in_filter})", "select": "*"}
            )
        ) or []
        return {r["id"]: r for r in rows}

    async def update_job(self, job_id: str, patch: dict[str, Any]) -> None:
        patch = {**patch, "updated_at": datetime.now(timezone.utc).isoformat()}
        await self._request("PATCH", f"{self.rest_url}/tts_jobs", params={"id": f"eq.{job_id}"}, json=patch)

    async def consume_trial_episode(self, user_id: int) -> bool:
        res = await self._rpc("consume_trial_episode", {"p_user_id": user_id})
        return bool(res)

    async def log_error(self, scope: str, code: str, message: str) -> None:
        try:
            await self._request(
                "POST",
                f"{self.rest_url}/error_logs",
                json={"scope": scope, "code": code[:60], "message": message[:240]},
                prefer="return=minimal",
            )
        except Exception:
            pass
