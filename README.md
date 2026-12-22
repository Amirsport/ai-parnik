# ai-parnik

Панель и сервер «Умной AI-Теплицы»: 12 участков, датчики, полив,
проветривание, досветка, автоматика, аккаунты и домашний агент Arduino.

## Состав

```
backend/            REST API, автоматика, БД (SQLite/PostgreSQL), Arduino
front/              панель (HTML/CSS/JS без сборщиков), PWA и экран входа
hardware/           прошивка Arduino Nano для 12 участков
tools/              замеры производительности сервера
reports/            примеры выгрузок и метрик
docs/               отчёты и задание по практике
_setup_vps.sh       установка на VPS (PostgreSQL, systemd, nginx, HTTPS)
_upload_to_vps.ps1  сборка архива и выгрузка на сервер
_run_public.ps1     публикация панели через туннель
```

Игр AmrGames здесь нет: они вынесены в отдельный репозиторий `amrgames`.

## Запуск

Нужен Python 3.11 или новее.

```powershell
py backend/server.py                     # эмулятор датчиков, http://127.0.0.1:8000
py backend/server.py --serial COM3       # реальная Arduino
py backend/server.py --open              # открыть панель в браузере
py backend/server.py --dsn postgresql://greenhouse:пароль@localhost:5432/greenhouse
```

Панель открывается по адресу сервера: он раздаёт и API, и статику `front/`.
При первом запуске создаётся администратор `admin`; пароль печатается в
консоль (или задайте `GREENHOUSE_ADMIN_PASSWORD`).

API-ключ включается флагом `--token` или переменной `GREENHOUSE_TOKEN`.
Подробности схемы API — в шапке `backend/server.py`.

## База данных

Без `--dsn` данные лежат в `data/greenhouse.sqlite3` (каталог в .gitignore).
Для PostgreSQL выполните `backend/schema_postgres.sql` или запустите
`python backend/migrate_to_postgres.py --dsn ...` — он создаст схему и
перенесёт данные из SQLite.
