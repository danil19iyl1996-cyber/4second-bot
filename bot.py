import os
import re
import json
import html
import random
import asyncio
import logging
import secrets
import shutil
import subprocess
import tempfile
import threading
import time

import requests

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, KeyboardButton, Bot
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    filters,
    ContextTypes,
    CallbackQueryHandler,
)
from yandex_music import Client as YMClient
from yandex_music.exceptions import UnauthorizedError, TimedOutError, NotFoundError

logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO,
)
log = logging.getLogger(__name__)

# ====================== НАСТРОЙКИ (RAILWAY VARIABLES) ======================
TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
PUBLIC_TOKEN = os.getenv("YANDEX_MUSIC_TOKEN", "")
OWNER_ID = int(os.getenv("OWNER_ID", "0"))
TOKENS_FILE = os.getenv("TOKENS_FILE", "tokens.json")

user_tokens = {}

# На Railway диск эфемерный: токены, выданные через /settoken, теряются при редеплое.
# Чтобы они пережили рестарт — положи тот же словарь {"<user_id>": "y0_..."} в переменную TOKENS_JSON.
_env_tokens = os.getenv("TOKENS_JSON", "").strip()
if _env_tokens:
    try:
        user_tokens = {int(k): v for k, v in json.loads(_env_tokens).items()}
    except Exception:
        log.exception("Не смог разобрать TOKENS_JSON")

if os.path.exists(TOKENS_FILE):
    try:
        with open(TOKENS_FILE, 'r') as f:
            user_tokens.update({int(k): v for k, v in json.load(f).items()})
    except Exception:
        log.exception("Не смог прочитать %s", TOKENS_FILE)


def save_tokens():
    try:
        with open(TOKENS_FILE, 'w') as f:
            json.dump(user_tokens, f)
    except Exception:
        log.exception("Не смог сохранить %s", TOKENS_FILE)


# ====================== ЯНДЕКС-КЛИЕНТ + ПОНЯТНЫЕ ОШИБКИ ======================
def make_client(token=None) -> YMClient:
    """Клиент Яндекс.Музыки с инициализацией (проверка токена)."""
    return YMClient(token or PUBLIC_TOKEN).init()


def err_text(e: Exception) -> str:
    """Короткое человеческое сообщение об ошибке вместо вечного прогресс-бара."""
    s = str(e).lower()
    if isinstance(e, UnauthorizedError) or 'unauthorized' in s or '401' in s:
        return ("❌ Яндекс не принял токен (401).\n"
                "Проверь YANDEX_MUSIC_TOKEN в Variables или пришли свой через /settoken y0_...")
    if '451' in s or 'legal' in s:
        return ("❌ Яндекс отклонил запрос (451). Проверь, что YANDEX_MUSIC_TOKEN задан "
                "в Railway Variables и он рабочий.")
    if isinstance(e, TimedOutError) or 'timed out' in s or 'timeout' in s:
        return "⏱ Яндекс не ответил вовремя. Попробуй ещё раз."
    return "❌ Не получилось загрузить данные из Яндекс.Музыки. Попробуй ещё раз."


def token_for_user(user_id: int) -> str:
    return user_tokens.get(user_id) or PUBLIC_TOKEN


def token_for(update: Update) -> str:
    return token_for_user(update.effective_user.id)


main_keyboard = ReplyKeyboardMarkup([
    [KeyboardButton("Мои лайки"), KeyboardButton("Поиск трека")],
    [KeyboardButton("Артисты"), KeyboardButton("Моя волна")],
    [KeyboardButton("Найти текст"), KeyboardButton("Регистрация")],
], resize_keyboard=True)

# ====================== СПИСКИ: ПАГИНАЦИЯ ПО 5 ТРЕКОВ ======================
PAGE_SIZE = 5
BAR_LEN = 8
MAX_LISTS = 8

_TRACK_CB = re.compile(r"^t:([A-Za-z0-9_-]+):(\d+)$")
_PAGE_CB = re.compile(r"^pg:([A-Za-z0-9_-]+):(\d+)$")
_D10_CB = re.compile(r"^d10:([A-Za-z0-9_-]+)$")
_SIM_CB = re.compile(r"^sm:([A-Za-z0-9_-]+):(\d+)$")
_LIKE_CB = re.compile(r"^lk:([A-Za-z0-9_-]+):(\d+)$")
_SEP_CB = re.compile(r"^sp:([A-Za-z0-9_-]+):(\d+)$")
_SEP_RUN_CB = re.compile(r"^sp([vi]):([A-Za-z0-9_-]+):(\d+)$")


class TrackTooBig(Exception):
    pass


def render_bar(pct: int) -> str:
    pct = max(0, min(100, int(pct)))
    filled = int(round(pct * BAR_LEN / 100))
    return "▰" * filled + "▱" * (BAR_LEN - filled)


def _progress_text(num: int, name: str, pct: int, prefix: str = "⏳ Скачиваю") -> str:
    return f"{prefix}\n{num}. {html.escape(name)}\n\n{render_bar(pct)} {pct}%"


def _artist_of(track) -> str:
    """Все исполнители трека через запятую (а не только первый)."""
    try:
        names = track.artists_name()
    except Exception:
        names = []
    if not names:
        try:
            names = [a.name for a in (getattr(track, 'artists', None) or []) if getattr(a, 'name', None)]
        except Exception:
            names = []
    clean = []
    for n in names:
        n = (n or "").strip()
        if n and n not in clean:
            clean.append(n)
    return ", ".join(clean) if clean else "?"


def _is_full(track) -> bool:
    return getattr(track, 'title', None) is not None and getattr(track, 'artists', None) is not None


def _short_id(s) -> str:
    """id трека в виде 'track_id' или 'id:album_id' — одинаково годится для ym.tracks()."""
    tid = getattr(s, 'track_id', None)
    if tid:
        return str(tid)
    tid = getattr(s, 'id', None)
    album_id = getattr(s, 'album_id', None)
    if not album_id:
        albums = getattr(s, 'albums', None) or []
        album_id = getattr(albums[0], 'id', None) if albums else None
    if isinstance(tid, str) and ':' in tid:
        return tid
    return f"{tid}:{album_id}" if album_id else str(tid)


def _track_key(t) -> str:
    """Числовой id трека (без части с альбомом) — по нему сравниваем лайки."""
    tid = getattr(t, 'track_id', None) or getattr(t, 'id', None)
    if not tid:
        return ""
    return str(tid).split(':')[0]


def _track_ref(t) -> str:
    """id для запросов вроде tracks_similar / users_likes_tracks_add."""
    tid = getattr(t, 'id', None) or getattr(t, 'track_id', None)
    if tid:
        return str(tid)
    return _short_id(t)


