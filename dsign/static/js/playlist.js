import { t, getUiLang, applyI18n } from './i18n.js';
import { AddToPlaylistModal } from './add-to-playlist-modal.js?v=20261217';
import { audioFormatLabel } from './media-tile-ui.js?v=20261217';

const AUDIO_EXTENSIONS = ['mp3', 'wav', 'ogg', 'oga', 'flac', 'm4a', 'aac', 'opus'];

function fileExtLower(filename) {
    const fn = String(filename || '').toLowerCase();
    return fn.includes('.') ? fn.split('.').pop() : '';
}

function isPlaylistAudioFile(file) {
    if (file?.is_audio) return true;
    return AUDIO_EXTENSIONS.includes(fileExtLower(file?.filename));
}

function isPlaylistVideoFile(file) {
    if (file?.is_video) return true;
    if (file?.is_external) return true;
    const fn = String(file?.filename || '');
    if (fn.startsWith('ext-')) return true;
    return ['mp4', 'avi', 'mov', 'mkv', 'webm', 'm4v'].includes(fileExtLower(fn));
}

function isPlaylistTimedMedia(file) {
    return isPlaylistVideoFile(file) || isPlaylistAudioFile(file);
}

// Кэш для превью медиафайлов
const previewCache = new Map();

// Утилитные функции
function getPlaylistId() {
    const params = new URLSearchParams(window.location.search);
    let id = params.get('id') || window.location.pathname.split('/').pop();
    return id && !isNaN(id) ? id : null;
}

function getCSRFToken() {
    return document.querySelector('meta[name="csrf-token"]')?.content || '';
}

function toggleButtonState(button, isLoading) {
    if (!button) return;
    button.disabled = isLoading;
    const lang = getUiLang();
    if (isLoading) {
        button.innerHTML = `⏳ <span class="save-playlist__label">${t('saving_ellipsis', lang)}</span>`;
    } else {
        button.innerHTML = `💾 <span class="save-playlist__label" data-i18n="btn_save_playlist">${t('btn_save_playlist', lang)}</span>`;
    }
}

// UI компонент для уведомлений
class PlaylistUI {
    constructor() {
        this.setupStyles();
    }

    setupStyles() {
        const style = document.createElement('style');
        style.textContent = `
            @keyframes slideIn {
                from { transform: translateX(100%); opacity: 0; }
                to { transform: translateX(0); opacity: 1; }
            }
            @keyframes fadeOut {
                to { opacity: 0; transform: translateX(100%); }
            }
        `;
        document.head.appendChild(style);
    }

    showAlert(message, type = 'info', duration = 5000) {
        // Создаем контейнер для уведомлений, если его еще нет
        let alertsContainer = document.getElementById('alerts-container');
        if (!alertsContainer) {
            alertsContainer = document.createElement('div');
            alertsContainer.id = 'alerts-container';
            alertsContainer.style.position = 'fixed';
            alertsContainer.style.top = '20px';
            alertsContainer.style.right = '20px';
            alertsContainer.style.zIndex = '10000';
            alertsContainer.style.maxWidth = '350px';
            alertsContainer.style.width = '100%';
            document.body.appendChild(alertsContainer);
        }

        // Создаем элемент уведомления
        const alertDiv = document.createElement('div');
        alertDiv.className = `alert alert-${type}`;
        alertDiv.style.cssText = `
            padding: 15px;
            margin-bottom: 15px;
            border-radius: 8px;
            background: ${this.getAlertColor(type)};
            color: white;
            box-shadow: 0 4px 12px rgba(0,0,0,0.15);
            animation: slideIn 0.3s ease-out forwards;
            display: flex;
            align-items: center;
            justify-content: space-between;
        `;

        // Добавляем иконку в зависимости от типа
        const icons = {
            success: '✓',
            error: '×',
            warning: '!',
            info: 'i'
        };

        const lang = getUiLang();
        const title =
            type === 'error' ? t('alert_error', lang) :
            type === 'success' ? t('alert_success', lang) :
            type === 'warning' ? t('alert_warning', lang) :
            t('alert_info', lang);

        alertDiv.innerHTML = `
            <div style="display: flex; align-items: center; gap: 10px;">
                <span aria-hidden="true" style="font-size: 1.35rem; line-height: 1;">${icons[type] || 'i'}</span>
                <div>
                    <div style="font-weight: bold; margin-bottom: 5px;">${title}</div>
                    <div>${message}</div>
                </div>
            </div>
            <button class="alert-close-btn" style="background: none; border: none; color: white; cursor: pointer;">
                <span aria-hidden="true">×</span>
            </button>
        `;

        // Добавляем уведомление в контейнер
        alertsContainer.prepend(alertDiv);

        // Настраиваем закрытие по клику
        const closeBtn = alertDiv.querySelector('.alert-close-btn');
        closeBtn.addEventListener('click', () => {
            this.closeAlert(alertDiv);
        });

        // Автоматическое закрытие
        setTimeout(() => {
            this.closeAlert(alertDiv);
        }, duration);

        return {
            element: alertDiv,
            close: () => this.closeAlert(alertDiv)
        };
    }

