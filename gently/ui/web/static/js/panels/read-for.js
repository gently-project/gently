/**
 * Read for — what perception is asked of each volume of an embryo, listed and
 * changed.
 *
 *     ReadForPanel.mount('op-readfor');
 *
 * An embryo's role is a preset of standing questions; this is the embryo's own
 * list. It sits under the table the role is changed in, and unlike that table
 * it stays through a run: a question added mid-run is answered from the next
 * volume.
 *
 * It is one of two clients of one door. The agent's `watch_for` and
 * `stop_watching` and this form all go through
 * `PUT /api/embryos/{id}/questions`' own function, and every change comes back
 * as the embryo list (EMBRYOS_UPDATE -> SharedState.embryos), which is all
 * this draws from. So a question the agent adds appears here, and one added
 * here is in the agent's state, with nothing kept in this file.
 */
const ReadForPanel = (() => {
    'use strict';

    let host = null;
    let chosen = null;      // the embryo shown; follows the selection until it is picked here

    const esc = s => String(s == null ? '' : s).replace(/[&<>"]/g, c =>
        ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
    const words = a => String(a == null ? '' : a).replace(/_/g, ' ');
    const numberOf = id => { const m = String(id).match(/(\d+)/); return m ? m[1] : id; };

    function mount(hostId) {
        host = document.getElementById(hostId);
        if (!host) return;
        host.innerHTML = `
            <h3 class="op-panel-name">Read for</h3>
            <div class="op-field">
                <label class="op-label" for="rf-embryo">Embryo</label>
                <select class="op-sel" id="rf-embryo"></select>
            </div>
            <ul class="rf-list" id="rf-list" aria-label="What each volume of this embryo is read for"></ul>
            <details class="rf-add">
                <summary>Ask on every volume…</summary>
                <form id="rf-form">
                    <label class="op-label" for="rf-watch">The question, in words</label>
                    <input class="op-num-in" id="rf-watch" name="watch" list="rf-known" required maxlength="400"
                           autocomplete="off" placeholder="Has the embryo moved since the last timepoint?">
                    <datalist id="rf-known"></datalist>
                    <label class="op-label" for="rf-answers">Answers it must choose from (optional, comma-separated)</label>
                    <input class="op-num-in" id="rf-answers" name="answers" autocomplete="off" placeholder="yes, no, unclear">
                    <div class="op-field">
                        <label class="op-label" for="rf-every">Every Nth timepoint</label>
                        <input class="op-num-in" id="rf-every" name="every" type="number" min="1" step="1" value="1" required>
                    </div>
                    <p class="rf-note">A question in your own words costs one model call for every volume it is asked of.</p>
                    <p class="rf-error" id="rf-error" role="alert" hidden></p>
                    <button class="op-btn" type="submit">Ask</button>
                </form>
            </details>`;
        const pick = host.querySelector('#rf-embryo');
        pick.onchange = () => { chosen = pick.value; render(); };
        host.querySelector('#rf-list').onclick = e => {
            const b = e.target.closest('[data-drop]');
            if (b) change({ drop: b.dataset.drop });
        };
        host.querySelector('#rf-form').onsubmit = async e => {
            e.preventDefault();
            const f = e.target;
            const answers = f.answers.value.split(',').map(a => a.trim()).filter(Boolean);
            const ok = await change({
                watch: f.watch.value.trim(),
                ...(answers.length ? { answers } : {}),
                every: Number(f.every.value) || 1,
            });
            if (ok) f.reset();
        };
        // The questions that have a name: offered as the form is typed in, so
        // one taken off (the stage, say) can be put back by name.
        fetch('/api/questions').then(r => (r.ok ? r.json() : {})).then(d => {
            host.querySelector('#rf-known').innerHTML = (d.questions || [])
                .map(q => `<option value="${esc(q.name)}">${esc(q.label)}</option>`).join('');
        }).catch(() => {});
        SharedState.on('embryos', render);
        SharedState.on('selectedEmbryoId', id => { if (id) chosen = id; render(); });
        chosen = SharedState.get('selectedEmbryoId') || null;
        render();
    }

    /** Send one change through the door; the list redraws when the embryo list comes back. */
    async function change(body) {
        const error = host.querySelector('#rf-error');
        error.hidden = true;
        let said = '';
        try {
            const res = await fetch(`/api/embryos/${encodeURIComponent(chosen || '')}/questions`, {
                method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
            });
            if (res.ok) return true;
            const d = await res.json().catch(() => ({}));
            said = typeof d.detail === 'string' ? d.detail : `HTTP ${res.status}`;
        } catch (err) {
            said = 'The app did not answer.';
        }
        // The door's own words: it says what is wrong and what there is instead.
        error.textContent = said;
        error.hidden = false;
        host.querySelector('.rf-add').open = true;
        return false;
    }

    function render() {
        if (!host) return;
        const embryos = SharedState.get('embryos') || [];
        if (!embryos.some(e => e.id === chosen)) chosen = embryos.length ? embryos[0].id : null;
        const pick = host.querySelector('#rf-embryo');
        const options = embryos.map(e => `<option value="${esc(e.id)}">${esc(numberOf(e.id))}${e.nickname ? ` · ${esc(e.nickname)}` : ''}</option>`).join('');
        if (pick._options !== options) { pick.innerHTML = options; pick._options = options; }
        pick.value = chosen || '';
        host.querySelector('.rf-add').hidden = !chosen;
        const emb = embryos.find(e => e.id === chosen);
        const list = host.querySelector('#rf-list');
        if (!emb) { list.innerHTML = '<li class="rf-empty">No embryos yet.</li>'; return; }
        const answers = emb.answers || {};
        const qs = emb.questions || [];
        list.innerHTML = qs.length ? qs.map(q => {
            const a = answers[q.name];
            const what = q.asked || q.label || q.name;
            const meta = [
                q.every > 1 ? `every ${q.every} timepoints` : '',
                q.paused ? `paused (${words(q.paused)})` : '',
                a && a.answer != null ? `${words(a.answer)}${a.stable_for ? ` ×${a.stable_for}` : ''}` : '',
            ].filter(Boolean).join(' · ');
            return `<li class="rf-q${q.paused ? ' is-paused' : ''}" data-q="${esc(q.name)}">
                      <span class="rf-what" title="${esc(q.asked || q.description || what)}">${esc(what)}</span>
                      ${meta ? `<span class="rf-meta">${esc(meta)}</span>` : ''}
                      <button class="rp-btn rp-del" type="button" data-drop="${esc(q.name)}"
                        title="Stop asking this of embryo ${esc(numberOf(emb.id))}"
                        aria-label="Stop asking: ${esc(what)}">×</button>
                    </li>`;
        }).join('') : '<li class="rf-empty">Read for nothing: no question is asked of its volumes.</li>';
    }

    return { mount, render };
})();
