# DSign Player — установочный ISO (Ubuntu Server 24.04 + DSign)

Скрипт `build-iso.sh` берёт официальный образ **Ubuntu Server 24.04 LTS x86_64** (с проверкой SHA256 с `releases.ubuntu.com`), добавляет в него репозиторий DSign и конфигурацию автоматической установки Subiquity (`autoinstall`) и собирает загрузочный ISO с поддержкой **UEFI и BIOS**.

## Что происходит при установке с флешки

1. Загрузите приставку с USB-флешки (в меню GRUB по умолчанию выбран пункт **Install DSign Player**; через 10 секунд он запускается сам).
2. В стандартном режиме установщик задаст всего **два вопроса**:
   - **Network connections** — подключите Ethernet-кабель (DHCP) или нажмите *Done* (Wi-Fi и статический IP можно будет задать уже на экране приставки после загрузки).
   - **Guided storage configuration** — выберите диск и подтвердите разметку (*Done* → *Continue*).
3. Дальше всё происходит автоматически: ставится Ubuntu Server, OpenSSH, NetworkManager, копируется DSign в `/opt/dsign` и запускается `install.sh`.
4. После перезагрузки приставка сразу загружается в плеер. Если сеть не подключена — на мониторе появится окно настройки Wi-Fi / LAN (`Ctrl+Alt+N` в любой момент).
5. Веб-панель будет доступна по адресу `http://<IP-приставки>/`.

## Сборка ISO

### Вариант A: через Docker (Windows, macOS, Linux)

Нужен только установленный Docker (на Windows — Docker Desktop):

```bash
bash iso/build-iso.sh --docker
```

Готовый файл появится в `iso/out/dsign-ubuntu-24.04-amd64.iso`. Образ Ubuntu кэшируется в Docker-volume `dsign-iso-cache`, поэтому повторные сборки идут быстро.

### Вариант B: на машине с Ubuntu / Debian

```bash
sudo apt update && sudo apt install -y xorriso curl openssl python3
sudo bash iso/build-iso.sh
```

### Дополнительные флаги

- `--offline` — скачать все `.deb`-пакеты и Google Chrome внутрь ISO. Приставка установится **полностью без интернета** (образ вырастет до ~3 ГБ).
- `--unattended` — полностью автоматическая установка **без единого клика** (автоматическая разметка LVM на первом диске + DHCP на Ethernet). Используйте только если уверены, какой диск будет размечен.
- `--output <путь>` — куда сохранить ISO.
- `--os-user <имя>` — логин пользователя ОС для SSH/sudo (по умолчанию `dsign-admin`; имя `admin` зарезервировано установщиком Ubuntu и отклоняется ещё при сборке).
- `--admin-password <пароль>` — пароль пользователя ОС и администратора веб-панели DSign (по умолчанию `admin`).
- `--hostname <имя>` — сетевое имя приставки (по умолчанию `dsign`).
- `--timezone <зона>` — часовой пояс (по умолчанию `Europe/Moscow`).
- `--keep-work` — не удалять временную папку сборки (для отладки).

Пример со всеми опциями:

```bash
bash iso/build-iso.sh --docker --offline --admin-password 'MyStrongPass123'
```

## Запись на USB-флешку

- **Rufus (Windows):** выберите ISO → при запросе режима записи выберите **DD-образ** (рекомендуется) или ISO-образ.
- **balenaEtcher (Windows/macOS/Linux):** *Flash from file* → выберите ISO → *Flash*.
- **Ventoy:** просто скопируйте `.iso` на флешку с Ventoy.

## Параметры по умолчанию после установки

- **ОС:** Ubuntu Server 24.04 LTS, пользователь `dsign-admin` (пароль `admin`, если не меняли при сборке), включён SSH (`sudo systemctl status ssh`).
- **Веб-панель DSign:** `admin` / `admin` (смените пароль после первого входа).
- **Обновление DSign без пересборки ISO:**
  ```bash
  cd /opt/dsign && sudo git pull origin main && sudo bash install.sh
  ```
  (если ISO собирался из локальной папки без `.git`, достаточно заново склонировать репозиторий в `~/dsign` и запустить `sudo bash install.sh`).

## Как это устроено

- `user-data.template` — шаблон Subiquity `autoinstall` (`#cloud-config`). В `late-commands` репозиторий копируется из `/cdrom/dsign` в `/target/opt/dsign`, после чего `curtin in-target` запускает `install.sh` в chroot установленной системы.
- `install.sh` определяет chroot-режим (отсутствует `/run/systemd/system`), включает сервисы systemd и linger для первого старта, а в `dsign-netplan-to-nm` сразу настраивает netplan на NetworkManager — без попыток перезапустить сеть внутри установщика.
- `build-iso.sh` сохраняет оригинальные параметры El Torito (`xorriso -report_el_torito as_mkisofs`), поэтому ISO загружается и в UEFI, и в Legacy BIOS режимах.
