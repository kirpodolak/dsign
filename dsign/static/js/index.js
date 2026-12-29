import { showAlert, showError, showSuccess } from './utils/alerts.js';
import { toggleButtonState } from './utils/helpers.js';
import { fetchAPI, getCSRFToken } from './utils/api.js';
import { t, getUiLang } from './i18n.js?v=20261221a';
import { initSchedule, showScheduleView, hideScheduleView, refreshScheduleIfVisible } from './schedule.js?v=20261221a';
import { createPlaylistOverridesController, fetchPlaylistOverrides } from './playlist-overrides.js?v=20261221a';

function setBtnIconText(btn, text) {
    if (!btn) return;
    let el = btn.querySelector('.btn-icon');
    if (!el) {
        el = document.createElement('span');
        el.className = 'btn-icon';
        el.setAttribute('aria-hidden', 'true');
        btn.prepend(el);
    }
    el.textContent = String(text || '');
}

// Application configuration
const CONFIG = {
    api: {
        baseUrl: '',
        endpoints: {
            settings: '/api/settings/current',
            playlists: '/api/playlists',
            playback: '/api/playback',
            scheduleWeek: '/api/schedule/week',
            returnToSchedule: '/api/playback/return-to-schedule',
            systemStatus: '/api/system/status',
            networkStatus: '/api/system/network/status',
            uploadLogo: '/api/media/upload_logo',
            media: '/api/media/files',
            mediaUpload: '/api/media/upload',
            serveMedia: '/api/media',
            previewImage: '/api/media/mpv_screenshot'
        },
        headers: {
            'Accept': 'application/json',
            'X-CSRFToken': document.querySelector('meta[name="csrf-token"]')?.content ||
                          document.cookie.match(/csrf_token=([^;]+)/)?.[1] || ''
        }
    },
    selectors: {
        playlistCards: '#playlist-cards',
        createPlaylistBtn: '#create-playlist-btn',
        modal: '#create-playlist-modal',
        modalClose: '.modal .close',
        playlistForm: '#create-playlist-form',
        statusIndicator: '#playlist-status',
        logoReplaceBtn: '#idle-logo-trigger',
        logoForm: '#logo-upload-form',
        settingsPanel: '#settings-container',
        logoImage: '#idle-logo',
        previewImage: '#mpv-preview-image',
        mpvPreviewPlaceholder: '#mpv-preview-placeholder',
        nowScreenTitle: '#now-screen-title',
        currentSettings: '#current-settings',
        loadingIndicator: '#loading-indicator',
        logoFileInput: '#logo-upload',
        refreshPreviewBtn: '#refresh-mpv-preview',
        mpvLastUpdate: '#mpv-last-update',
        viewTabs: '.home-view-tab',
        viewPlaylists: '#view-playlists',
        viewSchedule: '#view-schedule',
        playbackSourceBadge: '#playback-source-badge',
        playbackSourceLabel: '#playback-source-label',
        returnToScheduleBtn: '#return-to-schedule-btn',
    },
    defaultLogo: '/static/images/placeholder.jpg',
    defaultPreview: '/static/images/default-preview.jpg',
    // Polling cadence. Playing used 2s × 4 endpoints → noisy logs and IPC contention; 5s is enough for UI.
    refreshIntervalActiveMs: 5000,
    refreshIntervalIdleMs: 30000,
    // Refresh heavy /settings/current only occasionally during auto-poll (playback/system/network stay fresher).
    settingsPollEveryNTicks: 6,
    // When we have socket push, polling becomes a slow safety net only.
    refreshIntervalSocketFallbackMs: 60000,
    previewRefreshInterval: 15000,
    maxImageLoadAttempts: 3
};

// Initialize DOM elements
const elements = Object.fromEntries(
    Object.entries(CONFIG.selectors)
        .map(([key, selector]) => [key, document.querySelector(selector)])
);

function sortPlaylistsByOrder(playlists) {
    return [...(playlists || [])].sort((a, b) => {
        const ao = Number(a.sort_order ?? 0);
        const bo = Number(b.sort_order ?? 0);
        if (ao !== bo) return ao - bo;
        return Number(a.id) - Number(b.id);
    });
}

function playlistsFromDomOrder(orderIds, playlists) {
    const byId = new Map((playlists || []).map((p) => [Number(p.id), p]));
    return orderIds.map((id) => byId.get(id)).filter(Boolean);
}

// Application state
const state = {
    playlists: [],
    currentSettings: {},
    playbackStatus: null,
    refreshIntervalId: null,
    previewRefreshId: null,
    logoLoadAttempts: 0,
    previewLoadAttempts: 0,
    fallbackLogoUsed: false,
    fallbackPreviewUsed: false,
    isPreviewRefreshing: false,
    previewCaptureCooldownUntil: 0,
    sockets: null,
    usingSocketPush: false,
    refreshTimerId: null,
    refreshInFlight: false,
    refreshBackoffMs: 0,
    autoRefreshTickCount: 0,
    lastMpvPreviewRefreshAt: 0,
    mpvPreviewRequestId: 0,
    lastAppliedPlaybackKey: '',
    activeHomeView: 'playlists',
    playlistOverridesById: new Map(),
};

// API functions
const api = {
    async request(url, options = {}) {
        const { showLoading = true, ...fetchOptions } = options || {};
        try {
            // Avoid blocking UI for background polling / image refreshes.
            if (showLoading && elements.loadingIndicator) {
                elements.loadingIndicator.style.display = 'block';
            }

            const csrfToken = document.querySelector('meta[name="csrf-token"]')?.content || 
                            document.cookie.match(/csrf_token=([^;]+)/)?.[1] || 
                            '';

            const method = (fetchOptions.method || 'GET').toUpperCase();
            const mergedHeaders = {
                ...CONFIG.api.headers,
                'X-CSRFToken': csrfToken,
                ...(fetchOptions.headers || {})
            };
            if (['POST', 'PUT', 'PATCH', 'DELETE'].includes(method)) {
                if (!mergedHeaders['Content-Type'] && !mergedHeaders['content-type']) {
                    mergedHeaders['Content-Type'] = 'application/json';
                }
            } else {
                delete mergedHeaders['Content-Type'];
                delete mergedHeaders['content-type'];
            }

            const response = await fetch(`${CONFIG.api.baseUrl}${url}`, {
                ...fetchOptions,
                method,
                headers: mergedHeaders,
                credentials: 'include' // Ensure cookies are sent with requests
            });

            if (response.status === 401) {
                const path = window.location.pathname || '';
                if (!path.includes('/api/auth/login')) {
                    const next = encodeURIComponent(path + window.location.search);
                    window.location.href = `/api/auth/login?next=${next}`;
                }
                throw new Error('Authentication required');
            }

            if (!response.ok) {
                let errorDetails = '';
                try {
                    const errorResponse = await response.clone().json();
                    errorDetails = errorResponse.message || JSON.stringify(errorResponse);
                } catch (e) {
                    errorDetails = await response.text().catch(() => '');
                }
                
                const error = new Error(`HTTP error! status: ${response.status}. Details: ${errorDetails}`);
                error.status = response.status;
                error.details = errorDetails;
                throw error;
            }

            return await response.json();
        } catch (error) {
            console.error(`API request failed: ${url}`, error);
            throw error;
        } finally {
            if (showLoading && elements.loadingIndicator) {
                elements.loadingIndicator.style.display = 'none';
            }
        }
    },

    async getSettings() {
        const resp = await this.request(CONFIG.api.endpoints.settings);
        // API may return wrapper: { success, settings, profile }
        if (resp && typeof resp === 'object' && !Array.isArray(resp) && resp.settings) {
            return resp.settings;
        }
        return resp;
    },

    async getPlaylists() {
        const response = await this.request(CONFIG.api.endpoints.playlists);
        const playlists = Array.isArray(response) ? response : (response.playlists || []);
        // Ensure customer is always a string (even empty)
        return sortPlaylistsByOrder(playlists.map(playlist => ({
            ...playlist,
            customer: playlist.customer || ''
        })));
    },

    async reorderPlaylists(order) {
        return this.request(`${CONFIG.api.endpoints.playlists}/reorder`, {
            method: 'POST',
            body: JSON.stringify({ order })
        });
    },

    async createPlaylist(data) {
        const response = await this.request(CONFIG.api.endpoints.playlists, {
            method: 'POST',
            body: JSON.stringify({
                ...data,
                customer: data.customer || '' // Always send string
            })
        });
        return response;
    },

    async deletePlaylist(id) {
        return this.request(`${CONFIG.api.endpoints.playlists}/${id}`, {
            method: 'DELETE'
        });
    },

    async startPlayback(playlistId, resume = false) {
        return this.request(`${CONFIG.api.endpoints.playback}/play`, {
            method: 'POST',
            body: JSON.stringify({ playlist_id: playlistId, resume: Boolean(resume) })
        });
    },

    async pausePlayback() {
        return this.request(`${CONFIG.api.endpoints.playback}/pause`, {
            method: 'POST'
        });
    },

    async resumePlayback() {
        return this.request(`${CONFIG.api.endpoints.playback}/resume`, {
            method: 'POST'
        });
    },

    async getPauseState() {
        return this.request(`${CONFIG.api.endpoints.playback}/pause_state`, { showLoading: false });
    },

    async setSystemAudio(payload) {
        return this.request('/api/system/audio', {
            method: 'POST',
            body: JSON.stringify(payload || {}),
            showLoading: false,
        });
    },

    async seekPlayback(position) {
        return this.request(`${CONFIG.api.endpoints.playback}/seek`, {
            method: 'POST',
            body: JSON.stringify({ position }),
            showLoading: false,
        });
    },

    async stopPlayback() {
        return this.request(`${CONFIG.api.endpoints.playback}/stop`, {
            method: 'POST'
        });
    },

    async getPlaybackStatus() {
        return this.request(`${CONFIG.api.endpoints.playback}/status`, { showLoading: false });
    },

    async returnToSchedule() {
        return this.request(CONFIG.api.endpoints.returnToSchedule, { method: 'POST' });
    },

    async getSystemStatus() {
        return this.request(CONFIG.api.endpoints.systemStatus, { showLoading: false });
    },

    async getNetworkStatus() {
        return this.request(CONFIG.api.endpoints.networkStatus, { showLoading: false });
    },

    async uploadLogo(formData) {
        try {
            const csrfToken = document.querySelector('meta[name="csrf-token"]')?.content || 
                            document.cookie.match(/csrf_token=([^;]+)/)?.[1] || '';
            
            const response = await fetch(`${CONFIG.api.baseUrl}${CONFIG.api.endpoints.uploadLogo}`, {
                method: 'POST',
                headers: {
                    'X-CSRFToken': csrfToken
                },
                body: formData,
                credentials: 'include'
            });

            if (!response.ok) {
                let errorDetails = '';
                try {
                    const errorResponse = await response.clone().json();
                    errorDetails = errorResponse.message || JSON.stringify(errorResponse);
                } catch (e) {
                    errorDetails = await response.text().catch(() => '');
                }
                
                throw new Error(`Logo upload failed: ${errorDetails}`);
            }

            const result = await response.json();
            
            // Update application state
            state.fallbackLogoUsed = false;
            state.logoLoadAttempts = 0;
            
            return result;
        } catch (error) {
            console.error('Logo upload error:', error);
            showError(`Failed to upload logo: ${error.message}`);
            throw error;
        }
    },

    async uploadMediaFiles(formData) {
        try {
            const csrfToken = document.querySelector('meta[name="csrf-token"]')?.content || 
                            document.cookie.match(/csrf_token=([^;]+)/)?.[1] || 
                            '';
            
            const response = await fetch(`${CONFIG.api.baseUrl}${CONFIG.api.endpoints.mediaUpload}`, {
                method: 'POST',
                headers: {
                    'X-CSRFToken': csrfToken
                },
                body: formData,
                credentials: 'include'
            });

            if (!response.ok) {
                let errorDetails = '';
                try {
                    const errorResponse = await response.clone().json();
                    errorDetails = errorResponse.message || JSON.stringify(errorResponse);
                } catch (e) {
                    errorDetails = await response.text().catch(() => '');
                }
                throw new Error(`Media upload failed: ${errorDetails}`);
            }

            return await response.json();
        } catch (error) {
            console.error('Media upload error:', error);
            throw error;
        }
    },

    async refreshPreview() {
        try {
            state.isPreviewRefreshing = true;
            const result = await this.request(`${CONFIG.api.endpoints.previewImage}/capture`, {
                method: 'POST',
                headers: {
                    // Explicitly mark this as a user-initiated capture (manual click).
                    // Server may reject background/implicit captures when Auto preview is Off.
                    'X-DSIGN-Preview-Intent': 'manual'
                }
            });
            return result && typeof result === 'object' ? result : { success: true };
        } catch (error) {
            console.warn('Preview refresh failed:', error);
            return { success: false, error };
        } finally {
            state.isPreviewRefreshing = false;
        }
    }
};

