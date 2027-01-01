# chekcer-card — Telegram-бот сортировки клиентов по Citibank/Citi

Бот принимает CSV, TXT/TSV или XLSX-файл документом, автоматически делит
строки на две группы (с упоминанием Citibank/Citi и без него) и отправляет
обратно два CSV-файла с исходными колонками. Дополнительно бот определяет
упоминания эмитентов и поставщиков услуг: Citi/Citibank, Chase, Amex, Experian,
TransUnion, Equifax, Plaid.

Записи в результате сортируются по поставщикам: Citi/Citibank → Experian →
TransUnion → Equifax → Plaid → Chase → Amex → остальные. Внутри одной группы
порядок исходных строк сохраняется. Логика вынесена в модули:

- `is_citi_row.py` — `is_citi_row(name, card_data)`: проверка Citi/Citibank
  (CitiBank, CitiCard, Citibank, Citi, Citibank Customer, Citi Customer);
- `sort_citi_data.py` — `sort_citi_data(records)`: стабильная сортировка строк,
  словарей и других записей по приоритету поставщика.

## Команды

- `/start`, `/help` — справка;
- `/upload`, `/process` — как отправить файл;
- `/issuer_check` — список проверяемых эмитентов и поставщиков;
- `/summary` — статистика по последнему загруженному файлу;
- `/export citi` (или `/export 1`) — CSV со строками по выбранному поставщику.

Автообработка запускается сразу после отправки файла. Последний файл чата
хранится во временной папке сервера до 24 часов, чтобы работали `/summary` и
`/export`; исходные данные третьим лицам не передаются.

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