    closeAlert(alertDiv) {
        if (alertDiv.parentNode) {
            alertDiv.style.animation = 'fadeOut 0.3s ease-in forwards';
            setTimeout(() => alertDiv.remove(), 300);
        }
    }

    getAlertColor(type) {
        const colors = {
            success: '#28a745',
            error: '#dc3545',
            warning: '#ffc107',
            info: '#17a2b8'
        };
        return colors[type] || colors.info;
    }
}

// Основной класс плейлиста
export class PlaylistManager {
    constructor() {
        if (window.App?.PlaylistManager) {
            return window.App.PlaylistManager;
        }
        this.playlistId = getPlaylistId();
        this.fileListEl = document.getElementById('file-list');
        this.saveBtn = document.getElementById('save-playlist');
        this.addMediaBtn = document.getElementById('add-media-modal-btn');
        this.exportBtn = document.getElementById('export-m3u');
        this.emptyMessage = document.getElementById('empty-playlist-message');
        this.ui = new PlaylistUI();
        this._thumbObserver = null;
        this._lastFiles = null;

        this.init();
    }

    init() {
        if (!this.fileListEl || !this.saveBtn) {
            console.error('Не найдены необходимые элементы DOM');
            return;
        }

        this.saveBtn.addEventListener('click', () => this.savePlaylist());

        if (this.addMediaBtn && this.playlistId) {
            this._addModal = new AddToPlaylistModal(this.playlistId, {
                getCSRFToken,
                onAppended: () => {
                    sessionStorage.removeItem(`playlist-editor-files-${this.playlistId}`);
                    this.loadMediaFiles();
                },
                showMessage: (msg, type = 'info') => this.ui.showAlert(msg, type),
            });
            this.addMediaBtn.addEventListener('click', async () => {
                try {
                    await this._addModal.open();
                } catch (err) {
                    console.error('Add-media modal failed:', err);
                    this.ui.showAlert(`Add-media error: ${err && err.message ? err.message : err}`, 'error');
                }
            });
        }

        // AirPlay/wincast mode: the settings panel opens from either toggle
        // button; the active receiver shows a compact card instead of fields.
        this.airplayToggleBtn = document.getElementById('airplay-toggle-btn');
        this.wincastToggleBtn = document.getElementById('wincast-toggle-btn');
        this.airplayPanel = document.getElementById('airplay-panel');
        this.airplayNameInput = document.getElementById('airplay-name');
        this.airplayPinInput = document.getElementById('airplay-pin');
        this.airplayApplyBtn = document.getElementById('airplay-apply-btn');
        this.airplayCancelBtn = document.getElementById('airplay-cancel-btn');
        this.airplayHero = document.getElementById('airplay-hero');
        this.airplayHeroImg = document.getElementById('airplay-hero-img');
        this.airplayHeroName = document.getElementById('airplay-hero-name');
        this.airplayHeroPin = document.getElementById('airplay-hero-pin');
        this.airplayEditBtn = document.getElementById('airplay-edit-btn');
        this._castMode = 'airplay';
        this.airplayToggleBtn?.addEventListener('click', () => this._toggleCast('airplay').catch(() => {}));
        this.wincastToggleBtn?.addEventListener('click', () => this._toggleCast('wincast').catch(() => {}));
        this.airplayApplyBtn?.addEventListener('click', () => this._applyAirplay().catch(() => {}));
        this.airplayCancelBtn?.addEventListener('click', () => this._cancelAirplaySetup());
        this.airplayEditBtn?.addEventListener('click', () => this._openAirplaySetup());
        this._loadAirplayMode().catch(() => {});

        if (this.exportBtn) {
            this.exportBtn.addEventListener('click', () => this.exportM3U());
        }
        
        this.loadMediaFiles();
        this.fileListEl.addEventListener('click', (e) => {
            const btn = e.target.closest('.pl-row-remove');
            if (!btn || !this.fileListEl.contains(btn)) return;
            e.preventDefault();
            const tr = btn.closest('tr');
            tr?.remove();
            this._onPlaylistOrderChanged();
        });
        this._bindRowReorder();

        document.addEventListener('dsign:language-changed', () => {
            applyI18n();
            if (this._lastFiles) {
                this.renderFileTable(this._lastFiles);
            }
        });
        
        if (window.App?.Sockets?.socket) {
            window.App.Sockets.socket.on('playlist_updated', (data) => {
                if (data.playlist_id == this.playlistId) {
                    sessionStorage.removeItem(`playlist-editor-files-${this.playlistId}`);
                    this.loadMediaFiles();
                    
                    if (data.m3u_generated) {
                        this.ui.showAlert('M3U файл был автоматически обновлен', 'info');
                    }
                }
            });
        }
    }

