# AnkiPaper — AGENTS.md

Документ фиксирует архитектурные решения, know-how и тонкости реализации.
Прежде чем менять код — прочитайте соответствующий раздел.

## 1. Общая архитектура

Один процесс FastAPI. Всё состояние аккаунтов — в SQLite-файлах
`collection.anki21` (нативный формат Anki). На инстансе может быть **несколько AnkiWeb-аккаунтов** (см. раздел 17): каждый со своим каталогом данных и своей коллекцией.

```
Kindle Browser ─► uvicorn ─► app/* ─► anki.collection.Collection
                                                │
                                                ▼
                                        /data/session.secret           (Fernet для cookie+CSRF)
                                        /data/hostkey.secret           (Fernet для hostkey.enc)
                                        /data/accounts/<id>/
                                              ├── collection.anki21
                                              ├── hostkey.enc
                                              ├── media.last_usn
                                              └── collection.media/
```

- **Стек:** Python 3.11+, FastAPI, Jinja2, anki 26.x (Rust-бэкенд),
  cryptography, itsdangerous, zstandard, stdlib urllib (не httpx),
  redis 5+ (rate-limit).
- **Хранилище:** SQLite (нативный формат Anki, не своя схема).
- **Планировщик:** FSRS (V3), как у десктопного Anki.
- **Auth:** cookie `ankipaper_session` (itsdangerous, ключ из Fernet-файла
  `session.secret`), в cookie — `{"user": "<account_id>"}`. hostKey
  аккаунта шифруется Fernet и хранится per-account. На все state-changing
  POST (кроме `/login`) требуется CSRF-токен (см. раздел 14).
- **Деплой:** `docker compose` (ДВА сервиса — `ankipaper` + `redis`).

## 2 Общие правила
- **Главное архитектурное правило:** нельзя использовать сырые SQL-запросы к файлу коллекций. Использовать только методы backend API!
- **Действия с побочным эффектом** (Sync, Logout, Answer, Rebuild) — POST-формы с `<button type="submit">`, **не** `<a href="...">`.
- **JS** — Kindle WebKit поддерживает `ECMAScript 2015 (ES6)`, но не выше.
- **Python: отступ — 2 пробела.** 4-пробельный отступ в Python-коде не используется.
- **Метки Prometheus — только из ограниченного словаря.** Значение метки нельзя
  брать из сырого пользовательского ввода (заголовок, query-параметр, путь):
  `prometheus_client` навсегда оставляет каждый новый набор значений метки в
  памяти процесса, поэтому неограниченный словарь позволяет любому клиенту
  растить память процесса и число серий в Prometheus. Сырые значения — в
  access-лог; в метку — только заранее заданные корзины.
- Комментарии в коде - на английском языке.
- Очень полезен репозиторий пакета Anki здесь - `../_anki_repo`.
- Очень полезен репозиторий Anki Android здесь - `../_anki_android_repo`.
- После выполнения задачи нужно запустить проверку типов и корректность компиляции командой `npm run type-check`. Если есть ошибки, нужно исправить их и запустить проверку снова.
- Избегай параметров и возвращаемых типов методов вроде `list[tuple[str, int]]`. Это очень плохо читается. В таких случая создавай DTO-классы.
- Максимальное кол-во строк в файле - 500. Если кол-во строк больше - файл нужно разбивать на более мелкие модули.
  Исключение: `app/web/static/js/study_spa/` — каталог TypeScript-модулей SPA
  (`index.ts` + `_types.ts` + `_state.ts` + `_dom.ts` + `_api.ts` +
  `_render.ts` + `_actions.ts` + `_events.ts`).
  `app/web/static/js/study_spa.js` — эмиттированный ES6 IIFE-бандл
  (esbuild), его править руками не нужно. Лимит для каждого `.ts`:
  ~700 строк. Сборка: `npm run build:js` →
  `esbuild ... --bundle --format=iife --target=es6`. Type-check:
  `tsc --noEmit` (esbuild типы не проверяет). Подробности — раздел 23.

## 3. Sync-протокол AnkiWeb

### Два этапа синхронизации

1. **Коллекция** (через Rust-бэкенд `col.sync_collection`):
   - `sync_status` — нужен ли sync.
   - `sync_collection` — incremental.
   - При пустой локальной коллекции — `full_upload_or_download(upload=False)`
     через `_backend.full_upload_or_download` (Rust берёт ownership коллекции,
     скачивает zip, переоткрывает). После — `col.reopen(after_full_sync=True)`.

2. **Медиа** (через прямой HTTP в `app/sync/media_http.py`, минуя Rust-бэкенд):
   - `col.sync_media` в нашей среде падает с `BackendIOError: Failed to
     create file in '<col>': File exists` (проблема Docker bind-mount +
     WAL). Поэтому media-sync идёт прямой реализацией sync-протокола v11
     (zstd + JSON).

### URL-ы sync-протокола (v11, zstd)

Сервер AnkiWeb — **разные** URL для разных операций:

| Операция | URL |
|----------|-----|
| Коллекция | `{endpoint}/sync/{method}` |
| **Медиа** | `{endpoint}/**msync**/{method}` |

`msync`, не `sync` — это частая ошибка. См. `../_anki_repo/rslib/src/sync/http_server/mod.rs:248-249`:
```rust
.nest("/sync", collection_sync_router())
.nest("/msync", media_sync_router())
```

### Эндпоинты media-sync (sync v11)

- `POST {endpoint}/msync/begin` — получить `server_usn`, `sk: hostKey`
- `POST {endpoint}/msync/mediaChanges` — список изменений (camelCase JSON)
- `POST {endpoint}/msync/downloadFiles` — скачать zip с файлами
- `POST {endpoint}/msync/uploadChanges` — загрузить новые

Все методы требуют:
- Header `Anki-Sync: {"v": 11, "k": hostKey, "c": clientVer, "s": sessionKey}`
- Тело — zstd-сжатый JSON
- Ответ — zstd-сжатый, с заголовком `Anki-Original-Size`

Лимит файлов в одном `downloadFiles` — **25** (см. `../_anki_repo/rslib/src/sync/media/mod.rs:29`,
`MAX_MEDIA_FILES_IN_ZIP`).

### Формат ответов

Media-sync оборачивает JSON-ответы в `JsonResult` (untagged enum):
- `Ok`: `{"data": <T>, "err": ""}`
- `Err`: `{"err": "..."}`

`downloadFiles` возвращает сырой zip (НЕ обёрнутый в JsonResult).

`MediaChange` сериализуется как **tuple** через `#[derive(Serialize_tuple)]`:
`[fname, usn, sha1]` — не объект.

Zip-файл с медиа содержит:
- Файлы, названные по индексу: `"0"`, `"1"`, ...
- `_meta` — JSON-словарь `{"0": "real_name.jpg", "1": "real_name_2.png", ...}`

### new_endpoint (redirect)

AnkiWeb может прислать `208 Permanent Redirect` на конкретный
sync-сервер (например, `https://sync20.ankiweb.net/`). Этот `new_endpoint`
**обязательно** нужно пробрасывать в **следующий** sync-запрос,
иначе будет `HttpError: missing original size` (см. `../_anki_repo/rslib/src/sync/collection/meta.rs:99-114`).

В нашем коде:
- `try_sync` через `col.sync_status` / `col.sync_collection` берёт `result.new_endpoint`.
- `sync_media_direct` (HTTP) принимает `endpoint` параметром и передаёт в URL.

### Как определить, что нужен full sync

Если после `sync_collection` коллекция всё ещё пустая, а
`sync_status.required` вернул `True` — нужен full download.

В `app/web/routes/sync.py`:
```python
is_empty = await _collection_is_empty(account)
if is_empty:
    full = await account.manager.run(full_download, host_key, result.new_endpoint)
```

### Замечание по локальным изменениям
Метод `collection.sync_status` обращается к AnkiWeb по сети только при одновременном соблюдении двух условий:
1. Нет локальных изменений
2. С момента последней онлайн-проверки необходимости синхронизации прошло не меньше 300 секунд

### Обработка ошибок авторизации

`BackendError` от sync может означать протухший hostKey. Маркеры:
`auth`, `invalid`, `credential`, `token`, `expired`, `expire`,
`incorrect`, `unauthorized`. При совпадении — удалить hostKey
(`account.delete_host_key()`), отправить на `/login?reason=auth_expired`.

## 4. Структура модулей

```
app/
├── config.py                  # pydantic-settings, ANKIPAPER_* переменные
├── main.py                    # create_app(), logging.basicConfig, /healthz
├── storage/
│   ├── account.py             # Account/AccountStore — per-account всё
│   ├── collection.py          # CollectionManager (per-account, async-lock + to_thread)
│   ├── secrets.py             # Fernet для session.secret, hostkey.secret
│   ├── media/                 # хранилище медиа — см. раздел 28
│   │   ├── base.py            # MediaStore (ABC), is_safe_media_name, safe_media_path
│   │   ├── local.py           # LocalMediaStore + FS-специфика
│   │   ├── s3.py              # S3MediaStore (boto3, presigned URL)
│   │   ├── factory.py         # get_media_store(settings, account_id),
│   │   │                      #   media_store_put_many(store, entries)
│   │   └── migration.py       # reset_media_usn_if_storage_backend_changed —
│   │                          #   детект смены бэкенда
│   └── __init__.py
├── sync/
│   ├── auth.py                # login() → hostKey, AuthError, _open_temp_collection
│   ├── client.py              # sync через Rust-бэкенд: try_sync/full_download/full_upload,
│   │                          #   SyncResult.full_sync_kind (CONFLICT/DOWNLOAD/UPLOAD),
│   │                          #   is_sync_required_or_throw
│   ├── endpoints.py           # normalize_endpoint — корректный https-prefix для sync URL
│   ├── media_files.py         # iter_zip_entries (разбор media-zip), SUPPORTED_EXTENSIONS
│   ├── media_http.py          # оркестрация media-sync: sync_media_direct,
│   │                          #   _collect_changes (mediaChanges)
│   ├── media_download.py      # фаза загрузки: download_all, _download_batch
│   │                          #   (повтор при усечении zip сервером)
│   ├── media_deletions.py     # фаза удаления: apply_deletions (пересечение
│   │                          #   с содержимым хранилища перед удалением)
│   ├── media_progress.py      # ProgressCallback, emit_progress
│   ├── media_protocol.py      # JSON/zstd протокол: mediaChanges/downloadFiles/uploadChanges
│   ├── state.py               # SyncState — per-account состояние media-sync +
│   │                          #   conflict_* (full-sync conflict UI state),
│   │                          #   _KNOWN_ERROR_CODES
│   └── __init__.py
├── domain/
│   ├── scheduler.py           # list_deck_stats (дерево колод), get_next_card,
│   │                          #   answer_card, get_deck_due_breakdown, get_card_view,
│   │                          #   rebuild_filtered_deck, set_card_flag,
│   │                          #   set_card_marked, set_deck_collapsed,
│   │                          #   CardView/CardIntervals/DueBreakdown
│   ├── card_html.py           # sanitize_for_eink — HTML карточки под e-ink
│   │                          #   (ссылки на медиа через MediaStore), см. раздел 28
│   ├── type_answer.py         # resolve_type_placeholders — «type in the answer»
│   │                          #   ({{type:Field}}), см. раздел 25
│   └── reschedule.py          # reschedule_card — перепланирование карточки
│                              #   (set_due_date с суффиксом «!»), см. раздел 29

├── web/
│   ├── csrf.py                # CSRF-токены (itsdangerous, salt="ankipaper-csrf")
│   ├── deps.py                # get_session, get_current_account[_optional]
│   ├── ratelimit.py           # Redis rate-limit: login (per-IP/per-user), sync (per-account)
│   ├── session.py             # itsdangerous + cookie (хранит account_id)
│   ├── req_types/             # Pydantic DTO SPA-роутов
│   │                          #   (StudyCardIntervals, StudyCardPayload,
│   │                          #    StudyUndoPayload, StudyStatePayload,
│   │                          #    DeckCollapseReq)
│   ├── routes/
│   │   ├── auth.py            # /login, /logout
│   │   ├── study.py           # GET / (home: лендинг или оболочка),
│   │   │                      #   GET /decks (HTML-фрагмент дерева),
│   │   │                      #   GET /sync-status (индикатор «●»),
│   │   │                      #   POST /deck/{id}/collapse (сворачивание дерева)
│   │   ├── study_spa.py       # study-SPA: GET /deck/{id} (shell) +
│   │   │                      #   /deck/{id}/state|reveal|answer|undo|mark|flag|delete|rebuild|empty|reschedule,
│   │   │                      #   303-редиректы со старых /study и /spa
│   │   ├── sync.py            # POST /sync, GET /sync/wait, /sync/conflict, /sync/full
│   │   └── media.py           # GET /ms/{filename:path}
│   ├── templates/             # Jinja2 (Kindle WebKit OK)
│   │                          #   landing.html, home.html (оболочка),
│   │                          #   home_decks_fragment.html (фрагмент дерева дек),
│   │                          #   login.html, study_spa.html (SPA shell),
│   │                          #   sync_wait.html, sync_conflict.html,
│   │                          #   sync_confirm_full.html
│   ├── static/
│   │   ├── css/eink.css
│   │   ├── css/press.css        # подавление press-состояний кнопок (мерцание
│   │   │                          #   на e-ink, issue #15), см. раздел 11
│   │   ├── css/decks.css       # дерево колод: скрытые строки + треугольник
│   │   ├── css/study_spa.css   # стили ревью-SPA: busy-состояние кнопок (is-busy)
│   │                          #   + блок «Reschedule», раздел 29
│   │   └── js/
│   │       ├── study_spa.js   # emitted IIFE bundle (esbuild, не править руками)
│   │       ├── study_spa/     # TypeScript source modules (8 файлов, см. раздел 23)
│   │       ├── home.js        # emitted IIFE bundle (esbuild, не править руками)
│   │       └── home/          # TypeScript source modules (4 файла, см. раздел 26)
deploy/
├── docker-compose.yml         # ankipaper + redis
└── .env.example               # пример .env файла
```

## 5. Media-sync: как не сломать

`app/sync/media_http.py` — обход Rust-бэкенда. Частые грабли:

