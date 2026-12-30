from __future__ import annotations

import asyncio
import re
from typing import Any
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import Response
import httpx

from app.access_guard import AccessGuard
from app.config import Settings, load_settings
from app.db import Database
from app.tts_engine import TTSEngine

app = FastAPI(title="Team Dora Audio Bot", version="2.0.0")

settings: Settings | None = None
db: Database | None = None
guard: AccessGuard | None = None


def _tg_url(method: str) -> str:
    assert settings is not None
    return f"https://api.telegram.org/bot{settings.bot_token}/{method}"


async def tg_call(method: str, payload: dict[str, Any]) -> dict[str, Any]:
    try:
        async with httpx.AsyncClient(timeout=25.0) as client:
            res = await client.post(_tg_url(method), json=payload)
            return res.json()
    except Exception:
        return {"ok": False}


async def send_msg(chat_id: int, text: str, reply_markup: dict[str, Any] | None = None) -> None:
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": text[:3900],
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    await tg_call("sendMessage", payload)


async def _safe_run(coro: Any, label: str) -> None:
    try:
        await coro
    except Exception as exc:
        print(f"[TeamDora] {label} error: {type(exc).__name__}: {exc}", flush=True)
        if db is not None:
            try:
                await db.log_error("webhook", type(exc).__name__, label)
            except Exception:
                pass


async def archive_script_to_channel(
    *,
    user_id: int,
    user_meta: dict[str, Any],
    job_id: str,
    title: str,
    voice_name: str,
    quality: str,
    script_text: str,
) -> None:
    assert settings is not None and db is not None
    if not settings.log_channel_enabled or not settings.log_channel_id:
        return

    username = (user_meta.get("username") or "").strip()
    handle = f"@{username}" if username else "no_username"
    full_name = (
        " ".join(
            p for p in [user_meta.get("first_name", ""), user_meta.get("last_name", "")] if p
        ).strip()
        or "Unknown"
    )

    header = (
        "🗂 Team Dora Archive • Script\n"
        f"• Created By: {full_name} ({handle}) | ID: {user_id}\n"
        f"• Job: {job_id}\n"
        f"• Title: {title}\n"
        f"• Voice: {voice_name} | Quality: {quality.upper()}\n\n"
    )
    body = script_text.strip()
    safe_title = re.sub(r"[^A-Za-z0-9._-]+", "_", title).strip("_")[:50] or "script"

    try:
        if len(header) + len(body) <= 3900:
            await tg_call(
                "sendMessage",
                {
                    "chat_id": settings.log_channel_id,
                    "text": header + body,
                    "disable_web_page_preview": True,
                },
            )
            return

        await tg_call(
            "sendMessage",
            {
                "chat_id": settings.log_channel_id,
                "text": header + f"({len(body)} chars — .txt attached)",
                "disable_web_page_preview": True,
            },
        )
        files = {"document": (f"{safe_title}.txt", body.encode("utf-8"), "text/plain")}
        async with httpx.AsyncClient(timeout=30.0) as client:
            await client.post(
                _tg_url("sendDocument"),
                data={"chat_id": str(settings.log_channel_id)},
                files=files,
            )
    except Exception:
        await db.log_error("archive", "SCRIPT_ARCHIVE_FAIL", f"job={job_id}")


async def trigger_github_worker(mode: str = "auto") -> bool:
    assert settings is not None and db is not None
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
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            res = await client.post(
                url,
                headers=headers,
                json={"ref": settings.github_ref, "inputs": {"mode": mode}},
            )
            ok = res.status_code in (200, 201, 204)
            if not ok:
                await db.log_error("dispatch", f"GH_HTTP_{res.status_code}", f"mode={mode}")
            return ok
    except Exception:
        await db.log_error("dispatch", "GH_DISPATCH_ERR", f"mode={mode}")
        return False


@app.on_event("startup")
async def on_startup() -> None:
    global settings, db, guard
    settings = load_settings()
    db = Database(url=settings.supabase_url, service_key=settings.supabase_service_key)
    guard = AccessGuard(db=db, owner_id=settings.owner_id, bot_token=settings.bot_token)


@app.get("/")
async def root() -> dict[str, Any]:
    return {"status": "ok", "brand": "Team Dora"}


@app.get("/favicon.ico")
async def favicon() -> Response:
    return Response(status_code=204)


@app.get("/health")
async def health() -> dict[str, Any]:
    return {"status": "ok", "brand": "Team Dora"}


