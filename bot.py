import os
import json
import logging
import asyncio
import random
import threading
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, KeyboardButton, Bot
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    filters,
    ContextTypes,
    CallbackQueryHandler,
)
from yandex_music import Client as YMClient
from yandex_music.exceptions import UnauthorizedError, TimedOutError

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


def token_for(update: Update) -> str:
    return user_tokens.get(update.effective_user.id) or PUBLIC_TOKEN


main_keyboard = ReplyKeyboardMarkup([
    [KeyboardButton("Мои треки"), KeyboardButton("Поиск трека")],
    [KeyboardButton("Артисты"), KeyboardButton("Рекомендации")],
    [KeyboardButton("Моя волна"), KeyboardButton("Случайный микс")],
    [KeyboardButton("Найти текст"), KeyboardButton("Топ за месяц")],
    [KeyboardButton("Регистрация токена")],
    [KeyboardButton("Подержать проект ❤️")],
], resize_keyboard=True)

# ====================== START ======================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_sticker("CAACAgQAAxkBAAFFY5Bpv2clCdvfN3V0QPS1npkZF6XQpgACvBYAApoXiVOiEe7vsB73zDoE")
    await update.message.reply_text(
        "Привет!\n\n"
        "Что умею:\n"
        "• Мои треки, Поиск, Артисты, Топ, Найти текст — список + цифра\n"
        "• Рекомендации, Моя волна, Случайный микс — бот САМ кидает 10 треков подряд (аудио файлы)\n\n"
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

# ====================== ПРОГРЕСС-БАР ======================
async def progress_bar(message, prefix="Загружаю", total_steps=5):
    for i in range(total_steps + 1):
        filled = "█" * i
        empty = "░" * (total_steps - i)
        percent = i * 100 // total_steps
        try:
            await message.edit_text(f"{prefix}\n{filled}{empty} {percent}%")
        except Exception:
            pass
        await asyncio.sleep(0.3)

# ====================== ПРЯМАЯ ОТПРАВКА 10 ТРЕКОВ ======================
async def send_direct_tracks(update: Update, context: ContextTypes.DEFAULT_TYPE, title: str, shuffle: bool):
    """БОТ САМ КИДАЕТ 10 АУДИО ТРЕКОВ подряд — без списка и без цифр"""
    loading = await update.message.reply_text(f"🎵 Генерирую {title}...")
    await progress_bar(loading, title)

    def fetch():
        ym = make_client(token_for(update))
        tracks_list = ym.chart('russia').chart.tracks
        if shuffle:
            tracks_list = list(tracks_list)
            random.shuffle(tracks_list)
        return tracks_list[:10]  # строго 10 треков

    try:
        tracks = await asyncio.to_thread(fetch)
    except Exception as e:
        log.exception("Не смог получить список треков (%s)", title)
        await loading.edit_text(err_text(e))
        return

    await loading.delete()
    await update.message.reply_text(f"🚀 Начинаю отправку {title} (10 треков подряд):")

    for i, short in enumerate(tracks, 1):
        try:
            full_id = getattr(short, 'track_id', None) or f"{short.id}:{getattr(short, 'album_id', '') or (short.albums[0].id if getattr(short, 'albums', None) else '')}"
            ym = make_client(token_for(update))
            track = ym.tracks(full_id)[0]
            artist = track.artists_name()[0] if track.artists_name() else "?"
            title_track = track.title
            name = f"{artist} - {title_track}"

            await update.message.reply_text(f"⏳ Скачиваю {i}/{len(tracks)}: {name}")
            info = track.get_download_info(get_direct_links=True)
            filename = f"{name}.mp3".replace("/", "_").replace(":", "-")
            track.download(filename=filename)

            with open(filename, "rb") as audio_file:
                await update.message.reply_audio(
                    audio=audio_file,
                    title=title_track,
                    performer=artist,
                    caption=f"{i}. {name}"
                )
            os.remove(filename)
            await asyncio.sleep(1.5)  # пауза, чтобы Telegram не блокировал и было удобно слушать
        except Exception as e:
            log.exception("Ошибка с треком %s", i)
            if str(e) and ('401' in str(e) or 'unauthorized' in str(e).lower()):
                await update.message.reply_text(err_text(e))
                return
            await update.message.reply_text(f"❌ Ошибка с треком {i}, пропускаю...")

    await update.message.reply_text(f"✅ {title} полностью отправлена! Нажми кнопку снова — получишь новые 10 треков.")

# ====================== МОИ ТРЕКИ (оставлен список + цифра) ======================
async def show_likes(update: Update, context: ContextTypes.DEFAULT_TYPE, page: int = 0) -> None:
    user_id = update.effective_user.id
    token = user_tokens.get(user_id)
    if not token:
        await update.message.reply_text("Для «Мои треки» нужен личный токен.\nНапиши /reg или /settoken y0_твой_токен")
        return
    loading = await update.message.reply_text("Загружаю твои лайки...")
    await progress_bar(loading, "Загружаю лайки")
    try:
        tracks = await asyncio.to_thread(lambda: make_client(token).users_likes_tracks().tracks)
    except Exception as e:
        log.exception("Не смог загрузить лайки")
        await loading.edit_text(err_text(e))
        return
    await loading.edit_text("Лайки загружены ✅")
    await update.message.reply_sticker("CAACAgQAAxkBAAFFZodpv7TxhRtQ1OSTRW6nPUcKATAwogACAhQAAu9CMFNPsjiXNEo1EToE")
    await show_tracks(update, context, tracks, page, "Твои лайкнутые треки", "likes")

# ====================== ПОКАЗ СПИСКА (только для режимов, где нужна цифра) ======================
async def show_tracks(update: Update, context: ContextTypes.DEFAULT_TYPE, tracks, page: int, title: str, mode: str):
    total = len(tracks)
    total_pages = (total + 10 - 1) // 10
    start = page * 10
    end = min(start + 10, total)
    if start >= total:
        await update.message.reply_text("Конец списка")
        return
    page_slice = tracks[start:end]

    def build_page(slice_tracks, start_idx, page_num, total_p, tot):
        ym = make_client(token_for(update))
        ids = []
        for s in slice_tracks:
            tid = getattr(s, 'track_id', None)
            if tid:
                ids.append(tid)
            else:
                album_id = getattr(s, 'album_id', None) or (s.albums[0].id if getattr(s, 'albums', None) and s.albums else None)
                ids.append(f"{s.id}:{album_id}" if album_id else str(s.id))
        full_tracks = ym.tracks(ids)
        text = f"<b>✅ Напишите просто цифру трека чтобы скачать его</b>\n\n{title} (стр {page_num+1}/{total_p}):\n\n"
        for i, t in enumerate(full_tracks, start_idx + 1):
            artist = t.artists_name()[0] if t.artists_name() else "?"
            text += f"{i}. {artist} — {t.title}\n"
        return text

    try:
        text = await asyncio.to_thread(build_page, page_slice, start, page, total_pages, total)
    except Exception as e:
        log.exception("Не смог собрать страницу списка")
        err = err_text(e)
        if update.callback_query:
            await update.callback_query.edit_message_text(err)
        else:
            await update.message.reply_text(err)
        return

    keyboard = []
    row = []
    if page > 0: row.append(InlineKeyboardButton("◀️ Назад", callback_data=f"{mode}_{page-1}"))
    if end < total: row.append(InlineKeyboardButton("Дальше ▶️", callback_data=f"{mode}_{page+1}"))
    if row: keyboard.append(row)
    reply_markup = InlineKeyboardMarkup(keyboard) if keyboard else None

    if update.callback_query:
        await update.callback_query.edit_message_text(text, reply_markup=reply_markup, parse_mode='HTML')
    else:
        await update.message.reply_text(text, reply_markup=reply_markup, parse_mode='HTML')

    context.user_data['current_tracks'] = tracks
    context.user_data['current_mode'] = mode
    context.user_data['current_title'] = title

# ====================== ПОИСК / АРТИСТЫ / ТОП / ТЕКСТ ======================
async def show_search(update: Update, context: ContextTypes.DEFAULT_TYPE, query: str = None, page: int = 0) -> None:
    if query is None:
        await update.message.reply_text("Что ищешь сегодня?")
        context.user_data['waiting_for_search'] = True
        return
    loading = await update.message.reply_text(f"Ищу «{query}»...")
    await progress_bar(loading, "Поиск")
    def do_search(q):
        ym = make_client(token_for(update))
        sr = ym.search(q)
        return sr.tracks.results if sr.tracks and sr.tracks.results else []
    try:
        tracks = await asyncio.to_thread(do_search, query)
    except Exception as e:
        log.exception("Поиск не удался")
        await loading.edit_text(err_text(e))
        return
    await loading.delete()
    if not tracks:
        await update.message.reply_text("Ничего не нашёл 😔")
        return
    context.user_data['search_tracks'] = tracks
    await show_tracks(update, context, tracks, page, f"Результаты: {query}", "search")

async def send_recommendations(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await send_direct_tracks(update, context, "Рекомендации", shuffle=False)

async def show_wave(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await send_direct_tracks(update, context, "Моя волна", shuffle=True)

async def show_mix(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await send_direct_tracks(update, context, "Случайный микс", shuffle=True)

async def show_artist(update: Update, context: ContextTypes.DEFAULT_TYPE, artist_name: str, page: int = 0) -> None:
    loading = await update.message.reply_text("Ищу артиста и ВСЕ его треки...")
    def fetch():
        ym = make_client(token_for(update))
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
    await loading.delete()
    if not tracks:
        await update.message.reply_text("Артист не найден")
        return
    context.user_data['artist_tracks'] = tracks
    await show_tracks(update, context, tracks, page, f"Треки {name} (все доступные)", "artist")

async def show_top(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text("Топ за месяц (Россия)", reply_markup=InlineKeyboardMarkup([
        [InlineKeyboardButton("Показать", callback_data="top_normal")]
    ]))

async def top_choice_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    loading = await query.message.reply_text("Загружаю топ...")
    await progress_bar(loading, "Загружаю топ")
    try:
        tracks = await asyncio.to_thread(lambda: make_client(token_for(update)).chart('russia').chart.tracks)
    except Exception as e:
        log.exception("Не смог загрузить топ")
        await loading.edit_text(err_text(e))
        return
    await loading.edit_text("Топ загружен ✓")
    await show_tracks(update, context, tracks, 0, "Топ за месяц (Россия)", "top")

async def show_lyrics_search(update: Update, context: ContextTypes.DEFAULT_TYPE, query: str) -> None:
    loading = await update.message.reply_text(f"Ищу треки для текста «{query}»...")
    await progress_bar(loading, "Поиск")
    def do_search(q):
        ym = make_client(token_for(update))
        sr = ym.search(q)
        return sr.tracks.results if sr.tracks and sr.tracks.results else []
    try:
        tracks = await asyncio.to_thread(do_search, query)
    except Exception as e:
        log.exception("Поиск для текста не удался")
        await loading.edit_text(err_text(e))
        return
    await loading.delete()
    if not tracks:
        await update.message.reply_text("Ничего не нашёл 😔")
        return
    context.user_data['current_tracks'] = tracks
    await show_tracks(update, context, tracks, 0, f"Треки для текста: {query}", "lyrics")

async def get_lyrics(update: Update, context: ContextTypes.DEFAULT_TYPE, full_id: str) -> None:
    loading = await update.message.reply_text("Ищу текст песни...")
    try:
        ym = make_client(token_for(update))
        track = ym.tracks(full_id)[0]
        name = f"{track.artists_name()[0] if track.artists_name() else '?'} - {track.title}"
        lyrics = track.get_lyrics() if hasattr(track, 'get_lyrics') else track.lyrics()
        lyrics_text = ''
        if lyrics is not None:
            lyrics_text = (lyrics.fetch_lyrics() if hasattr(lyrics, 'fetch_lyrics') else getattr(lyrics, 'text', '')) or ''
        if not lyrics_text.strip():
            await loading.edit_text(f"🎤 У «{name}» текста нет 😔")
            return
        # Telegram режет сообщения на 4096 символах
        await loading.edit_text(f"🎤 Текст {name}:\n\n{lyrics_text[:3900]}")
    except Exception as e:
        log.exception("Ошибка получения текста")
        await loading.edit_text(err_text(e))

# ====================== СКАЧИВАНИЕ ОДНОГО ТРЕКА (mp3 в чат) ======================
async def download_track(update: Update, context: ContextTypes.DEFAULT_TYPE, full_id: str) -> None:
    loading = await update.message.reply_text("Подготавливаю...")
    await update.message.reply_sticker("CAACAgQAAxkBAAFFZphpv7YJ8OjGuUWTYrN83jdG_6GZTwACJhwAAhIMOVOI39W6Hs6uEjoE")
    filename = None
    try:
        ym = make_client(token_for(update))
        track = ym.tracks(full_id)[0]
        artist = track.artists_name()[0] if track.artists_name() else "?"
        title = track.title
        name = f"{artist} - {title}"
        await loading.edit_text(f"Скачиваю {name}")
        await progress_bar(loading, f"Скачиваю {name}")
        info = track.get_download_info(get_direct_links=True)
        filename = f"{name}.mp3".replace("/", "_").replace(":", "-")
        track.download(filename=filename)
        await loading.edit_text(f"Готово! Отправляю {name}")
        with open(filename, "rb") as audio_file:
            await update.message.reply_audio(audio=audio_file, title=title, performer=artist, caption=name)
    except Exception as e:
        log.exception("Ошибка скачивания")
        await loading.edit_text(err_text(e))
    finally:
        if filename and os.path.exists(filename):
            try:
                os.remove(filename)
            except OSError:
                pass

# ====================== ПАГИНАЦИЯ ======================
async def pagination_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    parts = query.data.rsplit("_", 1)
    mode = parts[0]
    page = int(parts[1]) if len(parts) > 1 else 0
    if mode == "likes":
        await show_likes(update, context, page)
        return
    tracks = context.user_data.get('current_tracks')
    if tracks:
        title = context.user_data.get('current_title', 'Треки')
        await show_tracks(update, context, tracks, page, title, mode)

# ====================== ОБРАБОТКА СООБЩЕНИЙ ======================
async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = update.message.text.strip()

    # === КНОПКИ, КОТОРЫЕ САМИ КИДАЮТ 10 ТРЕКОВ ===
    if text == "Моя волна":
        return await show_wave(update, context)
    if text == "Случайный микс":
        return await show_mix(update, context)
    if text == "Рекомендации":
        return await send_recommendations(update, context)

    # === ОСТАЛЬНЫЕ КНОПКИ ===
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
        # ... (тот же код создания бота) ...
        del context.user_data['waiting_for_bot_token']
        own_token = text.strip()
        if len(own_token) < 35 or ':' not in own_token:
            await update.message.reply_text("Токен выглядит неправильно.")
            return
        try:
            own_app = Application.builder().token(own_token).build()
            own_app.add_handler(CommandHandler("start", start))
            own_app.add_handler(CommandHandler("settoken", settoken))
            own_app.add_handler(CommandHandler("reg", reg))
            own_app.add_handler(CommandHandler("bot", create_own_bot))
            own_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
            own_app.add_handler(CallbackQueryHandler(pagination_handler, pattern=r"^(likes|search|artist|top|lyrics)_\d+$"))
            own_app.add_handler(CallbackQueryHandler(top_choice_handler, pattern="^top_"))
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
        tracks = context.user_data.get('current_tracks', [])
        if num < 1 or num > len(tracks):
            await update.message.reply_text(f"Номер от 1 до {len(tracks)}")
            return
        short = tracks[num - 1]
        full_id = getattr(short, 'track_id', None) or f"{short.id}:{getattr(short, 'album_id', '') or (short.albums[0].id if getattr(short, 'albums', None) else '')}"
        if context.user_data.get('current_mode') == "lyrics":
            await get_lyrics(update, context, full_id)
            return
        await download_track(update, context, full_id)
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


def create_application(token: str) -> Application:
    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("settoken", settoken))
    app.add_handler(CommandHandler("reg", reg))
    app.add_handler(CommandHandler("bot", create_own_bot))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_handler(CallbackQueryHandler(pagination_handler, pattern=r"^(likes|search|artist|top|lyrics)_\d+$"))
    app.add_handler(CallbackQueryHandler(top_choice_handler, pattern="^top_"))
    app.add_error_handler(on_error)
    return app

def main():
    if not TELEGRAM_TOKEN:
        raise SystemExit("Не задана переменная TELEGRAM_BOT_TOKEN")
    if not PUBLIC_TOKEN:
        raise SystemExit("Не задана переменная YANDEX_MUSIC_TOKEN")
    app = create_application(TELEGRAM_TOKEN)
    print("Бот запущен ✅ — ТЕПЕРЬ Моя волна / Случайный микс / Рекомендации САМИ КИДАЮТ 10 АУДИО ТРЕКОВ!")
    app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    main()
