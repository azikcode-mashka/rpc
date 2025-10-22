import asyncio
import os
import random
import string
from datetime import datetime, timedelta
from typing import Dict, Optional

from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command
from aiogram.client.default import DefaultBotProperties
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

# ========== Config ==========
load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_USER_ID = int(os.getenv("ADMIN_USER_ID", "0"))          # required for admin-only commands
LOG_CHANNEL_ID = os.getenv("LOG_CHANNEL_ID", "").strip()      # optional: channel to log first-time users

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is missing. Put it in .env")
if not ADMIN_USER_ID:
    raise RuntimeError("ADMIN_USER_ID is missing. Put it in .env")

def _parse_chat_id(s: str):
    # Accept -100... integers or @username strings; return None if empty
    if not s:
        return None
    return int(s) if s.lstrip("-").isdigit() else s

LOG_CHAT = _parse_chat_id(LOG_CHANNEL_ID)

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
dp = Dispatcher(storage=MemoryStorage())

# ========== In-memory user tracking (no DB) ==========
# users[user_id] = {"name": "<Full Name>", "username": "@handle" or ""}
users: Dict[int, Dict[str, str]] = {}

async def log_new_user(u: types.User):
    """One-time 'new user' notification to the log channel (per process run)."""
    if not LOG_CHAT:
        return
    name = u.full_name or (u.username and f"@{u.username}") or str(u.id)
    uname = f" (@{u.username})" if u.username else ""
    mention = f'<a href="tg://user?id={u.id}">{name}</a>'
    text = (
        "🆕 <b>New user</b>\n"
        f"👤 {mention}{uname}\n"
        f"🆔 <code>{u.id}</code>"
    )
    try:
        await bot.send_message(LOG_CHAT, text, disable_web_page_preview=True)
    except Exception:
        pass  # best-effort

def track_user(u: types.User) -> bool:
    """
    Track user in memory and log to channel if first time this run.
    Returns True if newly added; False otherwise.
    """
    if not u:
        return False
    is_new = u.id not in users
    users[u.id] = {
        "name": u.full_name or (u.username and f"@{u.username}") or str(u.id),
        "username": f"@{u.username}" if u.username else "",
    }
    if is_new:
        asyncio.create_task(log_new_user(u))
    return is_new

def users_summary(limit: int = 50) -> str:
    total = len(users)
    if total == 0:
        return "📭 No users yet (this session)."
    lines = []
    for i, (uid, meta) in enumerate(list(users.items())[:limit], start=1):
        label = meta["username"] or meta["name"]
        lines.append(f"{i}. {label} — <code>{uid}</code>")
    more = f"\n… and <b>{total - limit}</b> more." if total > limit else ""
    return f"👥 Users (this session): <b>{total}</b>\n" + "\n".join(lines) + more

def menu_text(is_admin: bool) -> str:
    base = (
        "👋 Hi! Play <b>Rock–Paper–Scissors</b>.\n\n"
        "Single-player: /rps\n"
        "Two-player (duel): /duel\n"
        "Other: /score • /reset • /help"
    )
    if is_admin:
        base += " • /users"
    return base

# ========== Game definitions ==========
MOVES = {
    "rock": {"emoji": "🪨", "beats": "scissors"},
    "paper": {"emoji": "📄", "beats": "rock"},
    "scissors": {"emoji": "✂️", "beats": "paper"},
}

def decide(user_move: str, opp_move: str) -> str:
    if user_move == opp_move:
        return "tie"
    return "win" if MOVES[user_move]["beats"] == opp_move else "loss"

def kb_rps(prefix: str) -> InlineKeyboardMarkup:
    # prefix distinguishes different game contexts, e.g., "rps" vs "r2:<code>"
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🪨 Rock", callback_data=f"{prefix}:rock"),
        InlineKeyboardButton(text="📄 Paper", callback_data=f"{prefix}:paper"),
        InlineKeyboardButton(text="✂️ Scissors", callback_data=f"{prefix}:scissors"),
    ]])

# ========== Scores ==========
# Per-user overall scores (bot + duels combined)
scores: Dict[int, Dict[str, int]] = {}   # {uid: {"wins":..,"losses":..,"ties":..}}
def init_user(uid: int):
    scores.setdefault(uid, {"wins": 0, "losses": 0, "ties": 0})