    _renumberPlaylistRows() {
        if (!this.fileListEl) return;
        this.fileListEl.querySelectorAll('tr').forEach((tr, i) => {
            const num = tr.querySelector('.playlist-col-num');
            if (num) num.textContent = String(i + 1);
        });
        if (!this.fileListEl.querySelector('tr')) {
            if (this.emptyMessage) this.emptyMessage.style.display = 'block';
        } else if (this.emptyMessage) {
            this.emptyMessage.style.display = 'none';
        }
    }

    _onPlaylistOrderChanged() {
        this._renumberPlaylistRows();
        sessionStorage.removeItem(`playlist-editor-files-${this.playlistId}`);
    }

    _clearRowDropIndicators() {
        if (!this.fileListEl) return;
        this.fileListEl.querySelectorAll('tr').forEach((tr) => {
            tr.classList.remove('is-dragging', 'is-drop-before', 'is-drop-after');
        });
    }

    _markDropTarget(targetRow, clientY) {
        this._clearRowDropIndicators();
        if (this._dragRow) this._dragRow.classList.add('is-dragging');
        if (!targetRow || targetRow === this._dragRow) {
            this._dropTargetRow = null;
            this._dropAfter = false;
            return;
        }
        const rect = targetRow.getBoundingClientRect();
        this._dropAfter = clientY > rect.top + rect.height / 2;
        targetRow.classList.add(this._dropAfter ? 'is-drop-after' : 'is-drop-before');
        this._dropTargetRow = targetRow;
    }

    _commitRowDrop() {
        const row = this._dragRow;
        const target = this._dropTargetRow;
        if (row && target && row !== target) {
            if (this._dropAfter) target.after(row);
            else target.before(row);
            this._onPlaylistOrderChanged();
        }
        this._dragRow = null;
        this._dropTargetRow = null;
        this._dropAfter = false;
        this._clearRowDropIndicators();
    }

    _createDragHandle(row) {
        const lang = getUiLang();
        const td = document.createElement('td');
        td.className = 'playlist-col-drag';
        const handle = document.createElement('button');
        handle.type = 'button';
        handle.className = 'pl-row-drag';
        handle.draggable = true;
        const label = t('pl_drag_handle', lang);
        handle.title = label;
        handle.setAttribute('aria-label', label);
        handle.innerHTML = '<svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true" focusable="false"><path fill="currentColor" d="M9 5h2v2H9V5zm4 0h2v2h-2V5zM9 11h2v2H9v-2zm4 0h2v2h-2v-2zM9 17h2v2H9v-2zm4 0h2v2h-2v-2z"/></svg>';

        handle.addEventListener('dragstart', (e) => {
            this._dragRow = row;
            this._dropTargetRow = null;
            row.classList.add('is-dragging');
            e.dataTransfer.effectAllowed = 'move';
            e.dataTransfer.setData('text/plain', row.dataset.filename || '');
        });
        handle.addEventListener('dragend', () => {
            this._dragRow = null;
            this._dropTargetRow = null;
            this._clearRowDropIndicators();
        });
        handle.addEventListener('keydown', (e) => {
            if (e.key !== 'ArrowUp' && e.key !== 'ArrowDown') return;
            e.preventDefault();
            if (e.key === 'ArrowUp' && row.previousElementSibling) {
                row.parentElement.insertBefore(row, row.previousElementSibling);
                this._onPlaylistOrderChanged();
                handle.focus();
            } else if (e.key === 'ArrowDown' && row.nextElementSibling) {
                row.parentElement.insertBefore(row.nextElementSibling, row);
                this._onPlaylistOrderChanged();
                handle.focus();
            }
        });

        handle.addEventListener('touchstart', (e) => {
            const pt = e.touches[0];
            this._dragRow = row;
            this._dropTargetRow = null;
            this._touchDragActive = false;
            this._touchStartY = pt.clientY;
            row.classList.add('is-dragging');
        }, { passive: true });

        handle.addEventListener('touchmove', (e) => {
            if (this._dragRow !== row) return;
            e.preventDefault();
            this._touchDragActive = true;
            const pt = e.touches[0];
            const under = document.elementFromPoint(pt.clientX, pt.clientY);
            const targetRow = under?.closest?.('tr');
            this._markDropTarget(targetRow && this.fileListEl.contains(targetRow) ? targetRow : null, pt.clientY);
            if (pt.clientY < 90) window.scrollBy(0, -12);
            else if (pt.clientY > window.innerHeight - 90) window.scrollBy(0, 12);
        }, { passive: false });

        const finishTouch = () => {
            if (this._dragRow !== row) return;
            if (this._touchDragActive) this._commitRowDrop();
            else {
                this._dragRow = null;
                this._dropTargetRow = null;
                this._clearRowDropIndicators();
            }
            this._touchDragActive = false;
        };
        handle.addEventListener('touchend', finishTouch);
        handle.addEventListener('touchcancel', finishTouch);

        td.appendChild(handle);
        return td;
    }

