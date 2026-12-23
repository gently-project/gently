/**
 * Readings — what perception answered about an embryo, drawn one way wherever
 * it shows: the session's card after the fact, the embryo's panel while it
 * runs.
 *
 * It draws records and knows no question by name except `stage`, which keeps
 * its colour ramp and its WormBase term. The same three depths everywhere:
 *
 *   1. the answer at a glance: a strip per standing question (its latest
 *      answer, how many readings in a row gave it, the answers along time);
 *   2. what it rests on: a reading opened to its reasoning and evidence;
 *   3. the full trail: opened again, each look and what the reading cost.
 *
 * A standing question's readings are fetched when its list is opened
 * (GET /api/sessions/{sid}/embryos/{eid}/readings?question=), never up front.
 * No statement of the model's own confidence is drawn anywhere.
 *
 * Classic script: `Readings` is a global, read by review.js and embryos.js.
 */
const Readings = {
    // The palette for an answer that is not a stage: --q-1 to --q-6 (review.css).
    COLOURS: 6,

    esc(v) { return escapeHtml(String(v ?? '')); },

    stageText(stage) {
        if (!stage) return '';
        return String(stage).replace(/_/g, ' ').replace(/^1 5 fold$/, '1.5-fold').replace(/(\d) fold$/, '$1-fold');
    },

    // An answer in words: a stage the way stages are written, anything else as it was given.
    text(q, answer) {
        return q && q.name === 'stage' ? this.stageText(answer) : String(answer ?? '').replace(/_/g, ' ');
    },

    // Consecutive readings that gave one answer, as one segment: a strip of
    // 300 readings is a few spans.
    runs(readings) {
        const runs = [];
        readings.forEach(p => {
            const r = runs[runs.length - 1];
            if (r && r.answer === p.answer) { r.n++; r.last = p; } else runs.push({ answer: p.answer, n: 1, first: p, last: p });
        });
        return runs;
    },

    // What the run read this embryo for: one strip per standing question,
    // each the same three things whatever was asked. The head says the
    // question, its latest answer and how many readings in a row gave it; the
    // bar is the answers along time, a segment per run of equal answers; the
    // key says the first and the latest in words. The stage keeps its ramp;
    // any other question takes the palette in the order of its fixed answers,
    // or of first appearance when it has none. With more answers than the
    // palette has colours the bar stops colouring and shows only where the
    // answer changed.
    //
    // `ontology` maps a stage to its WormBase term (the payload's
    // stage_ontology). `e` is an embryo of the session payload: embryo_id,
    // questions[], stage.
    strips(e, ontology) {
        const qs = e.questions || [];
        if (!qs.length) return '<div class="q-none">nothing read yet</div>';
        const esc = this.esc;
        const termOf = s => (ontology || {})[s] || (ontology || {})[String(s).replace(/-/g, '')] || null;
        return qs.map(q => {
            const isStage = q.name === 'stage';
            const say = a => this.text(q, a);
            const got = (q.readings || []).filter(r => r.answer != null);
            const last = got[got.length - 1];
            // A session whose stage is known only from its saved state has no reading to draw.
            const latest = last ? last.answer : (isStage ? e.stage : null);
            const order = [...new Set([...(q.choices || []), ...got.map(r => r.answer)])];
            const changes = !isStage && order.length > this.COLOURS;
            const colour = a => isStage ? (typeof stageColor === 'function' ? stageColor(a) : 'var(--text-muted)')
                : changes ? 'var(--q-plain)' : `var(--q-${order.indexOf(a) + 1})`;
            const term = isStage && latest ? termOf(latest) : null;
            const runs = this.runs(got);
            const notes = [
                q.every > 1 ? `every ${q.every} timepoints` : '',
                q.active === false ? 'no longer asked' : '',
                q.paused ? `paused (${String(q.paused).replace(/_/g, ' ')})` : '',
            ].filter(Boolean);
            const tip = r => `${r.n === 1 ? `t${r.first.timepoint}` : `t${r.first.timepoint}–t${r.last.timepoint}`} · ${say(r.answer)}${isStage && termOf(r.answer) ? ` · ${termOf(r.answer)}` : ''}`;
            return `
            <div class="q-strip${q.active === false ? ' is-past' : ''}" data-embryo="${esc(e.embryo_id)}" data-q="${esc(q.name)}">
                <div class="q-head">
                    <span class="q-label">${esc(q.asked || q.label || q.name)}</span>
                    ${latest != null
                        ? `<span class="q-answer" title="${esc(say(latest))}">${esc(say(latest))}</span>${last ? `<span class="q-stable" title="${q.stable_for} reading${q.stable_for === 1 ? '' : 's'} in a row gave this answer">×${esc(q.stable_for)}</span>` : ''}`
                        : '<span class="q-answer is-none">no answer yet</span>'}
                    ${notes.map(n => `<span class="q-note">${esc(n)}</span>`).join('')}
                    <span class="q-at" hidden></span>
                </div>
                ${got.length ? `
                <div class="q-bar">
                    <div class="stage-bar${changes ? ' is-changes' : ''}">
                        ${runs.map(r => `<span style="background:${colour(r.answer)};flex-grow:${r.n}" title="${esc(tip(r))}"></span>`).join('')}
                    </div>
                    <i class="q-mark" hidden></i>
                </div>
                <div class="stage-bar-key"><span>t${esc(got[0].timepoint)} ${esc(say(got[0].answer))}</span>${changes ? `<span>${runs.length - 1} change${runs.length === 2 ? '' : 's'}</span>` : ''}<span>${esc(say(last.answer))} t${esc(last.timepoint)}</span></div>` : ''}
                ${term ? `<div class="stage-ontology">${esc(say(latest))} · <a href="https://wormbase.org/species/all/life_stage/${encodeURIComponent(term)}" target="_blank" rel="noopener" title="WormBase life stage">${esc(term)}</a></div>` : ''}
                <details class="q-readings" data-key="readings:${esc(e.embryo_id)}:${esc(q.name)}">
                    <summary>each reading</summary>
                    <div class="q-readings-body"></div>
                </details>
            </div>`;
        }).join('');
    },

    // The strips answer to a moment (the Sessions page's scrubber): each is
    // marked there and says what it read (its newest reading at or before it).
    mark(root, embryos, t) {
        if (root) root.querySelectorAll('.q-strip[data-q]').forEach(el => {
            const e = (embryos || []).find(x => x.embryo_id === el.dataset.embryo);
            const q = e && (e.questions || []).find(x => x.name === el.dataset.q);
            const at = el.querySelector('.q-at'), mark = el.querySelector('.q-mark');
            if (!q || !at) return;
            const got = (q.readings || []).filter(r => r.answer != null);
            let i = -1;
            if (t != null) got.forEach((r, k) => { if (r.timepoint <= t) i = k; });
            at.hidden = t == null || !got.length;
            at.textContent = i < 0 ? `t${t}: not read yet` : `t${got[i].timepoint}: ${this.text(q, got[i].answer)}`;
            if (mark) {
                mark.hidden = i < 0;
                mark.style.left = `${((i + 0.5) / got.length) * 100}%`;
            }
        });
    },

    // Readings as a list, newest first, each at three depths: the answer (the
    // line), what it rests on (opened), and what was looked at to get there
    // and what it cost (opened again). It draws the record's fields and knows
    // nothing of the question: a question put once and a standing question's
    // reading show the same way. A reading that failed, was refused or was
    // skipped says so, with why, and is never drawn as an answer.
    // `onT`, when given, is the name of a global function a reading's
    // timepoint calls (the Sessions page's scrubber).
    asked(records, onT) {
        const esc = this.esc;
        return (records || []).slice().reverse().map(r => {
            const tr = r.trace || {}; const looks = r.looks || [];
            const ok = (r.status || 'ok') === 'ok';
            const cost = [
                `${looks.length} look${looks.length === 1 ? '' : 's'}`,
                tr.cost_usd != null ? `$${Number(tr.cost_usd).toFixed(3)}` : '',
                tr.latency_s != null ? `${Math.round(tr.latency_s)} s` : '',
                tr.model || '',
            ].filter(Boolean).join(' · ');
            const action = (r.details || {}).action;
            const why = tr.error || (!ok ? r.reasoning : '');
            const key = `${r.question || 'ask'}:${r.timepoint}:${r.asked_at || ''}`;
            return `
            <details class="asked-one${ok ? '' : ' is-failed'}" data-key="${esc(key)}">
                <summary title="${esc(r.asked)}">${onT && r.timepoint != null
                    ? `<button type="button" class="asked-t" title="Put the pictures at t${esc(r.timepoint)}" onclick="event.preventDefault(); ${onT}(${Number(r.timepoint)})">t${esc(r.timepoint)}</button>`
                    : `<span class="asked-t">t${esc(r.timepoint)}</span>`}${ok
                    ? `<span class="asked-answer">${esc(String(r.answer || 'no answer').replace(/_/g, ' '))}</span>`
                    : `<span class="asked-answer asked-failed">${esc(r.status)}${why ? `: ${esc(why)}` : ''}</span>`}${r.late ? '<span class="q-note">late</span>' : ''}</summary>
                <div class="asked-body">
                    ${r.asked ? `<div class="asked-q">${esc(r.asked)}${r.asked_at ? ` <span class="asked-when">${esc(formatDate(r.asked_at))}</span>` : ''}</div>` : (r.asked_at ? `<div class="asked-when">${esc(formatDate(r.asked_at))}</div>` : '')}
                    ${action && ok ? `<div class="asked-action">What follows: ${esc(action)}</div>` : ''}
                    ${ok && r.reasoning ? `<p>${esc(r.reasoning)}</p>` : ''}
                    ${!ok && why ? `<p class="asked-failed">${esc(why)}</p>` : ''}
                    ${(r.evidence || []).length ? `<ul>${r.evidence.map(x => `<li>${esc(x)}</li>`).join('')}</ul>` : ''}
                    <details class="asked-looks">
                        <summary>${esc(cost)}</summary>
                        ${looks.map(l => `
                        <div class="asked-look${l.error ? ' is-error' : ''}">
                            <code>${esc(l.tool)}(${esc(Object.entries(l.input || {}).map(([k, v]) => `${k}=${JSON.stringify(v)}`).join(', '))})</code>
                            ${l.why ? `<div class="asked-why">${esc(l.why)}</div>` : ''}
                            <pre>${esc(l.error || l.saw)}</pre>
                        </div>`).join('')}
                    </details>
                </div>
            </details>`;
        }).join('');
    },

    // A standing question's readings, read in full when its list is opened.
    // Bound once on a container that outlives its content (toggle does not
    // bubble, so it is caught on the way down).
    wire(root, sessionId) {
        root._readingsSession = sessionId;
        if (root._readingsWired) return;
        root._readingsWired = true;
        root.addEventListener('toggle', ev => {
            const d = ev.target;
            if (d.matches && d.matches('details.q-readings') && d.open) this.fill(d, root._readingsSession);
        }, true);
    },

    async fill(details, sessionId) {
        const strip = details.closest('.q-strip');
        const body = details.querySelector('.q-readings-body');
        if (!strip || !body || !sessionId) return;
        // What was open in the list before a redraw emptied it (reopen), or is now.
        const was = details._was || this.opened(body);
        details._was = null;
        try {
            const r = await fetch(`/api/sessions/${encodeURIComponent(sessionId)}/embryos/${encodeURIComponent(strip.dataset.embryo)}/readings?question=${encodeURIComponent(strip.dataset.q)}`);
            if (!r.ok) throw new Error(`HTTP ${r.status}`);
            const got = (await r.json()).readings || [];
            body.innerHTML = got.length ? `<div class="asked">${this.asked(got)}</div>` : '<div class="q-none">no reading yet</div>';
            this.reopen(body, was);
        } catch (err) {
            body.innerHTML = `<div class="q-none">The readings could not be read (${this.esc(err.message)}).</div>`;
        }
    },

    // What is open under a container, so a redraw can leave it open: the
    // content is redrawn whole when a reading lands, and must not shut what
    // someone is reading.
    opened(root) {
        return [...root.querySelectorAll('details[open]')].map(d => {
            const path = [];
            for (let n = d; n && n !== root; n = n.parentElement) {
                if (n.tagName === 'DETAILS') path.unshift(n.dataset.key || n.className);
            }
            return path.join(' > ');
        });
    },

    reopen(root, was) {
        const open = new Set(was);
        root.querySelectorAll('details').forEach(d => {
            const path = [];
            for (let n = d; n && n !== root; n = n.parentElement) {
                if (n.tagName === 'DETAILS') path.unshift(n.dataset.key || n.className);
            }
            const mine = path.join(' > ');
            if (!open.has(mine)) return;
            // A list that is filled when opened: what was open inside it waits for it.
            if (d.matches('.q-readings')) d._was = was.filter(w => w.startsWith(`${mine} > `)).map(w => w.slice(mine.length + 3));
            d.open = true;
        });
    },
};