def score_line(uid: int) -> str:
    s = scores[uid]
    return f"🏆 Wins: <b>{s['wins']}</b> • ❌ Losses: <b>{s['losses']}</b> • 🤝 Ties: <b>{s['ties']}</b>"

# ========== DUEL ROOMS (in-memory) ==========
# rooms[code] = {
#   "host_id": int, "host_name": str,
#   "guest_id": Optional[int], "guest_name": Optional[str],
#   "created": datetime, "moves": {uid: "rock"|"paper"|"scissors"},
# }
rooms: Dict[str, Dict] = {}
ROOM_TTL = timedelta(minutes=30)

def _code() -> str:
    return "".join(random.choice(string.ascii_uppercase + string.digits) for _ in range(6))

async def get_bot_username() -> Optional[str]:
    me = await bot.get_me()
    return me.username

def purge_old_rooms():
    now = datetime.utcnow()
    dead = [c for c, r in rooms.items() if now - r["created"] > ROOM_TTL]
    for c in dead:
        rooms.pop(c, None)

def room_summary(code: str) -> str:
    r = rooms.get(code)
    if not r:
        return "Room not found."
    host = r['host_name']
    guest = r['guest_name'] or "—"
    return f"🎮 Room: <code>{code}</code>\n👑 Host: <b>{host}</b>\n🧑‍🤝‍🧑 Guest: <b>{guest}</b>"

def kb_duel_wait(code: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔁 Refresh", callback_data=f"room:{code}:refresh")]
    ])

def kb_duel_moves(code: str) -> InlineKeyboardMarkup:
    # Prefix r2:<code> so callback looks like "r2:ABC123:rock"
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🪨 Rock", callback_data=f"r2:{code}:rock"),
        InlineKeyboardButton(text="📄 Paper", callback_data=f"r2:{code}:paper"),
        InlineKeyboardButton(text="✂️ Scissors", callback_data=f"r2:{code}:scissors"),
    ]])

def kb_duel_again(code_new: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="▶️ Play again", callback_data=f"room:{code_new}:again")]
    ])

# ========== Commands ==========
@dp.message(Command("start"))
async def cmd_start(m: types.Message):
    track_user(m.from_user)
    init_user(m.from_user.id)

    # deep-link join support
    args = (m.text or "").split(maxsplit=1)
    if len(args) == 2 and args[1].startswith("join_"):
        code = args[1][5:].strip().upper()
        await join_room_flow(m, code)
        return

    is_admin = m.from_user.id == ADMIN_USER_ID
    await m.answer(menu_text(is_admin))

@dp.message(Command("help"))
async def cmd_help(m: types.Message):
    track_user(m.from_user)
    is_admin = m.from_user.id == ADMIN_USER_ID
    text = (
        "🎮 <b>How to play</b>\n"
        "• /rps — vs bot\n"
        "• /duel — create a private room (send link/code to a friend)\n"
        "• Your friend clicks the link (or /start join_CODE) to join\n"
        "• Both pick moves; result sent to both chats\n\n"
        "• /score — your stats • /reset — reset your stats"
    )
    if is_admin:
        text += " • /users"
    await m.answer(text)

@dp.message(Command("users"))
async def cmd_users(m: types.Message):
    # Admin-only
    if m.from_user.id != ADMIN_USER_ID:
        await m.answer("⛔️ You are not authorized to use this command.")
        return
    await m.answer(users_summary())

@dp.message(Command("score"))
async def cmd_score(m: types.Message):
    track_user(m.from_user)
    init_user(m.from_user.id)
    await m.answer(score_line(m.from_user.id))

@dp.message(Command("reset"))
async def cmd_reset(m: types.Message):
    track_user(m.from_user)
    init_user(m.from_user.id)
    scores[m.from_user.id] = {"wins": 0, "losses": 0, "ties": 0}
    await m.answer("✅ Scores reset.\n" + score_line(m.from_user.id))

# === Single-player ===
@dp.message(Command("rps"))
async def cmd_rps(m: types.Message):
    track_user(m.from_user)
    init_user(m.from_user.id)
    await m.answer("Choose your move:", reply_markup=kb_rps("rps"))