    _bindRowReorder() {
        this.fileListEl.addEventListener('dragover', (e) => {
            if (!this._dragRow) return;
            e.preventDefault();
            e.dataTransfer.dropEffect = 'move';
            const targetRow = e.target.closest('tr');
            this._markDropTarget(targetRow && this.fileListEl.contains(targetRow) ? targetRow : null, e.clientY);
        });
        this.fileListEl.addEventListener('drop', (e) => {
            if (!this._dragRow) return;
            e.preventDefault();
            this._commitRowDrop();
        });
    }

    // Загрузка медиафайлов с кэшированием
    async loadMediaFiles() {
        if (!this.playlistId) {
            this.ui.showAlert('Неверный ID плейлиста', 'error');
            return;
        }

        try {
            const cacheKey = `playlist-editor-files-${this.playlistId}`;
            const cachedData = sessionStorage.getItem(cacheKey);

            if (cachedData) {
                const cache = JSON.parse(cachedData);
                if (Date.now() - cache.timestamp < 60000) {
                    this.renderFileTable(cache.data.files);
                    return;
                }
            }

            const itemsRes = await fetch(`/api/playlists/${this.playlistId}/items`, {
                headers: { 'Accept': 'application/json' },
                credentials: 'include'
            });

            if (!itemsRes.ok) throw new Error(`Ошибка списка плейлиста: ${itemsRes.status}`);

            const itemsData = await itemsRes.json();
            if (!itemsData?.success) throw new Error(itemsData?.error || 'Неверный ответ items');

            const list = (itemsData.items || []).slice().sort((a, b) => (a.order || 0) - (b.order || 0));
            const files = list.map((it) => ({
                filename: it.file_name,
                title: it.title || it.file_name,
                is_web: Boolean(it.is_web),
                duration: it.duration,
                muted: Boolean(it.muted),
                pdf_mode: it.pdf_mode || null,
                pdf_interval: it.pdf_interval || null,
                is_pdf: Boolean(it.is_pdf),
                is_video: Boolean(it.is_video),
                is_audio: Boolean(it.is_audio),
                is_external: Boolean(it.is_external),
            }));

            sessionStorage.setItem(cacheKey, JSON.stringify({
                timestamp: Date.now(),
                data: { files }
            }));
            this.renderFileTable(files);
        } catch (error) {
            console.error('Ошибка загрузки файлов:', error);
            this.ui.showAlert(`Не удалось загрузить медиафайлы: ${error.message}`, 'error');
        }
    }

    // Предпросмотр изображений
    _getPreviewUrl(file) {
        if (isPlaylistAudioFile(file)) {
            return '/static/images/placeholder.jpg';
        }
        return `/api/media/thumbnail/${encodeURIComponent(file.filename)}`;
    }

    _ensureThumbObserver() {
        if (this._thumbObserver) return;

        // Lazy-load thumbnails only when they become visible.
        this._thumbObserver = new IntersectionObserver((entries) => {
            for (const entry of entries) {
                if (!entry.isIntersecting) continue;
                const img = entry.target;
                const src = img.dataset.src;
                if (src && img.src !== src) {
                    img.src = src;
                }
                this._thumbObserver.unobserve(img);
            }
        }, { root: null, rootMargin: '300px 0px', threshold: 0.01 });
    }

