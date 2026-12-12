import asyncio
import logging
import os
import re
import sqlite3
from typing import Dict, Optional

from telethon import Button, TelegramClient, events
from telethon.errors import (
    AuthKeyUnregisteredError,
    FloodWaitError,
    PasswordHashInvalidError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    PhoneNumberInvalidError,
    SessionPasswordNeededError,
)
from telethon.sessions import StringSession

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
API_ID = int(os.environ.get("TG_API_ID", "31540199"))
API_HASH = os.environ.get("TG_API_HASH", "7f2c668772b9860370cec8a316ddf15e")
BOT_TOKEN = os.environ.get(
    "TG_BOT_TOKEN", "9192153598:AAFpGc1GVDffKPHT8YhjoCEjCVK9OQj0rUU"
)
DB_PATH = os.environ.get("BOT_DB_PATH", "bot_data.db")
DEFAULT_DELAY_SECONDS = 60

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("AutoDeleteBot")


# ---------------------------------------------------------------------------
# Render Health-Check HTTP Server (keeps Free Web Service port open)
# ---------------------------------------------------------------------------
async def start_health_server() -> asyncio.AbstractServer:
    port = int(os.environ.get("PORT", "10000"))

    async def handle_http(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            await reader.read(1024)
            response = (
                "HTTP/1.1 200 OK\r\n"
                "Content-Type: text/plain\r\n"
                "Content-Length: 2\r\n"
                "Connection: close\r\n\r\nOK"
            )
            writer.write(response.encode())
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle_http, "0.0.0.0", port)
    logger.info("Health check server listening on port %s", port)
    return server


# ---------------------------------------------------------------------------
# SQLite Storage
# ---------------------------------------------------------------------------
def init_db() -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                phone TEXT,
                session_string TEXT,
                delay_seconds INTEGER NOT NULL DEFAULT 60,
                enabled INTEGER NOT NULL DEFAULT 1
            )
            """
        )
        conn.commit()


def save_user_session(
    user_id: int,
    phone: str,
    session_string: str,
    delay_seconds: int = DEFAULT_DELAY_SECONDS,
    enabled: int = 1,
) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO users (user_id, phone, session_string, delay_seconds, enabled)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                phone = excluded.phone,
                session_string = excluded.session_string,
                enabled = excluded.enabled
            """,
            (user_id, phone, session_string, delay_seconds, enabled),
        )
        conn.commit()


def get_user(user_id: int) -> Optional[dict]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM users WHERE user_id = ?", (user_id,)
        ).fetchone()
        return dict(row) if row else None


def get_all_users() -> list[dict]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM users WHERE session_string IS NOT NULL"
        ).fetchall()
        return [dict(r) for r in rows]


def update_user_delay(user_id: int, delay_seconds: int) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE users SET delay_seconds = ? WHERE user_id = ?",
            (delay_seconds, user_id),
        )
        conn.commit()


def update_user_enabled(user_id: int, enabled: bool) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE users SET enabled = ? WHERE user_id = ?",
            (1 if enabled else 0, user_id),
        )
        conn.commit()


def delete_user(user_id: int) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM users WHERE user_id = ?", (user_id,))
        conn.commit()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def parse_duration(text: str) -> Optional[int]:
    """Parse duration like '10s', '5m', '2h', '1d', or plain seconds '30'."""
    text = text.strip().lower()
    match = re.fullmatch(r"(\d+)\s*([smhd]?)", text)
    if not match:
        return None
    value = int(match.group(1))
    unit = match.group(2) or "s"
    multipliers = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    seconds = value * multipliers[unit]
    return seconds if seconds > 0 else None


def format_duration(seconds: int) -> str:
    if seconds % 86400 == 0:
        return f"{seconds // 86400}d"
    if seconds % 3600 == 0:
        return f"{seconds // 3600}h"
    if seconds % 60 == 0:
        return f"{seconds // 60}m"
    return f"{seconds}s"


# ---------------------------------------------------------------------------
# Runtime State
# ---------------------------------------------------------------------------
bot = TelegramClient("bot_session", API_ID, API_HASH)
active_user_clients: Dict[int, TelegramClient] = {}
login_states: Dict[int, dict] = {}


async def cleanup_login_state(user_id: int) -> None:
    state = login_states.pop(user_id, None)
    if state and state.get("client"):
        try:
            await state["client"].disconnect()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Userbot Auto-Delete Handler