// UI functions
const ui = {
    _timelineTimer: null,

    _fmtTime(sec) {
        const s = Math.max(0, Math.floor(Number(sec) || 0));
        const m = Math.floor(s / 60);
        const r = s % 60;
        return `${m}:${String(r).padStart(2, '0')}`;
    },

    async openTimelineModal() {
        const lang = getUiLang();
        const modal = document.getElementById('timeline-modal');
        const slider = document.getElementById('timeline-slider');
        const curEl = document.getElementById('timeline-current');
        const totEl = document.getElementById('timeline-total');
        if (!modal || !slider) return;

        const statusResp = await api.getPlaybackStatus().catch(() => null);
        const st = statusResp?.status && typeof statusResp.status === 'object' ? statusResp.status : null;
        const duration = Number(st?.duration);
        if (!(duration > 0) || st?.web_viewer_active) {
            showAlert(t('timeline_unavailable', lang), 'info');
            return;
        }

        slider.max = String(Math.floor(duration));
        slider.value = String(Math.floor(Number(st?.time_pos) || 0));
        totEl.textContent = this._fmtTime(duration);
        curEl.textContent = this._fmtTime(slider.value);

        slider.oninput = () => {
            curEl.textContent = this._fmtTime(slider.value);
        };
        slider.onchange = async () => {
            try {
                await api.seekPlayback(Number(slider.value));
            } catch (e) {
                console.warn('seek failed:', e);
            }
        };

        modal.hidden = false;
        document.addEventListener('keydown', this._timelineEscHandler ||= ((e) => {
            if (e.key === 'Escape') this.closeTimelineModal();
        }));
        clearInterval(this._timelineTimer);
        this._timelineTimer = setInterval(async () => {
            if (document.activeElement === slider) return; // dragging
            const resp = await api.getPlaybackStatus().catch(() => null);
            const inner = resp?.status && typeof resp.status === 'object' ? resp.status : null;
            const pos = Number(inner?.time_pos);
            if (Number.isFinite(pos)) {
                slider.value = String(Math.floor(pos));
                curEl.textContent = this._fmtTime(pos);
            }
        }, 1000);
    },

    closeTimelineModal() {
        const modal = document.getElementById('timeline-modal');
        if (modal) modal.hidden = true;
        clearInterval(this._timelineTimer);
        this._timelineTimer = null;
    },

    showAlert(message, type = 'info', duration = 3000) {
        showAlert(message, type, duration);
    },

    getAlertColor(type) {
        const colors = {
            success: '#28a745',
            error: '#dc3545',
            warning: '#ffc107',
            info: '#17a2b8'
        };
        return colors[type] || colors.info;
    },

    updateStatus(message, type = 'info') {
        if (elements.statusIndicator) {
            elements.statusIndicator.textContent = message;
            elements.statusIndicator.className = `status-${type}`;
        }
    },

    updatePreviewAutoStatus() {
        /* Auto-preview hint removed from home UI */
    },

    _metricBarHtml(percent) {
        const safe = this._clampPercent(percent);
        if (safe === null) return '';
        const barClass = this._barClass(safe);
        const fillClass = barClass === 'is-danger' ? 'is-danger' : (barClass === 'is-warn' ? 'is-warn' : '');
        return `<div class="metric-bar"><div class="metric-bar-fill ${fillClass}" style="width:${Math.round(safe)}%;"></div></div>`;
    },

    _clampPercent(value) {
        const num = Number(value);
        if (!Number.isFinite(num)) return null;
        return Math.max(0, Math.min(100, num));
    },

    _barClass(percent) {
        if (percent === null) return 'is-ok';
        if (percent < 50) return 'is-ok';
        if (percent < 80) return 'is-warn';
        return 'is-danger';
    },

    _formatBytes(bytes) {
        const value = Number(bytes);
        if (!Number.isFinite(value) || value < 0) return t('value_na', getUiLang());
        const units = ['B', 'KB', 'MB', 'GB', 'TB'];
        let idx = 0;
        let size = value;
        while (size >= 1024 && idx < units.length - 1) {
            size /= 1024;
            idx += 1;
        }
        const precision = idx <= 1 ? 0 : 1;
        return `${size.toFixed(precision)} ${units[idx]}`;
    },

    _truncateText(input, maxLen = 28) {
        const text = String(input ?? '').trim();
        if (!text) return '';
        if (text.length <= maxLen) return text;
        return `${text.slice(0, maxLen - 3)}...`;
    },

    thumbnailUrl(filename) {
        if (!filename) return '';
        return `/api/media/thumbnail/${encodeURIComponent(filename)}`;
    },

    updateNowOnScreen(broadcastRaw) {
        const titleEl = elements.nowScreenTitle;
        if (titleEl) {
            titleEl.textContent = this._truncateText(broadcastRaw, 64) || '—';
        }
    },

    _nowScreenTitle(playbackStatus, playlists) {
        const lang = getUiLang();
        const st = String(playbackStatus?.status || '').toLowerCase();
        if (st === 'playing') {
            const rawPid = playbackStatus?.playlist_id;
            const active = (playlists || []).find((item) => String(item.id) === String(rawPid));
            return active?.name || `Playlist #${rawPid ?? ''}`.trim() || t('unnamed', lang);
        }
        return t('status_idle', lang);
    },

    _cardActionIcons() {
        return {
            play: '<svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true" focusable="false"><path d="M9 5v14l12-7-12-7z" fill="currentColor"/></svg>',
            pause: '<svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true" focusable="false"><path d="M7 5h4v14H7zM13 5h4v14h-4z" fill="currentColor"/></svg>',
            stop: '<svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true" focusable="false"><path d="M6 6h12v12H6z" fill="currentColor"/></svg>',
            edit: '<svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true" focusable="false"><path d="M3 17.25V21h3.75L17.81 9.94l-3.75-3.75L3 17.25zM20.71 7.04a1 1 0 0 0 0-1.41l-2.34-2.34a1 1 0 0 0-1.41 0l-1.83 1.83 3.75 3.75 1.83-1.83z" fill="currentColor"/></svg>',
            settings: '<svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true" focusable="false"><path d="M19.14 12.94a7.75 7.75 0 0 0 .05-.94 7.75 7.75 0 0 0-.05-.94l2.03-1.58a.6.6 0 0 0 .14-.76l-1.92-3.32a.6.6 0 0 0-.73-.26l-2.39.96a7.35 7.35 0 0 0-1.63-.94l-.36-2.54A.6.6 0 0 0 13.7 1h-3.4a.6.6 0 0 0-.59.5l-.36 2.54c-.58.23-1.12.54-1.63.94l-2.39-.96a.6.6 0 0 0-.73.26L2.68 7.6a.6.6 0 0 0 .14.76L4.85 9.94c-.03.31-.05.63-.05.94s.02.63.05.94l-2.03 1.58a.6.6 0 0 0-.14.76l1.92 3.32c.15.26.46.37.73.26l2.39-.96c.5.4 1.05.71 1.63.94l.36 2.54c.05.29.3.5.59.5h3.4c.29 0 .54-.21.59-.5l.36-2.54c.58-.23 1.12-.54 1.63-.94l2.39.96c.27.11.58 0 .73-.26l1.92-3.32a.6.6 0 0 0-.14-.76l-2.03-1.58zM12 15.5A3.5 3.5 0 1 1 12 8a3.5 3.5 0 0 1 0 7.5z" fill="currentColor"/></svg>',
            del: '<svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true" focusable="false"><path d="M6 19c0 1.1.9 2 2 2h8c1.1 0 2-.9 2-2V7H6v12zM19 4h-3.5l-1-1h-5l-1 1H5v2h14V4z" fill="currentColor"/></svg>',
        };
    },

    formatCardMeta(customer, filesCount, lang) {
        const cust = String(customer ?? '').trim() || '—';
        const files = this.formatFilesCount(filesCount, lang);
        if (lang === 'ru') {
            return `Заказчик: ${cust} • ${files}`;
        }
        return `Customer: ${cust} • ${files}`;
    },

    formatFilesCount(count, lang) {
        const n = Number(count) || 0;
        if (lang === 'ru') {
            const mod10 = n % 10;
            const mod100 = n % 100;
            if (mod10 === 1 && mod100 !== 11) return `${n} файл`;
            if (mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14)) return `${n} файла`;
            return `${n} файлов`;
        }
        return n === 1 ? `${n} file` : `${n} files`;
    },

    _activePlaylist(runtime = {}) {
        const playlists = Array.isArray(runtime.playlists) ? runtime.playlists : [];
        const playbackStatus = runtime.playbackStatus || {};
        const rawPid = playbackStatus?.playlist_id;
        if (rawPid === null || rawPid === undefined || rawPid === '') return null;
        return playlists.find((item) => String(item.id) === String(rawPid)) || null;
    },

    _renderMetricBar(percent) {
        if (percent === null) return '';
        const safePercent = this._clampPercent(percent);
        if (safePercent === null) return '';
        return `
            <div class="metric-bar">
                <div class="metric-bar__fill ${this._barClass(safePercent)}" style="width: ${safePercent}%;"></div>
            </div>
        `;
    },

    _resolveScreenValue(settings, systemStatus = {}) {
        const actualMode = String(systemStatus?.display?.current_resolution || '').trim();
        if (actualMode) return actualMode;
        const preset = String(settings?.display?.hdmi_mode_preset || '').trim().toLowerCase();
        if (preset === '1080p60') return '1920x1080';
        if (preset === '4k30' || preset === '4k60') return '3840x2160';
        const explicitResolution = String(settings?.resolution || '').trim();
        if (explicitResolution) return explicitResolution;
        return preset === 'auto' ? t('value_auto', getUiLang()) : t('value_na', getUiLang());
    },

    renderSettings(settings, runtime = {}) {
        if (!elements.settingsPanel) return;
        const lang = getUiLang();

        const playlists = Array.isArray(runtime.playlists) ? runtime.playlists : [];
        const playbackStatus = runtime.playbackStatus || {};
        const systemStatus = runtime.systemStatus || {};
        const networkStatus = runtime.networkStatus || {};

        const screenResolution = this._resolveScreenValue(settings, systemStatus);

        const systemAudio = systemStatus?.audio || {};
        const audioAvailable = Boolean(systemAudio?.available);
        const systemMuted = systemAudio?.muted;
        const settingsMuted = settings?.mute;
        // Local wheel/mute edits win over polled values for a few seconds so
        // the metric does not flicker back while the user is scrolling volume.
        const volUi = (state.volumeUi && state.volumeUi.holdUntil > Date.now()) ? state.volumeUi : null;
        const isMuted = volUi
            ? volUi.muted
            : (typeof systemMuted === 'boolean'
                ? systemMuted
                : (typeof settingsMuted === 'boolean' ? settingsMuted : false));
        const systemVolumeNum = Number(systemAudio?.volume_percent);
        const settingsVolumeNum = Number(settings?.volume);
        const volumeNum = volUi
            ? volUi.value
            : (audioAvailable && Number.isFinite(systemVolumeNum)
                ? systemVolumeNum
                : (Number.isFinite(settingsVolumeNum) ? settingsVolumeNum : null));
        const volumeIcon = isMuted ? '🔇' : (volumeNum !== null && volumeNum <= 0 ? '🔈' : '🔊');
        const volumeValue = isMuted
            ? t('value_mute', lang)
            : (volumeNum !== null ? `${Math.max(0, Math.min(100, Math.round(volumeNum)))}%` : t('value_na', lang));

        this.updateNowOnScreen(this._nowScreenTitle(playbackStatus, playlists));

        const storageData = systemStatus?.storage?.media || systemStatus?.storage?.root || null;
        const storagePercent = this._clampPercent(storageData?.used_percent);
        const storagePercentText = storagePercent !== null ? `${Math.round(storagePercent)}%` : t('value_na', lang);
        const storageSubLabel = storageData
            ? `${this._formatBytes(storageData.used)} / ${this._formatBytes(storageData.total)}`
            : '';

        const cpuTempRaw = Number(systemStatus?.cpu?.temp_c);
        const cpuTemp = Number.isFinite(cpuTempRaw) ? cpuTempRaw : null;
        const cpuTempValue = cpuTemp === null ? t('value_na', lang) : `${cpuTemp.toFixed(1)}°C`;

        const cpuLoadRaw = Number(systemStatus?.cpu?.usage_percent ?? systemStatus?.cpu?.load_percent);
        const cpuLoad = Number.isFinite(cpuLoadRaw) ? this._clampPercent(cpuLoadRaw) : null;
        const cpuLoadValue = cpuLoad === null ? t('value_na', lang) : `${cpuLoad.toFixed(1)}%`;

        const transcodeEnabledRaw = settings?.display?.auto_transcode_videos;
        const transcodeEnabled = transcodeEnabledRaw === true || String(transcodeEnabledRaw).toLowerCase() === 'true';
        const transcodeValue = transcodeEnabled ? t('transcode_on', lang) : t('transcode_off', lang);

        const ipValue = networkStatus?.primary_ip || t('value_na', lang);
        playerLabelController.sync(settings?.display?.player_label);

        const screenDisplay = String(screenResolution).replace(/x/i, '×');
        const cpuLoadLabel = cpuLoad === null
            ? ''
            : `${t('metric_cpu_load', lang)} ${cpuLoadValue}`;

        const html = `
            <div class="metric">
                <span class="metric-icon" aria-hidden="true">📺</span>
                <span class="metric-value">${this.escapeHtml(screenDisplay)}</span>
                <span class="metric-label">${this.escapeHtml(t('metric_screen', lang))}</span>
            </div>
            <button type="button" class="metric metric--button metric--volume" id="metric-volume-btn"
                    data-i18n-title="volume_ctl_hint" title="${this.escapeHtml(t('volume_ctl_hint', lang))}">
                <span class="metric-icon" aria-hidden="true">${volumeIcon}</span>
                <span class="metric-value">${this.escapeHtml(volumeValue)}</span>
                <span class="metric-label">${this.escapeHtml(t('metric_volume', lang))}</span>
            </button>
            <div class="metric">
                <span class="metric-icon" aria-hidden="true">💾</span>
                <span class="metric-value">${this.escapeHtml(storagePercentText)}</span>
                ${this._metricBarHtml(storagePercent)}
                <span class="metric-label">${this.escapeHtml(storageSubLabel || t('metric_storage', lang))}</span>
            </div>
            <div class="metric">
                <span class="metric-icon" aria-hidden="true">🌡</span>
                <span class="metric-value">${this.escapeHtml(cpuTempValue)}</span>
                ${this._metricBarHtml(cpuLoad)}
                <span class="metric-label">${this.escapeHtml(cpuLoadLabel || t('metric_cpu_temp', lang))}</span>
            </div>
            <div class="metric">
                <span class="metric-icon" aria-hidden="true">🎬</span>
                <span class="metric-value">${this.escapeHtml(transcodeValue)}</span>
                <span class="metric-label">${this.escapeHtml(t('metric_transcode', lang))}</span>
            </div>
            <button type="button" class="metric metric--button" id="metric-ip-btn" title="${this.escapeHtml(t('ip_modal_title', lang))}">
                <span class="metric-icon" aria-hidden="true">🌐</span>
                <span class="metric-value">${this.escapeHtml(ipValue)}</span>
                <span class="metric-label">${this.escapeHtml(t('metric_ip', lang))}</span>
            </button>
        `;
        elements.settingsPanel.innerHTML = html;
    },

    renderPlaylists(playlists) {
        const grid = elements.playlistCards;
        if (!grid) {
            console.error('Playlist cards container not found');
            return;
        }

        const playlistsArray = Array.isArray(playlists) ? playlists : [];
        const lang = getUiLang();
        const un = t('unnamed', lang);
        const pt = t('play_title', lang);
        const pauset = t('pause_title', lang);
        const st = t('stop_title', lang);
        const et = t('edit_title', lang);
        const ovt = t('pl_ov_title', lang);
        const dt = t('delete_title', lang);
        const noPreview = `📷 ${t('no_preview', lang)}`;
        const icons = this._cardActionIcons();

        grid.innerHTML = playlistsArray.map((playlist) => {
            const previewFile = playlist.preview_filename;
            const castKind = playlist.kind === 'wincast' ? 'wincast' : (playlist.kind === 'airplay' ? 'airplay' : null);
            const hasPreview = Boolean(castKind) || (Number(playlist.files_count || 0) > 0 && previewFile);
            const thumbSrc = castKind === 'wincast'
                ? '/static/images/wincast-preview.svg?v=3'
                : (castKind === 'airplay'
                    ? '/static/images/airplay-preview.svg?v=3'
                    : (hasPreview ? this.escapeHtml(this.thumbnailUrl(previewFile)) : ''));
            const meta = this.escapeHtml(this.formatCardMeta(playlist.customer, playlist.files_count, lang));
            const hasOv = Boolean(state.playlistOverridesById?.get(Number(playlist.id)));

            return `
            <article class="playlist-card" data-id="${playlist.id}" role="listitem" draggable="true">
                <div class="card-thumb-wrap">
                    ${hasPreview ? `<img class="card-thumb" src="${thumbSrc}" alt="" loading="lazy" decoding="async" onerror="this.style.display='none';this.nextElementSibling.hidden=false;">` : ''}
                    <div class="card-thumb-placeholder" ${hasPreview ? 'hidden' : ''}>
                        <span>${this.escapeHtml(noPreview)}</span>
                    </div>
                    <span class="card-status status-idle"></span>
                </div>
                <div class="card-body">
                    <div class="card-title">${this.escapeHtml(playlist.name || un)}</div>
                    <div class="card-meta">${meta}</div>
                    <div class="card-actions">
                        <button type="button" class="icon-btn play" data-id="${playlist.id}" title="${this.escapeHtml(pt)}">${icons.play}<span class="sr-only">${this.escapeHtml(pt)}</span></button>
                        <button type="button" class="icon-btn pause" data-id="${playlist.id}" title="${this.escapeHtml(pauset)}" disabled>${icons.pause}<span class="sr-only">${this.escapeHtml(pauset)}</span></button>
                        <button type="button" class="icon-btn stop" data-id="${playlist.id}" title="${this.escapeHtml(st)}" disabled>${icons.stop}<span class="sr-only">${this.escapeHtml(st)}</span></button>
                        <button type="button" class="icon-btn edit" data-id="${playlist.id}" title="${this.escapeHtml(et)}">${icons.edit}<span class="sr-only">${this.escapeHtml(et)}</span></button>
                        <button type="button" class="icon-btn settings${hasOv ? ' is-active' : ''}" data-id="${playlist.id}" title="${this.escapeHtml(ovt)}">${icons.settings}<span class="sr-only">${this.escapeHtml(ovt)}</span></button>
                        <button type="button" class="icon-btn danger delete" data-id="${playlist.id}" title="${this.escapeHtml(dt)}">${icons.del}<span class="sr-only">${this.escapeHtml(dt)}</span></button>
                    </div>
                </div>
            </article>
            `;
        }).join('');

        try {
            this.applyPlaybackStatusFromServer(state.playbackStatus, playlistsArray);
        } catch (e) {
            console.warn('Failed to apply playback status to cards:', e);
        }
    },

    refreshLanguageUI() {
        if (!elements.settingsPanel && !elements.playlistCards) return;
        this.renderSettings(state.currentSettings, {
            playlists: state.playlists,
            playbackStatus: state.playbackStatus,
            systemStatus: state.systemStatus,
            networkStatus: state.networkStatus,
        });
        this.renderPlaylists(state.playlists);
        playerLabelController.renderDisplay();
        try {
            this.applyPlaybackStatusFromServer(state.playbackStatus, state.playlists);
        } catch (e) {
            console.warn(e);
        }
    },

    escapeHtml(unsafe) {
        if (unsafe === null || unsafe === undefined) return '';
        return unsafe.toString()
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;")
            .replace(/'/g, "&#039;");
    },

    /**
     * @param {string|number} playlistId
     * @param {'playing'|'stopped'|'idle'} mode
     * @param {string|null|undefined} [currentMedia]
     */
    showResumeModal(pauseRow, onChoose) {
        const lang = getUiLang();
        const wrap = document.getElementById('resume-modal');
        if (!wrap) { onChoose(false); return; }
        const pos = Number(pauseRow.position_sec || 0);
        const mm = Math.floor(pos / 60);
        const ss = Math.floor(pos % 60).toString().padStart(2, '0');
        const textEl = document.getElementById('resume-modal-text');
        if (textEl) {
            textEl.textContent = t('resume_modal_text', lang)
                .replace('{time}', `${mm}:${ss}`);
        }
        const fromStartBtn = document.getElementById('resume-modal-start');
        const continueBtn = document.getElementById('resume-modal-continue');
        const close = () => {
            wrap.hidden = true;
            if (fromStartBtn) fromStartBtn.onclick = null;
            if (continueBtn) continueBtn.onclick = null;
        };
        if (fromStartBtn) fromStartBtn.onclick = async () => { close(); await onChoose(false); };
        if (continueBtn) continueBtn.onclick = async () => { close(); await onChoose(true); };
        wrap.querySelector('[data-resume-dismiss]')?.addEventListener('click', close, { once: true });
        wrap.hidden = false;
    },

    setPlaybackCardState(playlistId, mode, currentMedia) {
        const card = document.querySelector(`.playlist-card[data-id="${playlistId}"]`);
        if (!card) return;

        const playBtn = card.querySelector('button.play');
        const pauseBtn = card.querySelector('button.pause');
        const stopBtn = card.querySelector('button.stop');
        const badge = card.querySelector('.card-status');
        if (!playBtn || !stopBtn || !badge) return;

        const lang = getUiLang();
        card.classList.toggle('active', mode === 'playing');

        if (mode === 'paused') {
            // Play stays enabled: pressing the triangle is the natural way
            // to continue — it opens the resume choice modal.
            playBtn.disabled = false;
            if (pauseBtn) {
                pauseBtn.disabled = false;
                pauseBtn.title = t('resume_modal_continue', lang);
            }
            stopBtn.disabled = false;
            const media = String(currentMedia || '').trim();
            const mediaHtml = media
                ? `<span class="card-status__media">${this.escapeHtml(this._truncateText(media, 48))}</span>`
                : '';
            badge.innerHTML = `<span class="card-status__main">⏸ ${this.escapeHtml(t('status_paused', lang))}</span>${mediaHtml}`;
            badge.className = 'card-status status-paused';
        } else if (mode === 'playing') {
            playBtn.disabled = true;
            if (pauseBtn) {
                pauseBtn.disabled = false;
                pauseBtn.title = t('pause_title', lang);
            }
            stopBtn.disabled = false;
            const media = String(currentMedia || '').trim();
            const mediaHtml = media
                ? `<span class="card-status__media">${this.escapeHtml(this._truncateText(media, 48))}</span>`
                : '';
            badge.innerHTML = `<span class="card-status__main">▶ ${this.escapeHtml(t('status_playing', lang))}</span>${mediaHtml}`;
            badge.className = 'card-status status-live card-status--clickable';
            badge.title = t('timeline_open_hint', lang);
        } else if (mode === 'stopped') {
            playBtn.disabled = false;
            if (pauseBtn) pauseBtn.disabled = true;
            stopBtn.disabled = true;
            badge.textContent = `■ ${t('status_stopped', lang)}`;
            badge.className = 'card-status status-stopped';
        } else {
            playBtn.disabled = false;
            if (pauseBtn) pauseBtn.disabled = true;
            stopBtn.disabled = true;
            badge.textContent = `⚪ ${t('status_idle', lang)}`;
            badge.className = 'card-status status-idle';
        }
    },

    /**
     * Sets Playing / Stopped on the matching playlist and Idle on all others.
     * @param {object|null|undefined} statusPayload - { status, playlist_id } from API or local state
     * @param {Array<{id:number}>} playlists - current list (defaults to state.playlists)
     */
    applyPlaybackStatusFromServer(statusPayload, playlists) {
        const list = playlists && playlists.length ? playlists : state.playlists || [];
        const ids = list.map((p) => String(p.id));
        if (!ids.length) return;

        const rawPid = statusPayload && statusPayload.playlist_id;
        const pid =
            rawPid != null && rawPid !== '' ? String(rawPid) : '';
        const stale = Boolean(statusPayload?.stale_playing);
        // Prefer healed idle when API flags ghost playing-over-logo.
        const st = stale ? 'idle' : String(statusPayload?.status || '').toLowerCase();
        // DB may say idle while mpv still loops (orphan) — keep Stop usable.
        const orphan = Boolean(statusPayload?.orphan_mpv) && !stale;
        const stopEnabled = st === 'playing' || orphan;

        const currentMedia = statusPayload?.current_media;
        const pausedNow = Boolean(statusPayload?.paused);
        ids.forEach((id) => {
            if (pid === id && (st === 'playing' || orphan)) {
                this.setPlaybackCardState(id, pausedNow ? 'paused' : 'playing', currentMedia);
            } else if (pid === id && st === 'stopped' && !orphan) {
                this.setPlaybackCardState(id, 'stopped');
            } else {
                this.setPlaybackCardState(id, 'idle');
            }
            // Orphan / live: Stop must work even when badge is Idle on other cards.
            if (stopEnabled) {
                const stopBtn = document.querySelector(
                    `.playlist-card[data-id="${id}"] button.stop`
                );
                if (stopBtn) stopBtn.disabled = false;
            }
        });

        const playbackKey = `${st}|${pid}|${orphan ? 1 : 0}`;
        const playbackChanged = playbackKey !== state.lastAppliedPlaybackKey;
        state.lastAppliedPlaybackKey = playbackKey;

        this.updateNowOnScreen(this._nowScreenTitle(statusPayload, list));
        this.updatePlaybackSourceBadge(statusPayload);
        if (playbackChanged) {
            this.updatePreviewImage({ updateTimestamp: false, force: true });
        }
        refreshScheduleIfVisible();
    },

    updatePlaybackSourceBadge(statusPayload) {
        const lang = getUiLang();
        const badge = elements.playbackSourceBadge;
        const label = elements.playbackSourceLabel;
        const returnBtn = elements.returnToScheduleBtn;
        if (!badge || !label) return;

        const source = Boolean(statusPayload?.stale_playing)
            ? 'idle'
            : String(
                statusPayload?.schedule?.source || statusPayload?.source || 'idle'
            ).toLowerCase();

        const sourceMap = {
            schedule: { cls: 'playback-source-badge--schedule', key: 'playback_source_schedule' },
            manual: { cls: 'playback-source-badge--manual', key: 'playback_source_manual' },
            override: { cls: 'playback-source-badge--override', key: 'playback_source_override' },
            idle: { cls: 'playback-source-badge--idle', key: 'playback_source_idle' },
        };
        const meta = sourceMap[source] || sourceMap.idle;
        badge.className = `playback-source-badge ${meta.cls}`;
        label.textContent = t(meta.key, lang);

        if (returnBtn) {
            const showReturn = source === 'manual';
            returnBtn.hidden = !showReturn;
            returnBtn.disabled = false;
        }
    },

    updateLogo(logoPath) {
        if (!elements.logoImage) return;
        // The active logo is stored as a canonical file (idle_logo.jpg).
        // Do not trust settings.display.logo here (profiles may override display).
        if (logoPath) {
            state.fallbackLogoUsed = false;
            state.logoLoadAttempts = 0;
        }

        const basePath = state.fallbackLogoUsed
            ? CONFIG.defaultLogo
            : `${CONFIG.api.endpoints.serveMedia}/idle_logo.jpg`;

        const newSrc = `${basePath}?t=${Date.now()}`;

        elements.logoImage.onload = function() {
            this.style.display = 'block';
            state.logoLoadAttempts = 0;
        };

        elements.logoImage.onerror = function() {
            state.logoLoadAttempts++;
            
            if (state.logoLoadAttempts >= CONFIG.maxImageLoadAttempts && !state.fallbackLogoUsed) {
                console.warn('Max logo load attempts reached, using fallback');
                state.fallbackLogoUsed = true;
                this.src = `${CONFIG.defaultLogo}?t=${Date.now()}`;
            } else if (!state.fallbackLogoUsed) {
                setTimeout(() => {
                    this.src = `${CONFIG.api.endpoints.serveMedia}/idle_logo.jpg?t=${Date.now()}`;
                }, 2000);
            }
        };
        
        elements.logoImage.src = newSrc;
        elements.logoImage.style.display = 'none';
    },

    updatePreviewImage(options = {}) {
        if (!elements.previewImage) return;

        const { updateTimestamp = true, force = false } = options || {};
        const now = Date.now();
        const minGapMs = 5000;
        if (!force && state.lastMpvPreviewRefreshAt && now - state.lastMpvPreviewRefreshAt < minGapMs) {
            return;
        }

        const img = elements.previewImage;
        const placeholder = elements.mpvPreviewPlaceholder;
        const requestId = ++state.mpvPreviewRequestId;
        const newSrc = `${CONFIG.api.endpoints.previewImage}?t=${now}`;

        const onSuccess = () => {
            if (requestId !== state.mpvPreviewRequestId) return;
            img.style.display = 'block';
            if (placeholder) placeholder.classList.remove('is-visible');
            state.previewLoadAttempts = 0;
            state.lastMpvPreviewRefreshAt = Date.now();
            if (updateTimestamp && elements.mpvLastUpdate) {
                elements.mpvLastUpdate.textContent = new Date().toLocaleTimeString();
            }
        };

        const onFail = () => {
            if (requestId !== state.mpvPreviewRequestId) return;
            state.previewLoadAttempts += 1;
            if (state.previewLoadAttempts >= CONFIG.maxImageLoadAttempts && !state.fallbackPreviewUsed) {
                state.fallbackPreviewUsed = true;
                const fallback = new Image();
                fallback.onload = () => {
                    img.src = fallback.src;
                    onSuccess();
                };
                fallback.src = `${CONFIG.defaultPreview}?t=${Date.now()}`;
                return;
            }
            if (!state.fallbackPreviewUsed) {
                setTimeout(() => ui.updatePreviewImage({ updateTimestamp, force: true }), 3000);
                return;
            }
            img.style.display = 'none';
            if (placeholder) {
                placeholder.textContent = t('no_preview', getUiLang());
                placeholder.classList.add('is-visible');
            }
        };

        const loader = new Image();
        loader.onload = () => {
            if (requestId !== state.mpvPreviewRequestId) return;
            img.src = loader.src;
            onSuccess();
        };
        loader.onerror = onFail;
        loader.src = newSrc;
    },

    toggleModal(show = true) {
        if (elements.modal) {
            elements.modal.style.display = show ? 'block' : 'none';
        }
    },

    previewLogo(file) {
        if (!file) return;

        const reader = new FileReader();
        reader.onload = (e) => {
            elements.logoImage.src = e.target.result;
            elements.logoImage.style.display = 'block';
        };
        reader.onerror = (e) => {
            console.error('FileReader error:', e);
            showError('Failed to preview logo file');
        };
        reader.readAsDataURL(file);
    },

    setLogoUploadBusy(busy) {
        const btn = elements.logoReplaceBtn;
        if (!btn) return;
        btn.disabled = busy;
        btn.classList.toggle('is-uploading', Boolean(busy));
    }
};