1. **URL `/msync/`, не `/sync/`.** См. раздел 3.
2. **Батч ≤ 25 файлов.** Сервер отвергает `> 25` (см. `../_anki_repo/rslib/src/sync/media/database/server/entry/download.rs:22-24`).
3. **`session_key` — один на всю сессию.** Генерируется в начале, передаётся во все запросы.
4. **`JsonResult` обёртка** — `data`/`err`, не `result`/`error`.
5. **`MediaChange` — tuple `[fname, usn, sha1]`**, не объект.
6. **Zip-метаданные** — `_meta` маппит `"0"`, `"1"`, ... → real names.
7. **`new_endpoint`** — пробрасывать из `sync_status` / `sync_collection`.
8. **`image_only=True`** фильтрует по расширению: скачиваются статичные картинки
   (`.jpg`, `.jpeg`, `.png`, `.webp`) и шрифты (`.otf`, `.ttf`,
   `.woff`, `.woff2`). Аудио, видео, JS и прочее пропускаются.
9. **`batch_limit` по умолчанию — 25** (а не 1, 100 или другое).
10. **Все 3 эндпоинта требуют `Anki-Sync` header** с zstd-сжатым body.
11. **Path-traversal hardening** — имя файла проверяется перед записью:
    локальный бэкенд через `safe_media_path(real_name, target_dir)`
    (`app/storage/media/local.py`), S3-бэкенд через
    `is_safe_media_name(name)` (`app/storage/media/base.py`):
    отвергаются абсолютные пути, `..`-сегменты, NUL, drive-letter (`C:`),
    а также любые симлинки по пути внутри `target_dir`. Используется
    `Path.resolve()` + `relative_to(target_dir_resolved)`. Защита
    обязательна, потому что имена файлов в `_meta` zip-архива —
    пользовательский ввод.
12. **Удалённые на AnkiWeb медиа тоже применяются локально.** Запись
    `mediaChanges` с пустым `sha1` (вместо хеша) означает, что файл
    удалён на сервере; `sync_media_direct` после фазы download удаляет
    соответствующий файл через `store.delete_many()`
    (`app/sync/media_deletions.py:apply_deletions`).
    Удаления идут после загрузок, чтобы сбой download не оставлял
    «застрявших» записей. Ошибка бэкенда в фазе удаления (в т.ч.
    `MediaStoreError` из `filter_existing`) **прерывает** медиа-синк,
    и `last_usn` в этом случае **не** продвигается: незавершённые
    удаления повторятся при следующем синке (см. п. 17).
13. **Файлы кладутся в `MediaStore`, а не на диск напрямую.** Локальный
    и S3-бэкенды различаются только реализацией `put`/`delete`/
    `get_sha1_for_many`/`url_for`/`filter_existing` (см. раздел 28). Ошибка бэкенда прерывает
    медиа-синк целиком, и `media.last_usn` **не** продвигается —
    следующий синк повторит незавершённое.
14. **Tombstone обрабатывается только для `is_supported`-типов.** AnkiWeb
    не удаляет строки из своей media-БД: удалённый файл остаётся с
    `size = 0` и пустым sha1
    (`../_anki_repo/rslib/src/sync/media/database/server/schema_v4.sql`),
    поэтому полная история содержит «могилу» на каждый когда-либо
    удалённый файл. Проверка типа выполняется **до** проверки tombstone:
    в хранилище попадают только `is_supported`-файлы, значит и удалять
    имеет смысл только их (`app/sync/media_http.py:_collect_changes`).
15. **Удаляются только реально имеющиеся в хранилище файлы.** Список
    tombstone'ов пересекается с содержимым хранилища через
    `MediaStore.filter_existing` (`os.walk` для локального бекенда,
    `list_objects_v2` для S3) **до** удаления. Без этого пересечения
    полный переигрыш истории даёт 39 356 бессмысленных `delete_objects`
    (≈48 с) при нулевом реальном удалении. `filter_existing` вызывается
    только при непустом списке tombstone'ов.
16. **`downloadFiles` молча усекается по байтовому бюджету.** Сервер
    прекращает наполнять zip, как только сумма размеров превысит
    `MEDIA_SYNC_TARGET_ZIP_BYTES` (2.5 MiB), **без ошибки**
    (`../_anki_repo/rslib/src/sync/media/database/server/entry/download.rs:28-30`).
    Недостающие файлы дозапрашиваются следующим запросом: указатель
    двигается **по числу фактически пришедших файлов**
    (`pending = pending[len(yielded):]`), а не по сверке имён — AnkiWeb
    нормализует имена в NFC. При исчерпании попыток бросается
    `SyncHttpError`: синк падает, `media.last_usn` не продвигается.
17. **`media.last_usn` продвигается только после полностью успешной фазы
    загрузки.** Любая ошибка (исчерпание попыток, `MediaStoreError` от
    `list_objects_v2`) **бросается**, а не логируется: продвинутый USN
    при недокачанных файлах делает потерю файлов необратимой.
18. **Право `s3:ListBucket` обязательно** (см. раздел 28). Без него
    `filter_existing` падает с `MediaStoreError` — фолбэка нет:
    тихий фолбэк вернул бы 48-секундный хвост, который мы чиним.

## 6. Sync flow без JS

Синхронизация с AnkiWeb полностью фоновая и наблюдается через отдельную
страницу `/sync/wait` (а не через polling на `home.html`). Это позволяет
Kindle WebKit (без современного JS) видеть три состояния sync без
`fetch()` и setTimeout.

### POST `/sync` (`app/web/routes/sync.py`)

Обработчик только валидирует запрос и планирует фоновую задачу:

1. Проверки: авторизация (`host_key`), `check_sync_rate_limit`,
   текущее состояние (`running` → сразу `/sync/wait`, `conflict_pending`
   → `/sync/conflict` или `/sync/full/confirm`).
2. `asyncio.create_task(_run_collection_sync_background(...))`.
3. `303 → /sync/wait`.

`try_sync` и `_run_collection_sync_background` (`app/web/routes/sync.py`):

- Ставит `state.status="running"`, `phase="collection"`.
- Запускает `try_sync` через `manager.run`.
- При `full_sync_kind != None` — `state.begin_conflict(...)`,
  `state.status="idle"`. Media-sync **не** запускается — ждём пользователя.
- Если коллекция пуста — `full_download`.
- При успехе — `_start_media_sync_background(...)`.

`_start_media_sync_background` ставит `phase="mediaChanges"` (НЕ сбрасывая
`started_at`) и запускает `_run_media_sync_background`, который
обновляет `state.phase`/`current`/`total`/`downloaded` через
`progress_callback`.

### GET `/sync/wait` (`app/web/routes/sync.py`)

Читает `account.sync_state` и рендерит `sync_wait.html`:

| `status` | `phase` | Рендер |
|---|---|---|
| `running` | `collection` | «Syncing decks…» + `<meta http-equiv="refresh" content="2">` |
| `running` | `mediaChanges` | «Checking media (N changes)…» — **без процента** (USN-отношение не имеет смысла показывать как «процент файлов») + meta-refresh 2 сек |
| `running` | `downloadFiles` | «Syncing media (X%)…» + «Skipped (already present): N» + meta-refresh 2 сек |
| `running` | `deleteFiles` | «Removing media files (X%)…» + meta-refresh 2 сек |
| `done` | любая | «Done. Loading decks…» + `<meta http-equiv="refresh" content="1;url=/">` (проверяется через `done: bool` в template context) |
| `error` | — | Текст ошибки + ссылка «Back to decks» (без meta-refresh) |
| `error` == `"auth_expired"` | — | `303 → /login?reason=auth_expired` |
| `idle` | — | `303 → /` |
| `conflict_pending` | — | `303 → /sync/conflict` или `/sync/full/confirm` |

Кнопка «Sync ●» на главной рендерится пустым `<span id="sync-indicator">`,
а «●» ставит клиент из `GET /sync-status` (см. раздел 27). В `base.html`
(страницы без своего `{% block nav %}`) индикатор по-прежнему
рендерится серверно — `{% if sync_required %} ●{% endif %}`. `sync_required`
вычисляется через `_is_sync_required` (вызывает `is_sync_required_or_throw`).
Тот же паттерн используется в SPA-эндпоинте `/deck/{id}/state`
(`_is_sync_required` в `app/web/routes/study_spa.py`, вызывается из
`_build_front_payload`/`_build_back_payload`/`_build_done_payload`).
Probe скипается, если `sync_state.status == "running"` — иначе он
встал бы в очередь за `manager.run` активного sync-а.

### Background-task pattern (`_run_*_background` / `_start_*_background`)

Любая фоновая sync-задача в `app/web/routes/sync.py` оформляется парой:

- **`_run_*_background(account, ...)`** — собственно работа: открывает
  state в `running`, дёргает `manager.run(...)` (или `asyncio.to_thread(...)`),
  проставляет финальные `state.status`/`phase`/`finished_at`. На любом
  исключении вызывает `_fail_sync(state, error=..., account=account)`.
- **`_start_*_background(account, ...)`** — тонкая обёртка над
  `asyncio.create_task(self._run_*(...))`. Дополнительно занимается
  сбросом `current`/`total`/`downloaded`/`finished_at`/`error` и
  переключением `state.status="running"`.

Применяется для `_run_collection_sync_background`,
`_run_full_sync_background`, `_run_media_sync_background`. Главное
следствие: **POST-handler не делает ничего, кроме валидации, планирования
и `303 → /sync/wait`**. Никаких `try/except` со `RedirectResponse` в
обработчике — все ошибки уезжают в `state.error` через `_fail_sync`,
и `/sync/wait` их отрисует.

### `started_at` сохраняется между фазами sync

`_start_media_sync_background` ставит `state.started_at = time.time()`
**только если оно ещё 0**. Поэтому `state.elapsed` отражает длительность
всего sync (collection + media), а не только последней фазы. Если
обнулять `started_at` при хэндоффе — `elapsed` сбрасывается в ноль
после collection, и пользователь видит «0 сек» в media-фазе.

### Error code normalization (`_safe_error_code`)

`state.error` — пользовательский ввод (рендерится в HTML и попадает
в URL). Сырые строки исключений (`str(exc)`) **нельзя** класть туда
напрямую: они могут содержать stack-trace, имена файлов, пути,
credentials из rust-бэкенда.

`app/web/routes/sync.py:_safe_error_code(error)` нормализует любое
сообщение об ошибке до **whitelist-кода** из `_KNOWN_ERROR_CODES`:

- `auth_expired` — hostKey протух, нужно перелогиниться.
- `rate_limited` — спам против AnkiWeb.
- `full_download_failed` / `full_upload_failed` — full sync упал.
- `media_failed` — media sync упал.
- `sync_failed` — всё остальное.

Эвристика по подстрокам (`"rate" in lowered and "limit" in lowered`,
и т.п.) — fallback. Точные `_KNOWN_ERROR_CODES` имеют приоритет.
Все терминальные ошибки (`_fail_sync`) идут через `_safe_error_code`.
Login-flow не в этой системе — там свой путь.

### POST `/sync/full`

Аналогично POST `/sync`: проверяет direction/host_key, сбрасывает
`conflict_pending` и планирует `_run_full_sync_background` (выполняет
`full_upload`/`full_download`, затем media-sync). `303 → /sync/wait`.

### Rate-limit на `/sync`

`POST /sync` дополнительно ограничен через Redis (`app/web/ratelimit.py:check_sync_rate_limit`):
10 запросов / 60 секунд на `account_id`. При превышении — редирект на
`/?sync_error=rate_limited`. Fail-closed: недоступный Redis блокирует
синхронизацию, чтобы нельзя было «вырубить» защиту от спама против AnkiWeb.

### Media size limits

`sync_media_direct` принимает `max_file_bytes` и `max_collection_bytes`:
- `max_file_bytes` (`ANKIPAPER_MEDIA_MAX_FILE_BYTES`, default 1 MiB) — файл,
  превышающий лимит, **пропускается** (с warning в лог), даже если его
  имя прошло фильтр расширений.

Лимиты считаются от **реального** размера распакованного файла, не от
zip-header'а.

## 7. Render-цикл карточки

`card.question()` и `card.answer()` возвращают HTML со встроенным
`<style>`. Для e-ink нужно:

- Удалить `<script>` блоки (`sanitize_for_eink` в
  `app/domain/card_html.py`). `<style>` шаблона карточки **оставляем** —
  без него карточка теряет оригинальное оформление Anki.
- Переписать ссылки на медиа (через `store.url_for`, см. раздел 28):
  - `<img src="filename">` → `<img src="/ms/filename">` (локальный
    режим) или presigned-URL (S3-режим).
  - `<link href="filename.css">` → `/ms/filename.css`.
  - `url(filename.ttf)` внутри `<style>` → `url("/ms/filename.ttf")`.
- Удалить `<audio>`, `<video>`, `<source>`, `<iframe>`, `<object>`,
  `<embed>`, `<canvas>` — Kindle их не воспроизведёт.
- В `eink.css` стилизовать `.cloze` через `!important` (Anki рисует их
  синим, невидимым на e-ink). Сам формат `c1`/`c2` Anki расставляет сам.
- Шаблон карточки: `<article class="card">{{ card.question_html | safe }}</article>`.

### Известный разрыв: `.css` никогда не скачивается

`SUPPORTED_EXTENSIONS` (`app/sync/media_files.py:15-20`) не содержит
`.css`, но `app/domain/card_html.py:89-91` переписывает
`<link href="name.css">` в URL медиа, а `content_type_for` отдаёт
`.css → text/css`. Итог: стиль отдаётся как `text/css`, но **никогда
не скачивается** → `<link>` даёт 404 и оформление карточки теряется.

Фикс — добавить `.css` в `SUPPORTED_EXTENSIONS` (одна строка), но это
меняет состав скачиваемого и требует отдельного изменения (перекачать
медиа у существующих аккаунтов). Пока `.css` не в списке — не рассчитывать
на то, что внешние стили карточки работают.

## 8. State карточки в SPA-payload

На front-фазе `get_next_card` берёт `queued.cards[0].states.current`
(тип: new/learning/review/relearning) и `queued.cards[0].states.{again,hard,good,easy}`
(предпросмотр интервалов). На back-фазе повторный `get_queued_cards` уже не
вернёт ту же карточку, поэтому `/deck/{id}/reveal` (`_build_back_payload`)
собирает интервалы отдельным вызовом `get_card_intervals(card_id)` и
кладёт их в `StudyCardPayload.intervals` JSON-ответа. Скрытых полей
формы больше нет — legacy full-page-флоу удалён.

