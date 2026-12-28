import os
import re
import json
import html
import random
import asyncio
import logging
import secrets
import tempfile
import threading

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
    [KeyboardButton("Мои треки"), KeyboardButton("Поиск трека")],
    [KeyboardButton("Артисты"), KeyboardButton("Рекомендации")],
    [KeyboardButton("Моя волна"), KeyboardButton("Случайный микс")],
    [KeyboardButton("Найти текст"), KeyboardButton("Топ за месяц")],
    [KeyboardButton("Регистрация токена")],
    [KeyboardButton("Подержать проект ❤️")],
], resize_keyboard=True)

# ====================== СПИСКИ: ПАГИНАЦИЯ ПО 5 ТРЕКОВ ======================
PAGE_SIZE = 5
BAR_LEN = 8
MAX_LISTS = 8

_TRACK_CB = re.compile(r"^t:([A-Za-z0-9_-]+):(\d+)$")
_PAGE_CB = re.compile(r"^pg:([A-Za-z0-9_-]+):(\d+)$")
_D10_CB = re.compile(r"^d10:([A-Za-z0-9_-]+)$")


class TrackTooBig(Exception):
    pass


def render_bar(pct: int) -> str:
    pct = max(0, min(100, int(pct)))
    filled = int(round(pct * BAR_LEN / 100))
    return "▰" * filled + "▱" * (BAR_LEN - filled)


def _progress_text(num: int, name: str, pct: int, prefix: str = "⏳ Скачиваю") -> str:
    return f"{prefix}\n{num}. {html.escape(name)}\n\n{render_bar(pct)} {pct}%"


def _artist_of(track) -> str:
    try:
        names = track.artists_name()
        return names[0] if names else "?"
    except Exception:
        return "?"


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


def store_list(context, user_id: int, tracks, title: str, mode: str) -> str:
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

    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("‹", callback_data=f"pg:{lid}:{page - 1}"))
    nav.append(InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data="noop"))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton("›", callback_data=f"pg:{lid}:{page + 1}"))
    rows.append(nav)

    if state.get('mode') in ('wave', 'mix', 'reco'):
        rows.append([InlineKeyboardButton("⬇ 10 подряд", callback_data=f"d10:{lid}")])

    text = (
        f"<b>{html.escape(state['title'])}</b>\n"
        f"Страница {page + 1} из {total_pages}\n\n"
        "Нажми на трек — сразу начну скачивать.\n"
        "Или отправь номер цифрой."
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
        "• Мои треки, Поиск, Артисты, Топ, Найти текст — список по 5 треков, у каждого своя кнопка\n"
        "• Рекомендации, Моя волна, Случайный микс — тоже список + кнопка «⬇ 10 подряд»\n\n"
        "Жми на трек — скачаю и пришлю mp3 🎧\n"
        "Листать список — стрелками ‹ ›\n\n"
        "Выбирай кнопку ниже 👇",
        reply_markup=main_keyboard
    )

# ====================== /bot — ТОЛЬКО ДЛЯ ВЛАДЕЛЬЦА ======================
async def create_own_bot(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if OWNER_ID == 0 or update.effective_user.id != OWNER_ID:
        await update.message.reply_text("❌ Эта команда доступна только владельцу!")
        return
    await update.message.reply_text("Пришли токен нового бота от @BotFather")
    context.user_data['waiting_for_bot_token'] = True

# ====================== РЕГИСТРАЦИЯ ======================
async def reg(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "Как получить токен (подробная инструкция):\n\n"
        "1. Откройте сайт http://oauth.yandex.ru/authorize?response_type=token&client_id=23cabbbdc6cd418abb4b39c32c41195d\n"
        "2. Пройдите регистрацию \n"
        "3. Вас перебрасывает на Яндекс музыку\n"
        "4. В адресной строке Chrome нажми карандашик → скопируй ссылку\n"
        "5. Вставь в избранное и вытащи токен (после access_token=)\n"
        "6. Напиши /settoken y0_твой_токен",
        reply_markup=main_keyboard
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

# ====================== МОИ ТРЕКИ ======================
async def show_likes(update: Update, context: ContextTypes.DEFAULT_TYPE, page: int = 0) -> None:
    user_id = update.effective_user.id
    token = user_tokens.get(user_id)
    if not token:
        await update.message.reply_text("Для «Мои треки» нужен личный токен.\nНапиши /reg или /settoken y0_твой_токен")
        return
    loading = await update.message.reply_text("Загружаю твои лайки...")
    try:
        tracks = await asyncio.to_thread(lambda: make_client(token).users_likes_tracks().tracks)
    except Exception as e:
        log.exception("Не смог загрузить лайки")
        await loading.edit_text(err_text(e))
        return
    if not tracks:
        await loading.edit_text("Лайкнутых треков нет 🤷")
        return
    lid = store_list(context, user_id, tracks, "Твои лайкнутые треки", "likes")
    await render_list(context, lid, page, loading)

# ====================== СПИСКИ ИЗ ЧАРТА (волна / микс / рекомендации) ======================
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

async def show_mix(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await show_chart_list(update, context, "Случайный микс", True, "mix")

async def send_recommendations(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await show_chart_list(update, context, "Рекомендации", False, "reco")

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

async def show_top(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text("Топ за месяц (Россия)", reply_markup=InlineKeyboardMarkup([
        [InlineKeyboardButton("Показать", callback_data="top_normal")]
    ]))

async def top_choice_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    msg = query.message
    user_id = query.from_user.id
    try:
        await msg.edit_text("Загружаю топ...")
    except Exception:
        pass
    try:
        tracks = await asyncio.to_thread(lambda: make_client(token_for_user(user_id)).chart('russia').chart.tracks)
    except Exception as e:
        log.exception("Не смог загрузить топ")
        await msg.edit_text(err_text(e))
        return
    if not tracks:
        await msg.edit_text("Топ пуст 🤷")
        return
    lid = store_list(context, user_id, tracks, "Топ за месяц (Россия)", "top")
    await render_list(context, lid, 0, msg)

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
    if text == "Случайный микс":
        return await show_mix(update, context)
    if text == "Рекомендации":
        return await send_recommendations(update, context)
    if text == "Найти текст":
        await update.message.reply_text("Напишите название или исполнителя, и я помогу вам найти трек. Укажите его номер, и я пришлю текст.")
        context.user_data['waiting_for_lyrics_query'] = True
        return
    if text == "Регистрация токена": return await reg(update, context)
    if text == "Мои треки": return await show_likes(update, context, 0)
    if text == "Поиск трека":
        await update.message.reply_text("Что ищешь сегодня?")
        context.user_data['waiting_for_search'] = True
        return
    if text == "Артисты":
        await update.message.reply_text("Напиши имя артиста")
        context.user_data['waiting_for_artist'] = True
        return
    if text == "Топ за месяц": return await show_top(update, context)
    if text == "Подержать проект ❤️": return await donate(update, context)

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

# ====================== ДОНАТ ======================
async def donate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("❤️ Пожертвовать", url="https://pay.cloudtips.ru/p/5d5f5f4c")]])
    await update.message.reply_text("❤️ Спасибо! Твой донат помогает держать бот бесплатным.", reply_markup=kb)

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
    app.add_handler(CallbackQueryHandler(on_noop_cb, pattern=r"^noop$"))
    app.add_handler(CallbackQueryHandler(top_choice_handler, pattern=r"^top_normal$"))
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
