/**
 * The bounds the devices hold themselves to, and the way to change one.
 *
 * Each bound was a constant in the device layer: the SPIM head's floor, the
 * focus range, each laser line's power. A bound found wrong at the bench
 * could only be changed in source. They are listed, every one, in Settings
 * (#op-limits-host), and each panel on Scope opens the same editor on its
 * own bounds, in a dialog:
 *
 *     <button data-limits-open="spim_head,spim_head_typed">limits</button>
 *
 * The server owns all of it (GET/POST /api/devices/limits): which bounds
 * there are, what they are, whether one may be changed now. This draws what
 * it is told and keeps no number of its own. A change is two presses: the
 * numbers, then a line saying what was and what will be.
 *
 * The XY region is in the list as two bounds, one an axis. This is the one
 * place it is set; the map draws it. With the stage not read there is no
 * region to show, and the list says so.
 */
const LimitsPanel = (() => {
    'use strict';

    const URL = '/api/devices/limits';

    let host = null;          // the whole list, in Settings
    let dlg = null;           // a panel's own bounds, on Scope
    let dlgKeys = [];
    let data = { limits: [], running: false, last: null };
    let editing = null;       // the key whose row is open
    let confirming = null;    // {lo, hi} typed and waiting for the second press
    let failed = '';          // why the last set was refused, in the server's words
    let busy = false;

    const $ = id => document.getElementById(id);
    const esc = s => (typeof escapeHtml === 'function') ? escapeHtml(String(s == null ? '' : s)) : String(s == null ? '' : s);
    const n = v => (v == null || !Number.isFinite(Number(v))) ? null : Number(v);
    const fmt = v => (n(v) == null ? '?' : String(Math.round(n(v) * 100) / 100).replace('-', '−'));
    const range = (r, lo, hi) => `${fmt(lo)} … ${fmt(hi)} ${esc(r.unit)}`;

    /** What a change does, in a sentence: which end moves, and which way. */
    function changeWords(r, lo, hi) {
        const parts = [];
        if (lo !== r.lo) parts.push(`low bound ${fmt(r.lo)} → ${fmt(lo)} ${r.unit}`);
        if (hi !== r.hi) parts.push(`high bound ${fmt(r.hi)} → ${fmt(hi)} ${r.unit}`);
        return parts.length ? parts.join(', ') : 'no change';
    }

    /** Why these numbers cannot be asked for, or '' — the server checks again. */
    function problem(r, lo, hi) {
        if (lo == null || hi == null) return 'Both bounds are numbers.';
        if (lo >= hi) return 'The low bound must be below the high bound.';
        if (n(r.now) != null && (r.now < lo || r.now > hi)) {
            return `${r.label} is at ${fmt(r.now)} ${r.unit}, outside that: bring it inside first.`;
        }
        return '';
    }

    function rowHtml(r) {
        const own = r.set_at ? ` title="Set ${esc(r.set_at)}${r.by ? ' by ' + esc(r.by) : ''}; shipped as ${fmt(r.shipped_lo)} … ${fmt(r.shipped_hi)} ${esc(r.unit)}"` : '';
        const now = n(r.now) != null ? `now ${fmt(r.now)}` : '';
        const open = editing === r.key;
        const head = `<div class="lim-row" data-k="${esc(r.key)}">
            <span class="lim-what" title="${esc(r.note)}">${esc(r.label)}</span>
            <span class="lim-val${r.set_at ? ' is-own' : ''}"${own}>${range(r, r.lo, r.hi)}</span>
            <span class="lim-now">${now}</span>
            <button class="op-btn op-btn-quiet" type="button" data-lim-edit="${esc(r.key)}"
                    ${data.running || busy ? 'disabled' : ''} aria-expanded="${open}">${open ? 'Close' : 'Edit'}</button>
          </div>`;
        if (!open) return head;
        if (confirming) {
            return head + `<div class="lim-edit">
                <div class="lim-warn">${esc(r.label)}: ${esc(changeWords(r, confirming.lo, confirming.hi))}.
                  <small>${esc(r.note)} Every move after this is held to the new bound.</small></div>
                <div class="lim-foot">
                  <button class="op-btn" type="button" data-lim-back>Back</button>
                  <button class="op-btn op-btn-primary" type="button" data-lim-set ${busy ? 'disabled' : ''}>Set ${range(r, confirming.lo, confirming.hi)}</button>
                </div></div>`;
        }
        // "Where it is" as the low bound: the head brought down by the steps,
        // watching the picture, is the bound a person has just verified.
        const here = r.key === 'spim_head' && n(r.now) != null
            ? `<button class="op-btn op-btn-quiet" type="button" data-lim-here title="Make where the head is now its floor">Floor = where it is</button>` : '';
        return head + `<div class="lim-edit">
            <div class="lim-fields">
              <label>Low <input class="op-numbox" type="number" step="any" data-lim-lo value="${esc(r.lo)}"></label>
              <label>High <input class="op-numbox" type="number" step="any" data-lim-hi value="${esc(r.hi)}"></label>
              <span class="op-unit">${esc(r.unit)}</span>${here}
            </div>
            <div class="op-cap">${esc(r.note)} Shipped as ${range(r, r.shipped_lo, r.shipped_hi)}.</div>
            ${failed ? `<div class="op-cap op-cap-warn" role="alert">${esc(failed)}</div>` : ''}
            <div class="lim-foot">
              <button class="op-btn op-btn-primary" type="button" data-lim-next>Review change</button>
            </div></div>`;
    }

    const RUNNING = '<span class="op-cap-warn">A run is going: bounds cannot be changed until it ends.</span>';

    function render() {
        if (host) {
            const last = data.last
                ? `Last changed: ${esc((data.limits.find(r => r.key === data.last.key) || {}).label || data.last.key)} `
                  + `${fmt(data.last.was_lo)} … ${fmt(data.last.was_hi)} → ${fmt(data.last.lo)} … ${fmt(data.last.hi)}, `
                  + `${esc(String(data.last.set_at || '').replace('T', ' '))}${data.last.by ? ', by ' + esc(data.last.by) : ''}`
                : 'No bound has been changed on this rig: these are the ones the code ships with.';
            host.innerHTML = data.limits.map(rowHtml).join('')
                + (data.limits.some(r => r.key === 'xy_x') ? '' : `<div class="lim-row"><span class="lim-what">XY stage</span>
                     <span class="lim-val lim-wide">not read: the region shows once the microscope is connected</span></div>`)
                + `<div class="lim-last">${data.running ? RUNNING : last}</div>`;
        }
        if (dlg && dlg.open) {
            const rows = data.limits.filter(r => dlgKeys.includes(r.key));
            // The XY region is read from the stage, not from the rig's file: with
            // the microscope not connected it is missing, and that is said.
            const unread = dlgKeys.some(k => !rows.some(r => r.key === k));
            dlg.querySelector('[data-lim-body]').innerHTML = rows.map(rowHtml).join('')
                + (unread ? `<div class="op-cap op-cap-warn">${dlgKeys.some(k => k.startsWith('xy_')) ? 'The XY region' : 'A bound here'} is not read: the microscope is not connected.</div>` : '')
                + (data.running ? `<div class="lim-last">${RUNNING}</div>` : '');
        }
    }

    async function refresh() {
        try {
            const r = await fetch(URL);
            if (!r.ok) throw new Error(String(r.status));
            const d = await r.json();
            data = { limits: d.limits || [], running: !!d.running, last: d.last || null };
        } catch (e) {
            console.debug('limits not read', e);
        }
        render();
    }

    async function set(key, lo, hi) {
        busy = true; render();
        try {
            const r = await fetch(URL, {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ key, lo, hi }),
            });
            const d = await r.json().catch(() => ({}));
            if (!r.ok) throw new Error(d.detail || `refused (${r.status})`);
            failed = ''; editing = null; confirming = null;
            // The map draws the XY region from this store: have it read the new one.
            if (typeof XYLimitsState !== 'undefined') XYLimitsState.read();
            // The panels that draw a bound (the head's gauge, the light) read theirs again.
            if (typeof SharedState !== 'undefined') SharedState.set('deviceLimits', Date.now());
            if (typeof showGentlyToast === 'function') showGentlyToast('Bound set: every move after this is held to it');
        } catch (e) {
            failed = e.message || String(e); confirming = null;
        } finally {
            busy = false;
        }
        await refresh();
    }

    async function onClick(e) {
        const root = e.currentTarget;
        const t = e.target.closest('button');
        if (!t || !root.contains(t)) return;
        const row = data.limits.find(r => r.key === editing);
        if (t.dataset.limClose !== undefined) {
            dlg.close();
        } else if (t.dataset.limEdit) {
            const key = editing === t.dataset.limEdit ? null : t.dataset.limEdit;
            editing = null; confirming = null; failed = '';
            // Read first: the fields open on the bound and the reading as they are now.
            if (key) await refresh();
            editing = key;
            render();
        } else if (t.dataset.limHere !== undefined && row) {
            const lo = root.querySelector('[data-lim-lo]');
            if (lo) lo.value = row.now;
        } else if (t.dataset.limNext !== undefined && row) {
            const lo = n(root.querySelector('[data-lim-lo]').value), hi = n(root.querySelector('[data-lim-hi]').value);
            failed = problem(row, lo, hi) || (lo === row.lo && hi === row.hi ? 'That is the bound it has.' : '');
            confirming = failed ? null : { lo, hi };
            render();
        } else if (t.dataset.limBack !== undefined) {
            confirming = null; render();
        } else if (t.dataset.limSet !== undefined && row && confirming) {
            set(row.key, confirming.lo, confirming.hi);
        }
    }

    /** A panel's own bounds, in a dialog over the page. One bound opens ready to type in. */
    async function open(keys) {
        if (!dlg) {
            dlg = document.createElement('dialog');
            dlg.className = 'operate lim-dialog';
            dlg.innerHTML = `<div class="lim-dialog-head"><h3 class="op-panel-name">Limits</h3>
                <button class="op-btn op-btn-quiet" type="button" data-lim-close>Close</button></div>
                <div data-lim-body></div>
                <div class="op-cap">Every bound is listed in Settings, under Microscope.</div>`;
            dlg.addEventListener('click', onClick);
            dlg.addEventListener('close', () => { dlgKeys = []; editing = null; confirming = null; failed = ''; render(); });
            document.body.appendChild(dlg);
        }
        dlgKeys = keys; editing = null; confirming = null; failed = '';
        if (!dlg.open) dlg.showModal();
        await refresh();
        const there = data.limits.filter(r => keys.includes(r.key));
        if (there.length === 1 && !data.running) { editing = there[0].key; render(); }
    }

    function mount(hostId) {
        host = $(hostId);
        if (host) host.addEventListener('click', onClick);
        document.addEventListener('click', e => {
            const b = e.target.closest('[data-limits-open]');
            if (b) open(b.dataset.limitsOpen.split(','));
        });
        refresh();
    }

    return { mount, refresh, open, changeWords, problem };
})();

if (typeof document !== 'undefined') {
    document.addEventListener('DOMContentLoaded', () => LimitsPanel.mount('op-limits-host'));
}
if (typeof module !== 'undefined' && module.exports) module.exports = LimitsPanel;