const playerLabelController = {
    savedValue: '',
    editing: false,
    saving: false,

    $(id) {
        return document.getElementById(id);
    },

    sync(rawValue) {
        this.savedValue = String(rawValue ?? '');
        if (!this.editing) this.renderDisplay();
    },

    renderDisplay() {
        const textEl = this.$('player-label-text');
        const btn = this.$('player-label-display');
        if (!textEl || !btn) return;
        const lang = getUiLang();
        const hasValue = Boolean(this.savedValue);
        textEl.textContent = hasValue ? this.savedValue : t('player_label_placeholder', lang);
        btn.classList.toggle('is-empty', !hasValue);
        btn.title = t('player_label_edit_hint', lang);
    },

    startEdit() {
        if (this.editing || this.saving) return;
        const btn = this.$('player-label-display');
        const input = this.$('player-label-input');
        if (!btn || !input) return;
        this.editing = true;
        input.value = this.savedValue;
        btn.hidden = true;
        input.hidden = false;
        input.focus();
        input.select();
    },

    async finishEdit(shouldSave) {
        if (!this.editing) return;
        const btn = this.$('player-label-display');
        const input = this.$('player-label-input');
        this.editing = false;
        const nextValue = String(input?.value ?? '').trim();
        if (input) input.hidden = true;
        if (btn) btn.hidden = false;

        if (!shouldSave || nextValue === this.savedValue) {
            this.renderDisplay();
            return;
        }

        this.saving = true;
        try {
            const res = await fetchAPI('settings/player_label', {
                method: 'POST',
                body: { player_label: nextValue },
            });
            if (!res?.success) throw new Error(res?.error || 'Save failed');
            this.savedValue = String(res.player_label ?? nextValue);
            if (state.currentSettings) {
                state.currentSettings.display = {
                    ...(state.currentSettings.display || {}),
                    player_label: this.savedValue,
                };
            }
            showSuccess(t('settings_saved_auto', getUiLang()));
        } catch (err) {
            showError(err.data?.error || err.message);
        } finally {
            this.saving = false;
            this.renderDisplay();
        }
    },

    bind() {
        this.$('player-label-display')?.addEventListener('click', () => this.startEdit());
        this.$('player-label-input')?.addEventListener('keydown', (e) => {
            if (e.key === 'Enter') {
                e.preventDefault();
                this.finishEdit(true);
            } else if (e.key === 'Escape') {
                e.preventDefault();
                this.finishEdit(false);
            }
        });
        this.$('player-label-input')?.addEventListener('blur', () => this.finishEdit(true));
        this.renderDisplay();
    },
};