    // Рендеринг таблицы файлов
    renderFileTable(files) {
        if (!this.fileListEl) return;
        this._lastFiles = files;

        if (!files || files.length === 0) {
            this.fileListEl.innerHTML = '';
            if (this.emptyMessage && !this._airplayActive && !this._airplaySetupOpen) {
                this.emptyMessage.style.display = 'block';
            }
            this._applyAirplayView();
            return;
        }

        if (this.emptyMessage) this.emptyMessage.style.display = 'none';
        this.fileListEl.innerHTML = '';
        this._ensureThumbObserver();
        const lang = getUiLang();

        files.forEach((file, index) => {
            const row = document.createElement('tr');
            row.dataset.filename = file.filename;

            const isVideo = isPlaylistVideoFile(file);
            const isAudio = isPlaylistAudioFile(file);
            const isTimed = isVideo || isAudio;
            const isPdf = !isTimed && Boolean(
                file.is_pdf || String(file.filename || '').toLower().endsWith('.pdf')
            );
            row.dataset.isVideo = isVideo ? 'true' : 'false';
            row.dataset.isAudio = isAudio ? 'true' : 'false';
            row.dataset.isPdf = isPdf ? 'true' : 'false';

            const numTd = document.createElement('td');
            numTd.className = 'playlist-col-num';
            numTd.textContent = String(index + 1);

            const rmTd = document.createElement('td');
            rmTd.className = 'playlist-col-remove';
            const rmBtn = document.createElement('button');
            rmBtn.type = 'button';
            rmBtn.className = 'pl-row-remove btn secondary';
            rmBtn.setAttribute('aria-label', t('pl_row_remove_aria', lang));
            rmBtn.innerHTML = '<span aria-hidden="true">×</span>';
            rmTd.appendChild(rmBtn);

            const prevTd = document.createElement('td');
            prevTd.className = 'playlist-col-preview';
            const wrap = document.createElement('div');
            wrap.className = 'playlist-thumb-wrap';

            let img = null;
            let previewUrl = '';
            if (isAudio) {
                wrap.classList.add('playlist-thumb-wrap--audio');
                const glyph = document.createElement('span');
                glyph.className = 'playlist-audio-glyph';
                glyph.setAttribute('aria-hidden', 'true');
                glyph.textContent = '♪';
                wrap.appendChild(glyph);
                const fmt = document.createElement('span');
                fmt.className = 'playlist-audio-format';
                fmt.textContent = audioFormatLabel(file.filename);
                wrap.appendChild(fmt);
            } else {
                img = document.createElement('img');
                img.src = '/static/images/default-preview.jpg';
                img.alt = 'Preview';
                img.className = `playlist-thumb-img${isVideo ? ' playlist-thumb-img--video' : ''}`;
                img.dataset.filename = file.filename;
                img.loading = 'lazy';
                img.decoding = 'async';

                previewUrl = this._getPreviewUrl(file);
                img.dataset.src = previewUrl;
                img.dataset.thumbRetries = '0';
                img.onerror = function () {
                    const maxRetries = 6;
                    const cur = parseInt(this.dataset.thumbRetries || '0', 10) || 0;
                    if (cur >= maxRetries) {
                        this.src = '/static/images/default-preview.jpg';
                        return;
                    }
                    this.dataset.thumbRetries = String(cur + 1);
                    const delay = Math.min(15000, Math.round(800 * Math.pow(2, cur)));
                    this.src = '/static/images/default-preview.jpg';
                    setTimeout(() => {
                        const base = this.dataset.src || '';
                        if (!base) return;
                        const joiner = base.includes('?') ? '&' : '?';
                        this.src = `${base}${joiner}r=${Date.now()}`;
                    }, delay);
                };

                wrap.appendChild(img);
            }
            prevTd.appendChild(wrap);

            const nameTd = document.createElement('td');
            nameTd.className = 'playlist-col-name';
            nameTd.textContent = file.title || file.filename;
            nameTd.title = file.title || file.filename;

            const muteTd = document.createElement('td');
            muteTd.className = 'playlist-col-mute';
            const muteLabel = document.createElement('span');
            muteLabel.className = 'pl-ctl-label';
            muteLabel.dataset.i18n = 'pl_col_mute';
            muteLabel.textContent = t('pl_col_mute', lang);
            muteTd.appendChild(muteLabel);
            if (isTimed) {
                const mc = document.createElement('input');
                mc.type = 'checkbox';
                mc.className = 'mute-checkbox';
                mc.dataset.filename = file.filename;
                if (file.muted) mc.checked = true;
                muteTd.appendChild(mc);
            } else {
                const span = document.createElement('span');
                span.className = 'playlist-video-hint';
                span.textContent = '—';
                muteTd.appendChild(span);
            }

            row.appendChild(this._createDragHandle(row));
            row.appendChild(numTd);
            row.appendChild(rmTd);
            row.appendChild(prevTd);
            row.appendChild(nameTd);
            row.appendChild(muteTd);

            const durTd = document.createElement('td');
            durTd.className = 'playlist-col-duration';
            const durCtl = document.createElement('div');
            durCtl.className = 'pl-dur-ctl';
            const durLabel = document.createElement('span');
            durLabel.className = 'pl-ctl-label';
            durLabel.dataset.i18n = 'pl_col_duration';
            durLabel.textContent = t('pl_col_duration', lang);
            durCtl.appendChild(durLabel);
            const durLabelShort = document.createElement('span');
            durLabelShort.className = 'pl-ctl-label pl-ctl-label--short';
            durLabelShort.dataset.i18n = 'pl_col_sec';
            durLabelShort.textContent = t('pl_col_sec', lang);
            durCtl.appendChild(durLabelShort);
            const videoFullLabel = t('pl_video_full', lang);
            const imageSeconds = (() => {
                const d = file.duration;
                if (d != null && d !== '') {
                    const n = parseInt(String(d), 10);
                    if (Number.isFinite(n) && n >= 1) return n;
                }
                return 10;
            })();
            if (isTimed) {
                const span = document.createElement('span');
                span.className = 'playlist-video-hint';
                span.textContent = videoFullLabel;
                durCtl.appendChild(span);
            } else {
                if (isPdf) {
                    // Mode lives in the duration cell next to the interval —
                    // the old standalone PDF column was dropped as redundant.
                    const sel = document.createElement('select');
                    sel.className = 'pdf-mode-select';
                    sel.dataset.filename = file.filename;
                    const modeClick = document.createElement('option');
                    modeClick.value = 'click';
                    modeClick.dataset.i18n = 'pl_pdf_click_short';
                    modeClick.textContent = t('pl_pdf_click_short', lang);
                    const modeAuto = document.createElement('option');
                    modeAuto.value = 'auto';
                    modeAuto.dataset.i18n = 'pl_pdf_auto_short';
                    modeAuto.textContent = t('pl_pdf_auto_short', lang);
                    sel.appendChild(modeClick);
                    sel.appendChild(modeAuto);
                    sel.value = (file.pdf_mode === 'auto') ? 'auto' : 'click';
                    // The interval input is only editable in auto mode.
                    sel.addEventListener('change', () => {
                        const inp = row.querySelector('.duration-input');
                        if (inp) inp.disabled = sel.value !== 'auto';
                    });
                    durCtl.appendChild(sel);
                }
                const inp = document.createElement('input');
                inp.type = 'number';
                inp.className = 'duration-input';
                inp.dataset.filename = file.filename;
                inp.value = String(imageSeconds);
                inp.min = '1';
                if (isPdf) {
                    inp.value = String(Math.max(2, parseInt(String(file.pdf_interval || 15), 10) || 15));
                    inp.min = '2';
                    inp.title = t('pl_pdf_interval_hint', lang);
                    inp.disabled = (file.pdf_mode !== 'auto');
                }
                durCtl.appendChild(inp);
            }
            durTd.appendChild(durCtl);
            row.appendChild(durTd);
            this.fileListEl.appendChild(row);

            if (img) {
                if (index < 24) {
                    img.src = previewUrl;
                } else if (this._thumbObserver) {
                    this._thumbObserver.observe(img);
                } else {
                    img.src = previewUrl;
                }
            }
        });
    }

