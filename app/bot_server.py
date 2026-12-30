from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any
import httpx
from fastapi import FastAPI, Header, HTTPException, Request

from app.access_guard import AccessGuard
from app.config import Settings, load_settings
from app.db import Database
from app.tts_engine import split_script_into_chunks

app = FastAPI(title="Team Dora Audio Studio")

settings: Settings | None = None
db: Database | None = None
guard: AccessGuard | None = None
owner_states: dict[int, dict[str, Any]] = {}
user_drafts: dict[int, dict[str, Any]] = {}


def _tg_url(method: str) -> str:
    assert settings is not None
    return f"https://api.telegram.org/bot{settings.bot_token}/{method}"


async def tg_call(method: str, payload: dict[str, Any]) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=25.0) as client:
        res = await client.post(_tg_url(method), json=payload)
        if res.status_code != 200:
            return {"ok": False}
        return res.json()


async def send_msg(chat_id: int, text: str, reply_markup: dict[str, Any] | None = None) -> None:
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": text[:3900],
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    await tg_call("sendMessage", payload)


async def edit_msg(chat_id: int, message_id: int, text: str, reply_markup: dict[str, Any] | None = None) -> None:
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text[:3900],
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    await tg_call("editMessageText", payload)


async def answer_cb(callback_id: str, text: str = "", alert: bool = False) -> None:
    await tg_call(
        "answerCallbackQuery",
        {"callback_query_id": callback_id, "text": text[:190], "show_alert": alert},
    )


async def trigger_github_worker(mode: str = "auto") -> bool:
    assert settings is not None
    if not settings.github_token or not settings.github_repo:
        return False
    url = (
        f"https://api.github.com/repos/{settings.github_repo}"
        f"/actions/workflows/{settings.github_workflow_file}/dispatches"
    )
    headers = {
        "Authorization": f"Bearer {settings.github_token}",
        "Accept": "application/vnd.github+json",
    }
    async with httpx.AsyncClient(timeout=20.0) as client:
        res = await client.post(
            url,
            headers=headers,
            json={"ref": settings.github_ref, "inputs": {"mode": mode}},
        )
        return res.status_code in (200, 201, 204)


def home_keyboard(is_owner: bool) -> dict[str, Any]:
    rows = [
        [
            {"text": "🎙 Voice Picker", "callback_data": "u:voices"},
            {"text": "🎧 Quality", "callback_data": "u:quality"},
        ],
        [
            {"text": "✍️ New Episode", "callback_data": "u:new_ep"},
            {"text": "📊 My Status", "callback_data": "u:status"},
        ],
    ]
    if is_owner:
        rows.append([{"text": "🛠 Team Dora Owner Panel", "callback_data": "o:home"}])
    return {"inline_keyboard": rows}


def owner_keyboard(cfg: dict[str, Any]) -> dict[str, Any]:
    paused = bool(cfg.get("dispatch_paused"))
    mode = cfg.get("access_mode", "paid")
    fj = bool(cfg.get("force_join_enabled"))
    trial = bool(cfg.get("trial_enabled"))
    return {
        "inline_keyboard": [
            [
                {"text": "🔑 Key Pool", "callback_data": "o:keys"},
                {"text": "➕ Bulk Keys", "callback_data": "o:add_keys"},
            ],
            [
                {"text": "🎤 Voices", "callback_data": "o:voices"},
                {"text": "🎯 Slot Grants", "callback_data": "o:grants_prompt"},
            ],
            [
                {"text": f"Access: {mode.upper()}", "callback_data": "o:toggle_access"},
                {"text": "⏳ Free 6h", "callback_data": "o:free_6h"},
            ],
            [
                {"text": f"ForceJoin: {'ON' if fj else 'OFF'}", "callback_data": "o:toggle_fj"},
                {"text": f"Trial: {'ON' if trial else 'OFF'}", "callback_data": "o:toggle_trial"},
            ],
            [
                {"text": "▶️ Resume" if paused else "⏸ Pause", "callback_data": "o:toggle_pause"},
                {"text": "🧟 Zombie Now", "callback_data": "o:zombie_now"},
            ],
            [
                {"text": "⚡ Run Worker", "callback_data": "o:run_worker"},
                {"text": "🏠 User Menu", "callback_data": "u:home"},
            ],
        ]
    }


@app.on_event("startup")
async def on_startup() -> None:
    global settings, db, guard
    settings = load_settings()
    db = Database(settings.supabase_url, settings.supabase_service_key)
    guard = AccessGuard(settings.bot_token, settings.owner_id, db)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "brand": "Team Dora"}


