# DSign — сводный backlog (что осталось)

**Версия:** 2026-07-10 (pre-OTA docs sync)  
**Назначение:** единая точка входа — **только открытые задачи**. Закрыли пункт → `[x]` здесь и в исходном документе (колонка «Источник»).

**Уровни зрелости:** P0 (текущий backlog) = sellable edge player · **COM v1.0** = commercial launch · COM v1.5 = fleet scale · COM v2.0 = enterprise (отложено).

**Не дублирует:** выполненные фазы, спеки API, детальные prompt’ы — см. ссылки ниже.

---

## Исходные документы

| Документ | Роль | Когда открывать |
|----------|------|-----------------|
| [dsign_4phase_checklist.md](./dsign_4phase_checklist.md) | Фазы A→C→B→D, продуктовый roadmap | Контекст фазы, acceptance, Cursor prompt |
| [dsign_schedule_spec.md](./dsign_schedule_spec.md) | Спека расписания D2 (v1.5) | API, модель, UI расписания |
| [dsign_test_matrix.md](./dsign_test_matrix.md) | Ручные playback-тесты на плеере | Полевые проверки zero-gap, boot, network |
| [dsign_improvement_checklist.md](./dsign_improvement_checklist.md) | Production hardening (тесты, SRE) | Детали pytest, rate limit, subprocess |
| **Этот файл** | **Сводный backlog** | **С чего начать сегодня** |

---

## Уже сделано (не повторять)

Краткая сводка — детали в [4phase](./dsign_4phase_checklist.md).

| Область | Статус |
|---------|--------|
| D0 manifest + verify/apply | ✅ PR #82 |
| A0 network resilience | ✅ PR #80 |
| A1–A4 playback (код) | ✅ PR #85–#87 |
| A5 tech debt | ✅ |
| C1 ContentCache, C2 audio+logo | ✅ |
| B1–B5 API + Bearer playback | ✅ |
| **D2 расписание D2.1–D2.5** | ✅ PR #103–#107 |
| `GET /api/health`, upload limit 1 GiB, login rate limit | ✅ в коде |
| `MPVManager.shutdown()`, SIGTERM → `ScheduleEngine.stop()` | ✅ частично |
| **T-CI** GitHub Actions pytest (170 кейсов, Tier 1 + Tier 2) | ✅ |
| **H-REF** extract-only refactor `playlist_management.py` | ✅ PR #128–#131 |
| **Tier 2 pytest** (T-CACHE, T-MIX, prefetch/retry) | ✅ частично |
| **T-IPC** unit tests (`MpvJsonIpcSession`, 10 кейсов) | ✅ PR pytest-tier1 |
| **T-MPV** unit tests (`MPVManager._send_command`, 4 кейса) | ✅ PR #110 |
| **T-REC** recovery flows (9 кейсов) | ✅ PR t-rec-eof |
| **T-EOF** EOF detection 6 paths (7 кейсов) | ✅ PR t-rec-eof |
| **T-API** API smoke (8 кейсов) | ✅ PR t-api-sch |
| **T-SCH** schedule_service unit (7 кейсов) | ✅ PR t-api-sch |
| **T-AUD** audio subsystem integration (13 кейсов) | ✅ PR t-aud-ci |
| Device snapshot telemetry (`GET /api/health`, `/playback/status`) | ✅ нет истории / fleet hub |
| Auth: local user + `is_admin` + Bearer token | ✅ не SSO / не multi-tenant |

> **Расхождения в 4phase:** сводка помечает D0/A1 ✅, но в теле документа остались старые `[ ]` — ориентируйтесь на сводку + код. Секцию D0/A1 в 4phase стоит синхронизировать отдельным PR.

---

## Рекомендуемый порядок работ

```mermaid
flowchart TD
  DONE[Hardening + pytest 170 ✅] --> D1[D1 OTA]
  D1 --> OPS[D2-OPS fleet Bearer]
  OPS --> COM[COM v1.0: HTTPS, PoP, sec audit]
  COM --> ACC[Acceptance: test_matrix + D2 offline 24h]
  ACC --> C3[C3 nested playlists]
  C3 --> V15[COM v1.5: fleet config push]
```