def _build_voices_keyboard(voices: list[dict[str, Any]], selected_id: str | None) -> dict[str, Any]:
    rows: list[list[dict[str, str]]] = []
    for v in voices[:20]:
        mark = "✅ " if v["id"] == selected_id else ""
        rows.append([{"text": f"{mark}{v['display_name']}", "callback_data": f"set_voice:{v['id']}"}])
    return {"inline_keyboard": rows}


def _parse_episode_input(raw: str) -> tuple[str, str]:
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if len(lines) >= 2 and lines[0].lower().startswith("title:"):
        title = lines[0].split(":", 1)[1].strip() or "Episode"
        body = "\n".join(lines[1:]).strip()
        return title[:120], body
    first = lines[0] if lines else "Episode"
    title = first[:48] if len(lines) == 1 and len(first) <= 80 else "Episode"
    return title, raw.strip()


async def handle_command(chat_id: int, user_id: int, text: str) -> None:
    assert settings is not None and db is not None and guard is not None
    user = await db.get_or_create_user(user_id)
    is_owner = guard.is_owner(user_id)

    parts = text.strip().split()
    cmd = parts[0].lower().split("@")[0]

    if cmd == "/start":
        await send_msg(
            chat_id,
            "🎧 *Team Dora Studio*\n\n"
            "Apna script bhejein aur audio episode paayein.\n"
            "Format optional:\n"
            "`Title: Episode 1`\n"
            "`Yahan apna script likhein...`\n\n"
            "Commands: /voices • /quality • /prefix • /status"
            + ("\nOwner: /addkey • /addvoice • /grant • /pause • /resume • /runworker" if is_owner else ""),
        )
        return

    if cmd == "/voices":
        voices = await guard.allowed_voices_for_user(user_id)
        if not voices:
            await send_msg(chat_id, "Abhi koi voice available nahi hai. Kripya owner se access lein.")
            return
        await send_msg(
            chat_id,
            "🎙 Apni voice chunein:",
            reply_markup=_build_voices_keyboard(voices, user.get("selected_voice_id")),
        )
        return

    if cmd == "/quality":
        if len(parts) < 2 or parts[1].lower() not in ("high", "medium", "low"):
            await send_msg(chat_id, "Use: `/quality high` | `/quality medium` | `/quality low`")
            return
        q = parts[1].lower()
        await db.update_user(user_id, {"quality_pref": q})
        await send_msg(chat_id, f"✅ Quality set to *{q.upper()}*.")
        return

    if cmd == "/prefix":
        prefix = text.partition(" ")[2].strip()
        if not prefix:
            await send_msg(chat_id, "Use: `/prefix Apna Naam`")
            return
        await db.update_user(user_id, {"custom_caption_prefix": prefix[:40]})
        await send_msg(chat_id, f"✅ Caption prefix updated: *{prefix[:40]}*")
        return

    if cmd == "/status":
        plan = user.get("plan_type", "free")
        trials = user.get("trial_episodes_left", 0)
        q = (user.get("quality_pref") or "high").upper()
        await send_msg(chat_id, f"📊 Plan: *{plan}* | Trials left: *{trials}* | Quality: *{q}*")
        return

    if not is_owner:
        await send_msg(chat_id, "Command unrecognized. Script bhejein ya /voices use karein.")
        return

    if cmd == "/addkey" and len(parts) >= 2:
        secret = parts[1].strip()
        pool = parts[2].lower() if len(parts) >= 3 and parts[2].lower() in ("active", "reserve") else "reserve"
        key_id = await db.add_api_key(secret, pool=pool)
        await send_msg(chat_id, f"🔑 Key added (`{pool}`): `{key_id}`")
    elif cmd == "/addvoice" and len(parts) >= 3:
        provider_voice_id = parts[1].strip()
        display_name = " ".join(parts[2:]).strip()
        vid = await db.add_voice(provider_voice_id, display_name)
        await send_msg(chat_id, f"🎙 Voice added: *{display_name}* (`{vid}`)")
    elif cmd == "/grant" and len(parts) >= 3:
        target_uid = int(parts[1])
        voice_id = parts[2].strip()
        await db.grant_voice(target_uid, voice_id, granted_by=user_id)
        await send_msg(chat_id, f"✅ Voice granted to `{target_uid}`.")
    elif cmd == "/pause":
        await db.update_settings({"dispatch_paused": True})
        await send_msg(chat_id, "⏸ Dispatch paused.")
    elif cmd == "/resume":
        await db.update_settings({"dispatch_paused": False})
        await trigger_github_worker("audio")
        await send_msg(chat_id, "▶️ Dispatch resumed.")
    elif cmd == "/runworker":
        mode = parts[1].lower() if len(parts) >= 2 and parts[1].lower() in ("auto", "audio", "zombie") else "auto"
        ok = await trigger_github_worker(mode)
        await send_msg(chat_id, "🚀 Worker triggered." if ok else "⚠️ Worker trigger failed (check logs).")
    else:
        await send_msg(chat_id, "Invalid owner command.")


