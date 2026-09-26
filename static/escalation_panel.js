/* ── Human Escalation tab ─────────────────────────────────────────────────
 * Shared by /agents (agents.html) and the agent dashboard (agent_dashboard.html).
 * Both have the `nav-escalation` link and 'escalation' in allPanels, but neither
 * shipped a `panel-escalation`, so the link fell through to showPanel's "under
 * construction" placeholder. This file injects the panel into whichever page
 * loads it — one copy instead of two divergent ones.
 *
 * Read-only view of `human_escalations` plus a Resolve action. Rows are created
 * server-side (vobiz_sdk_routes call_transfer handler) BEFORE the transfer number
 * is dialed, so a freshly-transferred call is already here by the time the staff
 * phone rings — which is why this polls while the tab is open.
 */
(function () {
    // Each page named its auth-fetch helper differently; use whichever exists.
    function _fetch(url, opts) {
        const f = window.apiFetch || window.authenticatedFetch;
        if (!f) return Promise.reject(new Error('no auth fetch helper on this page'));
        return f(url, opts || {});
    }
    const _esc = window.esc || function (s) {
        if (s == null) return '';
        const d = document.createElement('div'); d.textContent = String(s); return d.innerHTML;
    };
    function _toast(m, t) {
        if (typeof window.showToast === 'function') window.showToast(m, t);
    }

    const PANEL_HTML = `
<header class="bg-white rounded-[16px] shrink-0 px-4 py-3 flex items-center justify-between flex-wrap gap-3">
  <div>
    <h2 class="text-base font-semibold text-gray-900 flex items-center gap-2"><i class="fa-solid fa-headset text-[#1f655d]"></i> Human Escalation</h2>
    <p class="text-xs text-gray-500 mt-0.5">Calls handed over to a human. Context is written here <b>before</b> the transfer number rings.</p>
  </div>
  <div class="flex items-center gap-2">
    <select id="esc-filter" class="text-sm border border-gray-300 rounded-md px-2 py-1.5" onchange="loadEscalations()">
      <option value="open">Open</option>
      <option value="resolved">Resolved</option>
      <option value="">All</option>
    </select>
    <label class="text-xs text-gray-500 flex items-center gap-1"><input type="checkbox" id="esc-auto" checked> Auto-refresh</label>
    <button onclick="loadEscalations()" class="text-sm bg-[#1f655d] text-white px-3 py-1.5 rounded-md hover:opacity-90"><i class="fa-solid fa-rotate"></i> Refresh</button>
  </div>
</header>
<div id="esc-list" class="flex flex-col gap-3">
  <div class="bg-white rounded-[16px] p-8 text-center text-gray-400 text-sm">Loading…</div>
</div>`;

    function ensurePanel() {
        let panel = document.getElementById('panel-escalation');
        if (panel) return panel;
        // Sit next to an existing panel so showPanel's show/hide toggling and the
        // page's layout classes apply to it unchanged.
        const sibling = document.getElementById('panel-appointments')
            || document.getElementById('panel-settings')
            || document.getElementById('panel-agents');
        const parent = (sibling && sibling.parentNode)
            || document.querySelector('main > .flex-1') || document.querySelector('main') || document.body;
        panel = document.createElement('div');
        panel.id = 'panel-escalation';
        panel.className = 'hidden h-full flex flex-col gap-3 p-4 overflow-y-auto';
        panel.innerHTML = PANEL_HTML;
        parent.appendChild(panel);
        return panel;
    }

    let _escTimer = null;
    const _escOpenIds = new Set();

    function escTimeAgo(iso) {
        if (!iso) return '';
        const s = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
        if (s < 60) return Math.round(s) + 's ago';
        if (s < 3600) return Math.round(s / 60) + 'm ago';
        if (s < 86400) return Math.round(s / 3600) + 'h ago';
        return new Date(iso).toLocaleString();
    }

    function escStateBadge(st, err) {
        // 'pending' is the honest state for the window between "context stored" and
        // "Vobiz accepted the redirect" — don't render it as a completed hand-off.
        const map = {
            pending: ['bg-amber-100 text-amber-800', 'fa-hourglass-half', 'Ringing staff…'],
            dialed: ['bg-green-100 text-green-800', 'fa-phone-volume', 'Transferred'],
            failed: ['bg-red-100 text-red-800', 'fa-triangle-exclamation', 'Transfer failed'],
        };
        const v = map[st] || map.pending;
        return `<span class="text-xs px-2 py-0.5 rounded-full ${v[0]} font-medium" title="${_esc(err || '')}"><i class="fa-solid ${v[1]}"></i> ${v[2]}</span>`;
    }

    async function loadEscalations() {
        ensurePanel();
        const box = document.getElementById('esc-list');
        if (!box) return;
        const sel = document.getElementById('esc-filter');
        const status = sel ? sel.value : 'open';
        try {
            const r = await _fetch('/api/human_escalations' + (status ? '?status=' + status : ''));
            if (!r || !r.ok) throw new Error('HTTP ' + (r && r.status));
            const rows = (await r.json()).escalations || [];
            if (!rows.length) {
                box.innerHTML = `<div class="bg-white rounded-[16px] p-10 text-center text-gray-400">
                    <i class="fa-solid fa-headset text-4xl mb-3 opacity-40"></i>
                    <p class="text-sm">No ${status === 'resolved' ? 'resolved' : 'open'} escalations.</p>
                    <p class="text-xs mt-1">When a caller asks to speak to a human, the call context appears here.</p></div>`;
                return;
            }
            box.innerHTML = rows.map(function (e) {
                // Keep cards the admin expanded open across polls — they may be
                // reading the transcript of a call that is ringing right now.
                const open = _escOpenIds.has(e.id);
                return `<div class="bg-white rounded-[16px] shadow-sm border ${e.status === 'open' ? 'border-amber-300' : 'border-gray-200'} overflow-hidden">
  <div class="px-4 py-3 flex items-start justify-between gap-3 flex-wrap">
    <div class="min-w-0">
      <div class="flex items-center gap-2 flex-wrap">
        <span class="font-semibold text-gray-900 text-sm">${_esc(e.caller_name || 'Unknown caller')}</span>
        <span class="text-xs text-gray-500 font-mono">${_esc(e.caller_phone || '')}</span>
        ${escStateBadge(e.transfer_state, e.transfer_error)}
        ${e.status === 'resolved' ? '<span class="text-xs px-2 py-0.5 rounded-full bg-gray-100 text-gray-600"><i class="fa-solid fa-check"></i> Resolved</span>' : ''}
      </div>
      <p class="text-sm text-gray-800 mt-1.5"><b>Reason:</b> ${_esc(e.reason)}</p>
      <p class="text-xs text-gray-500 mt-1">${escTimeAgo(e.created_at)} · ${_esc(e.direction || '')} · ${_esc((e.language || 'en').toUpperCase())} · ${e.turn_count || 0} caller turns${e.transfer_number ? ' · → ' + _esc(e.transfer_number) : ''}</p>
    </div>
    <div class="flex items-center gap-2 shrink-0">
      <button onclick="toggleEscalation('${e.id}')" class="text-xs border border-gray-300 rounded-md px-2 py-1 hover:bg-gray-50">
        <i class="fa-solid fa-chevron-${open ? 'up' : 'down'}"></i> ${open ? 'Hide' : 'Context'}
      </button>
      ${e.status === 'open' ? `<button onclick="resolveEscalation('${e.id}')" class="text-xs bg-[#1f655d] text-white rounded-md px-2 py-1 hover:opacity-90"><i class="fa-solid fa-check"></i> Resolve</button>` : ''}
    </div>
  </div>
  <div id="esc-body-${e.id}" class="${open ? '' : 'hidden'} border-t border-gray-100 px-4 py-3 bg-gray-50">
    <p class="text-xs font-semibold text-gray-600 uppercase tracking-wide mb-1">Summary of the call so far</p>
    <p class="text-sm text-gray-800 whitespace-pre-wrap">${_esc(e.summary)}</p>
    <p class="text-xs font-semibold text-gray-600 uppercase tracking-wide mt-3 mb-1">Transcript</p>
    <pre class="text-xs text-gray-700 whitespace-pre-wrap bg-white border border-gray-200 rounded-md p-3 max-h-72 overflow-y-auto">${_esc(e.transcript || '(no transcript captured)')}</pre>
    ${e.transfer_error ? `<p class="text-xs text-red-600 mt-2"><b>Transfer error:</b> ${_esc(e.transfer_error)}</p>` : ''}
    ${e.notes ? `<p class="text-xs text-gray-600 mt-2"><b>Notes:</b> ${_esc(e.notes)}</p>` : ''}
  </div>
</div>`;
            }).join('');
        } catch (err) {
            box.innerHTML = '<div class="bg-white rounded-[16px] p-8 text-center text-red-500 text-sm">Could not load escalations: '
                + _esc(err.message) + '</div>';
        }
    }

    function toggleEscalation(id) {
        const el = document.getElementById('esc-body-' + id);
        if (!el) return;
        el.classList.toggle('hidden');
        if (el.classList.contains('hidden')) _escOpenIds.delete(id); else _escOpenIds.add(id);
    }

    async function resolveEscalation(id) {
        const notes = prompt('Resolution notes (optional):');
        if (notes === null) return;
        const r = await _fetch('/api/human_escalations/' + id + '/resolve', {
            method: 'POST', body: JSON.stringify({ notes: notes || '' }),
        });
        if (r && r.ok) { _toast('Escalation resolved', 'success'); loadEscalations(); }
        else _toast('Failed to resolve escalation', 'error');
    }

    function startEscalationPolling() {
        stopEscalationPolling();
        loadEscalations();
        _escTimer = setInterval(function () {
            const panel = document.getElementById('panel-escalation');
            const auto = document.getElementById('esc-auto');
            if (!panel || panel.classList.contains('hidden')) return stopEscalationPolling();
            if (auto && auto.checked) loadEscalations();
        }, 15000);
    }
    function stopEscalationPolling() {
        if (_escTimer) { clearInterval(_escTimer); _escTimer = null; }
    }

    // Wrap showPanel rather than editing it in both templates. showPanel is
    // (re)assigned late on these pages, so wrap lazily on first navigation.
    function hookShowPanel() {
        const orig = window.showPanel;
        if (typeof orig !== 'function' || orig.__escHooked) return false;
        const wrapped = function (name) {
            const out = orig.apply(this, arguments);
            try {
                if (name === 'escalation') startEscalationPolling();
                else stopEscalationPolling();
            } catch (e) { console.error('escalation panel:', e); }
            return out;
        };
        wrapped.__escHooked = true;
        window.showPanel = wrapped;
        return true;
    }

    function init() {
        ensurePanel();
        if (!hookShowPanel()) {
            // showPanel not defined yet (or replaced after us) — retry briefly.
            let n = 0;
            const iv = setInterval(function () {
                if (hookShowPanel() || ++n > 40) clearInterval(iv);
            }, 100);
        }
    }

    window.loadEscalations = loadEscalations;
    window.toggleEscalation = toggleEscalation;
    window.resolveEscalation = resolveEscalation;
    window.startEscalationPolling = startEscalationPolling;
    window.stopEscalationPolling = stopEscalationPolling;

    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
    else init();
})();