| Шаг | Фокус | Зачем сейчас |
|-----|-------|--------------|
| 1 | **D1 OTA** | Fleet без ручного `git pull`; hardening + pytest gate готов |
| 2 | **D2-OPS** | `DSIGN_API_TOKEN` на fleet + curl schedule Bearer |
| 3 | **Acceptance** | test_matrix + offline 24 ч расписания (D2-24H) |
| 4 | **COM v1.0** | HTTPS, proof of play, security audit |
| 5 | **C3** | nested playlists — единственная открытая фаза C |
| 6 | **Tier 3 pytest** (опц.) | System/Settings API smoke |

---

## Сводная таблица открытых задач

| ID | Задача | 🔴🟡🟢 | Источник | Зависимости |
|----|--------|--------|----------|-------------|
| **D1** | `dsign-update` OTA (check/download/apply/rollback + timer) | ✅ | 4phase §D1 | D0 |
| **T-CI** | GitHub Actions: `pytest` на PR | ✅ | improvement §1 | — |
| **T-IPC** | Unit: `MpvJsonIpcSession` | ✅ | improvement §1.1 | — |
| **T-MPV** | Unit: `MPVManager._send_command()` | ✅ | improvement §1.2 | T-IPC |
| **T-REC** | Integration: recovery flows | ✅ | improvement §1.3 | T-IPC, T-MPV |
| **T-EOF** | Integration: EOF detection (6 путей) | ✅ | improvement §1.4 | T-IPC, T-MPV |
| **T-API** | API smoke (auth, Bearer, schedule, CSRF→**400**) | ✅ | improvement §1.5 | — |
| **T-SCH** | Unit/integration: `schedule_service`, exceptions, monthly | ✅ | schedule §10, 4phase D2 | — |
| **T-AUD** | Integration: audio subsystem | ✅ | improvement §1.6 | T-IPC |
| **H-RL** | Rate limiting API (play/stop/screenshot/reboot) | ✅ | improvement §2 | — |
| **H-SUB** | Subprocess timeout audit (`amixer` и др.) | ✅ | improvement §3 | `test_subprocess_audit.py` |
| **H-WIFI** | SSID/password validation (1–32, WPA 8–63) | ✅ | improvement §5 | — |
| **H-UPL** | Upload: disk check до save, streaming >100MB | ✅ | improvement §4 | `upload_disk.py`, `upload_stream.py` |
| **D2-OPS** | `DSIGN_API_TOKEN` на fleet + проверка schedule Bearer | 🟡 | 4phase D2, schedule §D2.5 | — |
| **D2-24H** | Offline 24 ч — расписание по timezone | 🟡 | schedule §D2.4, 4phase D2 | — |
| **C3** | Nested playlists (DB + flat play) | 🟡 | 4phase §C3 | — |
| **H-SD** | Graceful shutdown playback (join thread, logo, DB) | ✅ | improvement §6 | `graceful_shutdown`, `DSIGN_SHUTDOWN_JOIN_SEC` |
| **H-MEM** | `_media_backoff` TTL cleanup | ✅ | improvement §7 | `media_backoff.py` |
| **H-PREF** | ContentCache: thread pool + cancel on playlist change | ✅ | improvement §8 | `content_cache_prefetch.py` |
| **H-CACHE** | ContentCache download retry (exp backoff) | ✅ | improvement §9 | `content_cache_retry.py` |
| **H-REF** | Refactor длинных методов (extract-only) | ✅ | improvement §10 | PR #128–#131 |
| **H-RQ** | Recovery queue вместо `blocking=False` skip | ✅ | improvement §11 | `recovery_queue.py`, `DSIGN_RECOVERY_QUEUE_MAX` |
| **H-COAL** | Adaptive `DSIGN_MPV_RESTART_COALESCE_SEC` | ✅ | improvement §12 | `mpv_restart_coalesce.py`, `test_mpv_restart_coalesce.py` |
| **P-DOC** | `docs/ENVIRONMENT.md` (env vars) | ✅ | improvement §13 | `docs/ENVIRONMENT.md`, `test_environment_doc.py` |
| **P-TYP** | mypy strict на critical paths | 🟢 | improvement §14 | — |
| **P-CFG** | Расширить `Config`, убрать дубли `os.getenv` | 🟢 | improvement §15 | частично ✅ |
| **P-UI** | Operator dashboard (HTML над `/api/health`) | 🟢 | improvement §17 | частично ✅ health API |
| **P-ALERT** | Webhook/email alerting | 🟢 | improvement §18 | P-UI |
| **COM-POP** | Proof of play (журнал показов + export) | 🔴 | commercial v1.0 | D2 ✅ |
| **COM-HTTPS** | HTTPS + secure cookies (install/docs) | 🔴 | commercial v1.0 | — |
| **COM-SEC** | Security audit: inputs, uploads, API | 🔴 | commercial v1.0 | H-WIFI |
| **COM-TEL** | Telemetry: история + опциональный push | 🟡 | commercial v1.0 | частично ✅ health |
| **COM-FLEET** | Remote config push (fleet-wide settings) | 🟡 | commercial v1.5 | D1, COM-TEL |
| **COM-RBAC** | Multi-tenant / роли beyond `is_admin` | ⏸ v2.0 | commercial v2.0 | fleet platform |
| **COM-SSO** | OAuth2 / SAML | ⏸ v2.0 | commercial v2.0 | COM-RBAC |