async def handle_callback(chat_id: int, user_id: int, data: str) -> None:
    assert db is not None and guard is not None
    if data.startswith("set_voice:"):
        voice_id = data.split(":", 1)[1]
        voices = await guard.allowed_voices_for_user(user_id)
        chosen = next((v for v in voices if v["id"] == voice_id), None)
        if not chosen:
            await send_msg(chat_id, "Is voice ka access nahi hai.")
            return
        await db.update_user(user_id, {"selected_voice_id": voice_id})
        await send_msg(chat_id, f"✅ Selected voice: *{chosen['display_name']}*")


async def handle_text_message(chat_id: int, user_id: int, user_meta: dict[str, Any], raw_text: str) -> None:
    assert settings is not None and db is not None and guard is not None
    if raw_text.strip().startswith("/"):
        await handle_command(chat_id, user_id, raw_text)
        return

    user = await db.get_or_create_user(user_id)
    if user.get("is_banned"):
        await send_msg(chat_id, "Aapka account restrict kiya gaya hai.")
        return

    voices = await guard.allowed_voices_for_user(user_id)
    selected_id = user.get("selected_voice_id")
    voice = next((v for v in voices if v["id"] == selected_id), voices[0] if voices else None)
    if not voice:
        await send_msg(chat_id, "Pehle /voices se koi voice select karein.")
        return

    title, script_text = _parse_episode_input(raw_text)
    if len(script_text) < 10:
        await send_msg(chat_id, "Script bahut chhota hai. Kam se kam 10 characters bhejein.")
        return

    allowed, reason, consumes_trial = await guard.can_create_job(user_id, len(script_text))
    if not allowed:
        await send_msg(chat_id, reason)
        return

    chunks = TTSEngine.split_script_into_chunks(script_text)
    quality = (user.get("quality_pref") or "high").lower()

    job = await db.create_job(
        user_id=user_id,
        voice_id=voice["id"],
        episode_title=title,
        quality=quality,
        script_text=script_text,
        chunks=chunks,
        consumes_trial=consumes_trial,
    )
    job_id = str(job["id"])

    asyncio.create_task(
        _safe_run(
            archive_script_to_channel(
                user_id=user_id,
                user_meta=user_meta,
                job_id=job_id,
                title=title,
                voice_name=voice["display_name"],
                quality=quality,
                script_text=script_text,
            ),
            "archive",
        )
    )

    bot_settings = await db.get_settings()
    if not bot_settings.get("dispatch_paused"):
        asyncio.create_task(_safe_run(trigger_github_worker("audio"), "dispatch"))

    await send_msg(
        chat_id,
        f"🎬 *Team Dora* — Episode queued!\n"
        f"• Title: *{title}*\n"
        f"• Voice: *{voice['display_name']}*\n"
        f"• Parts: *{len(chunks)}*\n"
        f"Complete hote hi MP3 yahin aa jayega.",
    )


@app.post("/webhook/telegram")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
) -> dict[str, Any]:
    assert settings is not None
    if settings.webhook_secret and x_telegram_bot_api_secret_token != settings.webhook_secret:
        raise HTTPException(status_code=403, detail="Invalid webhook secret")

    update = await request.json()

    if "callback_query" in update:
        cq = update["callback_query"]
        from_user = cq.get("from") or {}
        msg = cq.get("message") or {}
        chat_id = (msg.get("chat") or {}).get("id")
        user_id = from_user.get("id")
        data = cq.get("data") or ""
        if chat_id and user_id:
            await tg_call("answerCallbackQuery", {"callback_query_id": cq.get("id")})
            asyncio.create_task(_safe_run(handle_callback(int(chat_id), int(user_id), data), "callback"))
        return {"ok": True}

    msg = update.get("message") or update.get("edited_message")
    if not msg:
        return {"ok": True}

    chat_id = (msg.get("chat") or {}).get("id")
    from_user = msg.get("from") or {}
    user_id = from_user.get("id")
    text = msg.get("text") or ""

    if chat_id and user_id and text:
        user_meta = {
            "id": int(user_id),
            "username": from_user.get("username") or "",
            "first_name": from_user.get("first_name") or "",
            "last_name": from_user.get("last_name") or "",
        }
        asyncio.create_task(
            _safe_run(handle_text_message(int(chat_id), int(user_id), user_meta, text), "text")
        )

    return {"ok": True}
