# bot.py
# Telebot (pyTelegramBotAPI) implementation with JSON storage:
# employees.json, pending.json, invites.json, violations.json, appeals.json, blocked_users.json, appeal_pending.json
# Features: verification -> one-time invite -> detect misuse -> mark banned (bot-local) -> appeals -> admin panel

import telebot
from telebot import types
import json
import os
import time
import threading
import logging
from typing import Dict, Any
from datetime import datetime

TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = 7740364880  # ← ТВОЙ Telegram ID
SECRET_CHAT_ID = -1003425290272  # ← ID секретного чата

bot = telebot.TeleBot(TOKEN)

# filenames
EMPLOYEES_FILE = "employees.json"          # users who are actually in the group (in_group, left_group, etc.)
PENDING_FILE = "pending.json"              # registration + invited states (pending_review, invited)
INVITES_FILE = "invites.json"              # invite_link -> meta
VIOLATIONS_FILE = "violations.json"        # violation logs
APPEALS_FILE = "appeals.json"              # formal appeals records
BLOCKED_FILE = "blocked_users.json"        # bot-local bans
APPEAL_PENDING_FILE = "appeal_pending.json"  # staged appeal drafts (text/photo)

# thread locks for safe file access
locks = {}
for p in [EMPLOYEES_FILE, PENDING_FILE, INVITES_FILE, VIOLATIONS_FILE, APPEALS_FILE, BLOCKED_FILE, APPEAL_PENDING_FILE]:
    locks[p] = threading.Lock()

# setup logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s | %(levelname)-8s | %(message)s', datefmt='%H:%M:%S')
log = logging.getLogger(__name__)

# -----------------------
# JSON helpers
# -----------------------
def load_json(path: str) -> Dict[str, Any]:
    if not os.path.exists(path):
        return {}
    with locks[path]:
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            log.error(f"Ошибка чтения {path}: {e}")
            return {}

def save_json(path: str, data: Dict[str, Any]):
    with locks[path]:
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception as e:
            log.error(f"Ошибка сохранения {path}: {e}")

# initialize files if not exist
for p in [EMPLOYEES_FILE, PENDING_FILE, INVITES_FILE, VIOLATIONS_FILE, APPEALS_FILE, BLOCKED_FILE, APPEAL_PENDING_FILE]:
    if not os.path.exists(p):
        save_json(p, {})

# -----------------------
# utility
# -----------------------
def escape_md(text: str) -> str:
    if text is None:
        return ""
    escape_chars = r'\_*[]()~`>#+-=|{}.!'
    return ''.join('\\'+c if c in escape_chars else c for c in str(text))

def now_ts() -> float:
    return time.time()

def readable_ts(ts: float = None) -> str:
    if ts is None:
        ts = time.time()
    try:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(ts)

# -----------------------
# Small helpers
# -----------------------
def is_private_chat(message_or_chat) -> bool:
    # Accept message object or chat object
    try:
        chat = getattr(message_or_chat, "chat", message_or_chat)
        # some events may not have chat.type, handle gracefully
        return getattr(chat, "type", None) == "private"
    except Exception:
        return False

def is_blocked_user(uid: str) -> bool:
    blocked = load_json(BLOCKED_FILE)
    return uid in blocked

def block_user_in_bot(uid: str, reason: str):
    blocked = load_json(BLOCKED_FILE)
    blocked[uid] = {"reason": reason, "ts": now_ts()}
    save_json(BLOCKED_FILE, blocked)
    # update pending or employees
    employees = load_json(EMPLOYEES_FILE)
    pending = load_json(PENDING_FILE)
    if uid in employees:
        employees[uid]["status"] = "banned"
        employees[uid]["banned_ts"] = now_ts()
        save_json(EMPLOYEES_FILE, employees)
    if uid in pending:
        pending[uid]["status"] = "banned"
        pending[uid]["banned_ts"] = now_ts()
        save_json(PENDING_FILE, pending)

def unblock_user_in_bot(uid: str):
    blocked = load_json(BLOCKED_FILE)
    if uid in blocked:
        del blocked[uid]
        save_json(BLOCKED_FILE, blocked)
    # move pending/employee to under_review (admin will decide to invite)
    employees = load_json(EMPLOYEES_FILE)
    pending = load_json(PENDING_FILE)
    if uid in employees:
        employees[uid]["status"] = "under_review"
        save_json(EMPLOYEES_FILE, employees)
    if uid in pending:
        pending[uid]["status"] = "under_review"
        save_json(PENDING_FILE, pending)

