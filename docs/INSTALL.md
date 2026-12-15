# DSign — установка с нуля на Ubuntu Server x86_64 и тест-драйв

**Целевая платформа:** x86_64 mini-PC / ПК, Ubuntu Server 24.04 LTS, Wayland (labwc) + MPV (`vo=gpu`).
**Дата актуализации:** 2026-12-15.

---

## 1. Подготовка системы

1. Установите Ubuntu Server 24.04 LTS (при разметке диска отметьте OpenSSH Server).
2. Подключите монитор по HDMI/DP и сеть (Ethernet или Wi-Fi).
3. Убедитесь, что система обновлена и есть доступ в интернет:

```bash
sudo apt update && sudo apt upgrade -y
ip -4 addr
```

> **Важно:** установщик создаёт отдельного пользователя `dsign` и определяет его реальный UID автоматически. Если при установке ОС вы создали пользователя `admin` (UID 1000), `dsign` получит UID 1001 — это штатная ситуация, конфиги Wayland будут настроены корректно.

---

## 2. Установка DSign

```bash
git clone https://github.com/kirpodolak/dsign.git
cd dsign
sudo ./install.sh
```

Установщик выполняет все шаги автоматически:
- ставит `labwc`, `imv`, `seatd`, `mpv`, `ffmpeg`, `yt-dlp`, `grim`, `foot`, `swayidle`, драйверы VA-API/Vulkan;
- создаёт пользователя `dsign`, включает `linger`, готовит `/var/lib/dsign` и `/var/log/dsign`;
- синхронизирует код в `/opt/dsign` и создаёт виртуальное окружение `/opt/dsign/.venv`;
- генерирует `SECRET_KEY` (`/var/lib/dsign/config/secret_key`) и API-токен (`/etc/dsign/api.env`);
- применяет `deploy/manifest.yaml` (юниты, скрипты, sudoers, MPV, labwc);
- создаёт SQLite-базу и администратора `admin` / `admin`;
- настраивает Nginx (порт 80, загрузка до 1 ГиБ, WebSocket) и запускает сервисы.

Повторный запуск `sudo ./install.sh` безопасен: существующие база, медиатека, настройки и токены не затираются.

---

## 3. Проверка после установки (smoke-тест)

### 3.1. Все сервисы активны

```bash
systemctl is-active dsign-compositor dsign-logo dsign-cursor dsign-mpv digital-signage nginx
```

Ожидаемый вывод — шесть строк `active`.

Если какой-то сервис не поднялся:

```bash
journalctl -u dsign-compositor -u dsign-mpv -u digital-signage -b --no-pager -n 80
```

### 3.2. Wayland и DRM-карта

```bash
cat /var/lib/dsign/config/wayland.env
ls -l /run/user/$(id -u dsign)/wayland-0
grep -H . /sys/class/drm/card*-*/status | grep connected
```

`WLR_DRM_DEVICES` должен указывать на карту с `connected`-выходом, `WLR_RENDERER` — `vulkan` (либо `gles2`, если Vulkan ICD не установлен).

### 3.3. MPV отвечает по IPC

```bash
echo '{"command":["get_property","idle-active"]}' | socat - /var/lib/dsign/mpv/socket
```

Ожидается JSON-ответ с `"error":"success"`.

### 3.4. Веб-интерфейс и API

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1/
TOKEN=$(sudo dsign-api-token show | cut -d= -f2-)
curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1/api/health | jq '{healthy, health_issues}'
```

---

## 4. Приёмочный тест-драйв плеера

Выполняется в веб-интерфейсе `http://<IP-приставки>/` (логин `admin` / `admin`):

1. **Медиатека:** загрузите 2 коротких локальных видео (H.264 MP4, 1080p) и 2 изображения.
2. **Плейлист A (видео):** добавьте оба видео, запустите воспроизведение.
   - Переходы между роликами без чёрных вспышек (MPV internal playlist + `prefetch-playlist`).
   - Логотип не перекрывает видео.
3. **Плейлист B (смешанный):** видео → картинка (5 с) → видео.
   - Картинка показывается заданное время, чёрного экрана между элементами нет.
4. **Превью «On Air»:** на главной странице нажмите обновить превью — снимок экрана обновляется (`screenshot.service` через grim).
5. **Устойчивость к сбою плеера:**

   ```bash
   sudo kill -9 $(pgrep -x mpv)
   ```

   Через несколько секунд `dsign-mpv.service` перезапускается, воспроизведение продолжается автоматически, чёрного экрана нет (подложка imv).
6. **Перезагрузка приставки:**

   ```bash
   sudo reboot
   ```

   После загрузки плеер сам поднимает labwc → логотип → восстанавливает воспроизведение активного плейлиста.

Полная матрица тестов (zero-gap, битые файлы, потеря сети, 48-часовой прогон): [dsign_test_matrix.md](./dsign_test_matrix.md).

---

## 5. Обновление проекта на приставке

```bash
cd /opt/dsign
sudo dsign-update auto --json        # OTA из ветки main
# либо вручную после git pull в /opt/dsign:
sudo dsign-apply-install --project-root /opt/dsign
sudo systemctl restart digital-signage.service dsign-mpv.service
```

---

## 6. Типовые проблемы

| Симптом | Диагностика / решение |
|---------|------------------------|
| Чёрный экран после установки | `sudo dsign-diagnose-compositor` — проверить `WLR_DRM_DEVICES` и `WLR_RENDERER`. |
| Нет звука по HDMI/DP | `sudo dsign-diagnose-audio`; в веб-интерфейсе Настройки → MPV → Audio route (`hdmi`/`dp`/`auto`). |
| Не загружаются большие видео | Проверить `client_max_body_size 1024m;` в `/etc/nginx/sites-available/dsign` и место в `/var/lib/dsign/media`. |
| Всплывает IP-адрес / курсор мыши | IP показывается один раз при загрузке; курсор скрывается через 3 с (`dsign-cursor.service`). |
| Сервисы не стартуют после правок unit | `sudo systemctl reset-failed dsign-compositor dsign-mpv digital-signage && sudo systemctl restart dsign-compositor dsign-mpv digital-signage`. |