**Локальный reveal.** Front-payload уже несёт `answer_html`, поэтому
«Show answer» для карточек **без** `input[name="typed_answer"]` в DOM
раскрывается локально: `ctx.state.phase = 'back'` + полный re-render
(`onReveal` в `_actions.ts`), без POST. `POST /reveal` и отдельный
`get_card_intervals` в `_build_back_payload` остаются только для
`{{type:...}}`-карточек — их back строится на сервере (`compare_answer`).

`CardView.css_class` возвращает CSS-класс типа карточки; в SPA-рендере
он используется для подсветки текущего chip в remaining-баре
(`chip-current` / `chip-empty` в `_render.ts`).

### Тип карточки для filtered decks

Для custom filtered deck Anki может возвращать `state.kind = filtered`,
а не `state.normal` (см. `../_anki_repo/proto/anki/scheduler.proto:117-122`).
У `Filtered.rescheduling` есть `original_state: Normal` — мы туда
рекурсивно заглядываем (`_card_type_from_state`). У `Filtered.preview`
трактуем как `"new"`.

`_normal_to_card_type` принимает `Normal` напрямую (а не
`SchedulingState`) — `Normal` не имеет поля `normal`, поэтому рекурсия
не работает.

## 9. Cookie и сессия

`session.secret` создаётся лениво при первом обращении
(`_load_or_create_fernet_key` в `app/storage/secrets.py`). Но
`web/session.py` пытается прочитать его при каждом запросе через
`read_session` dependency. До первого обращения файла нет — **нельзя
падать**.

`_serializer()` возвращает `None`, если файла нет. `read_session()`
обрабатывает это как «не аутентифицирован».

## 10. FastAPI gotchas

### `Annotated[Form("")]` ломает парсинг

```python
# НЕ РАБОТАЕТ
async def study_post(reveal: Annotated[str, Form("")] = ""): ...

# РАБОТАЕТ
async def study_post(reveal: str = Form("")): ...
```

### `RedirectResponse` рядом с `HTMLResponse` ломает response model

```python
@router.get("/...", response_model=None)
async def handler(...) -> HTMLResponse | RedirectResponse:
    ...
```

### `curl http://.../sync/` без слэша — редирект на `/sync` (trailing slash)

FastAPI по умолчанию `redirect_slashes=True` — учтите в curl/HTTP-клиентах.

## 11. CSS gotchas

### `:visited` перебивает `a { color }`

Браузерный дефолт `a:visited { color: rebeccapurple }` имеет специфичность
(0,1,1) и **перебивает** `a { color }` (0,0,1). Поэтому явно:

```css
a,
a:visited {
  color: #000000;
  text-decoration: underline;
}
```

Без этого посещённые ссылки (например, бренд `AnkiPaper` на страницах
ревью, ведущий на `/`) отображаются цветом по умолчанию браузера.

### Нет цвета — только чёрное/белое/серое

Kindle — e-ink. Любой `color: blue/green/red` не виден. Используем
`#000000` и `#ffffff` плюс оттенки серого через `opacity` или явно.

### Flex-вёрстка для split-кнопок

В `study_front.html` две кнопки (Back to decks, Show answer) лежат в
`.actions-split`:
```css
.actions-split {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin: 16px 0;
  gap: 8px;
}
```

### Мерцание кнопок при нажатии (Kindle, issue #15)

WebKit на каждое нажатие перерисовывает кнопку несколько раз: overlay
tap-highlight рисуется при finger-down и стирается при finger-up, плюс
движок может нарисовать нативный `:active`-вид кнопки. На LCD эти
перерисовки схлопываются в один кадр 16 мс (незаметно), на e-ink каждая
— медленный видимый флэш: кнопка «мерцает», инвертируя цвет 2-3 раза.
Фикс — `app/web/static/css/press.css` (подключается в `base.html`
сразу после `eink.css`, до page-CSS — чтобы `.btn.is-busy` из
`study_spa.css` продолжал выигрывать равную специфичность):

1. `-webkit-tap-highlight-color: rgba(0,0,0,0)` на `html` (свойство
   наследуемое) — overlay не рисуется вовсе;
2. `appearance: none` на `button`/`.btn`/`.flag-btn`/`.deck-toggle` —
   движок не рисует нативный pressed-виджет (кнопки и так полностью
   стилизованы; единственный видимый эффект — прямые углы, что и есть
   дизайн для e-ink);
3. `:active`-пины: press-цвета прибиты к rest-цветам каждого варианта
   кнопки (`.btn`/`.flag-btn` → белые, `.btn-primary`/`.flag-btn-on` →
   инвертированные, `.deck-toggle` → transparent).

Правила:

- **При добавлении нового варианта кнопки — добавить её `:active`-пин
  в `press.css`**, иначе мерцание вернётся для неё.
- Файл отдельный, а не правка `eink.css`, по двум причинам: `eink.css`
  ровно на лимите 500 строк (§2), а статика с `?v={{ version }}`
  кешируется immutable — новый URL гарантирует, что уже заходившие
  браузеры получат фикс без bump версии.
- Порядок правил внутри `press.css` важен: инвертированные пины идут
  после белых (одинаковая специфичность, побеждает последний).
- Busy-сигнал `is-busy` и focus-outline намеренно НЕ тронуты: первый —
  спроектированный отклик на нажатие (§23), второй нужен для
  d-pad-навигации.

## 12. Логирование

`main.py` обязан вызвать `logging.basicConfig(level=INFO)` **до**
создания приложения. Иначе uvicorn подавляет `logger.info(...)` из
модулей.

Все ошибки сбора статистики колод логируются с `logger.exception(...)`.

## 13. Хранилище

```
data/
├── session.secret                          # Fernet-ключ для подписи cookie+CSRF, mode 0600
├── hostkey.secret                          # Fernet-ключ для шифрования hostkey.enc, mode 0600
├── media.storage                           # сигнатура активного хранилища медиа (см. раздел 28)
└── accounts/
    └── <account_id>/                       # один каталог на AnkiWeb-аккаунт
        ├── collection.anki21               # SQLite, нативный формат Anki
        ├── collection.media/               # изображения и шрифты карточек (image_only=True);
        │                                   #   в S3-режиме остаётся на диске после переключения
        ├── hostkey.enc                     # Fernet(hostKey, key=hostkey.secret), mode 0600
        └── media.last_usn                  # последний server_usn для incremental media-sync
```

- **`<account_id>`** — AnkiWeb-username, прошедший санитизацию
  (`app/toolkit/account_toolkit.py:sanitize_account_id_or_throw`).
  Один `account_id` = один каталог; повторный login с тем же
  `account_id` переиспользует существующий аккаунт (перезаписывая
  hostKey).
- **`session.secret`** — Fernet-ключ для подписи cookie (`{"user":
  "<account_id>"}`) и CSRF-токенов. Не используется для шифрования
  других секретов.
- **`hostkey.secret`** — Fernet-ключ для шифрования
  `hostkey.enc`. Отдельный от `session.secret` (purpose separation):
  утечка одного не раскрывает другой. Создаётся лениво при первом
  сохранении hostKey (`app/storage/secrets.py:_load_or_create_hostkey_fernet_key`).
- `data/` — bind-mount в `compose.yml` (`./.data:/data`). Бэкап:
  целиком `data/` (включая оба секрет-файла).
- **Прод работает на HDD, девелоперская машина — на NVMe.** Все
  I/O-оценки, снятые локально, оптимистичны: операция, стоящая
  0.44 мс на NVMe, на прод-диске легко стоит в разы больше.
  Измерять стоимость нужно на прод-инстансе, а не на локальной
  машине — иначе «мгновенная» операция окажется многосекундной.
  Особенно это касается построчных записей (Anki делает отдельный
  UPDATE на каждую карточку в ежедневном unbury, см. раздел 26)
  и полных сканов таблицы `cards` (due-счётчики).
- `CollectionManager` и `SyncState` — per-account инстансы, создаются
  лениво в `AccountStore` (см. раздел 17). Глобального singleton для
  коллекции больше нет.
- **Lifecycle коллекции.** Коллекция закрывается в памяти после
  300 секунд без обращений через `manager.run(...)`. Активностью
  считается **только** `manager.run(...)` — media-sync идёт в обход
  менеджера и коллекцию не держит. Sweeper запускается в lifespan
  `app/main.py` и проходит по `AccountStore.iter_managers()` каждые
  60 секунд. При следующем запросе `_ensure_open()` переоткрывает
  коллекцию автоматически. Пороги зашиты константами в
  `app/storage/eviction.py` (`_IDLE_SECONDS`, `_EVICT_INTERVAL_SECONDS`)
  и не вынесены в env — это операционная настройка, намеренно
  недоступная пользователю self-hosted деплоя.

## 14. Безопасность

- `hostKey` хранится зашифрованным Fernet-ключом из `hostkey.secret`
  (отдельный от `session.secret`). Утечка одного из двух ключей не
  раскрывает второй: компрометация `session.secret` не даёт доступа
  к hostKey, компрометация `hostkey.secret` не позволяет подделывать
  cookie или CSRF-токены. Ротировать можно независимо.
- `secure=True` для cookie — включается автоматически при
  `ANKIPAPER_TRUSTED_UPSTREAM_HTTPS_PROXY=true`. Подавляется для `Host`-ов из
  `ANKIPAPER_COOKIE_INSECURE_HOSTS` (LAN-доступ через HTTP в обход
  Cloudflare).
- `httpOnly=True` и `SameSite=Lax` — обязательно.
- Эндпоинт `/ms/{filename:path}` раздаёт файлы из `collection.media/`
  с защитой от path traversal (`..` блокируется). Не делает
  аутентификацию — пользователь уже залогинен.

### CSRF

`app/web/csrf.py` — stateless HMAC-токены формата
`itsdangerous.URLSafeSerializer(session.secret, salt="ankipaper-csrf")`,
подписанное сообщение `{"sid": <account_id>}`. Особенности:

- Токен привязан к `sid` из cookie — без валидной сессии токен бесполезен.
- Stateless: никаких внешних хранилищ (Redis, БД) для токенов.
- В шаблонах доступен глобальный `csrf_token(request)` (регистрируется
  в `app/main.py` через `templates.env.globals`), каждая форма хранит
  скрытый `<input name="csrf_token">`.
- Зависимость `require_csrf` навешивается на POST-хендлеры:
  - `/login` — **исключение** (токен был бы привязан к пустому `sid`,
    одинаков у всех, не защищает от login CSRF, но ломает форму без JS).
  - Все остальные state-changing POST обязаны иметь `require_csrf`.
- Анонимные запросы (cookie нет) — `require_csrf` no-op, редирект
  на `/login` сделает сам хендлер.

### Rate-limit (`/login` и `/sync`)

`app/web/ratelimit.py` — два независимых Redis-счётчика для `/login`:

- **Per-IP** (`rl:login:ip:<ip>`, default 5 / 60 сек) — брутфорс с одного адреса.
- **Per-username** (`rl:login:user:<user>`, default 10 / 1 час) — credential
  stuffing под одну учётку с разных IP.

Окно ставится через `PEXPIRE` на первом `INCR` (атомарно через Lua).
Для **валидных по формату** username (прошедших `sanitize_account_id_or_throw`)
оба счётчика инкрементируются до запроса к AnkiWeb — неверные креды
тоже учитываются. На успешный логин `reset()` чистит **только per-user** —
per-IP не трогаем, иначе атакующий с валидным аккаунтом использует
его как «бесплатный сброс» для брутфорса других аккаунтов с того же IP.