def _fetch_liked_ids(token: str) -> set:
    """Все id лайкнутых треков пользователя."""
    ym = make_client(token)
    tl = ym.users_likes_tracks()
    return {_track_key(t) for t in (tl.tracks if tl else []) if _track_key(t)}


def _liked_ids(ym, state) -> set:
    """Закэшированный на 30 секунд набор id лайкнутых треков."""
    now = time.time()
    if state.get('liked') is not None and now - state.get('liked_at', 0) < 30:
        return state['liked']
    try:
        tl = ym.users_likes_tracks()
        ids = {_track_key(t) for t in (tl.tracks if tl else []) if _track_key(t)}
    except Exception:
        ids = state.get('liked') or set()
    state['liked'] = ids
    state['liked_at'] = now
    return ids


def resolve_full_tracks(ym, items):
    """Догружает полные Track для тех элементов списка, где пришёл только TrackShort."""
    out = []
    need = []
    for i, s in enumerate(items):
        if _is_full(s):
            out.append(s)
        else:
            out.append(None)
            need.append((i, _short_id(s)))
    if need:
        fetched = ym.tracks([tid for _, tid in need]) or []
        by_id = {}
        for t in fetched:
            by_id[str(getattr(t, 'id', ''))] = t
            full_tid = getattr(t, 'track_id', None)
            if full_tid:
                by_id[str(full_tid)] = t
        for i, tid in need:
            t = by_id.get(tid) or by_id.get(tid.split(':')[0])
            if t is not None:
                out[i] = t
    return out


def fetch_full_track(token: str, short):
    """Возвращает (клиент, полный Track)."""
    ym = make_client(token)
    if _is_full(short):
        return ym, short
    tid = _short_id(short)
    res = ym.tracks([tid]) or []
    if not res:
        res = ym.tracks([tid.split(':')[0]]) or []
    if not res:
        raise RuntimeError("Трек недоступен")
    return ym, res[0]


def store_list(context, user_id: int, tracks, title: str, mode: str, parent: str = None) -> str:
    lists = context.user_data.setdefault('lists', {})
    lid = secrets.token_urlsafe(4).replace('-', 'A').replace('_', 'B')
    lists[lid] = {
        'lid': lid,
        'user_id': user_id,
        'tracks': list(tracks),
        'title': title,
        'mode': mode,
        'page': 0,
        'busy': False,
        'parent': parent,
    }
    while len(lists) > MAX_LISTS:
        oldest = next(iter(lists))
        if oldest == lid:
            break
        lists.pop(oldest, None)
    context.user_data['current_list'] = lid
    return lid


def build_page(state, page: int):
    """Текст + клавиатура для одной страницы (5 треков, у каждого своя кнопка)."""
    tracks = state['tracks']
    total = len(tracks)
    total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(int(page), total_pages - 1))
    start = page * PAGE_SIZE
    slice_items = tracks[start:start + PAGE_SIZE]

    ym = make_client(token_for_user(state['user_id']))
    full = resolve_full_tracks(ym, slice_items)
    lid = state['lid']

    has_personal = state['user_id'] in user_tokens
    liked = _liked_ids(ym, state) if has_personal else set()

    rows = []
    for k, t in enumerate(full):
        num = start + k + 1
        if t is None:
            rows.append([InlineKeyboardButton(f"{num}. недоступен", callback_data="noop")])
            continue
        label = f"{num}. {_artist_of(t)} — {t.title or '?'}"
        if len(label) > 60:
            label = label[:59] + "…"
        rows.append([InlineKeyboardButton(label, callback_data=f"t:{lid}:{start + k}")])
        heart = "❤️" if _track_key(t) in liked else "🤍"
        rows.append([
            InlineKeyboardButton("🔎 Похожие", callback_data=f"sm:{lid}:{start + k}"),
            InlineKeyboardButton(heart, callback_data=f"lk:{lid}:{start + k}"),
            InlineKeyboardButton("🎛 Вокал/Инстр.", callback_data=f"sp:{lid}:{start + k}"),
        ])

    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("‹", callback_data=f"pg:{lid}:{page - 1}"))
    nav.append(InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data="noop"))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton("›", callback_data=f"pg:{lid}:{page + 1}"))
    rows.append(nav)

    if state.get('mode') == 'wave':
        rows.append([InlineKeyboardButton("⬇ 10 подряд", callback_data=f"d10:{lid}")])

    if state.get('parent'):
        rows.append([InlineKeyboardButton("‹ Назад", callback_data=state['parent'])])

    text = (
        f"<b>{html.escape(state['title'])}</b>\n"
        f"Страница {page + 1} из {total_pages}\n\n"
        "Нажми на трек — сразу начну скачивать.\n"
        "Под треком: «🔎 Похожие», сердечко — в лайки, «🎛 Вокал/Инстр.» — разделить вокал и инструментал."
    )
    return text, InlineKeyboardMarkup(rows), page


async def render_list(context, lid: str, page: int, message, send_new: bool = False):
    """Рисует страницу списка в том же сообщении (send_new=False) или в новом."""
    state = context.user_data.get('lists', {}).get(lid)
    if not state:
        text = "⌛ Этот список уже устарел. Открой раздел заново."
        try:
            if send_new:
                await message.reply_text(text)
            else:
                await message.edit_text(text)
        except Exception:
            pass
        return

    try:
        text, kb, page = await asyncio.to_thread(build_page, state, page)
    except Exception as e:
        log.exception("Не смог собрать страницу списка")
        text = html.escape(err_text(e))
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("‹ Попробовать снова", callback_data=f"pg:{lid}:{max(0, int(page))}")]])

    state['page'] = page
    context.user_data['current_list'] = lid

    try:
        if send_new:
            await message.reply_text(text, reply_markup=kb, parse_mode='HTML')
        else:
            await message.edit_text(text, reply_markup=kb, parse_mode='HTML')
    except BadRequest as e:
        if 'message is not modified' not in str(e).lower():
            log.exception("Не смог отправить/обновить список")


# ====================== СКАЧИВАНИЕ С ПРОГРЕСС-БАРОМ ======================
def pick_download_info(track):
    """Лучший доступный mp3 (320/192/128/64), с откатом на download-info."""
    for br in (320, 192, 128, 64):
        try:
            info = track._get_download_source('mp3', br, 30)
            if info is not None:
                return info
        except Exception:
            continue
    infos = track.get_download_info() or []
    mp3 = [i for i in infos if getattr(i, 'codec', '') == 'mp3'] or list(infos)
    if not mp3:
        raise RuntimeError("Яндекс не отдал ссылку на скачивание")
    return max(mp3, key=lambda i: getattr(i, 'bitrate', 0) or 0)