const networkIpController = {
    mode: 'auto',
    pending: null,
    timer: null,
    busy: false,

    $(id) {
        return document.getElementById(id);
    },

    format(key, vars) {
        let text = t(key, getUiLang());
        Object.entries(vars || {}).forEach(([k, v]) => {
            text = text.replace(`{${k}}`, String(v ?? ''));
        });
        return text;
    },

    setMode(mode) {
        this.mode = mode === 'manual' ? 'manual' : 'auto';
        this.$('network-ip-mode')?.querySelectorAll('button').forEach((btn) => {
            btn.classList.toggle('active', btn.dataset.mode === this.mode);
        });
        const fields = this.$('network-ip-fields');
        if (fields) fields.hidden = this.mode !== 'manual';
    },

    showError(message) {
        const box = this.$('network-ip-error');
        if (!box) return;
        box.textContent = message || '';
        box.hidden = !message;
        box.classList.remove('ip-modal__alert--info');
        box.classList.add('ip-modal__alert--error');
    },

    showInfo(message) {
        const box = this.$('network-ip-error');
        if (!box) return;
        box.textContent = message || '';
        box.hidden = !message;
        box.classList.remove('ip-modal__alert--error');
        box.classList.add('ip-modal__alert--info');
    },

    setBusy(busy) {
        this.busy = busy;
        const btn = this.$('network-ip-apply');
        if (btn) {
            btn.disabled = busy;
            btn.textContent = busy ? t('ip_applying', getUiLang()) : t('btn_apply', getUiLang());
        }
    },

    async open() {
        if (this.busy) return;
        this.showError('');
        const modal = this.$('network-ip-modal');
        if (!modal) return;
        modal.hidden = false;
        try {
            const data = await fetchAPI('system/network/ipv4');
            if (!data.success) throw new Error(data.error || 'Failed to load IPv4 settings');
            const kindLabel = data.kind === 'wifi'
                ? `Wi-Fi${data.ssid ? ' · ' + data.ssid : ''}`
                : 'Ethernet';
            const subtitle = this.$('network-ip-subtitle');
            if (subtitle) subtitle.textContent = `${kindLabel} (${data.device || ''})`;
            const cfg = data.ipv4 || {};
            this.setMode(cfg.method === 'manual' ? 'manual' : 'auto');
            this.$('network-ip-address').value = cfg.address || data.ip || '';
            this.$('network-ip-prefix').value = cfg.prefix || data.prefix || 24;
            this.$('network-ip-gateway').value = cfg.gateway || '';
            this.$('network-ip-dns').value = Array.isArray(cfg.dns) ? cfg.dns.join(', ') : '';
        } catch (err) {
            this.showError(err.data?.error || err.message);
        }
    },

    close() {
        if (this.busy) return;
        const modal = this.$('network-ip-modal');
        if (modal) modal.hidden = true;
        this.showError('');
    },

    async apply() {
        if (this.busy) return;
        this.showError('');
        const payload = { method: this.mode, timeout: 45 };
        if (this.mode === 'manual') {
            const address = this.$('network-ip-address')?.value.trim() || '';
            if (!address) {
                this.showError(t('ip_field_address', getUiLang()));
                return;
            }
            payload.address = address;
            payload.prefix = this.$('network-ip-prefix')?.value.trim() || '24';
            payload.gateway = this.$('network-ip-gateway')?.value.trim() || '';
            payload.dns = this.$('network-ip-dns')?.value.trim() || '';
        }

        this.setBusy(true);
        try {
            const result = await fetchAPI('system/network/ipv4', { method: 'POST', body: payload });
            if (!result.success) throw new Error(result.error || 'Failed to apply IPv4 settings');
            const previous = result.previous_ip || window.location.hostname;
            const next = result.new_ip || previous;
            if (next && next !== window.location.hostname) {
                this.showInfo(this.format('ip_confirm_redirect', {
                    ip: next,
                    sec: result.timeout_sec || 45,
                    prev: previous,
                }));
                setTimeout(() => {
                    window.location.href = `http://${next}/?ip_rollback=1`;
                }, 1500);
            } else {
                this.setBusy(false);
                this.close();
                this.showBanner({
                    new_ip: next,
                    previous_ip: previous,
                    remaining_sec: result.timeout_sec || 45,
                    timeout_sec: result.timeout_sec || 45,
                });
            }
        } catch (err) {
            this.showError(err.data?.error || err.message);
            this.setBusy(false);
        }
    },

    showBanner(pending) {
        if (!pending) return;
        this.pending = { ...pending };
        const banner = this.$('ip-rollback-banner');
        if (!banner) return;
        banner.hidden = false;
        const render = () => {
            if (!this.pending) return;
            const left = Math.max(0, Number(this.pending.remaining_sec ?? this.pending.timeout_sec ?? 45));
            const text = this.$('ip-rollback-text');
            if (text) {
                text.textContent = this.format('ip_banner_text', {
                    ip: this.pending.new_ip || window.location.hostname,
                    sec: left,
                    prev: this.pending.previous_ip || '',
                });
            }
        };
        render();
        clearInterval(this.timer);
        this.timer = setInterval(() => {
            if (!this.pending) return;
            this.pending.remaining_sec = Math.max(0, Number(this.pending.remaining_sec ?? 1) - 1);
            render();
            if (this.pending.remaining_sec <= 0) {
                clearInterval(this.timer);
                this.timer = null;
                this.pending = null;
                banner.hidden = true;
            }
        }, 1000);
    },

    hideBanner() {
        clearInterval(this.timer);
        this.timer = null;
        this.pending = null;
        const banner = this.$('ip-rollback-banner');
        if (banner) banner.hidden = true;
    },

    async confirm() {
        try {
            const res = await fetchAPI('system/network/ipv4/confirm', { method: 'POST', body: {} });
            if (!res.success) throw new Error(res.error || 'Confirm failed');
            this.hideBanner();
            showSuccess(t('ip_confirmed', getUiLang()));
        } catch (err) {
            showError(err.data?.error || err.message);
        }
    },

    async revert() {
        const previous = this.pending?.previous_ip;
        try {
            const res = await fetchAPI('system/network/ipv4/rollback', { method: 'POST', body: {} });
            if (!res.success) throw new Error(res.error || 'Rollback failed');
            this.hideBanner();
            showSuccess(t('ip_reverted', getUiLang()));
            if (previous && previous !== window.location.hostname) {
                setTimeout(() => { window.location.href = `http://${previous}/`; }, 800);
            } else {
                setTimeout(() => window.location.reload(), 800);
            }
        } catch (err) {
            showError(err.data?.error || err.message);
        }
    },

    async checkPending() {
        try {
            const data = await fetchAPI('system/network/ipv4');
            const pending = data?.pending_rollback;
            if (pending && typeof pending === 'object' && Object.keys(pending).length > 0) {
                this.showBanner(pending);
            } else {
                this.hideBanner();
            }
        } catch (err) {
            console.warn('Failed to check pending IPv4 rollback:', err);
        }
    },

    bind() {
        elements.settingsPanel?.addEventListener('click', (e) => {
            if (e.target.closest('#metric-ip-btn')) this.open();
        });
        this.$('network-ip-mode')?.addEventListener('click', (e) => {
            if (e.target.dataset.mode) this.setMode(e.target.dataset.mode);
        });
        this.$('network-ip-apply')?.addEventListener('click', () => this.apply());
        this.$('network-ip-cancel')?.addEventListener('click', () => this.close());
        this.$('network-ip-show-on-display')?.addEventListener('click', async (e) => {
            const btn = e.currentTarget;
            btn.disabled = true;
            try {
                const res = await fetchAPI('system/network/wifi/setup-on-display', { method: 'POST', body: {} });
                if (!res?.success) throw new Error(res?.error || 'Failed');
                showSuccess(t('network_setup_on_display_opened', getUiLang()));
            } catch (err) {
                showError(err.data?.error || err.message);
            } finally {
                btn.disabled = false;
            }
        });
        this.$('network-ip-modal')?.addEventListener('click', (e) => {
            if (e.target.dataset.ipClose) this.close();
        });
        this.$('ip-rollback-confirm')?.addEventListener('click', () => this.confirm());
        this.$('ip-rollback-revert')?.addEventListener('click', () => this.revert());
    },
};