**⏸ v2.0** — в backlog для трассировки, **не планировать до fleet dashboard / central SaaS**.

---

## COM — Commercial launch (gap analysis 2026-07-08)

Задачи **для клиента / интегратора**, не playback engine. **dsign** = edge player (один объект = один инстанс), не multi-tenant SaaS.

| Тема | Что это | У нас сейчас | Делать? | Когда |
|------|---------|--------------|---------|-------|
| Proof of play | ROI / billing | Нет журнала показов, только `PlaybackStatus` | **Да** | COM v1.0 |
| Device telemetry | Fleet health | `GET /api/health` ✅ snapshot; нет истории/hub | **Частично** | v1.0 + v1.5 |
| HTTPS | Security baseline | nginx HTTP :80 в install | **Да** | COM v1.0 |
| Input sanitization | Security | CSRF, `secure_filename`; Wi‑Fi слабый | **Да** (audit) | COM v1.0 |
| Multi-tenant / RBAC | Enterprise | `is_admin` only | **Нет** | v2.0 |
| Remote config push | Fleet ops | `settings.json` локально | **Да** | v1.5 |
| SSO | Enterprise login | Local auth | **Нет** | v2.0 |

### COM-POP — Proof of play

- [ ] Таблица `playback_events`: `started_at`, `ended_at`, `playlist_id`, `item_key`, `source`, `rule_id`
- [ ] Запись при play/stop/смене item (PlaylistManager + ScheduleEngine)
- [ ] `GET /api/reports/playbacks?from=&to=` (JSON/CSV), Bearer
- [ ] Retention (например 90 дней)

### COM-HTTPS — TLS