def _download_worker(ym, track, path: str, progress: dict):
    try:
        info = pick_download_info(track)
        # Размер узнаём заранее — тогда прогресс-бар знает, от чего считать проценты.
        try:
            progress['size'] = int(info.get_size() or 0)
        except Exception:
            progress['size'] = 0
        with open(path, 'wb') as f:
            # stream() в yandex-music 3.x сам тянет файл кусками,
            # переключается на зеркала и расшифровывает encraw.
            for chunk in info.stream():
                if not chunk:
                    continue
                f.write(chunk)
                progress['done'] += len(chunk)
    except Exception as e:
        progress['error'] = e
    finally:
        progress['finished'] = True


def _safe_name(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|\r\n\t]', '_', name).strip()[:80] or "track"


async def do_download(msg, user_id: int, short, num: int, restore=None, back_data: str = None):
    """
    Качает трек и показывает прогресс в ОДНОМ сообщении msg (edit_text).
    В конце отправляет аудио (с обложкой, если она есть). restore() — вернуть список.
    """
    token = token_for_user(user_id)
    path = None
    name = "трек"
    back_kb = InlineKeyboardMarkup([[InlineKeyboardButton("‹ К списку", callback_data=back_data)]]) if back_data else None
    try:
        try:
            await msg.edit_text("⏳ Готовлю трек…")
        except Exception:
            pass

        ym, track = await asyncio.to_thread(fetch_full_track, token, short)
        artist = _artist_of(track)
        title = track.title or "?"
        name = f"{artist} — {title}"

        try:
            await msg.edit_text(_progress_text(num, name, 0), parse_mode='HTML')
        except Exception:
            pass

        path = os.path.join(tempfile.gettempdir(), f"{_safe_name(name)}.mp3")
        progress = {'done': 0, 'size': 0, 'finished': False, 'error': None}
        threading.Thread(
            target=_download_worker, args=(ym, track, path, progress), daemon=True
        ).start()

        last = -1
        last_edit = 0.0
        loop = asyncio.get_running_loop()
        while not progress['finished']:
            await asyncio.sleep(0.4)
            pct = min(100, int(progress['done'] * 100 / progress['size'])) if progress['size'] else 0
            now = loop.time()
            # Telegram режет частоту правок одного сообщения (~1 в секунду),
            # поэтому обновляем бар не чаще раза в секунду и только когда процент изменился.
            if pct != last and (now - last_edit >= 1.0 or pct == 100):
                last = pct
                last_edit = now
                try:
                    await msg.edit_text(_progress_text(num, name, pct), parse_mode='HTML')
                except Exception:
                    pass

        if progress['error']:
            raise progress['error']

        if not os.path.exists(path) or os.path.getsize(path) == 0:
            raise RuntimeError("Файл не скачался")

        if os.path.getsize(path) > 49 * 1024 * 1024:
            raise TrackTooBig()

        try:
            await msg.edit_text(_progress_text(num, name, 100, prefix="✅ Готово"), parse_mode='HTML')
        except Exception:
            pass

        cover = None
        try:
            cover = await asyncio.to_thread(track.download_cover_bytes, '400x400')
        except Exception:
            cover = None

        with open(path, 'rb') as audio_file:
            await msg.reply_audio(
                audio=audio_file,
                title=title,
                performer=artist,
                caption=f"{num}. {name}",
                thumbnail=cover,
            )

        if restore is not None:
            await restore()

    except TrackTooBig:
        log.warning("Трек больше 49 МБ: %s", name)
        try:
            await msg.edit_text(
                f"❌ «{html.escape(name)}» весит больше 50 МБ — Telegram не пропустит такой файл.\n"
                "Попробуй другой трек.",
                reply_markup=back_kb, parse_mode='HTML'
            )
        except Exception:
            pass
    except Exception as e:
        log.exception("Ошибка скачивания")
        try:
            await msg.edit_text(
                f"❌ Не получилось скачать\n{html.escape(err_text(e))}",
                reply_markup=back_kb, parse_mode='HTML'
            )
        except Exception:
            pass
    finally:
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass


async def show_lyrics_for(msg, user_id: int, short, num: int, back_data: str = None):
    back_kb = InlineKeyboardMarkup([[InlineKeyboardButton("‹ К списку", callback_data=back_data)]]) if back_data else None
    try:
        await msg.edit_text("🎤 Ищу текст песни...")
    except Exception:
        pass
    try:
        _, track = await asyncio.to_thread(fetch_full_track, token_for_user(user_id), short)
        name = f"{_artist_of(track)} — {track.title or '?'}"
        lyrics_text = ''
        try:
            lyrics = track.get_lyrics() if hasattr(track, 'get_lyrics') else None
            if lyrics is not None:
                lyrics_text = (lyrics.fetch_lyrics() if hasattr(lyrics, 'fetch_lyrics') else getattr(lyrics, 'text', '')) or ''
        except NotFoundError:
            lyrics_text = ''
        if not lyrics_text.strip():
            await msg.edit_text(f"🎤 У «{html.escape(name)}» текста нет 😔", reply_markup=back_kb, parse_mode='HTML')
            return
        # Telegram режет сообщения на 4096 символах
        clipped = html.escape(lyrics_text[:3400])
        await msg.edit_text(
            f"🎤 <b>{html.escape(name)}</b>\n\n{clipped}",
            reply_markup=back_kb, parse_mode='HTML'
        )
    except Exception as e:
        log.exception("Ошибка получения текста")
        try:
            await msg.edit_text(err_text(e), reply_markup=back_kb)
        except Exception:
            pass


# ====================== START ======================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_sticker("CAACAgQAAxkBAAFFY5Bpv2clCdvfN3V0QPS1npkZF6XQpgACvBYAApoXiVOiEe7vsB73zDoE")
    await update.message.reply_text(
        "Привет!\n\n"
        "Что умею:\n"
        "• Мои лайки, Поиск, Артисты, Моя волна, Найти текст — список по 5 треков, у каждого своя кнопка\n"
        "• Под каждым треком — «🔎 Похожие», сердечко (🤍 добавлю в лайки, ❤️ уберу) и «🎛 Вокал/Инстр.» — разделю на вокал и инструментал\n"
        "• Моя волна — плюс кнопка «⬇ 10 подряд»\n\n"
        "Жми на трек — скачаю и пришлю mp3 🎧\n"
        "Листать список — стрелками ‹ ›\n\n"
        "Выбери кнопку ниже 👇",
        reply_markup=main_keyboard
    )