@dp.callback_query(F.data.startswith("rps:"))
async def cb_rps(call: types.CallbackQuery):
    track_user(call.from_user)
    uid = call.from_user.id
    init_user(uid)

    user_move = call.data.split(":")[1]
    bot_move = random.choice(list(MOVES.keys()))
    res = decide(user_move, bot_move)
    if res == "win":
        scores[uid]["wins"] += 1
        verdict = "You <b>WIN</b> 🎉"
    elif res == "loss":
        scores[uid]["losses"] += 1
        verdict = "You <b>LOSE</b> 😵"
    else:
        scores[uid]["ties"] += 1
        verdict = "<b>TIE</b> 🤝"

    text = (
        f"🫵 You: {MOVES[user_move]['emoji']} <b>{user_move.title()}</b>\n"
        f"🤖 Bot: {MOVES[bot_move]['emoji']} <b>{bot_move.title()}</b>\n\n"
        f"{verdict}\n\n{score_line(uid)}\n\nPlay again:"
    )
    try:
        await call.message.edit_text(text, reply_markup=kb_rps("rps"))
    except Exception:
        await call.message.answer(text, reply_markup=kb_rps("rps"))
    await call.answer()

# === Two-player (duel) ===
@dp.message(Command("duel"))
async def cmd_duel(m: types.Message):
    track_user(m.from_user)
    purge_old_rooms()
    uid = m.from_user.id
    name = m.from_user.full_name
    code = _code()
    rooms[code] = {
        "host_id": uid,
        "host_name": name,
        "guest_id": None,
        "guest_name": None,
        "created": datetime.utcnow(),
        "moves": {}
    }
    username = await get_bot_username()
    link = f"https://t.me/{username}?start=join_{code}" if username else f"(Open bot and send /start join_{code})"

    await m.answer(
        f"✅ Duel room created!\n\n{room_summary(code)}\n\n"
        f"Invite your friend with this link:\n{link}\n\n"
        "Waiting for guest to join…",
        reply_markup=kb_duel_wait(code)
    )

@dp.callback_query(F.data.startswith("room:"))
async def cb_room(call: types.CallbackQuery):
    track_user(call.from_user)
    # Variants: room:<code>:refresh  or  room:<newcode>:again
    _, code, action = call.data.split(":", maxsplit=2)
    purge_old_rooms()
    r = rooms.get(code)
    if action == "refresh":
        if not r:
            await call.message.edit_text("❌ Room expired or not found.")
            return
        await call.message.edit_text(room_summary(code), reply_markup=kb_duel_wait(code))
        await call.answer("Refreshed")
        return
    if action == "again":
        uid = call.from_user.id
        name = call.from_user.full_name
        new_code = _code()
        rooms[new_code] = {
            "host_id": uid,
            "host_name": name,
            "guest_id": None,
            "guest_name": None,
            "created": datetime.utcnow(),
            "moves": {}
        }
        username = await get_bot_username()
        link = f"https://t.me/{username}?start=join_{new_code}" if username else f"(Open bot and send /start join_{new_code})"
        await call.message.edit_text(
            f"✅ New duel room!\n\n{room_summary(new_code)}\n\nInvite link:\n{link}\n\nWaiting for guest…",
            reply_markup=kb_duel_wait(new_code)
        )
        await call.answer()
        return