def generate_new_invite_for(user_id: str) -> str:
    try:
        expire_ts = int(time.time()) + 15 * 60
        invite_obj = bot.create_chat_invite_link(chat_id=SECRET_CHAT_ID, expire_date=expire_ts, member_limit=1, name=f"inv_new_{user_id}")
        invite_link = invite_obj.invite_link
    except Exception as e:
        log.error(f"Ошибка создания новой ссылки для {user_id}: {e}")
        try:
            invite_obj = bot.create_chat_invite_link(chat_id=SECRET_CHAT_ID)
            invite_link = invite_obj.invite_link
        except Exception as e2:
            log.error(f"Fallback creation failed for {user_id}: {e2}")
            return None

    invites = load_json(INVITES_FILE)
    invites[invite_link] = {"user_id": user_id, "expire": time.time() + 15*60, "used": False, "issued_ts": now_ts()}
    save_json(INVITES_FILE, invites)

    # update pending status (not employees yet)
    pending = load_json(PENDING_FILE)
    if user_id in pending:
        pending[user_id]["status"] = "invited"
        pending[user_id]["last_invite_ts"] = now_ts()
        save_json(PENDING_FILE, pending)

    # send DM
    try:
        bot.send_message(int(user_id), f"Вам выдана новая ссылка:\n{invite_link}\n\nНе пересылайте!", disable_web_page_preview=True)
    except Exception as e:
        log.warning(f"Не удалось отправить новую ссылку пользователю {user_id}: {e}")
        bot.send_message(ADMIN_ID, f"Не могу отправить новую ссылку пользователю {user_id}")

    return invite_link

# -----------------------
# helper: send admin summary message & mark original admin message as processed
# -----------------------
def mark_callback_message_processed(call: types.CallbackQuery, processed_note: str):
    """
    Remove inline keyboard (so buttons cannot be pressed) and append a processed note to the message (if possible).
    This is best-effort: sometimes original message is a photo caption; handle both text and caption.
    """
    try:
        # remove inline keyboard
        if call.message:
            try:
                bot.edit_message_reply_markup(chat_id=call.message.chat.id, message_id=call.message.message_id, reply_markup=None)
            except Exception:
                pass
            # append small processed note where possible (text or caption)
            try:
                if call.message.caption is not None:
                    new_caption = (call.message.caption or "") + f"\n\n{processed_note}"
                    bot.edit_message_caption(chat_id=call.message.chat.id, message_id=call.message.message_id, caption=new_caption)
                elif call.message.text is not None:
                    new_text = (call.message.text or "") + f"\n\n{processed_note}"
                    bot.edit_message_text(new_text, chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode=None)
            except Exception:
                # ignore editing errors
                pass
    except Exception as e:
        log.debug(f"mark_callback_message_processed error: {e}")

def send_admin_action_summary(action: str, user_id: str, name: str = "", room: str = "", extra: str = ""):
    """
    Send a separate summary message to the admin (private chat).
    """
    ts = readable_ts()
    text = (
        f"🔔 Действие: {action}\n"
        f"ID: `{user_id}`\n"
        f"Имя: {escape_md(name)}\n"
        f"Комната: {escape_md(room)}\n"
        f"Время: {ts}\n"
    )
    if extra:
        text += f"\n{escape_md(extra)}\n"
    try:
        bot.send_message(ADMIN_ID, text, parse_mode="Markdown")
    except Exception as e:
        log.error(f"Не удалось отправить summary админу: {e}")

# -----------------------
# Admin command handlers — MUST be defined BEFORE the generic text handler
# (so generic handler will not intercept commands)
# -----------------------

# /start (private)
@bot.message_handler(commands=["start"])
def cmd_start(message: types.Message):
    if not is_private_chat(message):
        return
    uid = str(message.from_user.id)
    # blocked users -> instruct to /appeal
    if is_blocked_user(uid):
        bot.send_message(message.chat.id, "❌ Вы временно заблокированы. Чтобы подать апелляцию — отправьте команду /appeal.")
        return
    employees = load_json(EMPLOYEES_FILE)
    if uid in employees and employees[uid].get("status") in ("in_group", "active", "verified"):
        bot.send_message(message.chat.id, f"С возвращением, {employees[uid].get('name','')}! Ты уже в базе.")
        return
    bot.send_message(message.chat.id,
                     "1) Отправь номер комнаты (1–599)\n"
                     "2) После — пришли фото пропуска, где видно номер комнаты (без подписи)\n\n"
                     "После проверки админ пришлёт одноразовую инвайт-ссылку (1 вход, 15 минут).")