# ====================== /bot — ТОЛЬКО ДЛЯ ВЛАДЕЛЬЦА ======================
async def create_own_bot(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if OWNER_ID == 0 or update.effective_user.id != OWNER_ID:
        await update.message.reply_text("❌ Эта команда доступна только владельцу!")
        return
    await update.message.reply_text("Пришли токен нового бота от @BotFather")
    context.user_data['waiting_for_bot_token'] = True

# ====================== РЕГИСТРАЦИЯ (Яндекс device flow) ======================
YANDEX_CLIENT_ID = os.getenv("YANDEX_CLIENT_ID", "23cabbbdc6cd418abb4b39c32c41195d")
# Без client_secret обмен device_code -> токен возвращает invalid_client,
# и лайки пользователя никогда не появляются.
YANDEX_CLIENT_SECRET = os.getenv("YANDEX_CLIENT_SECRET", "53bc75238f0c4d08a118e51fe9203300")
YANDEX_DEVICE_URL = "https://oauth.yandex.ru/device/code"
YANDEX_TOKEN_URL = "https://oauth.yandex.ru/token"


def _device_code_request() -> dict:
    """Просим у Яндекса код и ссылку для входа (OAuth device flow)."""
    r = requests.post(
        YANDEX_DEVICE_URL,
        data={"client_id": YANDEX_CLIENT_ID, "device_id": "zaka-yandex-music-bot"},
        timeout=20,
    )
    return r.json()


def _device_token_request(device_code: str) -> dict:
    r = requests.post(
        YANDEX_TOKEN_URL,
        data={
            "grant_type": "device_code",
            "code": device_code,
            "client_id": YANDEX_CLIENT_ID,
            "client_secret": YANDEX_CLIENT_SECRET,
        },
        timeout=20,
    )
    return r.json()


async def _wait_device_token(chat_id: int, user_id: int, device_code: str,
                             interval: int, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Ждём, пока пользователь введёт код на ya.ru/device, и сохраняем токен."""
    wait = max(3, int(interval or 5))
    deadline = time.time() + 300
    final_text = "⌛ Код устарел. Нажми «Регистрация» ещё раз, чтобы получить новый."
    while time.time() < deadline:
        await asyncio.sleep(wait)
        try:
            data = await asyncio.to_thread(_device_token_request, device_code)
        except Exception:
            log.exception("Не смог опросить токен Яндекса")
            continue
        token = data.get("access_token")
        if token:
            user_tokens[user_id] = token
            save_tokens()
            try:
                await context.bot.send_message(
                    chat_id,
                    "✅ Готово! Ты зарегистрирован.\n"
                    "Открываю «Мои лайки»...",
                )
            except Exception:
                pass
            await _show_likes_from(context.bot, chat_id, user_id, context)
            return
        err = data.get("error")
        if err == "authorization_pending":
            continue
        if err == "slow_down":
            wait += 5
            continue
        if err == "access_denied":
            final_text = "🚫 Доступ отклонён на сайте Яндекса. Нажми «Регистрация» ещё раз."
            break
        if err in ("expired_token",):
            break
        if err:
            log.warning("OAuth device flow: %s — %s", err, data.get("error_description"))
            final_text = ("❌ Не получилось получить доступ к Яндекс.Музыке.\n"
                          "Нажми «Регистрация» ещё раз.")
            break
    try:
        await context.bot.send_message(chat_id, final_text)
    except Exception:
        pass


async def reg(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    try:
        data = await asyncio.to_thread(_device_code_request)
    except Exception as e:
        log.exception("Не смог запросить код у Яндекса")
        await update.message.reply_text(err_text(e))
        return
    if not data.get("user_code"):
        await update.message.reply_text("❌ Яндекс не выдал код. Попробуй ещё раз.")
        return
    user_code = data["user_code"]
    url = data.get("verification_url") or "https://ya.ru/device"
    device_code = data["device_code"]
    interval = data.get("interval", 5)
    await update.message.reply_text(
        "🔐 Регистрация в Яндекс.Музыке\n\n"
        f"1. Открой ссылку: {url}\n"
        f"2. Введи код: {user_code}\n\n"
        "После подтверждения я сам получу доступ и покажу твои лайки.",
    )
    context.application.create_task(
        _wait_device_token(chat_id, update.effective_user.id, device_code, interval, context)
    )

async def settoken(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.message.reply_text("Напиши /settoken y0_твой_токен")
        return
    token = context.args[0].strip()
    if not token.startswith('y0_'):
        await update.message.reply_text("Токен должен начинаться с y0_")
        return
    user_tokens[update.effective_user.id] = token
    save_tokens()
    await update.message.reply_text("Токен сохранён ✅")

# ====================== ПРЯМАЯ ОТПРАВКА 10 ТРЕКОВ ======================
async def send_direct_tracks(msg, user_id: int, title: str, tracks):
    """БОТ САМ КИДАЕТ до 10 АУДИО ТРЕКОВ подряд (по кнопке «10 подряд»)."""
    tracks = tracks[:10]
    if not tracks:
        await msg.reply_text("Список пуст 🤷")
        return
    await msg.reply_text(f"🚀 Начинаю отправку {title} ({len(tracks)} треков подряд):")
    for i, short in enumerate(tracks, 1):
        try:
            prog = await msg.reply_text(f"⏳ Скачиваю {i}/{len(tracks)}…")
        except Exception:
            return
        await do_download(prog, user_id, short, i)
        await asyncio.sleep(1.0)  # пауза, чтобы Telegram не блокировал и было удобно слушать
    await msg.reply_text(f"✅ {title} отправлена! Нажми «⬇ 10 подряд» снова — получишь новые треки.")

# ====================== МОИ ЛАЙКИ ======================
def _account_label(ym) -> str:
    """Логин аккаунта Яндекса, к которому привязан токен (для проверки, что это нужный аккаунт)."""
    try:
        acc = getattr(getattr(ym, 'me', None), 'account', None)
        name = getattr(acc, 'login', None) or getattr(acc, 'display_name', None)
        return str(name) if name else ""
    except Exception:
        return ""


async def _show_likes_from(bot, chat_id: int, user_id: int, context: ContextTypes.DEFAULT_TYPE,
                           page: int = 0) -> None:
    """Загружает лайки пользователя и рисует список (из кнопки и из успешной регистрации)."""
    token = user_tokens.get(user_id)
    if not token:
        await bot.send_message(
            chat_id,
            "Для «Мои лайки» нужна авторизация.\n"
            "Нажми «Регистрация» — покажу код и ссылку.",
        )
        return
    loading = await bot.send_message(chat_id, "Загружаю твои лайки...")
    try:
        ym = await asyncio.to_thread(make_client, token)
        tl = await asyncio.to_thread(lambda: ym.users_likes_tracks())
        tracks = list(getattr(tl, 'tracks', None) or []) if tl else []
    except Exception as e:
        log.exception("Не смог загрузить лайки")
        await loading.edit_text(err_text(e))
        return
    label = _account_label(ym)
    if not tracks:
        tail = f"\nАккаунт: {label}" if label else ""
        await loading.edit_text("Лайкнутых треков нет 🤷" + tail)
        return
    title = "Мои лайки" + (f" · {label}" if label else "")
    lid = store_list(context, user_id, tracks, title, "likes")
    await render_list(context, lid, page, loading)


async def show_likes(update: Update, context: ContextTypes.DEFAULT_TYPE, page: int = 0) -> None:
    await _show_likes_from(context.bot, update.effective_chat.id, update.effective_user.id, context, page)

# ====================== СПИСКИ ИЗ ЧАРТА (моя волна) ======================
async def show_chart_list(update: Update, context: ContextTypes.DEFAULT_TYPE, title: str, shuffle: bool, mode: str) -> None:
    user_id = update.effective_user.id
    loading = await update.message.reply_text(f"🎵 Генерирую {title}...")

    def fetch():
        ym = make_client(token_for_user(user_id))
        tracks_list = list(ym.chart('russia').chart.tracks)
        if shuffle:
            random.shuffle(tracks_list)
        return tracks_list

    try:
        tracks = await asyncio.to_thread(fetch)
    except Exception as e:
        log.exception("Не смог получить список треков (%s)", title)
        await loading.edit_text(err_text(e))
        return
    if not tracks:
        await loading.edit_text("Пусто 🤷")
        return
    lid = store_list(context, user_id, tracks, title, mode)
    await render_list(context, lid, 0, loading)

async def show_wave(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await show_chart_list(update, context, "Моя волна", True, "wave")

# ====================== ПОИСК / АРТИСТЫ / ТОП / ТЕКСТ ======================
def do_search(token: str, query: str):
    ym = make_client(token)
    sr = ym.search(query)
    return sr.tracks.results if sr.tracks and sr.tracks.results else []

async def show_search(update: Update, context: ContextTypes.DEFAULT_TYPE, query: str = None, page: int = 0) -> None:
    if query is None:
        await update.message.reply_text("Что ищешь сегодня?")
        context.user_data['waiting_for_search'] = True
        return
    loading = await update.message.reply_text(f"Ищу «{query}»...")
    try:
        tracks = await asyncio.to_thread(do_search, token_for(update), query)
    except Exception as e:
        log.exception("Поиск не удался")
        await loading.edit_text(err_text(e))
        return
    if not tracks:
        await loading.edit_text("Ничего не нашёл 😔")
        return
    lid = store_list(context, update.effective_user.id, tracks, f"Результаты: {query}", "search")
    await render_list(context, lid, page, loading)

async def show_artist(update: Update, context: ContextTypes.DEFAULT_TYPE, artist_name: str, page: int = 0) -> None:
    user_id = update.effective_user.id
    loading = await update.message.reply_text("Ищу артиста и ВСЕ его треки...")

    def fetch():
        ym = make_client(token_for_user(user_id))
        sr = ym.search(artist_name, type_='artist')
        if not sr.artists or not sr.artists.results:
            return None, []
        artist = sr.artists.results[0]
        name = artist.name
        all_tracks = []
        page_num = 0
        while True:
            page_tracks = ym.artists_tracks(artist.id, page=page_num, page_size=100).tracks
            if not page_tracks:
                break
            all_tracks.extend(page_tracks)
            if len(page_tracks) < 100:
                break
            page_num += 1
        return name, all_tracks

    try:
        name, tracks = await asyncio.to_thread(fetch)
    except Exception as e:
        log.exception("Не смог получить треки артиста")
        await loading.edit_text(err_text(e))
        return
    if not tracks:
        await loading.edit_text("Артист не найден")
        return
    lid = store_list(context, user_id, tracks, f"Треки {name} (все доступные)", "artist")
    await render_list(context, lid, page, loading)

async def show_lyrics_search(update: Update, context: ContextTypes.DEFAULT_TYPE, query: str) -> None:
    loading = await update.message.reply_text(f"Ищу треки для текста «{query}»...")
    try:
        tracks = await asyncio.to_thread(do_search, token_for(update), query)
    except Exception as e:
        log.exception("Поиск для текста не удался")
        await loading.edit_text(err_text(e))
        return
    if not tracks:
        await loading.edit_text("Ничего не нашёл 😔")
        return
    lid = store_list(context, update.effective_user.id, tracks, f"Треки для текста: {query}", "lyrics")
    await render_list(context, lid, 0, loading)

# ====================== РАЗДЕЛЕНИЕ: ВОКАЛ / ИНСТРУМЕНТАЛ ======================
SEP_SR = 44100
SEP_N_FFT = 2048
SEP_HOP = 512
SEP_FRAMES_PER_BLOCK = 400  # по 400 кадров за проход (≈4.6 сек) — чтобы не жечь память


def _ffmpeg_ok() -> bool:
    return shutil.which("ffmpeg") is not None


def _decode_stereo(path: str):
    """mp3 -> numpy (2, n) float32 через ffmpeg (без лишних копий — экономим память)."""
    import numpy as np
    cmd = ["ffmpeg", "-v", "error", "-i", path,
           "-ac", "2", "-ar", str(SEP_SR), "-f", "f32le", "-"]
    raw = subprocess.run(cmd, capture_output=True, check=True).stdout
    data = np.frombuffer(raw, dtype=np.float32)
    n = (len(data) // 2) * 2
    return data[:n].reshape(-1, 2).T


def _encode_audio(samples, path: str, channels: int) -> None:
    """numpy (channels, n) float32 -> mp3 через ffmpeg."""
    import numpy as np
    arr = np.ascontiguousarray(np.atleast_2d(samples).T, dtype=np.float32)
    tmp = path + ".f32"
    with open(tmp, "wb") as f:
        f.write(memoryview(arr).cast("B"))
    cmd = ["ffmpeg", "-v", "error", "-y", "-f", "f32le", "-ar", str(SEP_SR),
           "-ac", str(channels), "-i", tmp, "-b:a", "192k", path]
    try:
        subprocess.run(cmd, capture_output=True, check=True)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _center_split(x):
    """
    Разделение вокал / инструментал по стерео-центру (караоке-метод):
    голос обычно стоит по центру (одинаково в L и R), музыка — шире.
    Возвращает (vocals (n,), instrumental (2, n)) как float32.
    """
    import numpy as np

    n = x.shape[1]
    win = np.hanning(SEP_N_FFT).astype(np.float32)
    win2 = (win * win).astype(np.float32)

    # Ниже ~110 Гц вокала не бывает: там отдаём инструменталу оригинал целиком (бас, бочка)
    freqs = np.fft.rfftfreq(SEP_N_FFT, 1.0 / SEP_SR)
    wf = np.clip((freqs - 110.0) / (260.0 - 110.0), 0.0, 1.0).astype(np.float32)

    # Без копирования каналов: sliding_window_view даёт окно-представление прямо по x
    frames_l = np.lib.stride_tricks.sliding_window_view(x[0], SEP_N_FFT)[::SEP_HOP]
    frames_r = np.lib.stride_tricks.sliding_window_view(x[1], SEP_N_FFT)[::SEP_HOP]
    nf = frames_l.shape[0]
    out_len = nf * SEP_HOP + SEP_N_FFT

    vocal_buf = np.zeros(out_len, dtype=np.float32)
    inst_buf = np.zeros((2, out_len), dtype=np.float32)
    norm_buf = np.zeros(out_len, dtype=np.float32)

    for f0 in range(0, nf, SEP_FRAMES_PER_BLOCK):
        f1 = min(nf, f0 + SEP_FRAMES_PER_BLOCK)
        fl = np.fft.rfft(frames_l[f0:f1] * win, axis=1)
        fr = np.fft.rfft(frames_r[f0:f1] * win, axis=1)

        mid = 0.5 * (fl + fr)
        side = 0.5 * (fl - fr)
        al = np.abs(fl)
        ar = np.abs(fr)
        am = np.abs(mid)
        as_ = np.abs(side)

        # насколько сигнал «по центру»: 1 — каналы совпадают, 0 — разнесено по панораме
        sim = (2.0 * np.abs(fl * np.conj(fr))) / (al * al + ar * ar + 1e-9)
        rel = np.clip((am - as_) / (am + as_ + 1e-9), 0.0, 1.0)
        mask = (np.clip(sim, 0.0, 1.0) ** 2) * rel * wf[None, :]

        v_frames = np.fft.irfft(mid * mask, n=SEP_N_FFT, axis=1).astype(np.float32) * win
        il_frames = np.fft.irfft(fl * (1.0 - mask), n=SEP_N_FFT, axis=1).astype(np.float32) * win
        ir_frames = np.fft.irfft(fr * (1.0 - mask), n=SEP_N_FFT, axis=1).astype(np.float32) * win

        for i in range(f1 - f0):
            st = (f0 + i) * SEP_HOP
            en = st + SEP_N_FFT
            vocal_buf[st:en] += v_frames[i]
            inst_buf[0, st:en] += il_frames[i]
            inst_buf[1, st:en] += ir_frames[i]
            norm_buf[st:en] += win2

    # нормализуем на месте — так пик памяти заметно ниже
    norm = np.maximum(norm_buf, 1e-6)[:n]
    np.divide(vocal_buf[:n], norm, out=vocal_buf[:n])
    np.divide(inst_buf[:, :n], norm[None, :], out=inst_buf[:, :n])
    vocals = vocal_buf[:n]
    inst = inst_buf[:, :n]

    # мягкий фейд в конце — чтобы не было щелчка на недосчитанном хвосте
    tail = min(n, SEP_N_FFT * 2)
    if tail > 0:
        ramp = np.linspace(1.0, 0.0, tail, dtype=np.float32)
        vocals[-tail:] *= ramp
        inst[:, -tail:] *= ramp[None, :]
    return vocals, inst


async def _download_track_file(msg, num: int, name: str, ym, track, path: str) -> None:
    """Качает трек в path, рисуя прогресс-бар в msg. Бросает исключение при ошибке."""
    progress = {'done': 0, 'size': 0, 'finished': False, 'error': None}
    threading.Thread(target=_download_worker, args=(ym, track, path, progress), daemon=True).start()

    last = -1
    last_edit = 0.0
    loop = asyncio.get_running_loop()
    while not progress['finished']:
        await asyncio.sleep(0.4)
        pct = min(100, int(progress['done'] * 100 / progress['size'])) if progress['size'] else 0
        now = loop.time()
        if pct != last and (now - last_edit >= 1.0 or pct == 100):
            last = pct
            last_edit = now
            try:
                await msg.edit_text(_progress_text(num, name, pct), parse_mode='HTML')
            except Exception:
                pass
    if progress['error']:
        raise progress['error']
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        raise RuntimeError("Файл не скачался")


async def do_separate(msg, user_id: int, short, num: int, what: str,
                      back_data: str = None, restore=None) -> None:
    """Кнопка «🎤 Вокал / 🎹 Инструментал»: качает трек и отдаёт выбранный стем."""
    token = token_for_user(user_id)
    back_kb = InlineKeyboardMarkup([[InlineKeyboardButton("‹ К списку", callback_data=back_data)]]) if back_data else None
    src = out = None
    name = "трек"
    try:
        try:
            await msg.edit_text("⏳ Готовлю трек…")
        except Exception:
            pass
        ym, track = await asyncio.to_thread(fetch_full_track, token, short)
        artist = _artist_of(track)
        title = track.title or "?"
        name = f"{artist} — {title}"

        if not _ffmpeg_ok():
            raise RuntimeError("Разделение недоступно на этом сервере")

        src = os.path.join(tempfile.gettempdir(), f"sep_src_{secrets.token_hex(4)}.mp3")
        await _download_track_file(msg, num, name, ym, track, src)

        try:
            await msg.edit_text("🎛 Разделяю вокал и инструментал…", parse_mode='HTML')
        except Exception:
            pass

        def work():
            x = _decode_stereo(src)
            return _center_split(x)

        vocals, inst = await asyncio.to_thread(work)

        out = os.path.join(tempfile.gettempdir(), f"sep_{what}_{secrets.token_hex(4)}.mp3")
        if what == 'v':
            await asyncio.to_thread(_encode_audio, vocals.reshape(1, -1), out, 1)
            track_title = f"{title} — вокал"
            kind = "🎤 Вокал"
        else:
            await asyncio.to_thread(_encode_audio, inst, out, 2)
            track_title = f"{title} — инструментал"
            kind = "🎹 Инструментал"

        if not os.path.exists(out) or os.path.getsize(out) == 0:
            raise RuntimeError("Не получилось собрать файл")

        with open(out, 'rb') as f:
            await msg.reply_audio(
                audio=f,
                title=track_title,
                performer=artist,
                caption=f"{num}. {name} — {kind}",
            )

        if restore is not None:
            await restore()
    except Exception as e:
        log.exception("Ошибка разделения вокала")
        reason = str(e) if isinstance(e, RuntimeError) else err_text(e)
        try:
            await msg.edit_text(
                f"❌ Не получилось разделить\n{html.escape(reason)}",
                reply_markup=back_kb, parse_mode='HTML'
            )
        except Exception:
            pass
    finally:
        for p in (src, out):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass


# ====================== CALLBACK-КНОПКИ СПИСКА ======================
async def on_track_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    m = _TRACK_CB.match(q.data or "")
    if not m:
        await q.answer()
        return
    lid, idx = m.group(1), int(m.group(2))
    state = context.user_data.get('lists', {}).get(lid)
    if not state or idx >= len(state['tracks']):
        await q.answer("Список устарел — открой раздел заново")
        return
    if state.get('busy'):
        await q.answer("Уже скачиваю, секунду…")
        return
    await q.answer("Начинаю…")
    state['busy'] = True
    msg = q.message
    try:
        short = state['tracks'][idx]
        if state.get('mode') == 'lyrics':
            await show_lyrics_for(msg, state['user_id'], short, idx + 1, back_data=f"pg:{lid}:{state['page']}")
        else:
            await do_download(
                msg, state['user_id'], short, idx + 1,
                restore=lambda: render_list(context, lid, state['page'], msg),
                back_data=f"pg:{lid}:{state['page']}",
            )
    finally:
        state['busy'] = False

async def on_page_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    m = _PAGE_CB.match(q.data or "")
    if not m:
        await q.answer()
        return
    lid, page = m.group(1), int(m.group(2))
    state = context.user_data.get('lists', {}).get(lid)
    if not state:
        await q.answer("Список устарел — открой раздел заново")
        return
    if state.get('busy'):
        await q.answer("Скачиваю трек, секунду…")
        return
    await q.answer()
    await render_list(context, lid, page, q.message)

async def on_d10_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    m = _D10_CB.match(q.data or "")
    if not m:
        await q.answer()
        return
    lid = m.group(1)
    state = context.user_data.get('lists', {}).get(lid)
    if not state:
        await q.answer("Список устарел — открой раздел заново")
        return
    if state.get('busy'):
        await q.answer("Скачиваю трек, секунду…")
        return
    await q.answer()
    await send_direct_tracks(q.message, state['user_id'], state['title'], state['tracks'])

def _back_kb(lid: str, page: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("‹ К списку", callback_data=f"pg:{lid}:{page}")]])


async def on_similar_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Кнопка «🔎 Похожие» — подборка похожих треков."""
    q = update.callback_query
    m = _SIM_CB.match(q.data or "")
    if not m:
        await q.answer()
        return
    lid, idx = m.group(1), int(m.group(2))
    state = context.user_data.get('lists', {}).get(lid)
    if not state or idx >= len(state['tracks']):
        await q.answer("Список устарел — открой раздел заново", show_alert=True)
        return
    await q.answer("Ищу похожие…")
    msg = q.message
    user_id = state['user_id']
    short = state['tracks'][idx]

    def fetch():
        ym, track = fetch_full_track(token_for_user(user_id), short)
        sim = ym.tracks_similar(track.id)
        tracks = list(sim.similar_tracks) if sim else []
        return tracks, f"{_artist_of(track)} — {track.title or '?'}"

    try:
        tracks, name = await asyncio.to_thread(fetch)
    except Exception as e:
        log.exception("Не смог получить похожие треки")
        try:
            await msg.edit_text(err_text(e), reply_markup=_back_kb(lid, state['page']))
        except Exception:
            pass
        return

    if not tracks:
        try:
            await msg.edit_text("Похожих треков не нашлось 🤷", reply_markup=_back_kb(lid, state['page']))
        except Exception:
            pass
        return

    new_lid = store_list(context, user_id, tracks, f"Похожие: {name}", "similar",
                         parent=f"pg:{lid}:{state['page']}")
    await render_list(context, new_lid, 0, msg)


async def on_like_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Сердечко под треком: 🤍 -> добавляет в «Мои лайки», ❤️ -> убирает."""
    q = update.callback_query
    m = _LIKE_CB.match(q.data or "")
    if not m:
        await q.answer()
        return
    lid, idx = m.group(1), int(m.group(2))
    state = context.user_data.get('lists', {}).get(lid)
    if not state or idx >= len(state['tracks']):
        await q.answer("Список устарел — открой раздел заново", show_alert=True)
        return
    user_id = q.from_user.id
    token = user_tokens.get(user_id)
    if not token:
        await q.answer("Сначала пройди «Регистрация» — без неё не смогу менять твои лайки", show_alert=True)
        return
    await q.answer("⏳")
    short = state['tracks'][idx]
    key = _track_key(short)
    ref = _short_id(short)

    def work():
        ym = make_client(token)
        tl = ym.users_likes_tracks()
        ids = {_track_key(t) for t in (tl.tracks if tl else []) if _track_key(t)}
        if key in ids:
            ok = ym.users_likes_tracks_remove(ref)
            ids.discard(key)
            return bool(ok), ids, False
        ok = ym.users_likes_tracks_add(ref)
        ids.add(key)
        return bool(ok), ids, True

    try:
        ok, ids, added = await asyncio.to_thread(work)
    except Exception:
        log.exception("Не смог поменять лайк")
        try:
            await q.answer("Не получилось изменить лайк — попробуй ещё раз", show_alert=True)
        except Exception:
            pass
        return

    state['liked'] = ids
    state['liked_at'] = time.time()

    try:
        await render_list(context, lid, state['page'], q.message)
    except Exception:
        pass
    try:
        await q.answer("❤️ Добавлено в «Мои лайки»" if added else "🤍 Убрано из «Мои лайки»")
    except Exception:
        pass


async def on_sep_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Кнопка «🎛 Вокал/Инстр.» — подменю выбора стема."""
    q = update.callback_query
    m = _SEP_CB.match(q.data or "")
    if not m:
        await q.answer()
        return
    lid, idx = m.group(1), int(m.group(2))
    state = context.user_data.get('lists', {}).get(lid)
    if not state or idx >= len(state['tracks']):
        await q.answer("Список устарел — открой раздел заново", show_alert=True)
        return
    await q.answer()
    msg = q.message
    try:
        _, track = await asyncio.to_thread(fetch_full_track, token_for_user(state['user_id']), state['tracks'][idx])
        name = f"{_artist_of(track)} — {track.title or '?'}"
    except Exception as e:
        try:
            await msg.edit_text(err_text(e), reply_markup=_back_kb(lid, state['page']))
        except Exception:
            pass
        return

    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🎤 Вокал", callback_data=f"spv:{lid}:{idx}"),
         InlineKeyboardButton("🎹 Инструментал", callback_data=f"spi:{lid}:{idx}")],
        [InlineKeyboardButton("‹ К списку", callback_data=f"pg:{lid}:{state['page']}")],
    ])
    try:
        await msg.edit_text(
            f"🎛 <b>{html.escape(name)}</b>\n\n"
            "Что отделить?\n"
            "🎤 Вокал — только голос\n"
            "🎹 Инструментал — минус голос",
            reply_markup=kb, parse_mode='HTML'
        )
    except Exception:
        pass


