# Крипто-новостной бот для Telegram-канала

Что делает бот:
- **каждые 30 минут** собирает свежие новости из 11 крупных крипто-изданий (CoinDesk, Cointelegraph, Decrypt, The Block, ForkLog, РБК Крипто и других), убирает дубли и публикует пост в канал;
- **в 21:00** публикует «Итоги дня»: состояние рынка (BTC, ETH, SOL, XRP, BNB), главные события, тематические блоки и короткий вывод.

С ключом Claude API бот сам отбирает самые важные новости, объединяет сообщения об одном событии, переводит и пересказывает их по-русски и пишет связные итоги дня. Без ключа бот тоже работает, но публикует заголовки как есть (многие на английском) и простой список в итогах.

## 1. Подготовка (5 минут)

1. В Telegram откройте **@BotFather** → `/newbot` → получите **токен**.
2. Добавьте бота в свой канал **администратором** с правом «Публикация сообщений».
3. ID канала: для публичного канала это `@имя_канала`. Для приватного перешлите любой пост из канала боту **@userinfobot** и получите id вида `-100...`.
4. (Рекомендуется) Ключ Claude API: https://console.anthropic.com → API Keys.

## 2. Проверка

```bash
pip install -r requirements.txt
cp .env.example .env        # впишите токен, канал и ключ
python bot.py preview       # покажет пост в консоли, ничего не отправит
python bot.py news          # опубликует пост в канал
python bot.py preview-digest
```

## 3. Запуск 24/7. Выберите один вариант

### Вариант А: свой сервер/VPS (надёжнее всего)
```bash
sudo mkdir -p /opt/crypto-news-bot && sudo cp -r . /opt/crypto-news-bot && cd /opt/crypto-news-bot
python3 -m venv venv && venv/bin/pip install -r requirements.txt
cp .env.example .env && nano .env
sudo cp deploy/cryptobot.service /etc/systemd/system/
sudo systemctl enable --now cryptobot
journalctl -u cryptobot -f    # логи
```

### Вариант Б: бесплатно через GitHub Actions (без сервера)
1. Создайте **приватный** репозиторий на GitHub и загрузите туда эту папку.
2. Settings → Secrets and variables → Actions → добавьте секреты `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHANNEL_ID`, `ANTHROPIC_API_KEY`.
3. Готово: расписание уже в `.github/workflows/bot.yml`. Учтите, что GitHub иногда запускает задачи с опозданием на 5–15 минут.

## Настройки (`.env`)
| Переменная | По умолчанию | Значение |
|---|---|---|
| `TIMEZONE` | `Europe/Moscow` | часовой пояс для итогов |
| `DIGEST_HOUR` | `21` | час публикации итогов |
| `NEWS_INTERVAL_MIN` | `30` | интервал постов, минут |
| `MAX_NEWS_PER_POST` | `6` | новостей в одном посте |
| `CLAUDE_MODEL` | `claude-opus-5-5` | модель Claude |

Список источников — словарь `FEEDS` в начале `bot.py`: туда можно добавить любую RSS-ленту.
Если свежих новостей нет, пост пропускается, чтобы не публиковать пустые сообщения.
