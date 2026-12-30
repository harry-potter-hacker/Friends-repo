from __future__ import annotations

from typing import Any

from app.db import Database


class AccessGuard:
    def __init__(self, db: Database, owner_id: int, bot_token: str = "") -> None:
        self.db = db
        self.owner_id = int(owner_id)
        self.bot_token = bot_token

    def is_owner(self, user_id: int) -> bool:
        return int(user_id) == self.owner_id

    async def allowed_voices_for_user(self, user_id: int) -> list[dict[str, Any]]:
        voices = await self.db.list_voices(active_only=True)
        if not voices:
            return []

        if self.is_owner(user_id):
            return voices

        grants_fn = getattr(self.db, "list_user_voice_grants", None)
        granted_ids: set[str] = set()
        if callable(grants_fn):
            grants = await grants_fn(user_id)
            granted_ids = {str(g.get("voice_id")) for g in (grants or []) if g.get("voice_id")}

        allowed: list[dict[str, Any]] = []
        for voice in voices:
            vid = str(voice.get("id"))
            is_public = bool(voice.get("is_public", True))
            if is_public or vid in granted_ids:
                allowed.append(voice)
        return allowed

    async def can_create_job(self, user_id: int, script_len: int) -> tuple[bool, str, bool]:
        user = await self.db.get_or_create_user(user_id)

        if user.get("is_banned"):
            return False, "Aapka account restrict kiya gaya hai.", False

        if self.is_owner(user_id):
            return True, "", False

        plan = str(user.get("plan_type") or "free").lower()
        max_chars = int(user.get("max_chars_per_job") or 25000)
        if script_len > max_chars:
            return False, f"Script limit ({max_chars} chars) se bada hai.", False

        if plan in ("paid", "pro", "vip", "unlimited"):
            return True, "", False

        trials_left = int(user.get("trial_episodes_left") or 0)
        if trials_left > 0:
            return True, "", True

        return False, "Aapke free trial episodes khatam ho gaye hain. Kripya owner se contact karein.", False