# ---------------------------------------------------------------------------
async def start_user_client(user_id: int, session_string: str) -> bool:
    old_client = active_user_clients.pop(user_id, None)
    if old_client:
        try:
            await old_client.disconnect()
        except Exception:
            pass

    client = TelegramClient(StringSession(session_string), API_ID, API_HASH)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            logger.warning("User %s session is no longer authorized.", user_id)
            delete_user(user_id)
            return False
    except AuthKeyUnregisteredError:
        logger.warning("User %s auth key unregistered.", user_id)
        delete_user(user_id)
        return False
    except Exception as exc:
        logger.error("Failed to start user client for %s: %s", user_id, exc)
        return False

    @client.on(events.NewMessage(outgoing=True))
    async def on_outgoing_group_message(event: events.NewMessage.Event) -> None:
        if not event.is_group:
            return

        user_row = get_user(user_id)
        if not user_row or not user_row["enabled"]:
            return

        delay = int(user_row["delay_seconds"])
        chat_id = event.chat_id
        msg_id = event.id

        async def delete_after_delay() -> None:
            await asyncio.sleep(delay)
            latest_row = get_user(user_id)
            if not latest_row or not latest_row["enabled"]:
                return
            try:
                await client.delete_messages(chat_id, [msg_id], revoke=True)
            except Exception as del_err:
                logger.debug(
                    "Could not delete msg %s in chat %s for user %s: %s",
                    msg_id,
                    chat_id,
                    user_id,
                    del_err,
                )

        asyncio.create_task(delete_after_delay())

    active_user_clients[user_id] = client
    logger.info("Userbot started for user_id=%s", user_id)
    return True


# ---------------------------------------------------------------------------
# Bot UI & Commands
# ---------------------------------------------------------------------------
def timer_keyboard() -> list:
    return [
        [
            Button.inline("10 sec", b"set_delay:10"),
            Button.inline("30 sec", b"set_delay:30"),
            Button.inline("1 min", b"set_delay:60"),
        ],
        [
            Button.inline("5 min", b"set_delay:300"),
            Button.inline("15 min", b"set_delay:900"),
            Button.inline("1 hour", b"set_delay:3600"),
        ],
    ]


@bot.on(events.NewMessage(pattern=r"^/start$"))
async def handle_start(event: events.NewMessage.Event) -> None:
    if not event.is_private:
        return
    user_id = event.sender_id
    user = get_user(user_id)

    if user and user.get("session_string"):
        status = "Active (ON)" if user["enabled"] else "Paused (OFF)"
        delay_str = format_duration(user["delay_seconds"])
        await event.respond(
            f"Aapka Telegram account already logged in hai.\n\n"
            f"**Status:** {status}\n"
            f"**Auto-Delete Timer:** {delay_str}\n\n"
            "Niche diye buttons se timer set karein ya commands use karein:\n"
            "• `/settime 30s` (ya `5m`, `1h`)\n"
            "• `/toggle` (Auto-delete ON/OFF)\n"
            "• `/status` (Details dekhein)\n"
            "• `/logout` (Account disconnect karein)",
            buttons=timer_keyboard(),
        )
        return

    await cleanup_login_state(user_id)
    login_states[user_id] = {"step": "awaiting_phone"}
    await event.respond(
        "Welcome! Main aapke Telegram groups me bheje gaye messages ko "
        "set kiye gaye time ke baad automatically delete kar sakta hoon.\n\n"
        "Shuru karne ke liye apna **Telegram phone number** country code ke saath bhejein.\n"
        "Example: `+919876543210`\n\n"
        "Cancel karne ke liye `/cancel` bhejein."
    )


@bot.on(events.NewMessage(pattern=r"^/login$"))
async def handle_login_cmd(event: events.NewMessage.Event) -> None:
    if not event.is_private:
        return
    user_id = event.sender_id
    await cleanup_login_state(user_id)
    login_states[user_id] = {"step": "awaiting_phone"}
    await event.respond(
        "Apna **Telegram phone number** country code ke saath bhejein (e.g., `+919876543210`).\n"
        "Cancel karne ke liye `/cancel` bhejein."
    )


@bot.on(events.NewMessage(pattern=r"^/cancel$"))
async def handle_cancel(event: events.NewMessage.Event) -> None:
    if not event.is_private:
        return
    await cleanup_login_state(event.sender_id)
    await event.respond("Process cancel kar diya gaya hai. Dubara start karne ke liye `/start` bhejein.")