# /appeal (private) - start staged appeal
@bot.message_handler(commands=["appeal"])
def cmd_appeal(message: types.Message):
    if not is_private_chat(message):
        return
    uid = str(message.from_user.id)
    if not is_blocked_user(uid):
        bot.reply_to(message, "У вас нет оснований для апелляции (вы не заблокированы).")
        return
    appeal_pending = load_json(APPEAL_PENDING_FILE)
    appeal_pending[uid] = {"stage": "text", "text": None, "photo_file_id": None, "ts": now_ts()}
    save_json(APPEAL_PENDING_FILE, appeal_pending)
    bot.send_message(message.chat.id, "📝 Опишите причину нарушения одним сообщением (почему ваша ссылка попала к другому или зачем вы её передали).")

# Admin-only commands in private chat
@bot.message_handler(commands=["employees"])
def cmd_employees(message: types.Message):
    if message.from_user.id != ADMIN_ID or not is_private_chat(message):
        return
    employees = load_json(EMPLOYEES_FILE)
    if not employees:
        bot.reply_to(message, "Список проживающих пуст.")
        return
    text = "👥 Проживающие (employees.json):\n\n"
    for uid, info in employees.items():
        text += (
            f"ID: `{uid}`\n"
            f"Имя: {escape_md(info.get('name',''))}\n"
            f"Юзер: @{escape_md(info.get('username',''))}\n"
            f"Комната: {escape_md(info.get('cabinet',''))}\n"
            f"Статус: {escape_md(info.get('status',''))}\n\n"
        )
    bot.send_message(message.chat.id, text, parse_mode="Markdown")

@bot.message_handler(commands=["banned"])
def cmd_banned(message: types.Message):
    if message.from_user.id != ADMIN_ID or not is_private_chat(message):
        return
    blocked = load_json(BLOCKED_FILE)
    if not blocked:
        bot.reply_to(message, "Список заблокированных пуст.")
        return
    text = "⛔ Заблокированные пользователи (bot-local):\n\n"
    pending = load_json(PENDING_FILE)
    employees = load_json(EMPLOYEES_FILE)
    for uid, meta in blocked.items():
        name = pending.get(uid, {}).get("first_name") or employees.get(uid, {}).get("name") or ""
        ts = readable_ts(meta.get("ts"))
        reason = meta.get("reason","")
        text += f"ID: `{uid}`\nИмя: {escape_md(name)}\nПричина: {escape_md(reason)}\nВремя: {ts}\n\n"
    bot.send_message(ADMIN_ID, text, parse_mode="Markdown")

@bot.message_handler(commands=["violators"])
def cmd_violators(message: types.Message):
    if message.from_user.id != ADMIN_ID or not is_private_chat(message):
        return
    violations = load_json(VIOLATIONS_FILE)
    if not violations:
        bot.reply_to(message, "Нарушений не найдено.")
        return
    employees = load_json(EMPLOYEES_FILE)
    grouped = {}
    for vid, v in violations.items():
        uid = v.get("for_user")
        if not uid:
            continue
        grouped.setdefault(uid, []).append(v)
    text = "📛 Нарушители (были нарушителями, сейчас в группе):\n\n"
    found = False
    for uid, items in grouped.items():
        if uid in employees and employees[uid].get("status") in ("in_group","active","verified"):
            found = True
            name = employees[uid].get("name","")
            text += f"ID: `{uid}`\nИмя: {escape_md(name)}\nНарушений: {len(items)}\nПоследнее: {readable_ts(items[-1].get('ts'))}\n\n"
    if not found:
        bot.send_message(ADMIN_ID, "Нет нарушителей, находящихся сейчас в группе.")
        return
    bot.send_message(ADMIN_ID, text, parse_mode="Markdown")

@bot.message_handler(commands=["list_pending"])
def cmd_list_pending(message: types.Message):
    if message.from_user.id != ADMIN_ID or not is_private_chat(message):
        return
    pending = load_json(PENDING_FILE)
    pend = {k:v for k,v in pending.items() if v.get("status") == "pending_review"}
    if not pend:
        bot.reply_to(message, "Нет заявок.")
        return
    text = "Заявки:\n\n"
    for uid, info in pend.items():
        text += f"ID: {uid} — {info.get('first_name','')} — ком. {info.get('cabinet','?')}\n"
    bot.send_message(message.chat.id, text)

