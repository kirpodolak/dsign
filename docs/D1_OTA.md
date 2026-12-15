# D1 — OTA self-update (`dsign-update`)

**Актуализировано:** 2026-12-15 (единое дерево `/opt/dsign`, x86_64 + Wayland).

Fleet-обновление без ручного `git pull`: `git fetch` → `merge --ff-only` → `pip install` → `dsign-apply-install` → smoke-проверка синтаксиса → перезапуск сервисов с автоматическим rollback при ошибке.

---

## Схема установки (single-tree)

На приставке используется **одно дерево** репозитория:

| Путь | Назначение |
|------|------------|
| `/opt/dsign` | Git clone репозитория `kirpodolak/dsign` и рабочий каталог `digital-signage.service` |
| `/opt/dsign/.venv` | Python virtualenv (`DSIGN_VENV`) |
| `/etc/dsign/ota.env` | Конфигурация OTA |
| `/var/lib/dsign/ota/state.json` | Состояние последней проверки / обновления |
| `/var/lib/dsign/ota/rollback.json` | Коммит для отката |

```mermaid
flowchart LR
  A[git fetch + merge --ff-only в /opt/dsign] --> B[pip install -r requirements.txt]
  B --> C[dsign-apply-install: systemd, scripts, mpv, labwc]
  C --> D[compileall smoke check]
  D --> E[restart: compositor → logo → mpv → digital-signage]
  E -->|ошибка| F[git reset --hard + повторный apply]
```

---

## Команды

```bash
sudo dsign-update check --json      # проверить наличие обновлений (exit 1, если есть)
sudo dsign-update download --json   # скачать и сохранить точку отката
sudo dsign-update apply --json      # применить (pip + manifest + smoke + restart)
sudo dsign-update auto --json       # check → download → apply (вызывается таймером)
sudo dsign-update rollback --json   # откатиться на предыдущий коммит
sudo dsign-update status --json     # текущее состояние и версия инструмента
```

### Systemd timer (ежедневно в 03:00)

```bash
sudo systemctl enable --now dsign-update.timer
systemctl list-timers dsign-update.timer
journalctl -u dsign-update.service -b --no-pager
```

---

## Конфигурация `/etc/dsign/ota.env`

| Переменная | Значение по умолчанию | Описание |
|------------|------------------------|----------|
| `DSIGN_OTA_ENABLED` | `1` | `0` — отключить автоматическое обновление по таймеру |
| `DSIGN_OTA_BRANCH` | `main` | Ветка для отслеживания |
| `DSIGN_OTA_REMOTE` | `origin` | Git remote |
| `DSIGN_PROJECT_ROOT` | `/opt/dsign` | Корень git-клона |
| `DSIGN_RUNTIME_ROOT` | `/opt/dsign` | Каталог рантайма (совпадает с clone → sync пропускается) |
| `DSIGN_VENV` | `/opt/dsign/.venv` | Виртуальное окружение |
| `DSIGN_DISPLAY_BACKEND` | `wayland` | Стек вывода |

---

## Безопасность и откат

- Git-команды выполняются от пользователя `dsign` (`sudo -n -H -u dsign`), чтобы не ломать владельца `.git/objects`.
- `download` отказывается работать при наличии локальных незакоммиченных изменений в `/opt/dsign`.
- Перед `apply` в `rollback.json` записывается текущий `HEAD`. Если `pip install`, `dsign-apply-install` или smoke-проверка падают, выполняется автоматический `git reset --hard` и повторный `apply` предыдущей версии.

## Тесты

`tests/test_ota_update.py` — модульные тесты с mock git/pip/systemctl (без сети).
