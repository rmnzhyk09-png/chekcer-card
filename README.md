# chekcer-card — Telegram-бот сортировки клиентов по Citibank/Citi

Бот принимает CSV, TXT/TSV или XLSX-файл документом, автоматически делит
строки на две группы (с упоминанием Citibank/Citi и без него) и отправляет
обратно два CSV-файла с исходными колонками. Файлы обрабатываются во временной
папке и не сохраняются на сервере.

## Переменные окружения

| Переменная | Обязательно | Описание |
|---|---|---|
| `TELEGRAM_TOKEN` | да | токен бота от @BotFather (поддерживается также `TELEGRAM_BOT_TOKEN`) |
| `PORT` | на Render | порт HTTP health-check; Render задаёт автоматически |
| `PYTHON_VERSION` | нет | версия Python на Render, например `3.12.7` |

Токен не хранится в репозитории и не печатается в логах.

## Локальный запуск

```bash
pip install -r requirements.txt
set TELEGRAM_TOKEN=...        # Windows PowerShell: $env:TELEGRAM_TOKEN="..."
python telegram_bot.py
```

## Тесты

```bash
python -m unittest discover -s tests -v
```

## Render

Сервис `chekcer-card` (Python, free, oregon):

- Build command: `pip install -r requirements.txt`
- Start command: `python telegram_bot.py`
- Health check path: `/health`
- Репозиторий: https://github.com/rmnzhyk09-png/chekcer-card

Для бесплатного плана Render сервис засыпает после ~15 минут без входящих
HTTP-запросов. Workflow `.github/workflows/keepalive.yml` держит его awake:

- job `keepalive` работает ~5 ч 40 мин и каждые 4 минуты пингует `/health`;
- по завершении он запускает следующего keeper через GitHub API
  (`KEEPALIVE_PAT` в secrets репозитория), а cron `*/5 * * * *` и
  `concurrency` служат резервом и не дают запуститься двум keeper'ам сразу.

Это расходует ~730 из 750 бесплатных instance-часов Render в месяц, поэтому
держать так можно только один сервис. Для 100% гарантии без GitHub Actions
нужен платный план Render Starter.