@bot.message_handler(commands=["list_invites"])
def cmd_list_invites(message: types.Message):
    if message.from_user.id != ADMIN_ID or not is_private_chat(message):
        return
    invites = load_json(INVITES_FILE)
    if not invites:
        bot.reply_to(message, "Нет активных инвайтов.")
        return
    text = "Инвайты:\n\n"
    for link, meta in invites.items():
        text += f"{link} -> user {meta.get('user_id')} used={meta.get('used')} expire={readable_ts(meta.get('expire'))}\n"
    bot.send_message(message.chat.id, text)

# -----------------------
# generic text handler (registration & appeal text)
# Put AFTER commands so commands are not intercepted
# -----------------------
@bot.message_handler(content_types=['text'])
def handle_texts_and_appeal_text(message: types.Message):
    # If message is a command — do not process here
    if message.text and message.text.startswith("/"):
        return

    if not is_private_chat(message):
        return

    uid = str(message.from_user.id)
    text = message.text.strip()

    # If blocked -> only allow appeal flow
    if is_blocked_user(uid):
        appeal_pending = load_json(APPEAL_PENDING_FILE)
        # stage: waiting for text for appeal
        if uid in appeal_pending and appeal_pending[uid].get("stage") == "text":
            appeal_pending[uid]["text"] = text
            appeal_pending[uid]["stage"] = "photo"
            save_json(APPEAL_PENDING_FILE, appeal_pending)
            bot.send_message(message.chat.id, "Спасибо. Теперь отправьте фото пропуска.")
            return
        bot.send_message(message.chat.id, "❌ Вы заблокированы. Чтобы подать апелляцию — используйте команду /appeal.")
        return

    # If user is in appeal pending (edge case)
    appeal_pending = load_json(APPEAL_PENDING_FILE)
    if uid in appeal_pending and appeal_pending[uid].get("stage") == "text":
        appeal_pending[uid]["text"] = text
        appeal_pending[uid]["stage"] = "photo"
        save_json(APPEAL_PENDING_FILE, appeal_pending)
        bot.send_message(message.chat.id, "Теперь отправьте фото пропуска.")
        return

    # Normal registration flow
    pending = load_json(PENDING_FILE)
    employees = load_json(EMPLOYEES_FILE)

    # if already in employees (in group) — ignore
    if uid in employees and employees[uid].get("status") in ("in_group","active","verified"):
        return

    # waiting for photo
    if uid in pending and pending[uid].get("waiting_for") == "photo":
        bot.reply_to(message, "Жду фото пропуска.")
        return

    # expect numeric cabinet
    if not text.isdigit():
        return
    cab = int(text)
    if not (1 <= cab <= 599):
        bot.reply_to(message, "Комната должена быть 1–599.")
        return

    pending[uid] = {
        "cabinet": str(cab),
        "first_name": message.from_user.first_name or "",
        "username": message.from_user.username or "",
        "waiting_for": "photo",
        "status": "pending_creation",
        "ts": now_ts()
    }
    save_json(PENDING_FILE, pending)
    bot.reply_to(message, f"Комната {cab} принята. Теперь пришлите фото пропуска.")