async def render_voice_picker(chat_id: int, user_id: int, message_id: int | None = None) -> None:
    assert db is not None and guard is not None
    allowed_voices = await guard.get_allowed_voices(user_id)
    user = await db.get_or_create_user(user_id)
    selected_id = user.get("selected_voice_id")

    if not allowed_voices:
        text = "Team Dora: Abhi koi active voice assigned nahi hai."
        kb = {"inline_keyboard": [[{"text": "🏠 Home", "callback_data": "u:home"}]]}
    else:
        lines = [f"🎙 Team Dora Voice Picker ({len(allowed_voices)} available):"]
        rows = []
        for v in allowed_voices:
            mark = "✅ " if v["id"] == selected_id else ""
            lines.append(f"• {mark}{v['display_name']} ({v.get('tone', 'Studio')})")
            rows.append([{"text": f"{mark}{v['display_name']}", "callback_data": f"u:pick_v:{v['id']}"}])
        rows.append([{"text": "🏠 Home", "callback_data": "u:home"}])
        text = "\n".join(lines)
        kb = {"inline_keyboard": rows}

    if message_id:
        await edit_msg(chat_id, message_id, text, kb)
    else:
        await send_msg(chat_id, text, kb)


async def render_owner_panel(chat_id: int, message_id: int | None = None) -> None:
    assert db is not None
    cfg = await db.get_settings()
    stats = await db.get_key_pool_stats()
    text = (
        "🛠 Team Dora Owner Control Panel\n"
        f"• Workers/Key: {cfg.get('workers_per_key', 3)} | Max Chunks: {cfg.get('max_chunks', 50)}\n"
        f"• Dispatch: {'PAUSED' if cfg.get('dispatch_paused') else 'ACTIVE'}\n"
        f"• Keys: A={stats['active']} R={stats['reserve']} C={stats['cooldown']} D={stats['dead']} X={stats['disposed']}"
    )
    kb = owner_keyboard(cfg)
    if message_id:
        await edit_msg(chat_id, message_id, text, kb)
    else:
        await send_msg(chat_id, text, kb)


async def handle_text_message(user_id: int, chat_id: int, text: str) -> None:
    assert settings is not None and db is not None and guard is not None
    is_owner = user_id == settings.owner_id
    clean = text.strip()

    if is_owner and user_id in owner_states:
        state = owner_states.pop(user_id)
        action = state.get("action")
        if action == "add_keys":
            raw_keys = [line.strip() for line in clean.splitlines() if line.strip()]
            added = await db.bulk_add_api_keys(raw_keys, status="reserve")
            await send_msg(chat_id, f"✅ {added} keys reserve pool mein add ho gayi.", owner_keyboard(await db.get_settings()))
            return
        if action == "add_voice":
            parts = [p.strip() for p in clean.split("|")]
            if len(parts) >= 2:
                tier = parts[2].lower() if len(parts) >= 3 else "paid"
                await db.add_voice(parts[0], parts[1], tier=tier)
                await send_msg(chat_id, f"✅ Voice '{parts[0]}' add ho gayi.", owner_keyboard(await db.get_settings()))
            else:
                await send_msg(chat_id, "Format: DisplayName | VoiceRefId | tier(free/paid/vip)")
            return
        if action == "grant_slots":
            parts = clean.split(maxsplit=1)
            if len(parts) == 2:
                target_uid = int(parts[0])
                all_voices = await db.list_voices(active_only=True)
                tokens = [t.strip() for t in parts[1].split(",") if t.strip()]
                chosen_ids: list[str] = []
                for tok in tokens:
                    if tok.isdigit():
                        idx = int(tok) - 1
                        if 0 <= idx < len(all_voices):
                            chosen_ids.append(all_voices[idx]["id"])
                    else:
                        for v in all_voices:
                            if v["id"] == tok or v["display_name"].lower() == tok.lower():
                                chosen_ids.append(v["id"])
                chosen_ids = list(dict.fromkeys(chosen_ids))
                await db.set_user_voice_grants(target_uid, chosen_ids)
                await db.update_user(target_uid, {"is_allowed": True, "plan_tier": "paid"})
                await send_msg(chat_id, f"✅ User {target_uid} ko {len(chosen_ids)} voice slots grant ho gaye.")
            return

    if clean == "/start":
        decision = await guard.check_user_access(user_id)
        if not decision.allowed and decision.reason == "force_join":
            btns = [[{"text": f"Join {ch['label']}", "url": ch["url"]}] for ch in (decision.missing_channels or []) if ch.get("url")]
            btns.append([{"text": "✅ I Joined — Verify", "callback_data": "u:verify_join"}])
            await send_msg(chat_id, "Team Dora use karne ke liye pehle required channel join karein:", {"inline_keyboard": btns})
            return
        await send_msg(
            chat_id,
            "🎧 Team Dora Audio Studio\nApni voice chuniye aur audio episode banaiye.",
            home_keyboard(is_owner),
        )
        return

    if clean == "/panel" and is_owner:
        await render_owner_panel(chat_id)
        return

    draft = user_drafts.get(user_id)
    if draft and draft.get("stage") == "awaiting_title":
        draft["title"] = clean[:120]
        draft["stage"] = "awaiting_script"
        await send_msg(chat_id, f"Title set: '{draft['title']}'\nAb episode ka script bhejein.")
        return

    if draft and draft.get("stage") == "awaiting_script":
        user_drafts.pop(user_id, None)
        decision = await guard.check_user_access(user_id)
        if not decision.allowed:
            await send_msg(chat_id, "Access locked hai. Kripya access/subscription check karein.", home_keyboard(is_owner))
            return

        cfg = await db.get_settings()
        max_chunks = int(cfg.get("max_chunks") or 50)
        chunks = split_script_into_chunks(clean, max_chunks=max_chunks)
        if not chunks:
            await send_msg(chat_id, "Script khali lag raha hai.")
            return

        allowed_voices = await guard.get_allowed_voices(user_id)
        if not allowed_voices:
            await send_msg(chat_id, "Koi active voice available nahi hai.")
            return

        user = await db.get_or_create_user(user_id)
        voice_id = user.get("selected_voice_id")
        if voice_id not in {v["id"] for v in allowed_voices}:
            voice_id = allowed_voices[0]["id"]

        job = await db.create_job_with_chunks(
            user_id=user_id,
            episode_title=draft.get("title") or "Episode",
            voice_id=voice_id,
            quality=user.get("preferred_quality") or "high",
            chunks=chunks,
            consumes_trial=decision.consumes_trial,
        )
        dispatched = await trigger_github_worker("audio")
        status_note = "Worker dispatched." if dispatched else "Queued for next worker cycle."
        await send_msg(
            chat_id,
            f"✅ Team Dora Job Queued\n• Episode: {job['episode_title']}\n• Parts: {len(chunks)}\n• {status_note}",
            home_keyboard(is_owner),
        )
        return

    await send_msg(chat_id, "Buttons ka use karein ya /start dabayein.", home_keyboard(is_owner))


