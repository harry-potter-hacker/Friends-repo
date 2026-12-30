from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
import httpx


@dataclass
class AccessDecision:
    allowed: bool
    reason: str  # ok | force_join | paid_required | expired
    consumes_trial: bool = False
    missing_channels: list[dict[str, str]] | None = None


class AccessGuard:
    def __init__(self, bot_token: str, owner_id: int, db) -> None:
        self.bot_token = bot_token
        self.owner_id = owner_id
        self.db = db
        self.tg_api = f"https://api.telegram.org/bot{bot_token}"
        self._join_cache: dict[tuple[int, str], tuple[bool, float]] = {}

    async def _is_chat_member(self, user_id: int, chat_id: str, verify_mode: str) -> bool:
        now = time.monotonic()
        cache_key = (user_id, chat_id)
        if verify_mode == "cached":
            cached = self._join_cache.get(cache_key)
            if cached and cached[1] > now:
                return cached[0]

        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                res = await client.get(
                    f"{self.tg_api}/getChatMember",
                    params={"chat_id": chat_id, "user_id": user_id},
                )
                data = res.json()
                status = (data.get("result") or {}).get("status", "left")
                ok = bool(data.get("ok")) and status in ("member", "administrator", "creator")
        except Exception:
            ok = False

        if verify_mode == "cached":
            self._join_cache[cache_key] = (ok, now + 60.0)
        return ok

    async def check_force_join(self, user_id: int, settings: dict[str, Any]) -> list[dict[str, str]]:
        if user_id == self.owner_id or not settings.get("force_join_enabled"):
            return []

        verify_mode = settings.get("force_join_verify_mode", "strict")
        channels = [
            ("Channel 1", settings.get("force_join_ch1_id"), settings.get("force_join_ch1_url")),
            ("Channel 2", settings.get("force_join_ch2_id"), settings.get("force_join_ch2_url")),
        ]
        missing: list[dict[str, str]] = []
        for label, ch_id, ch_url in channels:
            if not ch_id:
                continue
            joined = await self._is_chat_member(user_id, str(ch_id).strip(), verify_mode)
            if not joined:
                url = (ch_url or "").strip()
                if not url and str(ch_id).startswith("@"):
                    url = f"https://t.me/{str(ch_id).lstrip('@')}"
                missing.append({"label": label, "chat_id": str(ch_id), "url": url})
        return missing

    async def grant_first_join_trial_if_eligible(self, user_id: int, settings: dict[str, Any]) -> int:
        if not settings.get("trial_enabled"):
            return 0
        user = await self.db.get_or_create_user(user_id)
        if user.get("trial_claimed"):
            return 0
        trial_eps = int(settings.get("trial_episodes") or 1)
        await self.db.update_user(
            user_id,
            {"trial_claimed": True, "trial_episodes_left": trial_eps},
        )
        return trial_eps

    async def check_user_access(self, user_id: int) -> AccessDecision:
        if user_id == self.owner_id:
            return AccessDecision(allowed=True, reason="ok")

        settings = await self.db.get_settings()

        # 1. Force Join Gate
        missing = await self.check_force_join(user_id, settings)
        if missing:
            return AccessDecision(allowed=False, reason="force_join", missing_channels=missing)

        # Grant one-time first-join trial if user passed force-join and hasn't claimed yet
        await self.grant_first_join_trial_if_eligible(user_id, settings)

        # 2. Temporary Global Free Mode (auto-reverted in db.get_settings())
        if settings.get("access_mode") == "free_all":
            return AccessDecision(allowed=True, reason="ok")

        # 3. Paid / Allowed User Check
        user = await self.db.get_or_create_user(user_id)
        if user.get("is_allowed"):
            exp = user.get("expires_at")
            if not exp:
                return AccessDecision(allowed=True, reason="ok")
            exp_dt = datetime.fromisoformat(exp.replace("Z", "+00:00"))
            if exp_dt > datetime.now(timezone.utc):
                return AccessDecision(allowed=True, reason="ok")
            return AccessDecision(allowed=False, reason="expired")

        # 4. First-Join Free Trial Quota Check
        if int(user.get("trial_episodes_left") or 0) > 0:
            return AccessDecision(allowed=True, reason="ok", consumes_trial=True)

        return AccessDecision(allowed=False, reason="paid_required")

    async def get_allowed_voices(self, user_id: int) -> list[dict[str, Any]]:
        voices = await self.db.list_voices(active_only=True)
        if not voices:
            return []
        if user_id == self.owner_id:
            return voices

        # Priority 1: Exact per-user slot grants (e.g. 8 voices -> exact 3 granted)
        granted_ids = set(await self.db.get_user_voice_grants(user_id))
        if granted_ids:
            return [v for v in voices if v["id"] in granted_ids]

        # Priority 2: Tier-based fallback
        user = await self.db.get_or_create_user(user_id)
        plan = user.get("plan_tier", "free")
        tier_rank = {"free": 0, "trial": 1, "paid": 2, "vip": 3}
        user_rank = tier_rank.get(plan, 0)
        if int(user.get("trial_episodes_left") or 0) > 0 and user_rank < 1:
            user_rank = 1

        allowed = [v for v in voices if tier_rank.get(v.get("tier", "paid"), 2) <= user_rank]
        if allowed:
            return allowed

        # Safe default fallback so user picker never crashes
        defaults = [v for v in voices if v.get("is_default")]
        return defaults[:1] if defaults else voices[:1]