# Photo handler (private) - handles registration photo and appeal photo
@bot.message_handler(content_types=['photo'])
def handle_photo(message: types.Message):
    if not is_private_chat(message):
        return

    uid = str(message.from_user.id)
    # Appeal flow photo
    appeal_pending = load_json(APPEAL_PENDING_FILE)
    if uid in appeal_pending and appeal_pending[uid].get("stage") == "photo":
        file_id = message.photo[-1].file_id
        appeal_pending[uid]["photo_file_id"] = file_id
        appeal_pending[uid]["stage"] = "submitted"
        save_json(APPEAL_PENDING_FILE, appeal_pending)

        # create a formal appeal entry in APPEALS_FILE
        appeals = load_json(APPEALS_FILE)
        aid = str(int(time.time() * 1000))
        appeals[aid] = {
            "user_id": uid,
            "text": appeal_pending[uid].get("text"),
            "photo_file_id": file_id,
            "status": "pending",
            "ts": now_ts(),
            "admin_reply": None
        }
        save_json(APPEALS_FILE, appeals)

        # remove from appeal_pending
        try:
            del appeal_pending[uid]
            save_json(APPEAL_PENDING_FILE, appeal_pending)
        except KeyError:
            pass

        # notify admin with inline controls
        markup = types.InlineKeyboardMarkup()
        markup.add(
            types.InlineKeyboardButton("Разблокировать + новая ссылка", callback_data=f"ap_newlink_{aid}"),
            types.InlineKeyboardButton("Оставить в бане", callback_data=f"ap_reject_{aid}")
        )
        try:
            bot.send_photo(ADMIN_ID, file_id, caption=f"📣 Апелляция {aid} от {uid}\nТекст:\n{escape_md(appeals[aid]['text'])}", reply_markup=markup)
        except Exception:
            bot.send_message(ADMIN_ID, f"📣 Апелляция {aid} от {uid}\nТекст:\n{escape_md(appeals[aid]['text'])}", reply_markup=markup)
        bot.send_message(uid, "Ваша апелляция отправлена администратору. Ожидайте решения.")
        return

    # Registration photo flow
    pending = load_json(PENDING_FILE)
    if uid not in pending or pending[uid].get("waiting_for") != "photo":
        bot.reply_to(message, "Сначала отправь номер комнаты (1–599).")
        return

    if message.caption:
        bot.reply_to(message, "Пожалуйста, пришлите фото без подписи.")
        return

    file_id = message.photo[-1].file_id
    # save data into pending (don't add to employees yet)
    pending[uid].update({
        "photo_file_id": file_id,
        "requested_ts": now_ts(),
        "status": "pending_review",
        "waiting_for": None
    })
    save_json(PENDING_FILE, pending)

    # send to admin with inline buttons
    markup = types.InlineKeyboardMarkup()
    markup.add(
        types.InlineKeyboardButton("Впустить", callback_data=f"approve_{uid}"),
        types.InlineKeyboardButton("Отказать", callback_data=f"reject_{uid}")
    )

    caption = (
        f"*Заявка*\n"
        f"Имя: {escape_md(pending[uid].get('first_name',''))}\n"
        f"Комната: {escape_md(pending[uid].get('cabinet',''))}\n"
        f"TG: @{escape_md(pending[uid].get('username',''))}\n"
        f"ID: `{uid}`"
    )
    try:
        bot.send_photo(ADMIN_ID, file_id, caption=caption, parse_mode="Markdown", reply_markup=markup)
        bot.reply_to(message, "Заявка отправлена администратору.")
        log.info(f"Заявка от {uid} отправлена админу.")
    except Exception as e:
        log.error(f"Не удалось отправить заявку админу: {e}")
        bot.reply_to(message, "Ошибка отправки заявки админу. Свяжитесь с ним напрямую.")