    async _loadAirplayMode() {
        if (!this.playlistId || !this.airplayPanel) return;
        try {
            const res = await fetch(`/api/playlists/${this.playlistId}/airplay`, {
                headers: { Accept: 'application/json' },
                credentials: 'include',
            });
            const data = await res.json().catch(() => ({}));
            if (!data.success) return;
            this._airplayKind = data.kind === 'wincast' ? 'wincast' : (data.kind === 'airplay' ? 'airplay' : 'media');
            this._airplayActive = this._airplayKind !== 'media';
            this._airplaySetupOpen = false;
            this._airplayName = (data.airplay_name || '').trim();
            this._airplayPin = (data.airplay_pin || '').trim();
            this._airplayLabel = (data.player_label || '').trim();
            if (this.airplayNameInput) {
                this.airplayNameInput.value = this._airplayName || this._airplayLabel || '';
            }
            if (this.airplayPinInput) {
                this.airplayPinInput.value = this._airplayPin;
            }
            this._applyAirplayView();
        } catch (e) { /* keep the media view */ }
    }

    _applyAirplayView() {
        const lang = getUiLang();
        const active = this._airplayActive === true;
        const setup = this._airplaySetupOpen === true;
        const kind = this._airplayKind === 'wincast' ? 'wincast' : 'airplay';
        if (this.airplayPanel) {
            this.airplayPanel.hidden = !setup;
            this.airplayPanel.style.display = setup ? '' : 'none';
        }
        const showHero = active || setup;
        if (this.airplayHero) {
            this.airplayHero.hidden = !showHero;
            this.airplayHero.style.display = showHero ? '' : 'none';
        }
        if (this.airplayHeroImg) {
            this.airplayHeroImg.src = kind === 'wincast'
                ? '/static/images/wincast-preview.svg?v=3'
                : '/static/images/airplay-preview.svg?v=3';
        }
        if (this.airplayHeroName) {
            this.airplayHeroName.textContent = (this.airplayNameInput?.value || '').trim() || this._airplayLabel || '—';
        }
        if (this.airplayHeroPin) {
            this.airplayHeroPin.textContent = (this.airplayPinInput?.value || '').trim() || '—';
        }
        if (this.airplayApplyBtn) {
            this.airplayApplyBtn.textContent = active ? t('airplay_save', lang) : t('airplay_enable', lang);
        }
        const tableScroll = document.querySelector('.playlist-table-scroll');
        const hideTable = active || setup;
        if (tableScroll) tableScroll.style.display = hideTable ? 'none' : '';
        if (this.addMediaBtn) this.addMediaBtn.style.display = hideTable ? 'none' : '';
        const empty = document.getElementById('empty-playlist-message');
        if (empty) empty.style.display = hideTable ? 'none' : '';
        if (this.airplayToggleBtn) {
            this.airplayToggleBtn.classList.toggle('is-active', kind === 'airplay' && !setup);
        }
        if (this.wincastToggleBtn) {
            this.wincastToggleBtn.classList.toggle('is-active', kind === 'wincast' && !setup);
        }
    }