@dp.callback_query(F.data.startswith("r2:"))
async def cb_duel_move(call: types.CallbackQuery):
    track_user(call.from_user)
    # r2:<code>:<move>
    _, code, move = call.data.split(":", maxsplit=2)
    purge_old_rooms()
    r = rooms.get(code)
    if not r:
        await call.answer("Room expired.", show_alert=True)
        return

    uid = call.from_user.id

    # Ensure user is part of the room
    if uid not in (r["host_id"], r.get("guest_id")):
        await call.answer("You are not in this room.", show_alert=True)
        return

    r["moves"][uid] = move
    await call.answer(f"You picked {move.title()} {MOVES[move]['emoji']}")

    # If both moved, resolve
    if r.get("guest_id") and len(r["moves"]) == 2:
        host_id = r["host_id"]
        guest_id = r["guest_id"]
        host_move = r["moves"][host_id]
        guest_move = r["moves"][guest_id]

        res_host = decide(host_move, guest_move)
        res_guest = "tie" if res_host == "tie" else ("win" if res_host == "loss" else "loss")

        # Update scores
        init_user(host_id); init_user(guest_id)
        for uid_, res in ((host_id, res_host), (guest_id, res_guest)):
            if res == "win": scores[uid_]["wins"] += 1
            elif res == "loss": scores[uid_]["losses"] += 1
            else: scores[uid_]["ties"] += 1

        # Messages
        host_text = (
            f"👑 You: {MOVES[host_move]['emoji']} <b>{host_move.title()}</b>\n"
            f"🧑‍🤝‍🧑 Opponent: {MOVES[guest_move]['emoji']} <b>{guest_move.title()}</b>\n\n"
            f"{'You <b>WIN</b> 🎉' if res_host=='win' else ('You <b>LOSE</b> 😵' if res_host=='loss' else '<b>TIE</b> 🤝')}\n\n"
            f"{score_line(host_id)}"
        )
        guest_text = (
            f"👑 You: {MOVES[guest_move]['emoji']} <b>{guest_move.title()}</b>\n"
            f"🧑‍🤝‍🧑 Opponent: {MOVES[host_move]['emoji']} <b>{host_move.title()}</b>\n\n"
            f"{'You <b>WIN</b> 🎉' if res_guest=='win' else ('You <b>LOSE</b> 😵' if res_guest=='loss' else '<b>TIE</b> 🤝')}\n\n"
            f"{score_line(guest_id)}"
        )

        # Fresh room for rematch
        new_code = _code()
        rooms[new_code] = {
            "host_id": host_id,
            "host_name": r["host_name"],
            "guest_id": None,
            "guest_name": None,
            "created": datetime.utcnow(),
            "moves": {}
        }

        # Notify both players
        try:
            await bot.send_message(chat_id=host_id, text=host_text, reply_markup=kb_duel_again(new_code))
        except Exception:
            pass
        try:
            await bot.send_message(chat_id=guest_id, text=guest_text, reply_markup=kb_duel_again(new_code))
        except Exception:
            pass

        # Destroy finished room
        rooms.pop(code, None)

    else:
        # One player moved; keep waiting
        try:
            await call.message.edit_text(
                "Move received. Waiting for the opponent…", reply_markup=kb_duel_moves(code)
            )
        except Exception:
            pass

# ========== Deep-link join flow ==========
async def join_room_flow(m: types.Message, code: str):
    track_user(m.from_user)
    purge_old_rooms()
    code = code.upper()
    r = rooms.get(code)
    if not r:
        await m.answer("❌ Room not found or expired.")
        return

    uid = m.from_user.id
    name = m.from_user.full_name

    if uid == r["host_id"]:
        await m.answer(f"You created this room.\n\n{room_summary(code)}")
        return

    if r["guest_id"] and r["guest_id"] != uid:
        await m.answer("Room already has a guest.")
        return

    # Join as guest
    r["guest_id"] = uid
    r["guest_name"] = name

    await m.answer(
        f"✅ You joined the room!\n\n{room_summary(code)}\n\nPick your move:",
        reply_markup=kb_duel_moves(code),
    )
    try:
        await bot.send_message(
            chat_id=r["host_id"],
            text=f"🧑‍🤝‍🧑 <b>{name}</b> joined your room.\n\nPick your move:",
            reply_markup=kb_duel_moves(code),
        )
    except Exception:
        pass

# ========== Admin: broadcast to all tracked users ==========
@dp.message(Command("broadcast"))
async def cmd_broadcast(m: types.Message):
    if m.from_user.id != ADMIN_USER_ID:
        await m.answer("⛔️ Admins only.")
        return

    parts = (m.text or "").split(maxsplit=1)
    payload = None
    if len(parts) == 2 and parts[1].strip():
        payload = parts[1].strip()
    elif m.reply_to_message:
        payload = m.reply_to_message.text or m.reply_to_message.caption

    if not payload:
        await m.answer("Usage:\n/broadcast Your message here\n—or reply to a message with /broadcast")
        return

    targets = list(users.keys())
    if not targets:
        await m.answer("No tracked users to broadcast to (this session).")
        return

    await m.answer(f"📣 Broadcasting to <b>{len(targets)}</b> users…")

    sent = 0
    failed = 0
    for uid in targets:
        try:
            await bot.send_message(uid, payload)
            sent += 1
            await asyncio.sleep(0.05)  # gentle pacing
        except Exception:
            failed += 1

    await m.answer(f"✅ Done.\nSent: <b>{sent}</b> • Failed: <b>{failed}</b> • Total: <b>{len(targets)}</b>")

# ========== Runner ==========
async def main():
    print("🤖 RPS bot (vs bot + duels) — user tracking + channel log + admin-only /users + broadcast")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