# Unified callback handler (admin actions)
@bot.callback_query_handler(func=lambda call: True)
def handle_callbacks(call: types.CallbackQuery):
    # Only admin may press
    if call.from_user.id != ADMIN_ID:
        bot.answer_callback_query(call.id, "Только админ может выполнять это действие.")
        return

    data = call.data or ""

    # Approve initial registration: approve_<uid>
    if data.startswith("approve_"):
        user_id = data.split("approve_")[1]
        pending = load_json(PENDING_FILE)
        # check status to avoid repeated press
        if user_id not in pending or pending[user_id].get("status") != "pending_review":
            bot.answer_callback_query(call.id, "Заявка уже обработана или не найдена.")
            # still remove buttons visually
            try:
                mark_callback_message_processed(call, "⚠️ Попытка повторной обработки — заявка уже обработана.")
            except Exception:
                pass
            return

        # mark pending as invited and create invite
        pending[user_id]["status"] = "invited"
        pending[user_id]["approved_ts"] = now_ts()
        pending[user_id]["status_note"] = "invited_but_not_in_group"
        save_json(PENDING_FILE, pending)

        # create invite
        try:
            expire_ts = int(time.time()) + 15 * 60
            invite_obj = bot.create_chat_invite_link(chat_id=SECRET_CHAT_ID, expire_date=expire_ts, member_limit=1, name=f"inv_{user_id}")
            invite_link = invite_obj.invite_link
        except Exception as e:
            log.error(f"Ошибка создания ссылки: {e}")
            try:
                invite_obj = bot.create_chat_invite_link(chat_id=SECRET_CHAT_ID)
                invite_link = invite_obj.invite_link
            except Exception as e2:
                log.error(f"Ошибка создания ссылку (fallback): {e2}")
                bot.answer_callback_query(call.id, "Не удалось создать ссылку.")
                # mark message processed nonetheless
                mark_callback_message_processed(call, "❌ Ошибка при создании ссылки.")
                return

        invites = load_json(INVITES_FILE)
        invites[invite_link] = {"user_id": user_id, "expire": time.time() + 15*60, "used": False, "issued_ts": now_ts()}
        save_json(INVITES_FILE, invites)

        # send invite DM
        try:
            bot.send_message(int(user_id), f"Доступ одобрен!\n\nСсылка (1 раз, 15 минут):\n{invite_link}\n\nНе пересылайте!", disable_web_page_preview=True)
        except Exception:
            bot.send_message(ADMIN_ID, f"Не удалось отправить ссылку пользователю {user_id} (возможно, он не начал диалог).")

        # send message to group chat to note waiting (optional)
        try:
            bot.send_message(SECRET_CHAT_ID, f"Ожидаем вход: {escape_md(pending[user_id].get('first_name','?'))} (ком. {pending[user_id].get('cabinet','?')})")
        except Exception:
            pass

        # mark original admin message processed (remove buttons + append note)
        processed_note = f"✅ Обработано: Впущен админом {ADMIN_ID} в {readable_ts()}"
        mark_callback_message_processed(call, processed_note)

        # send separate summary to admin (in private chat)
        send_admin_action_summary("Впустить (выдана ссылка)", user_id,
                                  name=pending[user_id].get("first_name",""),
                                  room=pending[user_id].get("cabinet",""),
                                  extra=f"Ссылка: {invite_link}")

        bot.answer_callback_query(call.id, "Ссылка создана и отправлена")
        log.info(f"Approved {user_id}")
        return

    # Reject initial registration: reject_<uid>
    if data.startswith("reject_"):
        user_id = data.split("reject_")[1]
        pending = load_json(PENDING_FILE)
        if user_id not in pending:
            bot.answer_callback_query(call.id, "Заявка не найдена или уже обработана.")
            mark_callback_message_processed(call, "⚠️ Попытка отказа: заявка не найдена.")
            return

        # Only process if status allows
        if pending[user_id].get("status") not in ("pending_review", "pending_creation", "invited_but_not_in_group"):
            bot.answer_callback_query(call.id, "Заявка уже обработана.")
            mark_callback_message_processed(call, "⚠️ Попытка повторной обработки — заявка уже обработана.")
            return

        pending[user_id]["status"] = "declined"
        pending[user_id]["declined_ts"] = now_ts()
        save_json(PENDING_FILE, pending)

        # notify user
        try:
            bot.send_message(int(user_id), "❌ Ваша заявка отклонена.")
        except Exception:
            pass

        processed_note = f"❌ Обработано: Отказано админом {ADMIN_ID} в {readable_ts()}"
        mark_callback_message_processed(call, processed_note)

        send_admin_action_summary("Отказать (заявка отклонена)", user_id,
                                  name=pending[user_id].get("first_name",""),
                                  room=pending[user_id].get("cabinet",""),
                                  extra="Пользователю отправлено уведомление об отказе.")

        bot.answer_callback_query(call.id, "Отклонено")
        log.info(f"Rejected {user_id} by admin")
        return

    # Appeal admin actions:
    # ap_newlink_<aid>  -> give new link
    # ap_reject_<aid>   -> reject appeal
    if data.startswith("ap_newlink_"):
        aid = data.split("ap_newlink_")[1]
        appeals = load_json(APPEALS_FILE)
        appeal = appeals.get(aid)
        if not appeal:
            bot.answer_callback_query(call.id, "Апелляция не найдена")
            mark_callback_message_processed(call, "⚠️ Апелляция не найдена.")
            return
        if appeal.get("status") != "pending":
            bot.answer_callback_query(call.id, "Апелляция уже обработана.")
            mark_callback_message_processed(call, f"⚠️ Апелляция уже обработана ({appeal.get('status')}).")
            return

        uid = appeal["user_id"]
        link = generate_new_invite_for(uid)
        if link:
            appeal["status"] = "new_link"
            appeal["admin_reply"] = f"Новая ссылка выдана админом {ADMIN_ID}"
            appeal["admin_ts"] = now_ts()
            save_json(APPEALS_FILE, appeals)

            processed_note = f"✅ Обработано: Апелляция одобрена — новая ссылка выдана {readable_ts()}"
            mark_callback_message_processed(call, processed_note)

            send_admin_action_summary("Апелляция: выдана новая ссылка", uid,
                                      name="", room="",
                                      extra=f"Appeal ID: {aid}\nСсылка: {link}")

            bot.answer_callback_query(call.id, "Новая ссылка выдана")
        else:
            bot.answer_callback_query(call.id, "Ошибка выдачи ссылки")
            mark_callback_message_processed(call, "❌ Ошибка при попытке выдать новую ссылку.")
        return

    if data.startswith("ap_reject_"):
        aid = data.split("ap_reject_")[1]
        appeals = load_json(APPEALS_FILE)
        if aid not in appeals:
            bot.answer_callback_query(call.id, "Апелляция не найдена")
            mark_callback_message_processed(call, "⚠️ Апелляция не найдена.")
            return
        if appeals[aid].get("status") != "pending":
            bot.answer_callback_query(call.id, "Апелляция уже обработана")
            mark_callback_message_processed(call, f"⚠️ Апелляция уже обработана ({appeals[aid].get('status')}).")
            return

        appeals[aid]["status"] = "rejected"
        appeals[aid]["admin_reply"] = f"Отклонена админом {ADMIN_ID} в {now_ts()}"
        appeals[aid]["admin_ts"] = now_ts()
        save_json(APPEALS_FILE, appeals)

        # notify user
        try:
            bot.send_message(int(appeals[aid]["user_id"]), "Ваша апелляция отклонена. Вы остаётесь заблокированы.")
        except Exception:
            pass

        processed_note = f"❌ Обработано: Апелляция отклонена {readable_ts()}"
        mark_callback_message_processed(call, processed_note)

        send_admin_action_summary("Апелляция: отклонена", appeals[aid]["user_id"],
                                  name="", room="",
                                  extra=f"Appeal ID: {aid}")

        bot.answer_callback_query(call.id, "Апелляция отклонена")
        return

    # Manual unblock/newlink from /banned list:
    if data.startswith("ap_user_unblock_manual_"):
        uid = data.split("ap_user_unblock_manual_")[1]
        # ensure this user was actually blocked
        if not is_blocked_user(uid):
            bot.answer_callback_query(call.id, "Пользователь не найден в списке заблокированных.")
            mark_callback_message_processed(call, "⚠️ Попытка разбанить: пользователь не в списке блокировок.")
            return
        unblock_user_in_bot(uid)
        processed_note = f"ℹ️ Обработано: Пользователь помечен под review {readable_ts()}"
        mark_callback_message_processed(call, processed_note)
        send_admin_action_summary("Ручной разбан -> под review", uid,
                                  name="", room="",
                                  extra="Пользователь помечен как under_review; админ может выдать ссылку вручную.")
        try:
            bot.send_message(int(uid), "Ваша апелляция частично одобрена: ваш статус переведён в 'под проверкой'. Ожидайте новой ссылки или инструкции.")
        except Exception:
            pass
        bot.answer_callback_query(call.id, "Пользователь помечен под review")
        return

    if data.startswith("ap_user_newlink_manual_"):
        uid = data.split("ap_user_newlink_manual_")[1]
        if not (uid in load_json(PENDING_FILE) or uid in load_json(EMPLOYEES_FILE) or uid in load_json(BLOCKED_FILE)):
            bot.answer_callback_query(call.id, "Пользователь не найден в системе.")
            mark_callback_message_processed(call, "⚠️ Попытка выдать ссылку: пользователь не найден.")
            return
        link = generate_new_invite_for(uid)
        if link:
            processed_note = f"✅ Обработано: Ручная выдача новой ссылки {readable_ts()}"
            mark_callback_message_processed(call, processed_note)
            send_admin_action_summary("Ручная выдача ссылки", uid,
                                      name="", room="",
                                      extra=f"Ссылка: {link}")
            bot.answer_callback_query(call.id, "Новая ссылка выдана")
        else:
            bot.answer_callback_query(call.id, "Ошибка выдачи ссылки")
            mark_callback_message_processed(call, "❌ Ошибка при выдаче ссылки (manual).")
        return

    bot.answer_callback_query(call.id, "Неизвестное действие.")