const playlistOverridesController = createPlaylistOverridesController({
    onSaved: ({ playlist_id, has_overrides }) => {
        state.playlistOverridesById.set(Number(playlist_id), Boolean(has_overrides));
        ui.renderPlaylists(state.playlists);
        ui.applyPlaybackStatusFromServer(state.playbackStatus, state.playlists);
    },
});

// Event handlers
const handlers = {
    _volumeCtlBound: false,

    _volumeSnapshot() {
        const ui = state.volumeUi;
        if (ui && ui.holdUntil > Date.now()) {
            return { vol: Math.round(ui.value), muted: Boolean(ui.muted) };
        }
        const sys = state.systemStatus?.audio || {};
        const sysVol = Number(sys.volume_percent);
        const vol = Number.isFinite(sysVol)
            ? Math.round(sysVol)
            : Math.max(0, Math.min(100, Math.round(Number(state.currentSettings?.volume) || 0)));
        const muted = typeof sys.muted === 'boolean'
            ? sys.muted
            : Boolean(state.currentSettings?.mute);
        return { vol, muted };
    },

    _setVolumeUi(value, muted, dirty = {}) {
        const v = Math.max(0, Math.min(100, Math.round(value)));
        const prev = state.volumeUi && state.volumeUi.holdUntil > Date.now() - 5000
            ? state.volumeUi
            : null;
        state.volumeUi = {
            value: v,
            muted: Boolean(muted),
            holdUntil: Date.now() + 5000,
            dirty: {
                volume: Boolean(dirty.volume) || Boolean(prev?.dirty?.volume),
                muted: Boolean(dirty.muted) || Boolean(prev?.dirty?.muted),
            },
        };
        // Immediate feedback without waiting for the next poll.
        const btn = document.getElementById('metric-volume-btn');
        if (btn) {
            const icon = state.volumeUi.muted ? '🔇' : (v <= 0 ? '🔈' : '🔊');
            const iconEl = btn.querySelector('.metric-icon');
            const valEl = btn.querySelector('.metric-value');
            if (iconEl) iconEl.textContent = icon;
            if (valEl) valEl.textContent = state.volumeUi.muted ? t('value_mute', getUiLang()) : `${v}%`;
        }
        clearTimeout(state.volumeUiFlushTimer);
        state.volumeUiFlushTimer = setTimeout(() => this._flushVolumeUi(), 300);
    },

    async _flushVolumeUi() {
        const ui = state.volumeUi;
        if (!ui) return;
        // Send only what changed: a combined {volume, muted} POST triggers
        // "volume raised -> clear global mute" server-side and would erase
        // an explicit mute before it ever persisted.
        const payload = {};
        if (ui.dirty?.volume) payload.volume_percent = Math.round(ui.value);
        if (ui.dirty?.muted) payload.muted = ui.muted;
        if (!Object.keys(payload).length) return;
        try {
            const data = await api.setSystemAudio(payload);
            if (data?.audio) {
                state.systemStatus = state.systemStatus || {};
                state.systemStatus.audio = data.audio;
            }
        } catch (e) {
            console.warn('Volume save failed:', e);
            showError(t('volume_save_failed', getUiLang()));
            return;
        }
        ui.dirty = { volume: false, muted: false };
    },

    _bindVolumeControl() {
        if (this._volumeCtlBound) return;
        this._volumeCtlBound = true;
        document.addEventListener('wheel', (e) => {
            const m = e.target?.closest?.('.metric--volume');
            if (!m) return;
            e.preventDefault();
            const step = e.shiftKey ? 1 : 5;
            const { vol, muted } = this._volumeSnapshot();
            this._setVolumeUi(muted ? vol : vol + (e.deltaY < 0 ? step : -step), false, { volume: true });
        }, { passive: false });
        document.addEventListener('click', (e) => {
            const m = e.target?.closest?.('.metric--volume');
            if (!m) return;
            const { vol, muted } = this._volumeSnapshot();
            if (muted) {
                // Unmute: restore previous level (50% if it was all the way down).
                this._setVolumeUi(vol > 0 ? vol : 50, false, { muted: true });
            } else {
                this._setVolumeUi(vol, true, { muted: true });
            }
            // Mute is a discrete action — save right away instead of waiting
            // out the wheel debounce (user may navigate off immediately).
            clearTimeout(state.volumeUiFlushTimer);
            this._flushVolumeUi();
        });
    },

    async init() {
        try {
            this._bindVolumeControl();
            document.addEventListener('click', (e) => {
                if (e.target?.closest?.('[data-timeline-dismiss]')) ui.closeTimelineModal();
            });
            // Render the playlist grid as soon as the essentials arrive —
            // system/network status can take seconds cold (sudo/nmcli) and
            // must not gate the whole home page.
            const [settings, playlists, playbackStatusResp, overridesRows] = await Promise.all([
                api.getSettings(),
                api.getPlaylists(),
                api.getPlaybackStatus().catch((e) => {
                    console.warn('Failed to load playback status:', e);
                    return null;
                }),
                fetchPlaylistOverrides().catch(() => []),
            ]);
            state.playlistOverridesById = new Map(
                (overridesRows || []).map((r) => [Number(r.playlist_id), Boolean(r.has_overrides)])
            );

            state.currentSettings = settings;
            state.playlists = playlists;
            const innerStatus =
                playbackStatusResp &&
                typeof playbackStatusResp.status === 'object' &&
                playbackStatusResp.status !== null &&
                !Array.isArray(playbackStatusResp.status)
                    ? playbackStatusResp.status
                    : null;
            state.playbackStatus = innerStatus;

            ui.renderSettings(settings, {
                playlists: state.playlists,
                playbackStatus: state.playbackStatus,
                systemStatus: null,
                networkStatus: null,
            });
            ui.renderPlaylists(playlists);
            ui.updateLogo(settings.display?.logo);

            // Sidebar details catch up in the background.
            (async () => {
                const [systemStatusResp, networkStatusResp] = await Promise.all([
                    api.getSystemStatus().catch((e) => {
                        console.warn('Failed to load system status:', e);
                        return null;
                    }),
                    api.getNetworkStatus().catch((e) => {
                        console.warn('Failed to load network status:', e);
                        return null;
                    }),
                ]);
                state.systemStatus =
                    systemStatusResp &&
                    typeof systemStatusResp.status === 'object' &&
                    systemStatusResp.status !== null &&
                    !Array.isArray(systemStatusResp.status)
                        ? systemStatusResp.status
                        : null;
                state.networkStatus =
                    networkStatusResp &&
                    typeof networkStatusResp.network === 'object' &&
                    networkStatusResp.network !== null &&
                    !Array.isArray(networkStatusResp.network)
                        ? networkStatusResp.network
                        : null;
                try {
                    ui.renderSettings(state.currentSettings || settings, {
                        playlists: state.playlists,
                        playbackStatus: state.playbackStatus,
                        systemStatus: state.systemStatus,
                        networkStatus: state.networkStatus,
                    });
                } catch (e) {
                    console.warn('Sidebar refresh failed:', e);
                }
            })();

            initSchedule({ getPlaylists: () => state.playlists });
            this.setupHomeTabs();
            this.setupEventListeners();
            networkIpController.bind();
            playerLabelController.bind();
            playlistOverridesController.bind();
            networkIpController.checkPending();
            document.addEventListener('dsign:language-changed', () => {
                try {
                    ui.refreshLanguageUI();
                } catch (e) {
                    console.warn('Language refresh failed', e);
                }
            });
            this.setupSocketSubscriptions();

            requestAnimationFrame(() => {
                try {
                    ui.applyPlaybackStatusFromServer(state.playbackStatus, state.playlists);
                    ui.updatePreviewImage({ updateTimestamp: true, force: true });
                } catch (e) {
                    console.warn('Initial playback/preview paint failed', e);
                }
                this.startAutoRefresh();
                this.startPreviewRefresh(settings);
            });

        } catch (error) {
            console.error('Initialization failed:', error);
            showError('Failed to initialize application');
        }
    },

    setupHomeTabs() {
        const tabs = document.querySelectorAll(CONFIG.selectors.viewTabs);
        const viewPlaylists = elements.viewPlaylists || document.querySelector(CONFIG.selectors.viewPlaylists);
        const viewSchedule = elements.viewSchedule || document.querySelector(CONFIG.selectors.viewSchedule);
        if (!tabs.length || !viewPlaylists || !viewSchedule) return;

        const switchView = (view) => {
            const next = view === 'schedule' ? 'schedule' : 'playlists';
            state.activeHomeView = next;
            try {
                sessionStorage.setItem('dsign_home_view', next);
            } catch {
                /* ignore */
            }

            tabs.forEach((tab) => {
                const active = tab.dataset.view === next;
                tab.classList.toggle('active', active);
                tab.setAttribute('aria-selected', active ? 'true' : 'false');
            });

            const showPlaylists = next === 'playlists';
            document.querySelector('.home-main')?.classList.toggle('home-main--schedule', !showPlaylists);
            document.querySelector('.home-layout')?.classList.toggle('home-layout--schedule', !showPlaylists);
            viewPlaylists.hidden = !showPlaylists;
            viewPlaylists.classList.toggle('home-view-content--hidden', !showPlaylists);
            viewSchedule.hidden = showPlaylists;
            viewSchedule.classList.toggle('home-view-content--hidden', showPlaylists);

            if (showPlaylists) {
                hideScheduleView();
            } else {
                showScheduleView();
            }
        };

        tabs.forEach((tab) => {
            tab.addEventListener('click', () => switchView(tab.dataset.view));
        });

        let initial = 'playlists';
        try {
            const stored = sessionStorage.getItem('dsign_home_view');
            if (stored === 'schedule' || stored === 'playlists') initial = stored;
        } catch {
            /* ignore */
        }
        switchView(initial);
    },

    setupEventListeners() {
        elements.returnToScheduleBtn?.addEventListener('click', async () => {
            const btn = elements.returnToScheduleBtn;
            if (!btn || btn.disabled) return;
            btn.disabled = true;
            try {
                // Server accepts immediately; schedule play runs in background.
                const resp = await api.returnToSchedule();
                if (!resp?.success) throw new Error(resp?.error || t('return_to_schedule_err', getUiLang()));
                showAlert(t('return_to_schedule_ok', getUiLang()), 'success');
                const refreshStatus = async () => {
                    const statusResp = await api.getPlaybackStatus().catch(() => null);
                    const inner =
                        statusResp?.status && typeof statusResp.status === 'object'
                            ? statusResp.status
                            : null;
                    if (!inner) return;
                    state.playbackStatus = inner;
                    ui.applyPlaybackStatusFromServer(state.playbackStatus, state.playlists);
                };
                await refreshStatus();
                // Schedule evaluate/play may land a moment later — one delayed refresh.
                setTimeout(() => { refreshStatus(); }, 1500);
            } catch (err) {
                showError(err.message || t('return_to_schedule_err', getUiLang()));
            } finally {
                if (btn) btn.disabled = false;
            }
        });

        // Playlist modal
        elements.createPlaylistBtn?.addEventListener('click', () => {
            ui.toggleModal(true);
        });

        elements.modalClose?.addEventListener('click', () => {
            ui.toggleModal(false);
        });

        window.addEventListener('click', (e) => {
            if (e.target === elements.modal) {
                ui.toggleModal(false);
            }
        });

        // Create playlist form
        elements.playlistForm?.addEventListener('submit', async (e) => {
            e.preventDefault();
            const formData = new FormData(elements.playlistForm);
            
            try {
                const response = await api.createPlaylist({
                    name: formData.get('name'),
                    customer: formData.get('customer') || ''
                });

                state.playlists = sortPlaylistsByOrder([...state.playlists, {
                    id: response.playlist_id,
                    name: formData.get('name'),
                    customer: formData.get('customer') || '',
                    files_count: 0,
                    sort_order: state.playlists.length,
                }]);
                
                ui.renderPlaylists(state.playlists);
                ui.applyPlaybackStatusFromServer(state.playbackStatus, state.playlists);
                ui.toggleModal(false);
                elements.playlistForm.reset();
                showAlert('Playlist created successfully', 'success');
            } catch (error) {
                showError('Failed to create playlist: ' + error.message);
            }
        });

        elements.logoReplaceBtn?.addEventListener('click', () => {
            elements.logoFileInput?.click();
        });

        elements.logoFileInput?.addEventListener('change', async (e) => {
            const file = e.target.files && e.target.files[0] ? e.target.files[0] : null;
            if (!file) return;

            if (!file.type.match('image.*')) {
                showError('Only image files are allowed');
                e.target.value = '';
                return;
            }

            if (file.size > 10 * 1024 * 1024) {
                showError('File size should be less than 10MB');
                e.target.value = '';
                return;
            }

            ui.previewLogo(file);
            ui.setLogoUploadBusy(true);

            try {
                const formData = new FormData(elements.logoForm);
                const result = await api.uploadLogo(formData);

                state.fallbackLogoUsed = false;
                state.logoLoadAttempts = 0;

                ui.updateLogo(result.filename);
                ui.updatePreviewImage({ updateTimestamp: true, force: true });
                showAlert('Logo updated successfully', 'success');

                const settings = await api.getSettings();
                state.currentSettings = settings;
                ui.renderSettings(settings, {
                    playlists: state.playlists,
                    playbackStatus: state.playbackStatus,
                    systemStatus: state.systemStatus,
                    networkStatus: state.networkStatus,
                });
            } catch (error) {
                console.error('Logo upload failed:', error);
                showError('Failed to upload logo: ' + error.message);
                ui.updateLogo(state.currentSettings?.display?.logo);
            } finally {
                e.target.value = '';
                ui.setLogoUploadBusy(false);
            }
        });

        this.setupPlaylistDragDrop();

        // Refresh preview button
        elements.refreshPreviewBtn?.addEventListener('click', async () => {
            if (state.isPreviewRefreshing) return;
            // Server asked us to back off (auto-preview cooldown or rate limit).
            const cooldownLeft = (state.previewCaptureCooldownUntil || 0) - Date.now();
            if (cooldownLeft > 0) {
                showAlert(`Preview cooldown: ${Math.ceil(cooldownLeft / 1000)}s`, 'info');
                return;
            }

            try {
                elements.refreshPreviewBtn.disabled = true;

                const r = await api.refreshPreview();
                const now = Date.now();
                const retryMs = Math.max(0, Math.round((r?.retry_in_sec || 0) * 1000));
                if (r?.skipped) {
                    // Capture was throttled on server; just reload existing image and inform user.
                    state.previewCaptureCooldownUntil = now + retryMs;
                    ui.updatePreviewImage({ updateTimestamp: false, force: true });
                    showAlert('Preview is up to date', 'info');
                } else if (r?.success) {
                    setTimeout(() => ui.updatePreviewImage({ updateTimestamp: true, force: true }), 1200);
                    showAlert('Preview refreshed', 'success');
                } else {
                    throw new Error(r?.error || 'Preview refresh failed');
                }
            } catch (error) {
                console.warn('Failed to refresh preview:', error);
                if (String(error && error.message || error).includes('429')) {
                    state.previewCaptureCooldownUntil = Date.now() + 30000;
                    showError('Preview capture is rate-limited — wait ~30s');
                } else {
                    showError('Failed to refresh preview');
                }
            } finally {
                elements.refreshPreviewBtn.disabled = false;
            }
        });

        // Playlist actions
        elements.playlistCards?.addEventListener('click', async (e) => {
            // The playing status badge opens the video timeline (seek).
            if (e.target.closest?.('.card-status--clickable')) {
                ui.openTimelineModal().catch((err) => console.warn('timeline:', err));
                return;
            }
            const btn = e.target.closest('button');
            if (!btn || !btn.dataset.id) return;

            const playlistId = btn.dataset.id;
            
            try {
                if (btn.classList.contains('play')) {
                    // Offer resume-from-pause when a saved position exists.
                    // That includes the "still paused on this playlist" case:
                    // users naturally press the Play triangle to continue.
                    const samePlaylist = Number(state.playbackStatus?.playlist_id) === Number(playlistId);
                    const isCurrentPlaying = samePlaylist
                        && String(state.playbackStatus?.status) === 'playing'
                        && !state.playbackStatus?.paused;
                    const isPausedHere = samePlaylist && Boolean(state.playbackStatus?.paused);
                    let pauseRow = null;
                    if (!isCurrentPlaying) {
                        try {
                            const ps = await api.getPauseState();
                            pauseRow = (ps?.items || []).find(
                                (r) => Number(r.playlist_id) === Number(playlistId)
                            ) || null;
                        } catch (e) { pauseRow = null; }
                    }
                    const refreshStatus = async () => {
                        const statusResp = await api.getPlaybackStatus().catch(() => null);
                        const inner = statusResp?.status && typeof statusResp.status === 'object'
                            ? statusResp.status : null;
                        if (inner) {
                            state.playbackStatus = inner;
                            ui.applyPlaybackStatusFromServer(state.playbackStatus, state.playlists);
                        }
                    };
                    const doStart = async (resume) => {
                        await api.startPlayback(playlistId, resume);
                        state.playbackStatus = {
                            status: 'playing',
                            playlist_id: Number(playlistId),
                            source: 'manual',
                            rule_id: null,
                        };
                        ui.applyPlaybackStatusFromServer(state.playbackStatus, state.playlists);
                        ui.renderSettings(state.currentSettings, {
                            playlists: state.playlists,
                            playbackStatus: state.playbackStatus,
                            systemStatus: state.systemStatus,
                            networkStatus: state.networkStatus,
                        });
                        showAlert(resume ? 'Playback resumed' : 'Playback started', 'success');
                    };
                    if (pauseRow && Number(pauseRow.position_sec) > 1) {
                        if (isPausedHere) {
                            // Live pause: "continue" unfreezes in place — no
                            // stream reload; "start over" restarts the playlist.
                            ui.showResumeModal(pauseRow, async (resume) => {
                                if (resume) {
                                    const r = await api.resumePlayback();
                                    if (r && r.success) {
                                        await refreshStatus();
                                        showAlert('Playback resumed', 'success');
                                    } else {
                                        showError((r && r.error) || 'Resume failed');
                                    }
                                } else {
                                    await doStart(false);
                                }
                            });
                        } else {
                            ui.showResumeModal(pauseRow, doStart);
                        }
                    } else {
                        // Server clears a trivial (<1s) saved position on
                        // resume=false — a single request covers both cases.
                        await doStart(false);
                    }

                } else if (btn.classList.contains('pause')) {
                    // Toggle: pause during playback, resume while paused.
                    const cardEl = btn.closest('.playlist-card');
                    const isPaused = Boolean(
                        cardEl && cardEl.querySelector('.card-status.status-paused')
                    );
                    const r = isPaused
                        ? await api.resumePlayback()
                        : await api.pausePlayback();
                    if (r && r.success) {
                        showAlert(isPaused ? 'Playback resumed' : 'Playback paused', 'info');
                        const statusResp = await api.getPlaybackStatus().catch(() => null);
                        const inner = statusResp?.status && typeof statusResp.status === 'object'
                            ? statusResp.status : null;
                        if (inner) {
                            state.playbackStatus = inner;
                            ui.applyPlaybackStatusFromServer(state.playbackStatus, state.playlists);
                        }
                    } else {
                        showError((r && r.error) || (isPaused ? 'Resume failed' : 'Pause failed'));
                    }

                } else if (btn.classList.contains('stop')) {
                    await api.stopPlayback();
                    state.playbackStatus = {
                        status: 'stopped',
                        playlist_id: Number(playlistId)
                    };
                    ui.applyPlaybackStatusFromServer(state.playbackStatus, state.playlists);
                    ui.renderSettings(state.currentSettings, {
                        playlists: state.playlists,
                        playbackStatus: state.playbackStatus,
                        systemStatus: state.systemStatus,
                        networkStatus: state.networkStatus,
                    });
                    showAlert('Playback stopped', 'info');
                    
                } else if (btn.classList.contains('edit')) {
                    window.location.href = `/playlist/${playlistId}`;

                } else if (btn.classList.contains('settings')) {
                    const playlist = state.playlists.find((p) => Number(p.id) === Number(playlistId));
                    if (playlist) playlistOverridesController.open(playlist);

                } else if (btn.classList.contains('delete')) {
                    if (confirm('Are you sure you want to delete this playlist?')) {
                        try {
                            // Show loading state
                            setBtnIconText(btn, '…');
                            btn.disabled = true;

                            const delResult = await api.deletePlaylist(playlistId);
                            if (delResult && typeof delResult === 'object' && delResult.success === false) {
                                throw new Error(delResult.error || 'Delete failed');
                            }
                            
                            // Remove the playlist row immediately
                            const card = document.querySelector(`.playlist-card[data-id="${playlistId}"]`);
                            if (card) {
                                card.remove();
                            }
                            
                            // Update state
                            state.playlists = state.playlists.filter(p => p.id !== playlistId);
                            if (
                                state.playbackStatus &&
                                String(state.playbackStatus.playlist_id) === String(playlistId)
                            ) {
                                state.playbackStatus = null;
                            }
                            ui.applyPlaybackStatusFromServer(state.playbackStatus, state.playlists);
                            showAlert('Playlist deleted', 'info');
                        } catch (error) {
                            console.error('Delete failed:', error);
                            showError('Failed to delete playlist: ' + (error.details || error.message));
                            
                            // Reset button state
                            setBtnIconText(btn, '🗑');
                            btn.disabled = false;
                        }
                    }
                }
            } catch (error) {
                console.error('Action failed:', error);
                showError(error.status === 403 ? 
                    'Permission denied' : 'Action failed: ' + error.message);
            }
        });
    },

    setupPlaylistDragDrop() {
        const grid = elements.playlistCards;
        if (!grid || grid.dataset.dndBound === '1') return;
        grid.dataset.dndBound = '1';

        let draggedId = null;
        let dragOverCard = null;

        const blockDragTarget = (el) => el?.closest?.('button, a, input, textarea, select, label');

        grid.addEventListener('dragstart', (e) => {
            const card = e.target.closest('.playlist-card');
            if (!card || blockDragTarget(e.target)) {
                e.preventDefault();
                return;
            }
            draggedId = card.dataset.id;
            card.classList.add('is-dragging');
            e.dataTransfer.effectAllowed = 'move';
            e.dataTransfer.setData('text/plain', draggedId);
        });

        grid.addEventListener('dragend', () => {
            grid.querySelectorAll('.playlist-card.is-dragging').forEach((c) => c.classList.remove('is-dragging'));
            dragOverCard?.classList.remove('is-drag-over');
            dragOverCard = null;
            draggedId = null;
        });

        grid.addEventListener('dragover', (e) => {
            e.preventDefault();
            const card = e.target.closest('.playlist-card');
            const dragging = grid.querySelector('.playlist-card.is-dragging');
            if (!card || !dragging || card === dragging) return;
            e.dataTransfer.dropEffect = 'move';
            if (dragOverCard && dragOverCard !== card) {
                dragOverCard.classList.remove('is-drag-over');
            }
            dragOverCard = card;
            card.classList.add('is-drag-over');
            const rect = card.getBoundingClientRect();
            const after = e.clientY - rect.top > rect.height / 2;
            if (after) {
                card.after(dragging);
            } else {
                card.before(dragging);
            }
        });

        grid.addEventListener('dragleave', (e) => {
            const card = e.target.closest('.playlist-card');
            if (card && card === dragOverCard && !card.contains(e.relatedTarget)) {
                card.classList.remove('is-drag-over');
                if (dragOverCard === card) dragOverCard = null;
            }
        });

        grid.addEventListener('drop', async (e) => {
            e.preventDefault();
            dragOverCard?.classList.remove('is-drag-over');
            dragOverCard = null;
            grid.querySelectorAll('.playlist-card.is-dragging').forEach((c) => c.classList.remove('is-dragging'));

            if (!draggedId) return;

            const orderIds = [...grid.querySelectorAll('.playlist-card')].map((c) => Number(c.dataset.id));
            const prevPlaylists = state.playlists.map((p) => ({ ...p }));
            state.playlists = playlistsFromDomOrder(orderIds, state.playlists);

            try {
                const result = await api.reorderPlaylists(orderIds);
                if (!result?.success) {
                    throw new Error(result?.error || 'Reorder failed');
                }
                state.playlists = state.playlists.map((p, idx) => ({ ...p, sort_order: idx }));
            } catch (err) {
                console.warn('Playlist reorder failed:', err);
                state.playlists = prevPlaylists;
                ui.renderPlaylists(state.playlists);
                ui.applyPlaybackStatusFromServer(state.playbackStatus, state.playlists);
                showError('Failed to save playlist order');
            }
            draggedId = null;
        });
    },

    setupSocketSubscriptions() {
        // Socket manager is attached to window.App by base init.
        const sockets = window.App?.Sockets;
        if (!sockets || typeof sockets.on !== 'function') return;
        state.sockets = sockets;

        sockets.on('connect', () => {
            state.usingSocketPush = true;
            this.startAutoRefresh();
        });
        sockets.on('disconnect', () => {
            state.usingSocketPush = false;
            this.startAutoRefresh();
        });
        sockets.on('playback_update', (payload) => {
            // Merge so a partial emit (missing source) does not wipe badge attribution.
            if (payload && typeof payload === 'object') {
                state.playbackStatus = { ...(state.playbackStatus || {}), ...payload };
            }
            try {
                ui.applyPlaybackStatusFromServer(state.playbackStatus, state.playlists);
                ui.renderSettings(state.currentSettings, {
                    playlists: state.playlists,
                    playbackStatus: state.playbackStatus,
                    systemStatus: state.systemStatus,
                    networkStatus: state.networkStatus,
                });
            } catch (e) {
                console.warn('Failed to apply socket playback update:', e);
            }
        });
    },

    startAutoRefresh() {
        // Stop previous loop (if any).
        if (state.refreshIntervalId) {
            clearInterval(state.refreshIntervalId);
            state.refreshIntervalId = null;
        }
        if (state.refreshTimerId) {
            clearTimeout(state.refreshTimerId);
            state.refreshTimerId = null;
        }

        const isPlaying = () => {
            const s = state.playbackStatus || {};
            const v = (s.status || s.state || s.mode || '').toString().toLowerCase();
            return v === 'playing' || v === 'play';
        };

        const computeBaseIntervalMs = () => {
            if (state.usingSocketPush) return CONFIG.refreshIntervalSocketFallbackMs;
            return isPlaying() ? CONFIG.refreshIntervalActiveMs : CONFIG.refreshIntervalIdleMs;
        };

        const scheduleNext = (delayMs) => {
            const safeDelay = Math.max(3000, Number(delayMs) || 0);
            state.refreshTimerId = setTimeout(tick, safeDelay);
        };

        const tick = async () => {
            // Prevent overlapping refreshes (important when network is slow).
            if (state.refreshInFlight) {
                scheduleNext(computeBaseIntervalMs());
                return;
            }
            state.refreshInFlight = true;

            try {
                state.autoRefreshTickCount = (state.autoRefreshTickCount || 0) + 1;
                const tickN = state.autoRefreshTickCount;
                const settingsEvery = Math.max(1, Number(CONFIG.settingsPollEveryNTicks) || 6);
                const shouldFetchSettings =
                    tickN === 1 || tickN % settingsEvery === 0;

                const [settings, playbackStatusResp, systemStatusResp, networkStatusResp] = await Promise.all([
                    shouldFetchSettings
                        ? api.getSettings().catch(() => state.currentSettings)
                        : Promise.resolve(state.currentSettings),
                    api.getPlaybackStatus().catch(() => null),
                    api.getSystemStatus().catch(() => null),
                    api.getNetworkStatus().catch(() => null),
                ]);

                const latestPlaybackStatus =
                    playbackStatusResp &&
                    typeof playbackStatusResp.status === 'object' &&
                    playbackStatusResp.status !== null &&
                    !Array.isArray(playbackStatusResp.status)
                        ? playbackStatusResp.status
                        : state.playbackStatus;
                const latestSystemStatus =
                    systemStatusResp &&
                    typeof systemStatusResp.status === 'object' &&
                    systemStatusResp.status !== null &&
                    !Array.isArray(systemStatusResp.status)
                        ? systemStatusResp.status
                        : state.systemStatus;
                const latestNetworkStatus =
                    networkStatusResp &&
                    typeof networkStatusResp.network === 'object' &&
                    networkStatusResp.network !== null &&
                    !Array.isArray(networkStatusResp.network)
                        ? networkStatusResp.network
                        : state.networkStatus;

                const settingsChanged = JSON.stringify(state.currentSettings) !== JSON.stringify(settings);
                const playbackChanged = JSON.stringify(state.playbackStatus) !== JSON.stringify(latestPlaybackStatus);
                const systemChanged = JSON.stringify(state.systemStatus) !== JSON.stringify(latestSystemStatus);
                const networkChanged = JSON.stringify(state.networkStatus) !== JSON.stringify(latestNetworkStatus);

                if (settingsChanged) {
                    state.currentSettings = settings;
                    ui.updateLogo(settings.display?.logo);
                    // If Auto preview interval changed in Settings, reflect it here.
                    this.startPreviewRefresh(settings);
                }
                state.playbackStatus = latestPlaybackStatus;
                state.systemStatus = latestSystemStatus;
                state.networkStatus = latestNetworkStatus;

                if (settingsChanged || playbackChanged || systemChanged || networkChanged) {
                    ui.applyPlaybackStatusFromServer(state.playbackStatus, state.playlists);
                    ui.renderSettings(state.currentSettings, {
                        playlists: state.playlists,
                        playbackStatus: state.playbackStatus,
                        systemStatus: state.systemStatus,
                        networkStatus: state.networkStatus,
                    });
                }
            } catch (error) {
                console.error('Auto-refresh failed:', error);
                // Exponential backoff on failures to avoid flooding the browser/server.
                state.refreshBackoffMs = state.refreshBackoffMs ? Math.min(state.refreshBackoffMs * 2, 60000) : 2000;
            } finally {
                state.refreshInFlight = false;
            }
            const base = computeBaseIntervalMs();
            const delay = Math.max(base, state.refreshBackoffMs || 0);
            scheduleNext(delay);
        };

        state.refreshBackoffMs = 0;
        scheduleNext(computeBaseIntervalMs());
    },

    startPreviewRefresh(settings) {
        if (state.previewRefreshId) {
            clearInterval(state.previewRefreshId);
            state.previewRefreshId = null;
        }

        const intervalSec = Number(settings?.display?.preview_auto_interval_sec || 0);
        // If Auto preview is Off, do not background-refresh the preview image.
        if (!intervalSec) return;

        const intervalMs = Math.max(15000, intervalSec * 1000);
        state.previewRefreshId = setInterval(() => {
            if (Date.now() < (state.previewCaptureCooldownUntil || 0)) return;
            ui.updatePreviewImage({ updateTimestamp: true, force: false });
        }, intervalMs);
    },

    cleanup() {
        if (state.refreshIntervalId) {
            clearInterval(state.refreshIntervalId);
        }
        if (state.refreshTimerId) {
            clearTimeout(state.refreshTimerId);
        }
        if (state.previewRefreshId) {
            clearInterval(state.previewRefreshId);
        }
    }
};

// Initialize the application when DOM is ready
document.addEventListener('DOMContentLoaded', () => {
    handlers.init();
});

// Cleanup when page unloads
window.addEventListener('beforeunload', () => {
    handlers.cleanup();
});

export { api, ui, handlers, CONFIG, state, elements };