- [ ] `docs/DEPLOY_HTTPS.md` (Let's Encrypt / reverse proxy интегратора)
- [ ] Опционально `install_dsign.sh --https`
- [ ] `SESSION_COOKIE_SECURE=true` при TLS

### COM-SEC — Security audit

- [ ] Audit всех inputs: POST body, upload, Wi‑Fi, paths, admin endpoints
- [ ] Закрыть вместе с **H-WIFI**, **H-RL**

### COM-TEL — Telemetry

- [ ] История health snapshots (SQLite или log rotate)
- [ ] `GET /api/telemetry/history` — локально
- [ ] Webhook периодический → см. **P-ALERT**

### COM-FLEET — Remote config (v1.5)

- [ ] API приёма fleet-wide settings (push или pull + etag)
- [ ] Audit log применений
- [ ] После **D1 OTA**

### ⏸ COM v2.0 — отложено

- **COM-RBAC**, **COM-SSO** — нужны **central fleet portal**, не плеер на Pi

---

## P0 — Продукт и блокеры production

### D1 — `dsign-update` OTA ✅

- [x] `check` / `download` / `apply` / `rollback` / `auto` / `status` (`dsign/services/ota_update.py`)
- [x] systemd timer (`dsign-update.timer`, 03:00 ежедневно)
- [x] `apply` вызывает `dsign-apply-install` + smoke-проверку + авто-rollback при сбое
- [x] Полевой acceptance (downtime < 5 мин, rollback < 2 мин) — прогнать на тест-драйве приставки

*Источник:* [D1_OTA.md](./D1_OTA.md), [archive/dsign_4phase_checklist.md](./archive/dsign_4phase_checklist.md)

### T-CI — Continuous Integration ✅

- [x] Каталог `tests/` + `pytest` / `pytest-cov` (зависимости в `setup.py`, `packages=dsign` only)
- [x] GitHub Actions workflow на PR/push → `main` (`.github/workflows/pytest.yml`, `working-directory: dsign`)
- [x] Integration (fake MPV, recovery, EOF, audio) + API smoke + schedule в том же workflow
- [x] Merge gate: полный pytest suite must pass (**170** тестов на `main`)

*Источник:* improvement §1, стратегия тестов

### T-AUD — audio subsystem ✅

- [x] `expand_audio_route` / `build_mpv_audio_updates` (explicit device, HDMI/PCH, unmute hook)
- [x] `set_master_audio` persist volume/mute
- [x] `MPVManager.rebind_audio_output` (cycle ao + device-only path)
- [x] `MPVManager.force_alsa_ao_open` (ALSA PCM reopen)
- [x] `PlaylistManager` mute stack + route rebind + PCM force-open

*Файл:* `dsign/tests/test_audio_subsystem.py`

### T-IPC — `MpvJsonIpcSession` unit tests ✅

- [x] `command` / `commands_batch` (в т.ч. empty batch)
- [x] events: `subscribe_event`, `wait_event`, `drain_events`
- [x] `reset` / reconnect после reset
- [x] timeout, malformed JSON, concurrent commands, EOF

*Файлы:* `tests/test_mpv_ipc_session.py`, `tests/fake_mpv_ipc.py`  
*Фикс в проде:* reader игнорирует ошибки устаревшего сокета после `reset()`.

### T-REC — recovery flows ✅

- [x] `recover_after_mpv_systemd_restart` (resume index, advance, lock)
- [x] `get_resume_start_index_for_hung_recovery`
- [x] `consume_stall_recovery_advance`
- [x] hung recovery → post-restart callback
- [x] slideshow thread crash resume

*Файл:* `dsign/tests/test_playback_recovery.py`

### T-EOF — EOF detection ✅

- [x] end-file event (`mpv_end_file_eof`)
- [x] network idle (2× idle after stream_ready)
- [x] local idle
- [x] local time-pos stagnation
- [x] network near-EOF stagnation (VK/Rutube)
- [x] network duration reached (HLS)

*Файл:* `dsign/tests/test_playlist_eof_detection.py`  
*Фикс в проде:* не сбрасывать `consecutive_idle`, когда `idle-active` не опрашивался (чётные poll-тики сети).

### T-API — API smoke ✅

- [x] 401 без auth
- [x] Bearer: schedule rules, month, exceptions, health
- [x] Session POST без CSRF → **400**
- [x] Session POST с `X-CSRFToken` → 201

*Файл:* `dsign/tests/test_api_smoke.py`

### T-SCH — schedule_service ✅

- [x] monthly validation + `_monthly_matches`
- [x] `expand_week` / `expand_month`
- [x] exceptions skip instance
- [x] `batch_mutate` create/update/archive

*Файл:* `dsign/tests/test_schedule_service.py`

### T-IPC … T-AUD — pytest Tier 1 (остальное)

Детальный список кейсов — в [dsign_improvement_checklist.md](./dsign_improvement_checklist.md) §1.1–1.6.

**Добавлено в pytest (закрыто):**

- [x] `schedule_service`: `_monthly_matches`, exceptions, `expand_week` / `expand_month` — `test_schedule_service.py`
- [x] API: `POST /api/schedule/exceptions`, `GET /api/schedule/month` — `test_api_smoke.py`
- [x] Bearer: schedule endpoints с `DSIGN_API_TOKEN` (без CSRF) — `test_api_smoke.py`

**Поправки ожиданий:**

- CSRF на `/api/*` → **400**, не 403 (`api_token_auth.py`)
- [x] Тест rate limit play/stop — `tests/test_api_rate_limit.py`

### H-RL — Rate limiting API ✅

- [x] In-memory per-IP limiter (`dsign/services/api_rate_limit.py`, аналог login limiter)
- [x] `POST /api/playback/play` — 5/min; `stop` — 10/min
- [x] `POST /api/media/mpv_screenshot/capture` — 6/min
- [x] `POST /api/system/services/*/restart` — 3/min (admin)
- [x] `POST /api/system/reboot` — 1/hour (admin)
- [x] Глобально: 100 req/min per IP (`api_bp.before_request`)

*Файлы:* `dsign/services/api_rate_limit.py`, `dsign/tests/test_api_rate_limit.py`  
*Сейчас:* login limit в `auth_routes.py` — отдельный bucket.

*Источник:* improvement §2

### H-SUB — Subprocess timeouts ✅

- [x] `amixer` везде с `timeout=AMIXER_TIMEOUT_SEC`
- [x] Все `subprocess.run` / `check_output` в `routes/` и `services/` с `timeout=` (`test_subprocess_audit.py`)
- [x] `sudo` в вызовах из API — с флагом `-n` (без зависания на запросе пароля)

*Источник:* [archive/dsign_improvement_checklist.md](./archive/dsign_improvement_checklist.md) §3

### H-WIFI — Wi-Fi validation ✅

- [x] SSID: 1–32 UTF-8 bytes, без control chars
- [x] WPA password: 8–63 (если задан; пустой/`null` — open network)
- [x] Reject empty SSID (как раньше)

*Файлы:* `dsign/services/wifi_validation.py`, `dsign/tests/test_wifi_validation.py`  
*Endpoint:* `POST /api/system/network/wifi/connect`

*Источник:* improvement §5

---

## P1 — Acceptance и функциональные хвосты

### D2 — расписание (ops + тест)

- [ ] **D2-24H:** отключить NTP 24 ч, слоты срабатывают по `settings.timezone`
- [ ] **D2-OPS:** на fleet задать `DSIGN_API_TOKEN`; curl Bearer на `/api/schedule/rules`

*Источник:* [schedule §D2.4–D2.5](./dsign_schedule_spec.md), [4phase §D2](./dsign_4phase_checklist.md)

### C3 — Nested playlists

- [ ] Модель / миграция nested playlist
- [ ] При play — раскрытие в flat list

*Источник:* [4phase §C3](./dsign_4phase_checklist.md)

### Ручные acceptance (плеер)

Не автоматизировать вместо pytest — прогон по [dsign_test_matrix.md](./dsign_test_matrix.md). Открытые из 4phase:

- [ ] **A3:** плейлист [valid, corrupt, valid] — skip corrupt
- [ ] **A4:** Rutube/HLS скорость; judder 29.97@60Hz
- [ ] **A1/A2:** 10/10 zero gap local video (VID-VID-001 в test_matrix)
- [ ] **C1:** prefetch net2 до EOF net1

---

## P2 — Hardening и polish (после P0)

### H-UPL — Upload (дополнить существующее)

**Уже есть:** `MAX_CONTENT_LENGTH` 1 GiB, post-save size check.

- [x] Disk space check **до** сохранения файла (`upload_disk.py`)
- [x] Streaming upload для больших файлов (`upload_stream.py`, chunked save ≥100MB / unknown size)

*Источник:* improvement §4

### H-SD — Graceful shutdown

**Уже есть:** `MPVManager.shutdown()`, `MpvJsonIpcSession.close()`, SIGTERM → schedule engine stop.

- [x] SIGTERM/SIGINT: `_stop_event` → join playback thread (`DSIGN_SHUTDOWN_JOIN_SEC`, default 8s)
- [x] Idle logo перед exit; DB/session cleanup (`graceful_shutdown` в `playback_service.py`)

*Источник:* improvement §6

### H-PREF — ContentCache prefetch pool

- [x] `ThreadPoolExecutor` вместо thread-per-URL (`DSIGN_CONTENT_CACHE_PREFETCH_WORKERS`, default 1)
- [x] `cancel_prefetches()` при play/stop (playlist change)
- [x] Прерывание yt-dlp subprocess при cancel

*Источник:* improvement §8

### H-CACHE — ContentCache download retry

- [x] Exponential backoff retries in `_download` (`DSIGN_CONTENT_CACHE_DOWNLOAD_ATTEMPTS`, default 3)
- [x] Env: `DSIGN_CONTENT_CACHE_RETRY_BASE_SEC`, `DSIGN_CONTENT_CACHE_RETRY_MAX_SEC`
- [x] Respect prefetch cancel during retry wait

*Источник:* improvement §9

### H-RQ — Recovery queue

- [x] `RecoveryQueue` вместо silent skip при занятом `_recover_lock`
- [x] MPV recover + slideshow crash + socket-watch enqueue
- [x] Drain очереди после release lock; dedupe per job kind

*Источник:* improvement §11

### H-REF — refactor long methods ✅

Extract-only refactor `playlist_management.py` → отдельные модули (PR #128–#131):

| Модуль | Содержимое |
|--------|------------|
| `playback_eof.py` | EOF wait, end-file helpers |
| `playback_network.py` | stream open, headers, midstream reload |
| `playback_slideshow.py` | `_manual_slideshow_loop` |
| `playback_play.py` | `_play_impl` |

*Тесты:* `test_playback_eof_module.py`, `test_playback_network_module.py`, `test_playback_slideshow_module.py`, `test_playback_play_module.py`  
*Источник:* improvement §10

### H-COAL — adaptive MPV restart coalesce ✅

- [x] `adaptive_restart_coalesce_sec()` — base × 2^streak (cap 4 steps), max `DSIGN_MPV_RESTART_COALESCE_MAX_SEC`
- [x] `MPVManager._restart_coalesce_window_sec()` — streak из playback + watchdog IPC fails
- [x] `_restart_systemd_service_if_needed()` — не рестартит чаще окна; soft socket recover
- [x] Env: `DSIGN_MPV_RESTART_COALESCE_SEC` (default 8), `DSIGN_MPV_RESTART_COALESCE_MAX_SEC` (default 60)
- [x] pytest: `test_mpv_restart_coalesce.py` (6) + coalesce в `test_mpv_manager_send_command.py`

*Файлы:* `dsign/services/mpv_restart_coalesce.py`, `dsign/services/mpv_management.py`  
*Источник:* improvement §12

### P-DOC … P-ALERT — Nice to have

- [x] `docs/ENVIRONMENT.md`
- [ ] mypy `--strict` в CI
- [ ] Централизовать env в `Config` (расширить `dsign/config/config.py`)
- [ ] Operator UI поверх `GET /api/health` + `/api/playback/status`
- [ ] Alerting webhooks

---

## Быстрый старт для агента / разработчика

```
1. Открыть этот файл (dsign_backlog.md)
2. Выбрать ID из таблицы (например D1 или T-IPC)
3. Детали → исходный документ по колонке «Источник»
4. Закрыли → [x] здесь + в источнике + PR в колонке коммита
```

**Следующий логичный PR по продукту:** **D1 OTA**  
**Следующий ops на fleet:** **D2-OPS** (`DSIGN_API_TOKEN` + schedule Bearer)  
**Для commercial v1.0 после P0:** **COM-POP** + **COM-HTTPS** + **COM-SEC**

---

## Журнал backlog

| Дата | Изменение |
|------|-----------|
| 2026-12-15 | Реорганизация под Ubuntu Server x86_64 + Wayland: стандартная структура (`scripts/`, `deploy/`, `tests/` в корне), единый `install.sh` (`/opt/dsign`), единый `dsign-mpv.service`, `dsign-compositor-launch`, `dsign-cursor.service`, LF-контроль в D0, D1/H-SUB ✅ |
| 2026-07-10 | Docs sync: H-REF ✅, 170 pytest, Tier 2 partial, порядок → D1 OTA |
| 2026-07-10 | H-COAL ✅ (adaptive MPV restart coalesce; docs sync) |
| 2026-07-10 | H-RQ ✅ (recovery queue; 3+1 pytest) |
| 2026-07-10 | H-CACHE ✅ (ContentCache download retry backoff; 7 pytest) |
| 2026-07-09 | H-RL ✅ (API rate limits + 6 pytest cases) |
| 2026-07-09 | T-AUD + T-CI ✅ (13 audio tests; workflow `.github/workflows/pytest.yml`, 58 total) |
| 2026-07-09 | T-API + T-SCH ✅ (15 pytest cases) |
| 2026-07-09 | T-REC + T-EOF ✅ (16 pytest cases); network idle counter fix |
| 2026-07-08 | T-IPC ✅ (10 unit tests), T-CI частично (pytest workflow) |
| 2026-07-08 | COM v1.0/v1.5/v2.0: proof of play, HTTPS, sec audit, telemetry, fleet push |
| 2026-07-08 | Создан сводный backlog из 4phase + schedule_spec + improvement_checklist |