# -----------------------
# Group event handlers
# -----------------------

# new_chat_members - group events
@bot.message_handler(content_types=['new_chat_members'])
def on_new_members(message: types.Message):
    invites = load_json(INVITES_FILE)
    employees = load_json(EMPLOYEES_FILE)
    pending = load_json(PENDING_FILE)
    violations = load_json(VIOLATIONS_FILE)

    for member in message.new_chat_members:
        if member.is_bot:
            continue
        mid = str(member.id)
        log.info(f"Новый участник в чате: {mid} ({member.username or ''})")

        # Case A: user was in pending with status invited -> move to employees (in_group)
        if mid in pending and pending[mid].get("status") in ("invited", "invited_but_not_in_group"):
            pdata = pending[mid]
            employees[mid] = {
                "name": pdata.get("first_name",""),
                "username": pdata.get("username",""),
                "cabinet": pdata.get("cabinet",""),
                "status": "in_group",
                "joined_ts": now_ts()
            }
            save_json(EMPLOYEES_FILE, employees)
            # mark invites associated with this user used
            for link, meta in list(invites.items()):
                if meta.get("user_id") == mid and not meta.get("used", False):
                    invites[link]["used"] = True
                    save_json(INVITES_FILE, invites)
                    try:
                        bot.revoke_chat_invite_link(SECRET_CHAT_ID, link)
                    except Exception:
                        pass
            # remove from pending
            try:
                del pending[mid]
                save_json(PENDING_FILE, pending)
            except KeyError:
                pass
            bot.send_message(SECRET_CHAT_ID, f"✅ {escape_md(employees[mid].get('name',''))} (ID: `{mid}`) вошёл в чат.", parse_mode="Markdown")
            continue

        # Otherwise, try to match the most recent active invite (heuristic)
        candidate_link = None
        most_recent_ts = 0
        now = time.time()
        for link, meta in invites.items():
            if not meta.get("used", False) and meta.get("expire", 0) > now:
                if meta.get("issued_ts", 0) > most_recent_ts:
                    candidate_link = (link, meta)
                    most_recent_ts = meta.get("issued_ts", 0)

        if candidate_link:
            link, meta = candidate_link
            intended_user = meta.get("user_id")
            # mark invite used
            invites[link]["used"] = True
            save_json(INVITES_FILE, invites)
            try:
                bot.revoke_chat_invite_link(SECRET_CHAT_ID, link)
            except Exception:
                pass

            # record violation
            v_id = str(int(time.time() * 1000))
            violations[v_id] = {
                "for_user": intended_user,
                "attempt_by": mid,
                "type": "foreign_entry",
                "invite": link,
                "ts": now
            }
            save_json(VIOLATIONS_FILE, violations)

            # mark intended user as banned (in pending or employees)
            if intended_user in pending:
                pending[intended_user]["status"] = "banned"
                pending[intended_user]["banned_ts"] = now
                save_json(PENDING_FILE, pending)
            if intended_user in employees:
                employees[intended_user]["status"] = "banned"
                employees[intended_user]["banned_ts"] = now
                save_json(EMPLOYEES_FILE, employees)
            block_user_in_bot(intended_user, "Ссылка использована другим пользователем")

            # notify intended user
            try:
                bot.send_message(int(intended_user), "Ваша ссылка была использована другим пользователем. Вы временно заблокированы в системе. Чтобы подать апелляцию, отправьте команду /appeal.")
            except Exception:
                pass

            # kick intruder
            try:
                bot.ban_chat_member(SECRET_CHAT_ID, member.id)
                try:
                    bot.unban_chat_member(SECRET_CHAT_ID, member.id, only_if_banned=True)
                except TypeError:
                    try:
                        bot.unban_chat_member(SECRET_CHAT_ID, member.id)
                    except Exception:
                        pass
            except Exception as e:
                log.error(f"Ошибка при кике {mid}: {e}")

            bot.send_message(ADMIN_ID, f"⚠️ Нарушение: ссылка для {intended_user} была использована другим: {mid}. Нарушение зафиксировано (id {v_id}).")
            bot.send_message(SECRET_CHAT_ID, f"❌ Попытка входа по чужой ссылке — кикнут: {escape_md(member.first_name or '')} (ID {mid})", parse_mode="Markdown")
            continue

        # No candidate invite -> just kick
        try:
            bot.ban_chat_member(SECRET_CHAT_ID, member.id)
            try:
                bot.unban_chat_member(SECRET_CHAT_ID, member.id, only_if_banned=True)
            except TypeError:
                try:
                    bot.unban_chat_member(SECRET_CHAT_ID, member.id)
                except Exception:
                    pass
        except Exception as e:
            log.error(f"Ошибка при кике неизвестного {mid}: {e}")
        bot.send_message(ADMIN_ID, f"Кикнут не верифицированный пользователь {member.first_name} (ID {mid}) — не найдено подходящей инвайт-ссылки.")
        bot.send_message(SECRET_CHAT_ID, f"❌ Кикнут не верифицированный пользователь: {escape_md(member.first_name or '')} (ID {mid})", parse_mode="Markdown")

# left_chat_member - mark user left
@bot.message_handler(content_types=['left_chat_member'])
def on_left_member(message: types.Message):
    try:
        left = message.left_chat_member
        uid = str(left.id)
        employees = load_json(EMPLOYEES_FILE)
        if uid in employees:
            employees[uid]["status"] = "left_group"
            employees[uid]["left_ts"] = now_ts()
            save_json(EMPLOYEES_FILE, employees)
            log.info(f"Пользователь {uid} помечен как left_group")
    except Exception as e:
        log.debug(f"on_left_member error: {e}")

# -----------------------
# Start polling
# -----------------------
if __name__ == "__main__":
    log.info("Bot started — verification + invite + appeals (telebot + JSON)")
    bot.infinity_polling(timeout=60, long_polling_timeout=60)