    _openAirplaySetup(mode) {
        this._castMode = mode === 'wincast' ? 'wincast' : 'airplay';
        if (this.airplayNameInput && !this.airplayNameInput.value) {
            this.airplayNameInput.value = this._airplayName || this._airplayLabel || '';
        }
        if (this.airplayPinInput && !this.airplayPinInput.value) {
            this.airplayPinInput.value = this._airplayPin || '';
        }
        this._airplaySetupOpen = true;
        this._applyAirplayView();
        this.airplayNameInput?.focus();
    }

    _cancelAirplaySetup() {
        if (this.airplayNameInput) this.airplayNameInput.value = this._airplayName || this._airplayLabel || '';
        if (this.airplayPinInput) this.airplayPinInput.value = this._airplayPin || '';
        this._airplaySetupOpen = false;
        this._applyAirplayView();
    }

    async _toggleCast(mode) {
        if (this._airplaySetupOpen) {
            this._cancelAirplaySetup();
            return;
        }
        const kind = this._airplayKind === 'wincast' ? 'wincast' : 'airplay';
        if (this._airplayActive !== true || kind !== mode) {
            this._openAirplaySetup(mode);
            return;
        }
        const lang = getUiLang();
        const res = await fetch(`/api/playlists/${this.playlistId}/${mode}`, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-CSRFToken': getCSRFToken(),
            },
            credentials: 'include',
            body: JSON.stringify({ enabled: false }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data.success) {
            this.ui.showAlert(data.error || 'Cast update failed', 'error');
            return;
        }
        this._airplayActive = false;
        this._airplayKind = 'media';
        this._airplaySetupOpen = false;
        this._applyAirplayView();
        this.ui.showAlert(t(mode === 'wincast' ? 'wincast_disabled' : 'airplay_disabled', lang), 'success');
    }

