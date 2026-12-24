/**
 * The shared view: the agent's hand, shown where the thing lives.
 *
 * The operator clicks and the agent calls tools, on one instrument. Every
 * action that matters is one INSTRUMENT_ACTION event on the bus
 * (gently/core/shared_view.py): {by, text, surface, phase, ok, at}. A panel
 * that carries data-sv="<surface>" is where that surface lives, and this
 * marks it: outlined, with the tool's name, while the agent's tool is
 * running on it, and a quiet "agent" chip afterwards saying what it last did
 * there. The operator's own hand on the same panel takes the chip away: it
 * says whose the last change was, and it is theirs again.
 *
 * Attributes only, drawn by shared-view rules in operate.css, so a panel
 * that redraws its insides does not lose its mark.
 */
const SharedView = (() => {
    const panels = (surface) => document.querySelectorAll(`[data-sv="${surface}"]`);
    const clock = (at) => String(at || '').slice(11, 16);

    function show(a) {
        if (!a || !a.surface) return;
        panels(a.surface).forEach(el => {
            if (a.phase === 'start') {
                if (a.by === 'agent') el.dataset.svLive = `agent · ${a.key}…`;
                return;
            }
            if (a.by === 'agent') delete el.dataset.svLive;
            if (!a.ok) return;
            if (a.by === 'operator') { delete el.dataset.svBy; delete el.dataset.svSay; delete el.dataset.svWhat; return; }
            el.dataset.svBy = a.by;
            // The chip is short (the tool, or the start of the sentence);
            // the whole of what was done is in data-sv-what.
            const what = String(a.text || '').split('(')[0];
            el.dataset.svSay = `${a.by} · ${clock(a.at)} · ${what.length > 26 ? what.slice(0, 25) + '…' : what}`;
            el.dataset.svWhat = a.text;
        });
    }

    async function init() {
        if (typeof ClientEventBus !== 'undefined') ClientEventBus.on('INSTRUMENT_ACTION', show);
        // What was done before this page loaded.
        try {
            const d = await fetch('/api/shared-view').then(r => r.json());
            Object.values((d && d.surfaces) || {}).forEach(show);
        } catch (_) { /* a page with no marks yet */ }
    }

    document.addEventListener('DOMContentLoaded', init);
    return { show };
})();