async def on_sep_run_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    m = _SEP_RUN_CB.match(q.data or "")
    if not m:
        await q.answer()
        return
    what, lid, idx = m.group(1), m.group(2), int(m.group(3))
    state = context.user_data.get('lists', {}).get(lid)
    if not state or idx >= len(state['tracks']):
        await q.answer("Список устарел — открой раздел заново", show_alert=True)
        return
    if state.get('busy'):
        await q.answer("Уже работаю над треком, секунду…")
        return
    await q.answer("Разделяю…")
    state['busy'] = True
    msg = q.message
    try:
        await do_separate(
            msg, state['user_id'], state['tracks'][idx], idx + 1, what,
            back_data=f"pg:{lid}:{state['page']}",
            restore=lambda: render_list(context, lid, state['page'], msg),
        )
    finally:
        state['busy'] = False


async def on_noop_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.callback_query.answer()

async def on_unknown_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.callback_query.answer("Список устарел — открой раздел заново")

# ====================== ОБРАБОТКА СООБЩЕНИЙ ======================
async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = update.message.text.strip()
    user_id = update.effective_user.id

    # === КНОПКИ РАЗДЕЛОВ ===
    if text == "Моя волна":
        return await show_wave(update, context)
    if text == "Найти текст":
        await update.message.reply_text("Напишите название или исполнителя, и я помогу вам найти трек. Укажите его номер, и я пришлю текст.")
        context.user_data['waiting_for_lyrics_query'] = True
        return
    if text in ("Регистрация", "Регистрация токена"): return await reg(update, context)
    if text in ("Мои лайки", "Мои треки"): return await show_likes(update, context, 0)
    if text == "Поиск трека":
        await update.message.reply_text("Что ищешь сегодня?")
        context.user_data['waiting_for_search'] = True
        return
    if text == "Артисты":
        await update.message.reply_text("Напиши имя артиста")
        context.user_data['waiting_for_artist'] = True
        return

    # === ЛОГИКА ДЛЯ СПИСКОВ ===
    if context.user_data.get('waiting_for_lyrics_query'):
        del context.user_data['waiting_for_lyrics_query']
        await show_lyrics_search(update, context, text)
        return

    if context.user_data.get('waiting_for_bot_token'):
        del context.user_data['waiting_for_bot_token']
        own_token = text.strip()
        if len(own_token) < 35 or ':' not in own_token:
            await update.message.reply_text("Токен выглядит неправильно.")
            return
        try:
            own_app = Application.builder().token(own_token).build()
            register_handlers(own_app)
            async def run_own_bot():
                await own_app.initialize()
                await own_app.start()
                await own_app.updater.start_polling(drop_pending_updates=True)
                await asyncio.Future()
            threading.Thread(target=lambda: asyncio.run(run_own_bot()), daemon=True).start()
            me = await Bot(own_token).get_me()
            await update.message.reply_text(f"✅ Твой личный бот запущен!\nПиши ему: @{me.username}")
        except Exception as e:
            await update.message.reply_text(f"Ошибка запуска: {str(e)}\nНапиши @karoso")
        return

    if text.isdigit():
        num = int(text)
        lid = context.user_data.get('current_list')
        state = context.user_data.get('lists', {}).get(lid) if lid else None
        if not state or not state.get('tracks'):
            await update.message.reply_text("Сначала открой раздел со списком треков, потом отправь номер.")
            return
        if num < 1 or num > len(state['tracks']):
            await update.message.reply_text(f"Номер от 1 до {len(state['tracks'])}")
            return
        if state.get('busy'):
            await update.message.reply_text("Уже скачиваю, секунду…")
            return
        state['busy'] = True
        try:
            prog = await update.message.reply_text("⏳ Готовлю трек…")
            short = state['tracks'][num - 1]
            if state.get('mode') == 'lyrics':
                await show_lyrics_for(prog, state['user_id'], short, num)
            else:
                await do_download(prog, state['user_id'], short, num)
        finally:
            state['busy'] = False
        return

    if context.user_data.get('waiting_for_artist'):
        del context.user_data['waiting_for_artist']
        await show_artist(update, context, text, 0)
        return
    if context.user_data.get('waiting_for_search'):
        del context.user_data['waiting_for_search']
        await show_search(update, context, text, 0)
        return

    await update.message.reply_text("Выбери кнопку ниже")

