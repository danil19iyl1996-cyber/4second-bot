# 🎵 Yandex Music Telegram Bot

Telegram-бот, который возит треки из Яндекс.Музыки в чат: списки (лайки / поиск / артисты / топ / текст) и авторассылка 10 mp3-треков подряд по кнопкам «Моя волна», «Случайный микс», «Рекомендации».

## Что сделано при подготовке к Railway

- В файле были два `\~` в `filters.TEXT & \~filters.COMMAND` — Python падал с `SyntaxError` и скрипт вообще не запускался. Исправлено.
- Токены бота и Яндекс.Музыки больше не зашиты в код: читаются из переменных окружения `TELEGRAM_BOT_TOKEN` и `YANDEX_MUSIC_TOKEN`.
- `OWNER_ID` тоже вынесен в переменную окружения (0 = команда `/bot` отключена).
- Получение текста песни починено под актуальную версию `yandex-music`: `track.get_lyrics().fetch_lyrics()` (старый `track.lyrics().text` не работал).
- Пункт «скачивание mp3 и отправка в чат» оставлен как был — `track.download(...)` → `reply_audio`.
- Добавлены `Dockerfile`, `Procfile`, `requirements.txt`, `.env.example`, `.gitignore`.

## Переменные окружения (Railway → Variables)

| Переменная | Обязательна | Что это |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | да | токен бота от @BotFather |
| `YANDEX_MUSIC_TOKEN` | да | публичный токен Яндекс.Музыки (`y0_...`), им работает поиск/чарты, если у юзера нет своего |
| `OWNER_ID` | нет | твой Telegram ID — кому доступна `/bot` |
| `TOKENS_JSON` | нет | `{"123456":"y0_..."}` — личные токены юзеров, чтобы не терялись при редеплое |
| `TOKENS_FILE` | нет | путь к файлу токенов, по умолчанию `tokens.json` |

⚠️ Внимание: файловая система на Railway эпhemeral — всё, что юзеры сохраняют через `/settoken`, пропадает при каждом редеплое. Если это важно — либо прод-сервис с volume, либо `TOKENS_JSON` / внешняя БД.

## Локальный запуск

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
export TELEGRAM_BOT_TOKEN=...
export YANDEX_MUSIC_TOKEN=...
python bot.py
```

## Деплой на Railway

1. Залить этот репозиторий в GitHub:
   ```bash
   git init && git add . && git commit -m "yandex music bot"
   git branch -M main
   git remote add origin https://github.com/<ты>/<репо>.git
   git push -u origin main
   ```
2. Railway → **New Project** → **Deploy from GitHub repo** → выбрать репозиторий.
3. Settings → **Variables** → добавить `TELEGRAM_BOT_TOKEN`, `YANDEX_MUSIC_TOKEN`, `OWNER_ID`.
4. Settings → **Deploy** — Railway сам увидит `Dockerfile`.
5. Logs → должно быть `Бот запущен ✅`.

Порт не нужен: бот работает на long polling, Railway не требует `PORT`.

## Файлы

```
bot.py            — весь код бота
requirements.txt  — python-telegram-bot, yandex-music
Dockerfile        — образ для Railway
Procfile          — альтернатива для Railway/Nixpacks
.env.example      — шаблон переменных
.gitignore        — tokens.json, mp3, .env
```
