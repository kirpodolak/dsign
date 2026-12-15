# DSign — Digital Signage Player (Ubuntu Server x86_64)

Сетевой медиаплеер для цифровых вывесок (Digital Signage) на **Ubuntu Server 24.04 x86_64**.
Воспроизведение — **MPV (`vo=gpu`)** поверх композитора **Wayland (labwc)** с постоянным фоновым логотипом **imv** и автоматическим восстановлением после сбоев.

---

## Архитектура

```
+------------------------------------------------------+
|  Wayland (wayland-0) — labwc compositor              |
|  +------------------------------------------------+  |
|  |  imv — idle logo (нижний слой, всегда активен) |  |
|  |  MPV — видео / слайдшоу / аудио (vo=gpu)       |  |
|  |  foot + nmtui — настройка Wi-Fi на экране      |  |
|  +------------------------------------------------+  |
|  swayidle — автоматическое скрытие курсора           |
+-------------------------↓ DRM/KMS -------------------+
|  Flask + Socket.IO (digital-signage.service)         |
|  REST API + Web UI + SQLite + ContentCache + OTA     |
+------------------------------------------------------+
```

| Слой | Сервис systemd | Роль |
|------|----------------|------|
| Композитор | `dsign-compositor.service` | labwc на VT1, автовыбор DRM-карты и Vulkan-рендерера |
| Логотип | `dsign-logo.service` | imv показывает логотип, пока нет активного видео |
| Курсор | `dsign-cursor.service` | swayidle прячет указатель мыши после 3 с простоя |
| Плеер | `dsign-mpv.service` | MPV с JSON IPC (`/var/lib/dsign/mpv/socket`) |
| Контроллер | `digital-signage.service` | Flask + Socket.IO, плейлисты, расписание, API |
| Превью | `screenshot.service` + `screenshot.timer` | Снимок экрана через grim / MPV IPC для веб-интерфейса |
| Обновление | `dsign-update.timer` | OTA-обновление из GitHub (03:00 ежедневно, с rollback) |

---

## Быстрый старт (чистая приставка)

Требования: **x86_64 ПК / mini-PC**, чистая **Ubuntu Server 24.04 LTS**, доступ в интернет на время установки.

```bash
git clone https://github.com/kirpodolak/dsign.git
cd dsign
sudo ./install.sh
```

После завершения откройте в браузере `http://<IP-приставки>/`:
- **Логин / пароль по умолчанию:** `admin` / `admin` (смените после первого входа).
- **API-токен для внешнего управления:** `sudo dsign-api-token show`.

Подробный сценарий первого запуска и проверки: [docs/INSTALL.md](docs/INSTALL.md).

---

## Структура репозитория

```
dsign/
├── install.sh              # Единый идемпотентный установщик Ubuntu Server x86_64
├── pyproject.toml          # Зависимости Python, entry point, конфигурация pytest
├── requirements.txt        # Зависимости для pip / venv
├── run.py                  # Точка входа Flask + Socket.IO
├── dsign/                  # Python-пакет приложения
│   ├── config/             # Конфигурация Flask и схема настроек MPV
│   ├── routes/             # REST API (/api/*) и веб-страницы
│   ├── services/           # PlaybackService, PlaylistManager, MPV IPC, Schedule, OTA
│   ├── static/             # JS / CSS / изображения веб-интерфейса
│   └── templates/          # Jinja2-шаблоны
├── tests/                  # Автотесты pytest (unit + integration + API smoke)
├── scripts/                # Служебные утилиты dsign-* → /usr/local/bin/
├── deploy/
│   ├── manifest.yaml       # Карта установки «репозиторий → система» (D0)
│   ├── systemd/            # Unit-файлы сервисов
│   ├── sudoers/            # Правила sudo для пользователя dsign
│   ├── tmpfiles/           # Права на /run/dsign
│   ├── mpv/                # mpv.conf и Wayland-профиль
│   ├── labwc/              # rc.xml и autostart
│   └── config/             # Шаблоны .env и settings.json
└── docs/                   # Документация и тест-матрица
```

---

## Управление на устройстве

```bash
# Статус всего стека
systemctl status dsign-compositor dsign-logo dsign-cursor dsign-mpv digital-signage

# Живые логи контроллера и плеера
journalctl -u digital-signage -u dsign-mpv -f

# Полный диагностический отчёт одной командой
sudo dsign-diagnose-bundle

# Проверка расхождений «репозиторий vs система»
sudo dsign-verify-install

# Ручное OTA-обновление (check → download → apply)
sudo dsign-update status --json
sudo dsign-update auto --json
```

---

## Разработка и тесты

```bash
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
pytest
```

CI (GitHub Actions) запускает валидацию скриптов и весь набор pytest на каждый push в `main`.

---

## Документация

- [docs/INSTALL.md](docs/INSTALL.md) — установка с нуля и приёмочный тест-драйв
- [docs/ENVIRONMENT.md](docs/ENVIRONMENT.md) — справочник переменных окружения
- [docs/D1_OTA.md](docs/D1_OTA.md) — OTA-обновления и откат
- [docs/D2_OPS_FLEET.md](docs/D2_OPS_FLEET.md) — управление расписанием по API
- [docs/dsign_test_matrix.md](docs/dsign_test_matrix.md) — тест-матрица референсного плеера
- [docs/dsign_backlog.md](docs/dsign_backlog.md) — план развития