# ====================== ЗАПУСК ======================
async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("Необработанная ошибка", exc_info=context.error)


def register_handlers(app: Application) -> None:
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("settoken", settoken))
    app.add_handler(CommandHandler("reg", reg))
    app.add_handler(CommandHandler("bot", create_own_bot))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_handler(CallbackQueryHandler(on_page_cb, pattern=r"^pg:[A-Za-z0-9_-]+:\d+$"))
    app.add_handler(CallbackQueryHandler(on_track_cb, pattern=r"^t:[A-Za-z0-9_-]+:\d+$"))
    app.add_handler(CallbackQueryHandler(on_d10_cb, pattern=r"^d10:[A-Za-z0-9_-]+$"))
    app.add_handler(CallbackQueryHandler(on_similar_cb, pattern=r"^sm:[A-Za-z0-9_-]+:\d+$"))
    app.add_handler(CallbackQueryHandler(on_like_cb, pattern=r"^lk:[A-Za-z0-9_-]+:\d+$"))
    app.add_handler(CallbackQueryHandler(on_sep_cb, pattern=r"^sp:[A-Za-z0-9_-]+:\d+$"))
    app.add_handler(CallbackQueryHandler(on_sep_run_cb, pattern=r"^sp[vi]:[A-Za-z0-9_-]+:\d+$"))
    app.add_handler(CallbackQueryHandler(on_noop_cb, pattern=r"^noop$"))
    app.add_handler(CallbackQueryHandler(on_unknown_cb))
    app.add_error_handler(on_error)


def create_application(token: str) -> Application:
    app = Application.builder().token(token).build()
    register_handlers(app)
    return app

def main():
    if not TELEGRAM_TOKEN:
        raise SystemExit("Не задана переменная TELEGRAM_BOT_TOKEN")
    if not PUBLIC_TOKEN:
        raise SystemExit("Не задана переменная YANDEX_MUSIC_TOKEN")
    app = create_application(TELEGRAM_TOKEN)
    print("Бот запущен ✅ — список по 5 треков, кнопки на каждый трек, стрелки ‹ › и прогресс-бар скачивания")
    app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    main()