async def handle_callback(cb: dict[str, Any]) -> None:
    assert settings is not None and db is not None and guard is not None
    cb_id = cb["id"]
    user_id = cb["from"]["id"]
    msg = cb.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    msg_id = msg.get("message_id")
    data = cb.get("data") or ""
    is_owner = user_id == settings.owner_id

    if not chat_id or not msg_id:
        await answer_cb(cb_id)
        return

    if data == "u:home":
        await edit_msg(chat_id, msg_id, "🎧 Team Dora Audio Studio", home_keyboard(is_owner))
        await answer_cb(cb_id)
        return

    if data == "u:verify_join":
        decision = await guard.check_user_access(user_id)
        if decision.allowed:
            await edit_msg(chat_id, msg_id, "✅ Verified! Team Dora Audio Studio ready hai.", home_keyboard(is_owner))
            await answer_cb(cb_id, "Verified!")
        else:
            await answer_cb(cb_id, "Abhi channel join nahi hua.", alert=True)
        return

    if data == "u:voices":
        await render_voice_picker(chat_id, user_id, msg_id)
        await answer_cb(cb_id)
        return

    if data.startswith("u:pick_v:"):
        vid = data.split(":", 2)[2]
        await db.update_user(user_id, {"selected_voice_id": vid})
        await render_voice_picker(chat_id, user_id, msg_id)
        await answer_cb(cb_id, "Voice selected.")
        return

    if data == "u:quality":
        user = await db.get_or_create_user(user_id)
        nxt = "standard" if user.get("preferred_quality") == "high" else "high"
        await db.update_user(user_id, {"preferred_quality": nxt})
        await answer_cb(cb_id, f"Quality: {nxt.upper()}")
        await edit_msg(chat_id, msg_id, f"🎧 Quality set to {nxt.upper()}", home_keyboard(is_owner))
        return

    if data == "u:new_ep":
        decision = await guard.check_user_access(user_id)
        if not decision.allowed:
            await answer_cb(cb_id, "Access locked.", alert=True)
            return
        user_drafts[user_id] = {"stage": "awaiting_title"}
        await edit_msg(chat_id, msg_id, "✍️ Episode ka title bhejein:")
        await answer_cb(cb_id)
        return

    if data == "u:status":
        user = await db.get_or_create_user(user_id)
        grants = await db.get_user_voice_grants(user_id)
        txt = (
            "📊 Team Dora Status\n"
            f"• Plan: {user.get('plan_tier', 'free')}\n"
            f"• Trial Left: {user.get('trial_episodes_left', 0)}\n"
            f"• Granted Slots: {len(grants)}"
        )
        await edit_msg(chat_id, msg_id, txt, home_keyboard(is_owner))
        await answer_cb(cb_id)
        return

    if not is_owner:
        await answer_cb(cb_id, "Owner only.", alert=True)
        return

    cfg = await db.get_settings()
    if data == "o:home":
        await render_owner_panel(chat_id, msg_id)
    elif data == "o:keys":
        stats = await db.get_key_pool_stats()
        await answer_cb(cb_id, f"A:{stats['active']} R:{stats['reserve']} C:{stats['cooldown']} D:{stats['dead']}", alert=True)
    elif data == "o:add_keys":
        owner_states[user_id] = {"action": "add_keys"}
        await send_msg(chat_id, "Keys line-by-line bhejein (reserve pool mein add hongi):")
        await answer_cb(cb_id)
    elif data == "o:voices":
        voices = await db.list_voices(active_only=False)
        lines = [f"{i+1}. {v['display_name']} [{v['tier']}] {'ON' if v['is_active'] else 'OFF'}" for i, v in enumerate(voices)]
        owner_states[user_id] = {"action": "add_voice"}
        await send_msg(chat_id, "Voices:\n" + ("\n".join(lines) or "None") + "\n\nNayi voice ke liye: Name | VoiceRefId | tier")
        await answer_cb(cb_id)
    elif data == "o:grants_prompt":
        voices = await db.list_voices(active_only=True)
        v_list = "\n".join(f"{i+1}. {v['display_name']}" for i, v in enumerate(voices))
        owner_states[user_id] = {"action": "grant_slots"}
        await send_msg(chat_id, f"Slots grant karne ke liye bhejein: <user_id> <1,2,3>\n\n{v_list}")
        await answer_cb(cb_id)
    elif data == "o:toggle_access":
        nxt = "free_all" if cfg.get("access_mode") == "paid" else "paid"
        await db.update_settings({"access_mode": nxt, "free_pass_until": None})
        await render_owner_panel(chat_id, msg_id)
        await answer_cb(cb_id, f"Access: {nxt}")
    elif data == "o:free_6h":
        until = (datetime.now(timezone.utc) + timedelta(hours=6)).isoformat()
        await db.update_settings({"access_mode": "free_all", "free_pass_until": until})
        await render_owner_panel(chat_id, msg_id)
        await answer_cb(cb_id, "6h Free Pass ON")
    elif data == "o:toggle_fj":
        await db.update_settings({"force_join_enabled": not bool(cfg.get("force_join_enabled"))})
        await render_owner_panel(chat_id, msg_id)
        await answer_cb(cb_id, "Force Join toggled")
    elif data == "o:toggle_trial":
        await db.update_settings({"trial_enabled": not bool(cfg.get("trial_enabled"))})
        await render_owner_panel(chat_id, msg_id)
        await answer_cb(cb_id, "Trial toggled")
    elif data == "o:toggle_pause":
        await db.update_settings({"dispatch_paused": not bool(cfg.get("dispatch_paused"))})
        await render_owner_panel(chat_id, msg_id)
        await answer_cb(cb_id, "Dispatch toggled")
    elif data == "o:zombie_now":
        ok = await trigger_github_worker("zombie")
        await answer_cb(cb_id, "Zombie job triggered" if ok else "GitHub dispatch failed", alert=True)
    elif data == "o:run_worker":
        ok = await trigger_github_worker("audio")
        await answer_cb(cb_id, "Worker triggered" if ok else "GitHub dispatch failed", alert=True)


@app.post("/webhook/telegram")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
) -> dict[str, bool]:
    assert settings is not None
    if settings.webhook_secret and x_telegram_bot_api_secret_token != settings.webhook_secret:
        raise HTTPException(status_code=403, detail="Invalid webhook secret")

    update = await request.json()
    if "message" in update:
        msg = update["message"]
        txt = msg.get("text")
        if txt:
            asyncio.create_task(handle_text_message(msg["from"]["id"], msg["chat"]["id"], txt))
    elif "callback_query" in update:
        asyncio.create_task(handle_callback(update["callback_query"]))

    return {"ok": True}