    async _applyAirplay() {
        const lang = getUiLang();
        const mode = this._castMode === 'wincast' ? 'wincast' : 'airplay';
        const payload = {
            enabled: true,
            airplay_name: (this.airplayNameInput?.value || '').trim(),
            airplay_pin: (this.airplayPinInput?.value || '').trim(),
        };
        if (!/^\d{4}$/.test(payload.airplay_pin)) {
            this.ui.showAlert(t('airplay_pin_invalid', lang), 'error');
            this.airplayPinInput?.focus();
            return;
        }
        // uxplay cannot advertise non-ASCII names; wincast renders the name
        // on our own stub, so any text is fine there.
        if (mode === 'airplay' && !/^[A-Za-z0-9][A-Za-z0-9 _\-]{0,119}$/.test(payload.airplay_name)) {
            this.ui.showAlert(t('airplay_name_invalid', lang), 'error');
            this.airplayNameInput?.focus();
            return;
        }
        const res = await fetch(`/api/playlists/${this.playlistId}/${mode}`, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-CSRFToken': getCSRFToken(),
            },
            credentials: 'include',
            body: JSON.stringify(payload),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data.success) {
            this.ui.showAlert(data.error || 'Cast update failed', 'error');
            return;
        }
        this._airplayActive = true;
        this._airplayKind = mode;
        this._airplaySetupOpen = false;
        this._airplayName = payload.airplay_name;
        this._airplayPin = payload.airplay_pin;
        this._applyAirplayView();
        this.ui.showAlert(t(mode === 'wincast' ? 'wincast_enabled' : 'airplay_enabled', lang), 'success');
    }

    // Сохранение плейлиста с генерацией M3U
    async savePlaylist() {
        if (!this.playlistId) {
            this.ui.showAlert('Неверный ID плейлиста', 'error');
            return;
        }

        if (this._airplayActive === true) {
            const lang = getUiLang();
            const mode = this._airplayKind === 'wincast' ? 'wincast' : 'airplay';
            const payload = {
                enabled: true,
                airplay_name: (this.airplayNameInput?.value || '').trim(),
                airplay_pin: (this.airplayPinInput?.value || '').trim(),
            };
            if (!/^\d{4}$/.test(payload.airplay_pin)) {
                this.ui.showAlert(t('airplay_pin_invalid', lang), 'error');
                this.airplayPinInput?.focus();
                return;
            }
            toggleButtonState(this.saveBtn, true);
            try {
                const res = await fetch(`/api/playlists/${this.playlistId}/${mode}`, {
                    method: 'POST',
                    headers: {
                        'Content-Type': 'application/json',
                        'X-CSRFToken': getCSRFToken(),
                    },
                    credentials: 'include',
                    body: JSON.stringify(payload),
                });
                const data = await res.json().catch(() => ({}));
                if (!res.ok || !data.success) {
                    throw new Error(data.error || 'Cast update failed');
                }
                this.ui.showAlert(t(mode === 'wincast' ? 'wincast_enabled' : 'airplay_enabled', lang), 'success');
            } catch (error) {
                this.ui.showAlert(error.message || 'Ошибка сохранения', 'error');
            } finally {
                toggleButtonState(this.saveBtn, false);
            }
            return;
        }

        toggleButtonState(this.saveBtn, true);

        try {
            const rows = Array.from(document.querySelectorAll('#file-list tr'));
            const selectedFiles = [];
            let hasErrors = false;
            let selectedOrder = 0;
            const lang = getUiLang();

            for (const [index, row] of rows.entries()) {
                try {
                    const filename = row.dataset.filename;
                    if (!filename || typeof filename !== 'string') {
                        throw new Error(`Некорректное имя файла в строке ${index + 1}`);
                    }

                    const lower = String(filename || '').toLowerCase();
                    const isExternal = lower.startsWith('ext-');
                    const fileExt = lower.includes('.') ? lower.split('.').pop() : '';
                    const isVideo =
                        row.dataset.isVideo === 'true' ||
                        isExternal ||
                        ['mp4', 'avi', 'mov', 'mkv', 'webm', 'm4v'].includes(fileExt);
                    const isAudio =
                        row.dataset.isAudio === 'true' ||
                        AUDIO_EXTENSIONS.includes(fileExt);
                    const isTimed = isVideo || isAudio;

                    let duration = 10;
                    if (!isTimed) {
                        const durationInput = row.querySelector('.duration-input');
                        duration = Math.max(1, parseInt(durationInput?.value || 10));
                        
                        if (isNaN(duration)) {
                            throw new Error(`Некорректная длительность для файла ${filename}`);
                        }
                    }

                    const isPdf = row.dataset.isPdf === 'true';

                    selectedFiles.push({
                        file_name: filename,
                        duration: isTimed ? 0 : duration,
                        muted: isTimed ? Boolean(row.querySelector('.mute-checkbox')?.checked) : false,
                        pdf_mode: isPdf ? (row.querySelector('.pdf-mode-select')?.value || 'click') : null,
                        pdf_interval: isPdf
                            ? Math.max(2, parseInt(row.querySelector('.duration-input')?.value || '15', 10) || 15)
                            : null,
                        order: (selectedOrder += 1)
                    });

                } catch (error) {
                    console.error(`Ошибка обработки файла: ${error.message}`);
                    this.ui.showAlert(error.message, 'warning');
                    hasErrors = true;
                }
            }

            if (hasErrors) {
                throw new Error('Обнаружены ошибки в данных файлов');
            }

            const response = await fetch(`/api/playlists/${this.playlistId}/files`, {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': getCSRFToken()
                },
                body: JSON.stringify({
                    files: selectedFiles,
                    meta: {
                        generate_m3u: true
                    }
                })
            });

            const result = await response.json();
            
            if (!response.ok || !result.success) {
                const errorMsg = result.error || `HTTP error ${response.status}`;
                
                if (errorMsg.includes('file_name') || errorMsg.includes('invalid')) {
                    throw new Error('Ошибка данных. Пожалуйста, обновите страницу и попробуйте снова.');
                }
                throw new Error(errorMsg);
            }

            this.ui.showAlert(
                selectedFiles.length ? t('playlist_save_success', lang) : t('playlist_save_cleared', lang),
                'success'
            );
            sessionStorage.removeItem(`playlist-editor-files-${this.playlistId}`);

            if (window.App?.Sockets) {
                window.App.Sockets.emit('playlist_updated', {
                    playlist_id: this.playlistId,
                    updated_files: selectedFiles.length,
                    m3u_generated: true
                });
            }

            setTimeout(() => {
                window.location.href = '/';
            }, 400);

        } catch (error) {
            console.error('Ошибка сохранения:', error);
            
            let errorMessage = error.message;
            if (error.message.includes('недостаточно места')) {
                errorMessage = 'Недостаточно места на сервере';
            } else if (error.message.includes('validation')) {
                errorMessage = 'Ошибка валидации данных';
            }
            
            this.ui.showAlert(errorMessage || 'Не удалось сохранить плейлист', 'error');

        } finally {
            toggleButtonState(this.saveBtn, false);
        }
    }

    // Экспорт M3U
    async exportM3U() {
        if (!this.playlistId) return;
        
        try {
            const response = await fetch(`/api/playlists/${this.playlistId}/export-m3u`, {
                method: 'POST',
                headers: {
                    'X-CSRFToken': getCSRFToken()
                }
            });
            
            const result = await response.json();
            
            if (result.success) {
                this.ui.showAlert(`M3U файл успешно экспортирован: ${result.filename}`, 'success');
            } else {
                throw new Error(result.error || 'Ошибка экспорта');
            }
        } catch (error) {
            console.error('Ошибка экспорта:', error);
            this.ui.showAlert(error.message || 'Не удалось экспортировать M3U', 'error');
        }
    }
}

// Инициализация при загрузке DOM
document.addEventListener('DOMContentLoaded', () => {
    window.App = window.App || {};
    if (window.App.PlaylistManager) return;
    const playlistManager = new PlaylistManager();
    
    // Для обратной совместимости
    window.App.PlaylistManager = playlistManager;
}, { once: true });

export default PlaylistManager;