@bot.on(events.NewMessage(pattern=r"^/settime(?:\s+(.+))?$"))
async def handle_settime(event: events.NewMessage.Event) -> None:
    if not event.is_private:
        return
    user_id = event.sender_id
    user = get_user(user_id)
    if not user or not user.get("session_string"):
        await event.respond("Pehle `/start` bhej kar apna Telegram account login karein.")
        return

    arg = event.pattern_match.group(1)
    if not arg:
        await event.respond(
            "Group messages delete karne ka time duration select karein ya `/settime 45s` likhein:",
            buttons=timer_keyboard(),
        )
        return

    seconds = parse_duration(arg)
    if not seconds:
        await event.respond(
            "Invalid format! Examples: `/settime 15s`, `/settime 5m`, `/settime 1h`"
        )
        return

    update_user_delay(user_id, seconds)
    await event.respond(
        f"Auto-delete timer **{format_duration(seconds)}** set ho gaya hai. "
        "Ab kisi bhi group me aapka bheja hua message is time ke baad delete ho jayega."
    )


@bot.on(events.CallbackQuery(pattern=rb"^set_delay:(\d+)$"))
async def handle_delay_button(event: events.CallbackQuery.Event) -> None:
    user_id = event.sender_id
    user = get_user(user_id)
    if not user or not user.get("session_string"):
        await event.answer("Pehle /start se login karein.", alert=True)
        return

    seconds = int(event.pattern_match.group(1).decode())
    update_user_delay(user_id, seconds)
    await event.answer(f"Timer set to {format_duration(seconds)}")
    await event.edit(
        f"Auto-delete timer **{format_duration(seconds)}** set ho gaya hai!\n"
        f"Status: **{'Active (ON)' if user['enabled'] else 'Paused (OFF)'}**",
        buttons=timer_keyboard(),
    )


@bot.on(events.NewMessage(pattern=r"^/toggle$"))
async def handle_toggle(event: events.NewMessage.Event) -> None:
    if not event.is_private:
        return
    user_id = event.sender_id
    user = get_user(user_id)
    if not user or not user.get("session_string"):
        await event.respond("Pehle `/start` bhej kar login karein.")
        return

    new_state = not bool(user["enabled"])
    update_user_enabled(user_id, new_state)
    await event.respond(
        f"Auto-delete ab **{'ON (Active)' if new_state else 'OFF (Paused)'}** hai."
    )


@bot.on(events.NewMessage(pattern=r"^/status$"))
async def handle_status(event: events.NewMessage.Event) -> None:
    if not event.is_private:
        return
    user_id = event.sender_id
    user = get_user(user_id)
    if not user or not user.get("session_string"):
        await event.respond("Koi account logged in nahi hai. Login karne ke liye `/start` bhejein.")
        return

    is_running = user_id in active_user_clients
    await event.respond(
        f"**Account:** `{user['phone']}`\n"
        f"**Client Connected:** {'Yes' if is_running else 'No'}\n"
        f"**Auto-Delete:** {'ON' if user['enabled'] else 'OFF'}\n"
        f"**Timer:** {format_duration(user['delay_seconds'])}"
    )


@bot.on(events.NewMessage(pattern=r"^/logout$"))
async def handle_logout(event: events.NewMessage.Event) -> None:
    if not event.is_private:
        return
    user_id = event.sender_id
    client = active_user_clients.pop(user_id, None)
    if client:
        try:
            await client.log_out()
        except Exception:
            await client.disconnect()
    delete_user(user_id)
    await cleanup_login_state(user_id)
    await event.respond("Aapka account logout aur session delete kar diya gaya hai.")