Для **невалидных по формату** username (пустые, с пробелами, содержащие
`/`, `\`, NUL, зарезервированные `.`/`..`) rate-limit **не** вызывается:
санитизация в `login_post` стоит **перед** `limiter.check`, и запрос
отлупляется 401-кой сразу. Это намеренное решение: дешёвая строковая
валидация отсекает мусор без Redis-вызова и без log-amplification при
недоступном Redis. Цена — обход per-IP counter'а через мусорные username
(теоретический DoS, на практике несущественный для self-hosted деплоя).
Per-user brute-force protection не затронут — per-user bucket заряжается
только для валидных username.

`client_ip(request)` при `TRUSTED_UPSTREAM_HTTPS_PROXY=True`:
1. `CF-Connecting-IP` (если за Cloudflare) — не спуфается клиентом.
2. Первый `X-Forwarded-For` — спуфается, если origin доступен напрямую.
3. Иначе `request.client.host`

**Fail-closed.** Если Redis недоступен — `/login` отдаёт 503, `/sync`
редиректит на `/?sync_error=rate_limited`. Лучше заблокировать всех
на пару секунд, чем молча отключить защиту. На каждом запросе
делается `PING` + одна попытка переподключения, так что короткий blip
не лочит.

### Path-traversal в media-zip

`app/storage/media/local.py:safe_media_path(real_name, target_dir)` отвергает
любое имя, которое после `Path.resolve()` выходит за `target_dir`:
абсолютные пути, `..`-сегменты, NUL, drive-letter на Windows, симлинки
по пути. S3-бэкенд проверяет имя через
`app/storage/media/base.py:is_safe_media_name`. имена файлов в `_meta`
zip — пользовательский ввод (имя файла на сервере), это единственная
защита от злонамеренных медиа-имён. Подробнее — в разделе 5.

## 15. Что НЕ делать

- **Не использовать `find_cards` для подсчёта due/new.**
- **Не использовать `col.db.execute` с несколькими параметрами** —
  только 1.
- **Не смешивать `queue` и `type`** в SQL-запросах.
- **Не делать кнопки-навигации `<a href="...">` для действий с
  побочным эффектом** (Sync, Logout, Answer).
- **Не использовать CSS `color: blue/green/red`** для обозначений —
  невидимо на e-ink.
- **Не передавать `:memory:` в `anki.collection.Collection(...)`**
  — anki 26.x делает `os.path.abspath` на пути и `:memory:` ломается.
  Использовать `tempfile.mkstemp` (см. `app/sync/auth.py:_open_temp_collection`).
- **Не использовать `col.sync_media`** в нашей среде — падает с
  `BackendIOError`. Используй `app.sync.media_http.sync_media_direct`.
- **Не указывать `batch_limit > 25` для `downloadFiles`** — сервер
  отвергает 400.
- **Не** обходить CSRF: каждый новый state-changing POST обязан иметь
  `Depends(require_csrf)` и `<input name="csrf_token">` в форме. Иначе
  страница сломается при включённой защите.
- **Не** отключать `TRUSTED_UPSTREAM_HTTPS_PROXY=true` за reverse proxy — без него
  `Secure`-флаг не ставится, а rate-limit шарит один bucket на весь
  деплоймент.
- **Не** обходить `check_sync_rate_limit` в новых POST — спам против
  AnkiWeb может привести к бану IP.
- **Не** вызывать `full_upload`/`full_download` без явного действия
  пользователя — это перетирает локальную коллекцию.
- **Не** класть `str(exc)` напрямую в `state.error` — сырые исключения
  (особенно из rust-бэкенда) могут содержать stack-trace, пути и credentials.
  Используй `_safe_error_code(error)` из `app/web/routes/sync.py`, который
  сводит строку к whitelist-коду из `_KNOWN_ERROR_CODES`.
- **Не** вызывать `is_sync_required_or_throw` из background-tasks — это
  HTTP-probe AnkiWeb и должен идти только из request-handler-ов
  (`GET /sync-status`, `_build_front_payload`/`_build_back_payload`/`_build_done_payload`).
- **Не** ставить `state.started_at` в `_start_media_sync_background` без
  проверки `if not state.started_at` — иначе `elapsed` сбросится в ноль
  после collection-фазы и пользователь увидит «0 сек» в media-фазе.
- **Не** возвращать `RedirectResponse` из POST-handler-ов sync-а для
  ошибок — задачу планирует handler, ошибки обрабатывает `_fail_sync`,
  и `/sync/wait` их отрисует.
- **Не** добавлять inline JS в `home.html`/`base.html` для отображения
  sync-прогресса — используй страницу `/sync/wait` с
  `<meta http-equiv="refresh">` и клиентский `GET /sync-status`.
- **Не** блокировать `GET /` на коллекции — оболочка главной отдаётся
  мгновенно, список дек приезжает отдельным `GET /decks` (раздел 27).
- **Не коммитить без явного запроса** (по AGENTS.md общего уровня).

## 16. Источники правды

- `../_anki_repo/rslib/src/scheduler/timing.rs` — `days_elapsed`.
- `../_anki_repo/rslib/src/scheduler/service/mod.rs:80` —
  `counts_for_deck_today`.
- `../_anki_repo/rslib/src/sync/collection/normal.rs:87` — incremental sync.
- `../_anki_repo/rslib/src/sync/collection/full.rs` — full sync.
- `../_anki_repo/rslib/src/sync/http_server/mod.rs:248-249` — роутер
  `/sync` vs `/msync`.
- `../_anki_repo/rslib/src/sync/media/mod.rs:29` — `MAX_MEDIA_FILES_IN_ZIP = 25`.
- `../_anki_repo/rslib/src/sync/media/database/server/entry/changes.sql` —
  SQL для `mediaChanges` (limit 1000).
- `../_anki_repo/rslib/src/sync/media/database/server/entry/download.rs:22-24` —
  серверный лимит 25 файлов.
- `../_anki_repo/rslib/src/sync/collection/meta.rs:99-114` — `new_endpoint`
  redirect.
- `../_anki_repo/proto/anki/scheduler.proto:80-132` — `SchedulingState`,
  `Normal`, `Filtered`, `Preview`, `ReschedulingFilter`.
- `../_anki_repo/proto/anki/scheduler.proto:114-115` —
  `ReschedulingFilter.original_state` — тип `Normal`, не `SchedulingState`.

## 17. Несколько AnkiWeb-аккаунтов на инстансе

Один процесс обслуживает N пользователей. Каждый изолирован по
каталогу `data/accounts/<id>/` (см. раздел 13).

### Архитектура

- **`Account`** (`app/storage/account.py`) — dataclass с полями
  `id`, `username`, `data_dir`, `manager: CollectionManager`,
  `sync_state: SyncState`. Создаёт свой `CollectionManager` и
  `SyncState` в `__post_init__`.
- **`AccountStore`** — in-memory реестр аккаунтов с `threading.Lock`.
  - `get_or_create(username)` — создаёт, если нет в кэше, по
    sanitized-имени каталога.
  - `get(account_id)` — только из кэша.
  - `ensure(account_id)` — кэш + ленивая догрузка с диска, если
    на диске уже есть каталог с таким id (аккаунт «пережил» рестарт).
- `get_account_store()` — singleton c double-checked locking.
- Cookie `ankipaper_session` хранит `{"user": "<account_id>"}`. По этому
  id deps.py находит/догружает аккаунт.

### `sanitize_account_id` — защита от path traversal

Санитайзер (`app/toolkit/account_toolkit.py`) — единственная точка
нормализации пользовательского ввода в `account_id`. Вызывается
**только** в `login_post` (`app/web/routes/auth.py`); внутри приложения
работаем только с `account_id` — lowercased, без пробелов.

Санитайзер должен отвергать:

- пустую строку после `.strip()`;
- `.` и `..` (зарезервированные каталоги);
- любые `/`, `\`, NUL;
- длину > 64 символов.

`strip()` + `lower()` — часть нормализации, а не причина отказа. `Alice`
и `alice` отображаются на один и тот же `account_id`; AnkiWeb
регистронезависим, поэтому без этого два разных регистра создавали бы
два аккаунта и тихо перезаписывали hostKey. Аналогично `  alice  `
триммится до `alice` — это улучшение UX (раньше AnkiWeb отвергал такие
логины).

Все публичные методы `AccountStore` (`get_or_create`, `get_loaded_or_none`,
`try_load`, `can_create_new_account_if_not_exists`) принимают уже
санитизированный `account_id` и **не** вызывают санитайзер повторно.
`AccountBase.__init__` / `Account.__init__` принимают `account_id`
напрямую и не валидируют его — это ответственность единственной
границы, `login_post`.

### Login / Logout

- `POST /login` (`app/web/routes/auth.py`) — единственная граница, на
  которой сырой `username` из формы санитизируется в `account_id` (через
  `sanitize_account_id_or_throw`). Затем — логин в AnkiWeb,
  `store.get_or_create(account_id)` и `account.save_host_key(host_key)`.
  Cookie ставится через `write_session(response, account.id)`.
- `POST /logout` — `clear_session(response)` редиректит на `/login`.
  **Не удаляет** ни `hostkey.enc`, ни `collection.anki21`. Это намеренно:
  пользователь может снова войти и получить свой аккаунт обратно.
  Полное удаление — отдельный сценарий (TODO: `/account/delete`).

### `_resolve_account` в deps.py

```python
def _resolve_account(session, store) -> Account | None:
    cached = store.get_loaded_or_none(session.account_id)
    if cached is not None:
        return cached
    return store.try_load(session.account_id)
```

`get_current_account` (401 при отсутствии) и `get_current_account_optional`
(или `None`) — обе используют этот хелпер.

### Следствия

- `CollectionManager` и `SyncState` — per-account (см. разделы 5–6).
- `/ms/{filename}` раздаёт медиа ТОЛЬКО из `account.media_dir()` —
  у каждого аккаунта свой `collection.media/`.
- Login двух разных пользователей подряд без logout корректно
  переключает активный аккаунт (cookie переписывается).

## 18. Filtered decks: rebuild

AnkiWeb не переносит состояние filtered (cram) колод напрямую —
карточки в них динамически отбираются по search-терму. После sync
filtered-колода на устройстве может оказаться пустой, хотя на других
устройствах в ней есть карточки.

### Endpoint

`POST /deck/{deck_id}/rebuild` (`app/web/routes/study_spa.py`) вызывает
`scheduler.rebuild_filtered_deck(col, deck_id)`, который дёргает
`col._backend.rebuild_filtered_deck(int(deck_id))` (Rust-бэкенд). После
успеха эндпоинт возвращает front-payload `StudyStatePayload` (следующая
карточка или done), как `POST /deck/{deck_id}/answer`; количество
пересобранных карточек остаётся только в логе. `POST /deck/{deck_id}/empty`
по-прежнему возвращает `{"ok": true, "count": N}`.

### UI

- `DeckStats.is_filtered` (`app/domain/scheduler.py`) — `True` для
  filtered-деков (`col.decks.is_filtered(deck_id)`).
- SPA рендерит для filtered-колод кнопки **Rebuild deck** / **Empty deck**
  (`deckActionsRow` в `_render.ts`, data-action `rebuild`/`empty`).
- После успеха rebuild SPA рендерит полученный front-payload и сразу
  начинает ревью пересобранной колоды, не уходя на список колод. Empty
  deck по-прежнему ведёт на `/?empty_ok=<count>` (notice на `home.html`);
  при ошибке — сообщение на месте, без ухода со страницы. Error-параметров
  (`/?rebuild_error=…`) больше не существует.

## 19. Что НЕ делать (дополнения к разделу 15)

- **Не** хранить состояние аккаунтов в module-level singleton —
  используй `AccountStore`.
- **Не** строить пути к файлам аккаунта через `username` напрямую —
  используй санитизированный `account_id` (см. раздел 17).
- **Не** ставить hostKey в глобальный `/data/hostkey.enc` — он
  per-account: `<account_dir>/hostkey.enc`.
- **Не** добавлять inline JS в `base.html` — он должен оставаться без
  скриптов. Поллинг и любые клиентские эффекты живут в
  `{% block scripts %}` конкретной страницы.
- **Не** обходить проверку имени медиа-файла при записи — даже
  «очевидно безопасные» имена прогоняй через `safe_media_path` /
  `is_safe_media_name`.
- **Не** сохранять `username` в cookie/session — там только
  `account_id` (sanitised). Оригинальный username существует только в
  HTML-форме `login.html` и не пересекает границу `login_post`.
- **Не** возвращать `RedirectResponse` из `/decks` и `/sync-status` —
  `fetch()` молча следует за редиректом. Только `401` +
  `{"redirect": "/login"}`, клиент сам уходит на `/login`
  (см. раздел 27).

## 20. Full-sync conflict: двухшаговое разрешение

`try_sync` через Rust-бэкенд может вернуть `FullSyncKind` (см.
`app/sync/client.py`):

- `CONFLICT` — обе стороны имеют данные, нужен выбор направления.
- `DOWNLOAD` — локальная пустая, можно только скачать.
- `UPLOAD` — удалённая пустая, можно только залить.

### UI flow (`app/web/routes/sync.py`)

1. `POST /sync` → фоновый `_run_collection_sync_background` →
   `try_sync` → если `full_sync_kind is not None`,
   `SyncState.begin_conflict(...)` и `state.status="idle"`.
   POST редиректит на `GET /sync/wait`.
2. `/sync/wait` видит `conflict_pending` и редиректит на
   `GET /sync/conflict` (`sync_conflict.html`): пользователь выбирает
   upload / download / cancel.
3. `DOWNLOAD`/`UPLOAD` (односторонние) → сразу
   `GET /sync/full/confirm` (`sync_confirm_full.html`), без экрана
   выбора направления.
4. `POST /sync/conflict` (только для `CONFLICT`) → пишет
   `state.conflict_direction` и редиректит на `/sync/full/confirm`.
5. `POST /sync/full` → планирует `_run_full_sync_background` (выполняет
   `full_upload`/`full_download`, затем media-sync), редиректит на
   `/sync/wait`.
6. `POST /sync` повторно во время pending-conflict **не** стартует
   новый sync — редиректит обратно на текущий экран.

### `SyncState.conflict_*` поля

- `conflict_pending: bool` — есть нерешённый full-sync.
- `conflict_new_endpoint: str | None` — `new_endpoint` из ответа sync.
- `conflict_server_message: str` — `server_message` для UI.
- `conflict_direction: "upload" | "download" | ""` — пустая, пока не выбрали.

### Правила

- **Не** запускать `full_upload`/`full_download` без явного
  пользовательского действия — это стирает локальную (или удалённую)
  коллекцию.
- **Не** хранить `new_endpoint` в URL между шагами — он в
  `conflict_new_endpoint` (per-account), иначе между аккаунтами будут
  коллизии.
- **Не** сбрасывать `conflict_pending` посередине flow — только в
  `POST /sync/full` (после старта операции) или при cancel.

## 21. Marked / Flag в toolbar

Тулбар с mark-кнопкой (★/☆) и flag-select рендерится SPA-клиентом
(`_render.ts`, remaining-бар над карточкой).

Эндпоинты (`app/web/routes/study_spa.py`):

- **Mark** (`POST /deck/{id}/mark`, `study_spa_mark_post`) — выставляет
  `card.marked` (звезда ★/☆) в желаемое состояние. Form-тело:
  `card_id=<int>&marked=<bool>`.
- **Flag** (`POST /deck/{id}/flag`, `study_spa_flag_post`) — устанавливает
  user-flag `0..4` (None / Red / Yellow / Green / Blue). Form-тело:
  `card_id=<int>&flag=<int>`.

Коды ответа: `200` — успех, JSON `StudyMarkPayload`/`StudyFlagPayload`
(новое значение + `undo`-статус), `400` — `ValueError` из backend
(флаг вне 0..4, карточка не найдена, `{"error_msg": "..."}`),
`401` — нет авторизации (`{"redirect": "/login"}`), `403` —
невалидный CSRF.

CSRF передаётся в заголовке `X-CSRF-Token` (его читает
`app/web/csrf.py:require_csrf`).

UI обновляется оптимистично (`setMarkOptimistic`/`setFlagOptimistic`)
и подтверждается ответом; при ошибке API — откат к предыдущему
значению (`onMark`/`onFlag`). На `401` JS редиректит на `/login`.

Backend: `app/domain/scheduler.py:set_card_marked`,
`set_card_flag`. Обе функции меняют только одну карточку через
`col._backend` (Rust-бэкенд) и бросают `ValueError` на невалидных
аргументах — эндпоинт ловит его и отдаёт 400.

### Правила

- Оба эндпоинта обязаны иметь `require_csrf` (навешен через
  `Depends(require_csrf)`). Токен передаётся в `X-CSRF-Token` через
  `csrf_token(request)` в конфиге SPA (`spa-config` JSON).
- Поле «remaining» обновляется ТОЛЬКО из `get_queued_cards` — никакого
  SQL на `cards.due`.
- **Не** возвращать `RedirectResponse` на эти эндпоинты: fetch()
  молча следует за 303, и оптимистичный UI рассинхронизируется с
  сервером. Для unauth — `Response(status_code=401)`.

Если что-то непонятно в поведении — открываем исходники Anki.

## 22. Отладка приложения

### Запуск и остановка

- `npm run debug` (= `npm run build:js` + `docker build -t oixa/ankipaper:latest .`
  + `docker compose -f deploy/docker-compose.yml --project-directory . down`
  + `docker compose -f deploy/docker-compose.yml --project-directory . up`) —
  собирает локальный образ, тегирует его `oixa/ankipaper:latest` (тот же
  тег, что указан в `deploy/docker-compose.yml`) и рестартит
  оба контейнера: `ankipaper` (порт `127.0.0.1:8000:8000`) и
  `redis`. Compose-файл сам образ **не** собирает (только `image:` без
  `build:`), поэтому без шага `docker build` в скрипте `up` молча
  использовал бы ранее стянутый образ из registry. Использовать как
  основной способ запуска и перезагрузки, если поменялись исходники.
- `npm run logs` (= `docker compose logs -f`) — поток stdout/stderr
  всех сервисов.
- `docker ps --filter "name=ankipaper"` — состояние контейнера
  (`Up X minutes (healthy)` / `(health: starting)`).

### Что требует перезапуска контейнера

В текущем `Dockerfile` шаг `COPY app ./app` запекает исходники и
шаблоны внутрь образа. **Любое** изменение в `app/` (Python или
Jinja2) требует `npm run debug` для
пересборки — простой `docker compose up` без пересборки образа
запустил бы устаревший образ из registry. Исключение: монтирование `app/` через volume (в
проекте не настроено) сделало бы `.py`-правки живыми без рестарта,
но Jinja2-шаблоны всё равно кешируются Jinja2Templates с `auto_reload`
по умолчанию, так что рестарт надёжнее.

Изменения в `deploy/docker-compose.yml`, `Dockerfile`,
`pyproject.toml` (с новыми зависимостями) — всегда полный рестарт.

Правки только в `README.md`, `AGENTS.md`, `package.json` — рестарт
не нужен.

### Эндпоинты для ручной проверки

- `GET /healthz` — healthcheck, всегда `200 OK`. Используется
  `healthcheck:` в `docker-compose.yml`.
- `GET /metrics` — Prometheus-эндпоинт. Требует Basic auth с
  `ANKIPAPER_METRICS_USERNAME/PASSWORD`; иначе `503`.
- `GET /login` — форма входа. Анонимный пользователь с `/`
  редиректится сюда автоматически.
- `GET /` — оболочка главной (для залогиненных) или лендинг (для
  анонимных). Список дек приезжает отдельным `GET /decks`.

### Тестирование в десктопном Chrome

- Приложение отвечает на `http://localhost:8000/`. Логин ходит на
  реальный AnkiWeb — для прогона нужен действующий аккаунт, иначе
  до колод и карточек не дойти.
- В этой среде доступен Chrome DevTools MCP — можно автоматизировать
  клики/навигацию, делать `take_snapshot`, читать `scrollY` через
  `evaluate_script` (полезно для проверки скролл-поведения).

### Тесты TypeScript (vitest)

- `npm run test` — vitest suite, **не в CI**, ручной запуск.
  ~1.5 с, 117 теста в `tests/study-spa/` и `tests/home/`.
  В CI не зовётся — на усмотрение.
- `npm run test:watch` — watch-режим для локальной разработки.
- Тесты **не** добавлены в `type-check` и **не** запускаются в Docker build.
- Тест-стек: `vitest` + `happy-dom` (`vitest.config.ts` настраивает
  окружение). Алиас `@spa/*` → `app/web/static/js/study_spa/*`
  продублирован в `tsconfig.json.paths` (без него `tsc --noEmit` не
  разрешит импорты); алиас `@home/*` → `app/web/static/js/home/*`
  работает так же.
- При добавлении нового `.ts` модуля в `study_spa/` или `home/`, для
  него пишется одноимённый `tests/study-spa/_<name>.test.ts` или
  `tests/home/_<name>.test.ts` (по AGENTS.md общего уровня — без явного
  запроса пользователя новых тестов не плодим, но новый модуль без
  покрытия — антипаттерн). Тест для `index.ts` (bootstrap) не пишется —
  он глобальный side-effect, проверяется руками в браузере.

## 23. Study SPA: архитектура и gotchas

Единственный review-flow — без полного перезагруза страницы. История:
Kindle WebKit 1.x терял память при серии full page reloads (браузер
«зависал» после многих карточек, лечилось только перезапуском), поэтому
был написан SPA; legacy full-page-флоу после тестирования вырезан.
Все эндпоинты живут в `app/web/routes/study_spa.py`. Старые URL
`/deck/{id}/study` и `/deck/{id}/spa` отдают 303 на `/deck/{id}`.

### Эндпоинты (`app/web/routes/study_spa.py`)

- `GET  /deck/{id}` — SPA shell (`study_spa.html`); аноним → 303 `/login`
- `GET  /deck/{id}/state`    — текущее состояние сессии (`StudyStatePayload`)
- `POST /deck/{id}/reveal`   — front → back
- `POST /deck/{id}/answer`   — back → next, тело `card_id` + `rate`
- `POST /deck/{id}/undo`     — откат последнего действия
- `POST /deck/{id}/mark`     — toggle ★/☆
- `POST /deck/{id}/flag`     — toggle флага 1..3 (повторный клик = 0)
- `POST /deck/{id}/delete`   — удаление ноты (после подтверждения)
- `POST /deck/{id}/rebuild`  — для filtered-колод
- `POST /deck/{id}/empty`    — для filtered-колод
- `POST /deck/{id}/reschedule` — перепланирование карточки, тело
  `card_id` + `days` (7/30/60), см. раздел 29

DTO лежат в `app/web/req_types/study_dto.py` (Pydantic `BaseModel`
с `.build()`/`.for_done()`).

### Bundle (esbuild) и cache-busting

- `app/web/static/js/study_spa/index.ts` — entry, IIFE-обёртка
  вокруг композиции `createCtx` + `createApi` + `createRender` +
  `createActions` + `attachEvents`.
- `npm run build:js` → `esbuild ... --bundle --outfile=app/web/static/js/study_spa.js --target=es6 --format=iife`.
  Сборка ~3 мс, выход ~19 КБ несжатого.
- `tsc --noEmit` — отдельный шаг для type-check (esbuild типы не
  проверяет).
- `static.py` отдаёт бандл с `Cache-Control: public, max-age=3600,
  immutable`, поэтому `study_spa.html` подключает его с
  `?v=<mtime бандла>` (`_bundle_version()` в `study_spa.py`).
  HTML-шелл — `no-store`, так что после деплоя страница всегда
  ссылается на свежий бандл, и старая `immutable`-копия из кеша
  не может зациклиться на удалённых URL.
- **Не** использовать `tsc --outFile` (удалён в TS 5.6+, отсутствует
  в 7.0.2) и `module: "amd"` (тоже удалён в TS 7+). Для бандлинга —
  **только esbuild**.

### Паттерн render

- **Полная пересборка** `#study-root` на каждое состояние через
  `clear(root) + appendChild(...)`. Намеренно: освобождает DOM-узлы
  для GC Kindle WebKit 1.x (его проблема — утечка памяти при
  частичных апдейтах). `render(p)` — единственная точка входа.
  Локальный reveal (`onReveal` для карточек без type-box) — тоже
  `phase`-flip + полный re-render, не частичный апдейт DOM.
- `history.replaceState` (не `pushState`) — F5 возвращает к
  `/state` → `get_next_card`. URL не засоряется.
- Sync-индикатор `●` живёт **вне** `#study-root` (в `base.html`),
  апдейтится через `updateSyncIndicator(p.sync_required)` из render.

### Делегированные события

- Один `click` listener на `ctx.root`. Внутри —
  `closest('[data-action="..."]')`. Никаких `addEventListener` на
  пересоздаваемых кнопках.
- Все действия идентифицируются `data-action` атрибутом: `mark`,
  `flag`, `delete`, `rebuild`, `empty`, `undo`, `show-answer`,
  `answer`, `cancel-delete`, `confirm-delete`, `reschedule`.
- `data-rate` на кнопках `answer` несёт `1..4`.
- `data-days` на кнопках `reschedule` несёт интервал в днях (7/30/60).

- `withBusy(fn, busyEl?)` — re-entrancy guard: если `ctx.busy`, вызов
  игнорируется. `ctx.busy` снимается даже при ошибке (через
  `.then(..., e => { ctx.busy = false; throw e; })`). `busyEl` —
  кликнутая кнопка: `withBusy` ставит/снимает на ней класс `is-busy`
  и `aria-busy` (визуальный busy-сигнал, см. ниже).
- **Busy-состояние кнопок.** Кликнутая action-кнопка на время запроса
  получает класс `is-busy` (серый пунктир: `study_spa.css`, отдельно от
  `eink.css` — тот на лимите 500 строк). Специфичность двух классов
  перебивает `.btn-primary`/`.flag-btn-on`, инверсия снимается до
  ответа сервера. Без анимаций — e-ink.

### Optimistic mark/flag

- `setMarkOptimistic(isMarked)` / `setFlagOptimistic(flag)` — патчат
  существующие узлы в баре (`flag-btn` toggle класса + `★`/`☆` /
  `aria-label`). Без полного re-render.
- При ошибке API — `onMark`/`onFlag` откатывают оптимистичный
  апдейт (вызывают `setXOptimistic(prev)` повторно).
- `card.is_marked` / `card.flag` мутируются на успехе — `ctx.state.card`
  хранит «истину» между ответами.

### Конфиг SPA — `<script type="application/json">`

- Шаблон `study_spa.html` кладёт JSON-конфиг в
  `<script id="spa-config" type="application/json">{...}</script>`.
  Браузер этот блок **не выполняет** (не тот MIME), но парсит и
  кладёт в DOM — JS читает через `JSON.parse(textContent)`.
- В `index.ts` IIFE берёт `document.getElementById('spa-config')`,
  парсит JSON и проверяет `cfg`/root. Никаких глобалов на `window`,
  никаких `declare var`.
- **Почему не `window.__STUDY_SPA__`:** `{{ deck_id | tojson }}` в
  JS-контексте (внутри `<script>`) выглядит для статического
  анализатора как синтаксическая ошибка (`{{` — невалидный
  JS-токен). `<script type="application/json">` — стандартный
  паттерн (Turbo, Stimulus и т.п.), linter распознаёт содержимое
  как данные, а не как JS.
- В Jinja `tojson` уже сериализует значения в JSON-форме (`42`,
  `false`, `"abc"`), так что финальный вывод — валидный JSON.
- **Не** использовать `declare global { interface Window { ... } }` +
  `export {};` в `index.ts` — это превращает `.ts` в ES module, и
  `export {};` **эмиттится** в JS, ломая выполнение в script-mode
  (Kindle WebKit 1.x падает с `SyntaxError: Unexpected token 'export'`).

### Что НЕ делать (SPA)

- **Не** перемещать inline-скрипт `__STUDY_SPA__` в `base.html` —
  per-deck конфиг должен ставиться **после** `extends` и **до** загрузки бандла.
- **Не** использовать `<script type="module">` — Kindle WebKit 1.x не
  поддерживает ES modules в браузере.
- **Не** вызывать `require()`/`define()`/другие module-system функции
  в бандле — esbuild с `--format=iife` даёт чистый script-mode.
- **Не** заменять `render()` на частичный апдейт — сломается
  GC-профиль Kindle (старые узлы не освободятся).
- **Не** отключать `withBusy` — без него гонка состояний между
  быстрыми кликами Kindle даёт рассинхрон UI/сервера.
- **Не** подменять `esbuild` обратно на `tsc` namespaces/конкатенацию
  — теряется type-safety между модулями.
- **Не** добавлять тесты для `index.ts` — bootstrap глобальный,
  проверяется руками в браузере. Для остальных модулей — тесты
  обязательны (см. раздел 22).

## 24. Timezone и граница дня (rollover)

«День начинается в X часов» (日付更新時刻 в Anki Desktop) — **глобальная**
scheduling-настройка коллекции (Preferences → Scheduling), per-deck она не
задаётся. Хранится в config-таблице коллекции (`ConfigKey::Rollover`,
`../_anki_repo/rslib/src/config/mod.rs`, `get_v2_rollover`) и
синхронизируется с AnkiWeb — AnkiPaper получает её при sync. Но Anki
вычисляет границу дня как `rollover_hour` в **локальной таймзоне процесса**:
`local_utc_offset_for_user` (`../_anki_repo/rslib/src/scheduler/mod.rs`)
в client-режиме берёт offset через `chrono::Local` из `TZ`/`/etc/localtime`
окружения, где работает backend (и записывает его в `ConfigKey::LocalOffset`).

Все due-подсчёты AnkiPaper идут через Rust-бэкенд
(`col._backend.deck_tree(now=...)`, `get_queued_cards` —
`app/domain/scheduler.py`), поэтому граница дня считается в таймзоне
контейнера. Docker по умолчанию отдаёт UTC: при rollover 04:00
「день」 в контейнере начинается в 04:00 UTC = 07:00 по Москве, и до
07:00 утра AnkiPaper не показывает ревью, которые Anki Desktop уже
показывает. Настройка при этом **не игнорируется** — она применяется
в неправильной таймзоне.

### Решение

Сознательное решение: инстанс работает в **UTC** — единая нейтральная
граница дня для мультиаккаунтного инстанса (см. ниже). Плюмбинга
(`ANKIPAPER_TZ`, `environment:` в compose) нет, и возвращать его не нужно.

Опциональный escape-hatch для single-TZ деплоя: переменная `TZ` в
корневом `.env` — compose `env_file` пробрасывает её в контейнер, а
`tzdata` уже есть в базовом образе `python:3.11-slim` (проверено).
Граница дня сдвинется в локальное время. После правки `.env` —
`npm run debug`.

### Несколько аккаунтов из разных таймзон

`TZ` процесс-глобальна, поэтому граница дня **одна на весь инстанс** —
per-account таймзону backend Anki не поддерживает:

- Client-режим (наш) в `local_utc_offset_for_user` всегда берёт offset
  процесса и **перезаписывает** им `ConfigKey::LocalOffset`.
- Server-режим (`Collection(path, server=True)`) читал бы offset из
  `ConfigKey::LocalOffset` (его пишет Anki Desktop владельца аккаунта),
  но одновременно меняет семантику usn (`storage/sync.rs`), sync-сторону
  (`sync/collection/start.rs`) и отключает инициализацию каталога медиа
  (`pylib/anki/media.py`) — это режим встроенного sync-сервера, не
  клиентского приложения.

Последствия для аккаунта из другой TZ: его «день» (сброс daily-лимитов,
разблокировка новых ревью) начинается в момент 04:00 **по таймзоне
инстанса**. Целостность данных не страдает: расхождение offset'ов между
устройствами — штатный сценарий Anki («пользователь в поездке»,
`sched_timing_today_v2_new` в timing.rs явно принимает разные
creation/current offset'ы). Выбор не-UTC таймзоны для публичного
инстанса сместил бы границу в пользу одних пользователей и против
других — поэтому дефолт UTC; владелец single-user деплоя может включить
локальную границу себе через `TZ` в `.env` (см. «Решение»).

### Правила

- **Не** пытаться вычислить границу дня в Python и не протаскивать
  её в backend-вызовы — proto не принимает таймзону; Anki Desktop
  использует системную таймзону, и контейнер должен вести себя так же.
- **Не** возвращать `ANKIPAPER_TZ`-плюмбинг (compose `environment:`) —
  выбор одной таймзоны для мультиаккаунтного инстанса неправомерен;
  escape-hatch — голый `TZ` в `.env` на усмотрение владельца деплоя.
- Жалоба «ревью приходят раньше/позже, чем в Anki Desktop» — это этот
  раздел (граница дня в таймзоне инстанса), а не баг планировщика.
- DST внутри выбранной таймзоны (если `TZ` задан) обрабатывается самим
  Anki (`current_utc_offset` в timing.rs пересчитывается от текущего
  штампа) — отдельных мер не требуется.

## 25. Type-in-the-answer карточки (`{{type:Field}}`)

Стоковый тип заметки «Basic (type in the answer)» (и любой шаблон с
фильтром `type`) **не показывает правильный ответ в HTML карточки**.
Rust-бэкенд рендерит фильтр `type` в литеральный плейсхолдер
`[[type:Field]]` — на **обеих** сторонах карточки
(`../_anki_repo/rslib/src/template_filters.rs:167`):

```
Q: {{Front}}\n\n{{type:Back}}
A: {{Front}}\n\n<hr id=answer>\n\n{{type:Back}}
```

Дальше плейсхолдер обязан разобрать GUI: Anki Desktop и AnkiDroid
заменяют его на поле ввода (front) и на сравнение «ответ пользователя vs
правильный ответ» (back). AnkiPaper — тоже GUI, поэтому разбор делаем
мы: `app/domain/type_answer.py:resolve_type_placeholders`.

- **Front** → `<input name="typed_answer">` (первый плейсхолдер; остальные
  убираются). SPA читает значение инпута перед `POST /deck/{id}/reveal` и
  передаёт его в форме (`typed_answer`).
- **Back** → `col.compare_answer(expected, typed, combining)` — тот же
  вывод, что и в Anki Desktop (расхождение подсвечивается классами
  `typeGood` / `typeBad` / `typeMissed`; на e-ink цвета не видны, поэтому
  в `eink.css` им заданы начертание и вес).

Поддерживаются теги `Field`, `cloze:Field` (ответ — текст клозе с
порядковым номером карточки, `col.extract_cloze_for_typing`) и `nc:Field`
(без нормализации комбинирующих знаков).

### Правила

- **Не** отдавать наружу `[[type:...]]` — пользователь должен видеть
  ответ, а не плейсхолдер.
- **Не** экранировать введённый текст вручную: `compare_answer` делает
  это сам (`htmlescape::encode_minimal`).
- **Не** считать поле ответа самим «правильным ответом» в HTML-шаблоне
  карточки: в стоковом шаблоне ответа нет вообще, он есть только в
  поле заметки.

## 26. Сворачиваемое дерево колод

Главная (`GET /`) показывает дерево колод — как сайдбар в Anki Desktop:
собственное имя узла + отступ, у родителя — треугольник, клик по нему
прячет/показывает потомков.

### Состояние — в коллекции Anki

Флаг свёрнутости хранится в поле `browserCollapsed` карточки колоды
(scope `BROWSER` — тот же, что у сайдбара Anki Desktop, и он
синхронизируется с AnkiWeb):

- чтение: `col.decks.get(DeckId(did), default=False)["browserCollapsed"]`
  (только для узлов с детьми — у листьев флага нет);
- запись: `col.decks.set_collapsed(DeckId(did), collapsed, DeckCollapseScope.BROWSER)`.

`app/domain/scheduler.py`:
- `DeckStats` — узел дерева: `name` (собственное имя), `path` (полный
  путь, идёт в `title`), `collapsed`, `children`;
- `list_deck_stats(col)` — возвращает **дерево** (корни = `tree.children`),
  а не плоский список;
- `set_deck_collapsed(col, deck_id, collapsed)` — пишет флаг
  (`ValueError`, если колоды нет).

**Побочный эффект:** запись в коллекцию поднимает USN ⇒ на главной
появляется «Sync ●» (как в Anki Desktop). Это ожидаемо.

### Ежедневный rollover: unbury зарытых карточек

`col._backend.deck_tree(now=ts)` **внутри себя делает ежедневный
rollover Anki**: `unbury_if_day_rolled_over()`
(`../_anki_repo/rslib/src/decks/tree.rs:266-267`) →
`unbury_on_day_rollover()`
(`../_anki_repo/rslib/src/scheduler/bury_and_suspend.rs:44-50`) →
поиск всех зарытых/приостановленных карточек + **отдельный UPDATE на
каждую карточку**.

Стоимость — O(число зарытых карточек). На HDD прод-инстанса это
десятки секунд на коллекции с тысячами зарытых карточек (на NVMe
девелоперской машины — 0.44 мс на карточку, см. раздел 13).

**Это происходит ровно один раз в сутки** — Anki хранит день последнего
разрыва в конфиге `lastUnburied`, и `deck_tree()` пропускает разрыв, если
он уже был сегодня. Отсюда характерный симптом: **первая** загрузка
главной после смены суток Anki (04:00 UTC при rollover по умолчанию)
тормозит, а **все последующие** (F5) — мгновенные.

Тот же rollover делает и sync (`../_anki_repo/rslib/src/sync/collection/normal.rs:88`),
поэтому после синка главная уже быстрая.

В `app/domain/scheduler.py:list_deck_stats` rollover происходит **внутри**
`col._backend.deck_tree(now=…)` (тот же путь, что и в sync, —
`../_anki_repo/rslib/src/sync/collection/normal.rs:88`): отдельного вызова
`col.sched.today` в приложении нет, стоимость разрыва ничем не измеряется.

**Не** считать, что 10-секундная главная — это запрос к AnkiWeb:
проба `sync_status` идёт **после** `deck_tree` и на дерево дек не
влияет (Rust отпускает мьютекс коллекции до сетевого вызова — проверено
экспериментом).

### Эндпоинт

```
POST /deck/{deck_id}/collapse
Headers: X-CSRF-Token: <token>
Body:    {"collapsed": true|false}
→ 200 {"ok": true, "collapsed": bool}
→ 401 {"redirect": "/login"}   — нет аккаунта
→ 404 {"error_msg": "No collection."}
→ 400 {"error_msg": "..."}     — колода не найдена
```

Живёт в `app/web/routes/study.py` (не в SPA-модуле), DTO —
`app/web/req_types/deck_dto.py:DeckCollapseReq`. Запись идёт через
`account.run(...)` — тот же `asyncio.Lock`, что у sync-фона, поэтому
запись не пересекается с синхронизацией.

### Клиент

- Бандл: `app/web/static/js/home.js` (исходники — `app/web/static/js/home/`,
  `index.ts` — bootstrap главной страницы, `_api.ts` — HTTP-клиент,
  `_init.ts` — сворачивание дерева, `_tree.ts` — чистая логика).
- Рендер: `home_decks_fragment.html` — рекурсивная макро
  `deck_rows(nodes, depth, hidden)`; строка
  `<tr class="deck-row" data-depth data-deck-id data-collapsed>`,
  скрытые — с классом `is-hidden`.
- Фрагмент приезжает отдельным запросом `GET /decks` и вставляется
  в `#decks-root` через `innerHTML`; `initDeckTree(table, errorEl)`
  вызывается **после** вставки (см. раздел 27).
- Треугольник рисуется CSS-бордерами в `app/web/static/css/decks.css`
  (шрифтовые «▶/▼» на e-ink могут не отрисоваться); направление берётся
  из `data-collapsed` на `<tr>` — JS картинку не трогает.
- Имя колоды **переносится** (`overflow-wrap: anywhere` в `decks.css`).
  Это обязательное условие: см. «Таблица дек на узких экранах» ниже.
- CSRF-токен лежит в `data-csrf` на `#deck-tree` (без JSON-блока,
  `window.__X__` запрещён — см. раздел 23). Токен stateless и привязан
  к `account_id`, поэтому одинаков для `/` и `/decks`.
- Клик обрабатывается делегированным listener'ом по
  `[data-action="toggle-deck"]`; оптимистичное обновление + откат при
  ошибке API; при 401 → `location.assign('/login')`.

### Правила

- **Не** рисовать состояние свёрнутости «на клиенте» — источник правды
  в коллекции (иначе после Sync разъедусь с Anki Desktop).
- **Не** делать fallback без JS: дерево приезжает фрагментом, без JS
  список дек не отрисуется вовсе (осознанный размен, см. раздел 27).
- **Не** забывать, что счётчики родителя — из `deck_tree`, т.е. уже
  агрегированные и ограниченные лимитами Anki.

### Таблица дек на узких экранах

Имя колоды **не должно** иметь `white-space: nowrap` (`decks.css`).

Мобильный Chrome масштабирует страницу под содержимое только для того,
что было в разметке **при первой отрисовке**. Пока список дек рендерился
сервером, таблица была в исходном HTML, и Chrome ужимал страницу, чтобы
показать её целиком. Теперь список дек приезжает отдельным `GET /decks`
и вставляется JS'ом после загрузки — масштабирования уже не происходит,
и колонки New/Learn/Review уезжают за край экрана (репорт с телефона
411px).

Поэтому имя колоды переносится: `overflow-wrap: anywhere` в
`table.decks td.deck-name`. На широких экранах (e-ink >= 600px) места
хватает, имя остаётся в одну строку; на телефоне длинные имена
разбиваются на несколько строк, зато таблица всегда помещается.

- **Не** возвращать `white-space: nowrap` имени колоды.
- **Не** менять размер шрифта в зависимости от ширины экрана — размер
  шрифта в приложении фиксирован (20px). Вписывание достигается
  переносом, а не типографикой.
- Проверка: `table.decks` не должна выходить за
  `document.documentElement.clientWidth` на 320/360/411/600px.

## 27. Главная страница: список дек через fetch

`GET /` отдаёт **оболочку** мгновенно: он не открывает коллекцию и не
ходит в AnkiWeb. Список дек приезжает отдельным запросом `GET /decks`
и вставляется в `#decks-root` через `innerHTML`. Индикатор «●» у
кнопки Sync — третий запрос, `GET /sync-status`.

Исторически `home()` ждал до 2 с `list_deck_stats`, а при неудаче
отдавал `home_loading.html` с `<meta http-equiv="refresh">` — на e-ink
это полный рефреш и потеря позиции скролла. Старый путь удалён целиком.
Промежуточная версия `home()` держала inflight-таск с 2-с таймаутом
(`_deck_stats_inflight` + `asyncio.wait_for`) — от неё тоже отказались
в пользу простого ожидания за локом (см. ниже).

### Эндпоинты (`app/web/routes/study.py`)

| Метод | Путь | Ответ |
|-------|------|-------|
| GET | `/` | `home.html` — оболочка (лендинг для анонимов) |
| GET | `/decks` | `200 text/html` — фрагмент дерева дек; `401 {"redirect": "/login"}` |
| GET | `/sync-status` | `200 {"sync_required": bool}`; `401 {"redirect": "/login"}` |
| POST | `/deck/{id}/collapse` | без изменений |

- **`GET /decks`** ждёт коллекцию простым `await account.run(list_deck_stats)`
  — **без таймаута и без inflight-дедупликации**. Это осознанное решение:
  - запрос встаёт в очередь за per-account `asyncio.Lock` (`account.run`),
    т.е. во время фонового sync `/decks` ждёт его завершения — sync конечен,
    запрос завершится следом; таймаут здесь вернул бы meta-refresh-циклы
    или «retry»-фрагменты, от которых ушли;
  - параллельные `/decks` одного аккаунта сериализуются тем же локом:
    холодное открытие коллекции происходит один раз, второй запрос идёт
    по тёплой коллекции — отдельная inflight-механика не нужна.
- Ошибка чтения → фрагмент с `<p class="error">` (не HTTP 500).
- Нет файла коллекции → фрагмент с сообщением «No collection yet»
  (обычно недостижимо: оболочка при `!has_collection` не рендерит
  `#decks-root`, и клиент не делает запрос).
- **`GET /sync-status`** переиспользует `_is_sync_required` из `study.py`
  (fail-safe: при ошибке пробы возвращает `True`).

### Клиент (`app/web/static/js/home/`)

- `index.ts` — bootstrap: `GET /decks` → `innerHTML` в `#decks-root` →
  `initDeckTree(table)` → **после этого** `GET /sync-status`.
- `_api.ts` — `getDecksFragmentHtmlAsync()`, `getSyncStatusAsync()`. 401 →
  `{message: 'unauth'}`, не-2xx → `{message: 'HTTP <code>'}`, сетевой
  сбой → `{message: 'network'}`; `credentials: 'same-origin'`.
- `_init.ts` — `initDeckTree(table, errorEl)` (сворачивание дерева) и
  `markSyncRequired()` (ставит « ●» в `#sync-indicator`).
- `_tree.ts` — чистая логика дерева (без сети).

**Порядок «сначала дек, потом sync-status» обязателен:** проба AnkiWeb
берёт тот же `asyncio.Lock` коллекции (`account.run`), поэтому
параллельный запрос задержал бы показ списка дек на время пробы
(до 3 с). Индикатор «●» — мелочь, ей можно идти вторым шагом.

### Правила

- **Не** блокировать `GET /` на коллекции — оболочка отдаётся мгновенно.
- **Не** возвращать inflight-дедупликацию и `wait_for`-таймаут в `GET /decks`:
  простое ожидание за локом — осознанное решение (см. описание эндпоинта
  выше); таймаут реинтродуцирует retry/meta-refresh-циклы на e-ink.
- **Не** возвращать `RedirectResponse` из `/decks` и `/sync-status`:
  `fetch()` молча следует за редиректом. Только `401` +
  `{"redirect": "/login"}`, клиент сам уходит на `/login`.
- **Не** вызывать `initDeckTree` до вставки фрагмента — таблица
  ещё не в DOM.
- **Не** полагаться на `home_loading.html`/meta-refresh: файла больше
  нет, фолбэка без JS не предусмотрено (осознанный размен).
- **Не** забывать про `Cache-Control`: `CacheControlMiddleware`
  проставляет `no-store` для `text/html` с статусом 200 — HTML-фрагмент
  `/decks` покрывается автоматически, ручные заголовки не нужны.
- **Не** экранировать имя колода вручную: Jinja2Templates включает
  `autoescape=True`, имена дек экранируются сервером.

## 28. S3-хранилище медиа

Медиа-файлы коллекции могут храниться не на локальном диске, а в
S3-совместимом объектном хранилище (AWS S3, MinIO, Ceph). Переключение
выполняется конфигурацией, без миграции файлов.

### Пакет `app/storage/media/`

| Модуль | Что внутри |
|---|---|
| `base.py` | `MediaStore` (ABC), `is_safe_media_name`, `safe_media_path`, `content_type_for`, `MediaStoreError` |
| `local.py` | `LocalMediaStore` + FS-специфика (`safe_media_path`) |
| `s3.py` | `S3MediaStore` (boto3, presigned URL) |
| `factory.py` | `get_media_store(settings, account_id)`, `media_store_put_many(store, entries)` |
| `migration.py` | `reset_media_usn_if_storage_backend_changed(settings)` — детект смены бэкенда |

Интерфейс `MediaStore`:

```python
put(name, data) -> bool                              # False — имя отклонено как небезопасное
delete(name) -> bool                                 # True — файла больше нет
url_for(name) -> str                                 # /ms/<name> или presigned S3 URL
get_sha1_for_many(names) -> dict[str, str | None]    # None — нет/неизвестно/имя отклонено
filter_existing(names) -> set[str]                   # только реально существующие в хранилище

# Пакетная операция (стримится чунками, по умолчанию — по одному файлу):
delete_many(names) -> Iterable[dict[str, bool]]      # True — файла больше нет
```

Методов `stored_sha1` и `put_many` в интерфейсе **нет**: пакетная
загрузка вынесена в отдельную функцию `media_store_put_many()`
(`app/storage/media/factory.py`) — она одинаково работает с обоими
бэкендами и не требует дублировать её в каждом.

`url_for` — единственный метод, нужный на пути рендера карточки; он
дешёвый (подпись считается локально, без обращения к S3).

**Пакетная загрузка — не украшение.** Один запрос на файл в S3 — это
сетевой round-trip на файл: коллекция в 5 000 файлов после переключения
бэкенда (USN сброшен → качается всё) даёт ~10 000 строго последовательных
запросов, то есть минуты чистой задержки. Поэтому:

- `media_store_put_many()` (`app/storage/media/factory.py`) — параллельные
  `put_object` через `ThreadPoolExecutor` (8 потоков); локальный бэкенд
  через тот же хелпер пишет файлы параллельно (локальный I/O дешёвый,
  но 8 потоков не мешают);
- `S3MediaStore.delete_many` — `delete_objects` чунками по 1000 ключей.

**`filter_existing` — листинг с бюджетом.** `S3MediaStore.filter_existing`
ищет кандидатов (`list_objects_v2` по префиксу аккаунта). Размер аккаунта
заранее неизвестен, поэтому листинг получает **бюджет в одну страницу на
кандидата**: он никогда не стоит дороже, чем проверка каждого кандидата
через `head_object`. Дополнительно листинг останавливается, как только
найдены все кандидаты; то, что листинг не закрыл, проверяется
`head_object` напрямую. Итог: стоимость фазы удаления ограничена числом
кандидатов и не растёт вслед за размером бакета.

Локальный бэкенд в этом не нуждается: `os.walk` — это один проход
`getdents` по каталогу, а не сетевой round-trip на файл.

### Хэш уже сохранённого файла

`get_sha1_for_many(names)` отвечает на вопрос «файл с таким именем и таким
sha1 уже лежит в бэкенде?»; на этом построен skip-existing в
`_filter_batch_by_stored_hash` (`app/sync/media_download.py`).

- Локальный бэкенд считает sha1 файла на диске (streaming, чанк по 60 КБ).
- S3-бэкенд читает sha1 из метаданных объекта (`Metadata={"sha1": …}`,
  которые пишет `put`) через `head_object` — по одному запросу на имя,
  параллельно (`ThreadPoolExecutor`, 8 потоков).

Почему `head_object`, а не листинг: bulk-API метаданных в S3 нет.
`list_objects_v2` возвращает только `Key`, `ETag`, `Size`, `LastModified`,
`StorageClass` — user metadata из `put_object` он **не** отдаёт. `ETag`
одночастной загрузки — это MD5, а AnkiWeb отдаёт SHA1, поэтому по ETag
сравнение не построить. Единственный способ узнать sha1 чужого объекта —
`head_object` на этот объект.

Запросы идут **по кандидатам текущей батчи** (≤ `batch_limit` = 25 имён),
а не по всем объектам бакета: 25 HEAD-запросов на батч — тот же порядок,
что и 25 PUT-запросов самой загрузки, и на порядок дешевле повторного
скачивания файла с AnkiWeb. Дополнительно можно одним `list_objects_v2`
(1 запрос на 1000 объектов) узнать, какие из кандидатов вообще существуют,
и делать `head_object` только для них — это оптимизация, а не условие.

Пропуск файла работает в основном при повторе батчи после упавшего
синка (`media.last_usn` не продвинулся → батча качается заново): без
skip-existing всё перекачивается и перезаливается повторно.

Ошибки чтения хэша:

- **404** → объекта нет → `None`, файл скачивается заново;
- **403 / AccessDenied** → `MediaStoreError`: без `s3:GetObject` не
  работают и подписанные ссылки, поэтому ошибку нельзя прятать за тихим
  повторным скачиванием — синк падает (`media_failed`), `media.last_usn`
  не продвигается;
- прочие ошибки (сеть, 5xx) → warning в лог и `None`: файл скачается
  заново, синк не падает.

Альтернатива без своих метаданных: `put_object(ChecksumAlgorithm="SHA1")`
+ `head_object(ChecksumMode="ENABLED")` — тогда sha1 отдаёт сам S3. Но
поддержка `ChecksumAlgorithm` есть не у всех S3-совместимых хранилищ
(MinIO/Ceph), поэтому своя `Metadata={"sha1": …}` надёжнее.

### Переменные окружения

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `ANKIPAPER_S3_ENABLED` | `false` | Включает S3-хранилище |
| `ANKIPAPER_S3_ENDPOINT` | `""` | URL S3-сервиса (обязателен при `true`) |
| `ANKIPAPER_S3_ACCESS_KEY` | `""` | Access key (обязателен при `true`) |
| `ANKIPAPER_S3_SECRET_KEY` | `""` | Secret key (обязателен при `true`) |
| `ANKIPAPER_S3_BUCKET` | `""` | Имя приватного бакета (обязателен при `true`) |
| `ANKIPAPER_S3_REGION` | `us-east-1` | Регион для botocore (иначе `NoRegionError`) |
| `ANKIPAPER_S3_URL_TTL_SECONDS` | `3600` | TTL подписанной ссылки |
| `ANKIPAPER_S3_ADDRESSING_STYLE` | `auto` | `auto` / `path` / `virtual` |

Проверка обязательности — `model_validator` в `app/config.py`:
при `s3_enabled=true` пустые endpoint/key/secret/bucket поднимают
`ValueError` на создании `Settings` (процесс падает на старте — ровно
как требует спека AP-6). Пустая строка сравнивается после `strip()`.

### Формат ключа и подпись

- Ключ объекта: `accounts/<account_id>/<file>` (плоско, без вложенности).
  `account_id` в ключе не даёт ссылке одного аккаунта открыть файл
  другого.
- **Клиент boto3 — один на процесс**, под `threading.Lock`. Клиент
  потокобезопасен — им же пользуются 8 потоков параллельной загрузки.
  Настройки берутся из того же `Settings`, который передан в
  `S3MediaStore` (не из глобального `get_settings()`), поэтому клиент и
  стор всегда смотрят в один бакет. `boto3` импортируется на уровне
  модуля — старт платит ~250 мс независимо от `s3_enabled`; импорт можно
  унести внутрь `_get_s3_client()`, если это понадобится. Прогрева клиента
  в lifespan нет: первый запрос, попавший в S3-режим, платит ~300–500 мс
  на создание клиента (парсинг service model) **на event loop** — вынеси
  его в `asyncio.to_thread`, если этот разрез станет заметен.
  `types-boto3[s3]` — **dev-зависимость**: импорт стабов стоит под
  `TYPE_CHECKING`, в рантайме стабы не нужны.
- `url_for` → `generate_presigned_url("get_object", …, ExpiresIn=TTL)`,
  `signature_version="s3v4"`.
- Подпись — bearer-токен: получив её, получатель скачает файл до
  истечения TTL. Это осознанное ослабление относительно локального
  режима (там файл отдаётся только по cookie аккаунта) — раскрыто в
  §1.2 privacy policy.
- `put` кладёт sha1 в `Metadata={"sha1": …}` — это значение читает
  `get_sha1_for_many` через `head_object` (404 → `None`, файл качается
  заново).
- `ContentType` — из **общей** карты `content_type_for()`
  (`app/storage/media/base.py`): `.jpg/.jpeg/.png/.webp`, `.otf/.ttf/.woff/
  .woff2`, `.css`, fallback `mimetypes.guess_type`. Без `text/css` браузер
  не применит `<link rel="stylesheet">`, без `font/*` не заработает
  `@font-face`. Локальный роут `/ms/` использует **ту же** карту
  (`media_type=content_type_for(filename)`) — иначе один и тот же файл
  отдавался бы из S3 как `font/woff2`, а локально как
  `application/octet-stream` (а под `X-Content-Type-Options: nosniff`
  картинки бы не отрисовались вовсе).

### Кэш presigned URL

Presigned URL **не стабилен**: boto3 подписывает URL в момент вызова
(`X-Amz-Date` + подпись от него), поэтому два вызова `url_for` для одного
объекта дают два разных URL. Браузер ключует свой кэш по URL — новый URL
означает промах кэша и **повторную загрузку файла**.

Это бьёт по карточкам: `@font-face { src: url(...) }` живёт в `<style>`
шаблона карточки, а HTML карточки перерисовывается на **каждой** карточке
(SPA пересобирает `#study-root` целиком). С 4.5 МБ японским шрифтом
(`_NotoSansJP-Medium.otf`, `_HGSKyokashotai.ttf`) каждая карточка тянула
шрифт заново.

Поэтому `S3MediaStore.url_for` **кэширует URL на уровне процесса**
(`_URL_CACHE` в `app/storage/media/s3.py`) — это `OrderedDict`, где порядок
записей и есть LRU:

- ключ — `<bucket>/<account_id>/<file>` (собирается в `_cache_key()`), значение —
  `_URLCacheEntry(url, expires_at)`;
- кэш **процессный**, а не инстансный: `get_media_store()` создаёт новый
  `S3MediaStore` на каждый запрос (`app/storage/media/factory.py`), инстансный
  кэш не пережил бы ни одного запроса;
- URL переподписывается за 60 с до истечения TTL (но не более 10 % TTL),
  чтобы страница не получила «протухшую» ссылку;
- **LRU держится порядком самого `OrderedDict`**, а не отдельной меткой
  времени: `move_to_end` на попадании (`_get_url_cache`) и на записи
  (`_set_url_cache`) — самая давно использованная запись стоит в начале.
  Вытесняется именно она, а не запись с ближайшим сроком действия: LRU
  держит URL горячих файлов стабильным, а стабильный URL — это и есть цель
  кэша (браузер кэширует файл по URL, см. выше);
- кэш ограничен 10 240 записями (`10 * 1024`); при переполнении сначала
  вычищаются протухшие записи, затем вытесняется LRU-хвост:
  1. **чистка протухших** — снимок 128 самых холодных кандидатов
     (`list(islice(_URL_CACHE.items(), 128))`), из снимка удаляются **все**
     протухшие (`expires_at` в прошлом). Снимок обязателен: `pop()` внутри
     итерации по живому items-view ломает итератор
     (`RuntimeError: OrderedDict mutated during iteration`);
  2. **вытеснение** — `popitem(last=False)` по одному, пока кэш не впишется
     в лимит;
- протухшие записи глубже 128 самых холодных в один проход не вычищаются —
  они умрут, когда дойдут до холодного края (LRU) или при обращении к ним
  (`_get_url_cache` снимает протухшую запись сама);
- кэш общий для всех аккаунтов инстанса (в ключе есть `account_id`), лимит
  — на весь процесс;
- кэш не логирует ничего: попадание и промах молчаливые, подписание — локальная
  операция без обращения к объектному хранилищу.

Память: ~550–900 Б на запись (в зависимости от длины URL) → 10 240 записей
это ~5–9 МиБ против 12.7 МиБ, которые занимает сам boto3-клиент.

Стоимость операции — **O(1)**: чистка протухших ограничена 128 кандидатами,
вытеснение — O(k) записей, попадание — O(1) без аллокаций (запись при
попадании не пересоздаётся, меняется только порядок). Всё это — под
`_URL_CACHE_LOCK`, критическая секция теперь микросекунды. До перехода на
`OrderedDict` вытеснение было `O(n log k)` (`heapq.nsmallest` по метке
времени плюс полный скан кэша на протухшие): на заполненном кэше это
~1.1 мс и ~10 000 итераций на каждую подпись, сейчас ~0.01 мс.

Итог: файл скачивается браузером **раз в TTL**, а не раз в карточку —
браузер кэширует его по `Cache-Control: private, max-age=<TTL>`, который
проставляет `put`.

### Ссылки в HTML карточки

`app/domain/card_html.py:sanitize_for_eink(html, store)` — аккаунт- и
бэкенд- aware:

- `<img src="name">` / `<link href="name.css">` → `store.url_for(name)`;
- в `<style>` — `url("…")` **в кавычках** (S3-URL длинный, с query-строкой);
- URL экранируется `html.escape(url, quote=True)` в атрибутах и
  CSS-экранированием в `<style>` (в `<style>` HTML-entities не
  декодируются!);
- `re.sub` с **function**-replacement (lambda) — иначе `\` и `\g<…>`
  в значении будут обработаны как escape-последовательности `re.sub`;
- небезопасное имя (`..`, абсолютный путь, NUL) → ссылка остаётся
  как есть.
- **Подписанный URL попадает в JSON-payload SPA** (`/deck/{id}/state`,
  `/reveal`, `/answer`, `/undo` → `question_html`/`answer_html`), поэтому
  ответы с `application/json` отдаются с `Cache-Control: private, no-store`
  (`app/web/middlewares/cache_control_middleware.py`) — иначе кэш перед
  приложением сохранил бы bearer-токен и мог отдать его другому аккаунту.

### Детект смены хранилища

`app/storage/media/migration.py`:

- `reset_media_usn_if_storage_backend_changed(settings)` вызывается из
  `create_app()` (`app/main.py`) **до** старта sweeper'а;
- сигнатура бэкенда — `_storage_signature(settings)` → `"local"` либо
  `s3|<endpoint>|<bucket>|<region>|accounts` (полная сигнатура, а не
  флаг вкл/выкл — смена бакета/endpoint/региона тоже считается
  сменой);
- маркер — файл `/data/media.storage` (входит в бэкап `/data`); пишется
  **атомарно** (временный файл + `os.replace`), поэтому прерванная запись
  оставляет прежний маркер, а не пустой файл; `os.replace` заменяет
  маркер и при чужом владельце (важно только право на каталог);
- состояния маркера: **нет файла** → прежнее хранилище считается
  `local` (до фичи всё было локальным); **пустой файл** → запись была
  прервана, сброс уже выполнен (он идёт *до* записи), поэтому он не
  повторяется;
- при расхождении: `media.last_usn` всех аккаунтов сбрасывается в `0`,
  логируется
  `Storage backend changed: <previous> -> <current>, media_usn reset`.
  Локальные `collection.media` остаются на месте (файлы **не** удаляются);
- размер локальных медиа **не считается** при старте: обход требует
  stat'а на каждый файл и блокирует старт приложения (контейнер ещё не
  принимает запросы, healthcheck может не пройти). Размер папки данных
  отдаётся метрикой `ankipaper_data_folder_size`;
- сброс идёт **до** записи маркера: краш между ними повторит сброс на
  следующем старте (медиа просто перекачается), обратный порядок потерял
  бы сброс и оставил новое хранилище без медиа;
- **Ошибка чтения или записи маркера — фатальна**, приложение не
  стартует. При нечитаемом/невалидном маркере неизвестно, в каком
  хранилище лежат медиа; при невозможности записи маркера сброс
  `media.last_usn` не будет повторён — медиа навсегда останутся в старом
  бэкенде. Молчаливая потеря медиа у пользователя хуже, чем
  недоступный сервис, поэтому деградации «стартовать и перекачать лишний
  раз» здесь нет;
- **Ошибка сброса `media.last_usn` — тоже фатальна.** Если хоть один аккаунт
  не сбросился, маркер **не** обновляется (сброс идёт до записи маркера) —
  на следующем старте сброс повторится. Иначе аккаунт сохранил бы старый
  USN, а `mediaChanges` больше никогда не отдаст его файлы → битые
  картинки навсегда.

### Требования к деплою

- Бакет **приватный** (никакого публичного read) — доступ только по
  подписанной ссылке.
- `ANKIPAPER_S3_ENDPOINT` должен быть доступен **из браузера
  пользователя**, иначе `<img src>` не откроется. Внутренний адрес
  (`http://minio:9000`) не подходит — нужен публичный endpoint или
  CDN/прокси перед бакетом.
- **Схема endpoint'а — только `https://`.** Подписанная ссылка является
  bearer-токеном (даёт доступ к файлу до истечения TTL), поэтому по
  `http://` и файл, и подпись идут открытым текстом — в отличие от
  локального режима, где медиа отдаётся по HTTPS самого приложения.
  При не-https endpoint приложение пишет warning на старте
  (`app/main.py:_warn_about_insecure_s3_endpoint`).
- `ANKIPAPER_S3_SECRET_KEY` — долгоживущие креды на **весь бакет**
  (в отличие от per-account `hostkey.enc`): дают доступ ко всем медиа
  всех аккаунтов деплоя и позволяют mint'ить presigned-ссылки.
  Рекомендации: отдельный бакет на деплой; политика бакета ограничивает
  креды префиксом `accounts/*`; ключ не должен попадать в бэкапы.
- Права кредов: `s3:PutObject`, `s3:GetObject`, `s3:DeleteObject` на
  бакет **и `s3:ListBucket` на бакет**. `ListBucket` нужен для
  пересечения списка tombstone'ов с фактическим содержимым бакета перед
  удалением (`MediaStore.filter_existing`, §5 п. 15). Без него медиа-синк
  падает с `media_failed` (fail-closed, без фолбэка): тихий фолбэк
  вернул бы 48-секундный хвост из 39 356 бессмысленных `delete_objects`.
  Skip-existing по хэшу сделан на `head_object` и права `ListBucket` не
  требует (см. «Хэш уже сохранённого файла»).
- `s3:ListBucket` можно ограничить префиксом аккаунта
  (`accounts/<account_id>/*`), если политика бакета это позволяет.
- Медиа-синк **не держит лок коллекции**: он идёт в
  `asyncio.to_thread` мимо `account.run(...)`, поэтому во время
  перекачки медиа аккаунтом можно продолжать пользоваться.
- Шифрование at rest — на усмотрение провайдера (приложение SSE не
  настраивает). Смена бакета/endpoint/региона = полная перекачка медиа.

### Что НЕ делать

- **Не** удалять локальную папку `collection.media` при переключении
  на S3 — только warning с её размером (диск освобождает админ вручную).
- **Не** мигрировать существующие файлы в S3 (спека AP-6 запрещает).
- **Не** отдавать публичные ссылки на объекты (только presigned).
- **Не** отдавать в HTML presigned URL, полученный «на лету» — подпись
  меняется каждую секунду, браузер кэширует файл по URL, и «тяжёлые»
  файлы (шрифты, картинки) качаются заново на каждой карточке. URL
  берётся из `_URL_CACHE` (§28, «Кэш presigned URL»).
- **Не** итерировать по `_URL_CACHE` с мутацией внутри цикла (`pop`,
  `popitem`) — живой items-view ломается
  (`RuntimeError: OrderedDict mutated during iteration`); для обхода
  холодной зоны нужен снимок `list(islice(...))`.
- **Не** возвращать в кэш полный скан (`list(_URL_CACHE.items())`, `sorted`)
  — это O(n) на каждой вставке при заполненном кэше.
- **Не** хранить в записи кэша метку времени доступа (`last_accessed_at`) —
  LRU держится порядком `OrderedDict` (`move_to_end`).
- **Не** подписывать URL без bucket/endpoint — приложение упадёт на
  старте с `ValueError` (валидация в `app/config.py`).
- **Не** класть `str(exc)` из boto3 в `state.error` — ошибки S3 идут
  через `_safe_error_code` (§6).
- **Не** отдавать `url_for` без проверки имени: публичные методы
  `MediaStore` сами отклоняют небезопасные имена (`put`/`delete`
  возвращают `False`).
- **Не** забывать, что ошибка бэкенда (локального или S3) прерывает
  медиа-синк целиком (`media_failed`), а `media.last_usn` не продвигается —
  следующий синк повторит незавершённый. Поэтому `MediaStore.delete`
  возвращает `False` **только** для небезопасного имени, а сбой
  удаления обязан бросать `MediaStoreError` — иначе файл будет забыт
  навсегда (счётчик таких пропусков печатается в итоговой строке лога
  медиа-синка).

## 29. Reschedule: перепланирование карточки

На back-странице ревью в самом низу показывается блок «Reschedule» с
кнопками «7 days», «30 days», «60 days». Нажатие явно задаёт карточке
интервал через встроенный механизм Anki («Set Due Date» с суффиксом
`!`), карточка уходит из текущей очереди, пользователю показывается
следующая карточка. Спека: `docs/tech-specs/AP-7/AP-7.md`.

### Доменный слой

`app/domain/reschedule.py` (отдельный модуль — `app/domain/scheduler.py`
уже на пределе лимита в 500 строк):

- `RESCHEDULE_DAYS: tuple[int, ...] = (7, 30, 60)` — whitelist
  интервалов, которые сервер принимает;
- `reschedule_card(col, card_id, days)` — валидирует `days` по
  whitelist'у (`ValueError: unsupported interval: …`), проверяет
  существование карточки через `get_card_or_raise` (`ValueError:
  card not found: …`) и вызывает
  `col.sched.set_due_date([CardId(card_id)], f"{days}!")`.

Смысл суффикса `!` (`force_reset`) — «сбросить интервал карточки на
указанное число дней». Это ровно семантика диалога «Set Due Date» в
Anki Desktop / AnkiDroid (`../_anki_repo/rslib/src/scheduler/reviews.rs`,
`parse_due_date_str` + `Card::set_due_date`).

### Эндпоинт

`POST /deck/{deck_id}/reschedule` (`app/web/routes/study_spa.py`):

```
Headers: X-CSRF-Token: <token>
Body:    card_id=<int>&days=<7|30|60>

200 → StudyStatePayload (payload front-фазы следующей карточки;
      phase="done", если в колоде больше нет доступных карточек)
400 → {"error_msg": "unsupported interval: 14"}   — days вне whitelist
400 → {"error_msg": "card not found: 123"}       — карточки нет
400 → {"error_msg": "Reschedule failed"}          — неожиданная ошибка backend
401 → {"redirect": "/login"}
403 → CSRF-токен невалиден
```

- Эндпоинт под `require_csrf` + `get_current_account_optional`.
- Ответ — **front-фаза** следующей карточки (`_build_front_payload`),
  тот же контракт, что у `POST /deck/{id}/answer`.
- `ValueError` → 400 с текстом сообщения; любая другая ошибка → 400 с
  generic «Reschedule failed», детали — только в лог (`logger.exception`).
  Клиенту текст исключения наружу не отдаётся (паттерн §6).
- `set_due_date` на несуществующей карточке — тихий no-op, поэтому
  явная проверка `get_card_or_raise` обязательна.

### Клиент

- `_render.ts`: `renderReschedule()` рисует `#reschedule-block`
  (`.reschedule`, `.reschedule-title`, `.reschedule-buttons`) с тремя
  кнопками `[data-action="reschedule"][data-days="7|30|60"]`. Блок
  добавляется **только** на back-фазе, последним элементом `#study-root`
  (после `#secondary-actions`). Кнопки — `type="button"`, вне
  `form[data-spa-form="answer"]`.
- `_actions.ts`: `onReschedule(days)` шлёт `POST /deck/{id}/reschedule`
  с `card_id` и `days`, при успехе — `render(payload)`, при ошибке —
  `showError` с `error_msg` сервера (fallback «Reschedule failed»).
- `_events.ts`: кейс `case 'reschedule'` в общем `switch` по `data-action`;
  значение интервала читается из `data-days`.
- Константа `RESCHEDULE_DAYS` в `_render.ts` должна совпадать с
  `RESCHEDULE_DAYS` в `app/domain/reschedule.py` — рассинхрон даёт 400
  на клиенте.
- CSS — `app/web/static/css/study_spa.css` (не `eink.css`: он ровно
  500 строк, лимит из §2; там же живут busy-стили кнопок, см. §23).
  Зазор 6–10 px между блоком и кнопкой выше
  задаёт сам блок (`margin: 8px 0 16px 0`), а последняя строка
  `#secondary-actions` на back-фазе обнуляет `margin-bottom` и
  `padding-bottom` (без `:has()` — Kindle WebKit 1.x его не
  поддерживает); на front-фазе `#secondary-actions` получает пустой
  класс. Обнуление `padding-bottom` обязательно: `<style>` шаблона
  карточки может содержать правило `div { padding: … }`, которое
  протекает на всю страницу (HTML карточки вставляется как есть, §7)
  и иначе сдвинуло бы блок вниз.

### Поведение Anki (важно понимать до правок)

- **Граница дня.** `days` считается от границы дня коллекции
  (`timing_today().days_elapsed`, rollover по умолчанию 04:00 UTC), а не
  от момента клика.
- **FSRS — известное ограничение.** В `Card::set_due_date` ветка
  `if fsrs_enabled` идёт **раньше** ветки `force_reset`
  (`../_anki_repo/rslib/src/scheduler/reviews.rs:36-66`), поэтому при
  включённом FSRS не перезаписываются ни `card.interval`, ни
  FSRS-память карточки. Практически:
  - карточка гарантированно вернётся в ревью ровно через N дней
    (due = сегодня + N);
  - «три интервала» (Hard/Good/Easy) при следующем показе остаются
    прежними, т.к. под FSRS превью считается из `card.memory_state`;
  - без FSRS интервал карточки становится ровно N дней.
  Публичного API для установки `card.memory_state` в Anki нет, поэтому
  обойти это без самодельных proto-состояний нельзя.
- **Undo.** Операция `Op::SetDueDate` — полноценная undo-операция Anki,
  кнопка Undo показывает «Undo 'set due date'». Отдельный confirm-экран
  не нужен (в отличие от Delete note).
- **Filtered (cram) колоды.** Anki убирает карточку из cram-колоды и
  планирует её в домашней (`remove_from_filtered_deck_before_reschedule`).
- **Revlog.** Пишется запись вида `Manual` (rating 0) — в обучение FSRS
  она не попадает.
- Запись в коллекцию поднимает USN ⇒ на главной появляется «Sync ●».

### Что НЕ делать

- **Не** собирать состояние карточки вручную (сырой SQL, proto-сообщения)
  — только `col.sched.set_due_date` (§1, §15).
- **Не** добавлять произвольные интервалы: whitelist живёт в
  `RESCHEDULE_DAYS`, любое другое значение → 400.
- **Не** отдавать наружу `str(exc)` из backend-а — клиент получает
  только whitelist-сообщения.
- **Не** показывать блок на front-фазе и на экране «Session complete».
- **Не** класть кнопки Reschedule внутрь `form[data-spa-form="answer"]` —
  иначе клик уйдёт в ветку ответа и отправит rating.
- **Не** использовать `:has()` в CSS блока — Kindle WebKit 1.x.


