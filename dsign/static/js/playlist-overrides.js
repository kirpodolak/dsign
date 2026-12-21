import { showAlert } from './utils/alerts.js';
import { fetchAPI } from './utils/api.js';
import { t, getUiLang } from './i18n.js?v=20261221a';

const OUT_MAP = {
    auto: { dwidth: null, dheight: null },
    '1080p': { dwidth: 1920, dheight: 1080 },
    '720p': { dwidth: 1280, dheight: 720 },
};

function outPresetOf(overrides) {
    const w = overrides?.dwidth ?? null;
    const h = overrides?.dheight ?? null;
    if (w === 1920 && h === 1080) return '1080p';
    if (w === 1280 && h === 720) return '720p';
    return 'auto';
}

export async function fetchPlaylistOverrides() {
    const data = await fetchAPI('playlists/overrides');
    if (!data?.success) throw new Error(data?.error || 'Failed to load playlist overrides');
    return Array.isArray(data.playlists) ? data.playlists : [];
}

export function createPlaylistOverridesController({ onSaved } = {}) {
    const $ = (id) => document.getElementById(id);
    let currentPlaylistId = null;
    let busy = false;

    function setSeg(name, value) {
        const seg = document.querySelector(`#playlist-overrides-modal [data-ov-seg="${name}"]`);
        if (!seg) return;
        seg.querySelectorAll('button').forEach((btn) => {
            btn.classList.toggle('active', String(btn.dataset.value) === String(value));
        });
    }

    function getSeg(name, fallback) {
        const seg = document.querySelector(`#playlist-overrides-modal [data-ov-seg="${name}"]`);
        return seg?.querySelector('button.active')?.dataset?.value ?? fallback;
    }

    function syncEnabledState() {
        const enabled = Boolean($('pl-ov-enabled')?.checked);
        const fields = $('pl-ov-fields');
        if (fields) {
            fields.classList.toggle('is-disabled', !enabled);
            fields.querySelectorAll('button').forEach((b) => { b.disabled = !enabled; });
        }
    }

    function showError(msg) {
        const box = $('pl-ov-error');
        if (!box) return;
        box.textContent = msg || '';
        box.hidden = !msg;
    }

    function setBusy(value) {
        busy = value;
        const btn = $('pl-ov-save');
        if (btn) {
            btn.disabled = value;
            btn.textContent = value ? t('saving_ellipsis', getUiLang()) : t('btn_save', getUiLang());
        }
    }

    function close() {
        if (busy) return;
        const modal = $('playlist-overrides-modal');
        if (modal) modal.hidden = true;
        currentPlaylistId = null;
        showError('');
    }

    async function open(playlist) {
        const pid = Number(playlist?.id);
        if (!pid) return;
        currentPlaylistId = pid;
        showError('');
        const modal = $('playlist-overrides-modal');
        if (!modal) return;

        const nameEl = $('pl-ov-playlist-name');
        if (nameEl) nameEl.textContent = playlist.name || `#${pid}`;
        modal.hidden = false;

        try {
            const rows = await fetchPlaylistOverrides();
            if (currentPlaylistId !== pid) return;
            const row = rows.find((r) => Number(r.playlist_id) === pid) || {};
            const ov = row.overrides || {};
            const enabled = Boolean(row.has_overrides);
            const rotate = Number(ov.video_rotate ?? 0);
            const panscan = Number(ov.panscan ?? 0);

            $('pl-ov-enabled').checked = enabled;
            setSeg('rotate', [0, 90, 180, 270].includes(rotate) ? rotate : 0);
            setSeg('fit', panscan >= 0.5 ? '1' : '0');
            setSeg('mute', ov.mute ? '1' : '0');
            setSeg('out', outPresetOf(ov));
            syncEnabledState();
        } catch (err) {
            showError(err.message || 'Failed to load playlist settings');
        }
    }

    async function save() {
        if (busy || !currentPlaylistId) return;
        showError('');
        const enabled = Boolean($('pl-ov-enabled')?.checked);
        const out = OUT_MAP[getSeg('out', 'auto')] || OUT_MAP.auto;
        const payload = {
            playlist_id: currentPlaylistId,
            enabled,
            video_rotate: Number(getSeg('rotate', '0')),
            panscan: Number(getSeg('fit', '0')),
            mute: getSeg('mute', '0') === '1',
            dwidth: out.dwidth,
            dheight: out.dheight,
        };

        setBusy(true);
        try {
            const res = await fetchAPI('playlists/overrides', { method: 'POST', body: payload });
            if (!res?.success) throw new Error(res?.error || 'Save failed');
            const savedId = currentPlaylistId;
            setBusy(false);
            close();
            showAlert(t('pl_ov_saved', getUiLang()), 'success');
            if (typeof onSaved === 'function') {
                onSaved({ playlist_id: savedId, has_overrides: enabled });
            }
        } catch (err) {
            showError(err.data?.error || err.message);
            setBusy(false);
        }
    }

    function bind() {
        $('pl-ov-enabled')?.addEventListener('change', syncEnabledState);
        $('pl-ov-save')?.addEventListener('click', () => save());
        $('pl-ov-cancel')?.addEventListener('click', close);
        $('playlist-overrides-modal')?.addEventListener('click', (e) => {
            if (e.target.dataset.plOvClose) close();
            const btn = e.target.closest('[data-ov-seg] button');
            if (btn && !btn.disabled) {
                setSeg(btn.closest('[data-ov-seg]').dataset.ovSeg, btn.dataset.value);
            }
        });
        document.addEventListener('keydown', (e) => {
            if (e.key === 'Escape' && !$('playlist-overrides-modal')?.hidden) close();
        });
    }

    return { open, close, bind };
}