# ---------------------------------------------------------------------------
# Login Flow (Phone -> OTP -> Optional 2FA Password)
# ---------------------------------------------------------------------------
@bot.on(events.NewMessage)
async def handle_login_steps(event: events.NewMessage.Event) -> None:
    if not event.is_private or not event.raw_text:
        return
    text = event.raw_text.strip()
    if text.startswith("/"):
        return

    user_id = event.sender_id
    state = login_states.get(user_id)
    if not state:
        return

    step = state.get("step")

    if step == "awaiting_phone":
        phone = re.sub(r"[\s\-()]", "", text)
        if not phone.startswith("+") or not phone[1:].isdigit():
            await event.respond(
                "Please valid phone number country code ke saath bhejein. Example: `+919876543210`"
            )
            return

        client = TelegramClient(StringSession(), API_ID, API_HASH)
        try:
            await client.connect()
            sent_code = await client.send_code_request(phone)
        except PhoneNumberInvalidError:
            await client.disconnect()
            await event.respond("Ye phone number valid nahi hai. Sahi number dubara bhejein.")
            return
        except FloodWaitError as fw:
            await client.disconnect()
            await event.respond(
                f"Telegram rate limit lag gaya hai. {fw.seconds} seconds baad try karein."
            )
            await cleanup_login_state(user_id)
            return
        except Exception as exc:
            await client.disconnect()
            await event.respond(f"OTP bhejne me error aaya: `{exc}`")
            await cleanup_login_state(user_id)
            return

        login_states[user_id] = {
            "step": "awaiting_otp",
            "client": client,
            "phone": phone,
            "phone_code_hash": sent_code.phone_code_hash,
        }
        await event.respond(
            "Aapke Telegram app/number par **OTP** bhej diya gaya hai.\n\n"
            "**Important:** Telegram security ki wajah se seedha code bhejne par OTP expire ho sakta hai, "
            "isliye OTP ke digits ke beech space ya dot lagakar bhejein.\n"
            "Example: `1 2 3 4 5`"
        )

    elif step == "awaiting_otp":
        otp_code = re.sub(r"\D", "", text)
        if not otp_code:
            await event.respond("Please valid numeric OTP bhejein (e.g., `1 2 3 4 5`).")
            return

        client: TelegramClient = state["client"]
        phone: str = state["phone"]
        phone_code_hash: str = state["phone_code_hash"]

        try:
            await client.sign_in(
                phone=phone, code=otp_code, phone_code_hash=phone_code_hash
            )
        except SessionPasswordNeededError:
            state["step"] = "awaiting_2fa"
            await event.respond(
                "Aapke account par **Two-Step Verification (2FA Password)** laga hai. "
                "Please apna 2FA password bhejein:"
            )
            return
        except PhoneCodeInvalidError:
            await event.respond("Galat OTP hai! Dubara sahi OTP bhejein.")
            return
        except PhoneCodeExpiredError:
            await cleanup_login_state(user_id)
            await event.respond(
                "OTP expire ho gaya hai. Dubara login karne ke liye `/start` bhejein."
            )
            return
        except Exception as exc:
            await cleanup_login_state(user_id)
            await event.respond(f"Login failed: `{exc}`")
            return

        await finalize_login(event, user_id, phone, client)

    elif step == "awaiting_2fa":
        client = state["client"]
        phone = state["phone"]
        try:
            await client.sign_in(password=text)
        except PasswordHashInvalidError:
            await event.respond("Galat 2FA password! Dubara sahi password bhejein.")
            return
        except Exception as exc:
            await cleanup_login_state(user_id)
            await event.respond(f"2FA login failed: `{exc}`")
            return

        await finalize_login(event, user_id, phone, client)


async def finalize_login(
    event: events.NewMessage.Event,
    user_id: int,
    phone: str,
    client: TelegramClient,
) -> None:
    session_string = client.session.save()
    await client.disconnect()
    login_states.pop(user_id, None)

    save_user_session(user_id, phone, session_string, DEFAULT_DELAY_SECONDS, 1)
    started = await start_user_client(user_id, session_string)

    if started:
        await event.respond(
            "Login successful! Ab bot aapke account se connected hai.\n\n"
            f"Default auto-delete timer **{format_duration(DEFAULT_DELAY_SECONDS)}** set hai.\n"
            "Aap kisi bhi group me jo message bhejenge, vo set time ke baad automatically delete ho jayega.\n\n"
            "Timer change karne ke liye niche buttons use karein ya `/settime 30s` likhein:",
            buttons=timer_keyboard(),
        )
    else:
        await event.respond("Session save hua par client start karne me error aaya. `/start` dubara try karein.")


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------
async def main() -> None:
    init_db()
    health_server = await start_health_server()
    await bot.start(bot_token=BOT_TOKEN)
    logger.info("Control bot started.")

    for user in get_all_users():
        await start_user_client(user["user_id"], user["session_string"])

    try:
        await bot.run_until_disconnected()
    finally:
        health_server.close()
        await health_server.wait_closed()


if __name__ == "__main__":
    asyncio.run(main())
