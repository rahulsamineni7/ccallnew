/* ── Prompt Flow tab ──────────────────────────────────────────────────────
 * Visualises the LIVE conversation graph as
 *
 *     TEXT PROMPT  ->  GRAPH  ->  NODES
 *
 * i.e. the pipeline the running agent actually uses when GRAPH_PROMPT=1: the flat
 * system prompt supplies the global rules, prompt_graph.py routes the call through a
 * state machine, and each turn only the CURRENT node's text is sent to the model.
 *
 * Everything drawn here comes from GET /api/prompt_graph, which reads prompt_graph.py
 * at request time. Nothing about the graph is duplicated in this file on purpose — a
 * hardcoded copy would drift the moment a node changed, and a diagram that disagrees
 * with the real tool gate is worse than none: it reads as proof the gate is fine.
 *
 * The one thing worth staring at is the amber "+N via lookahead" chip. A node advertises
 * `tools`, but the gate actually sends `gated` = own tools + LOOKAHEAD edges ahead. Every
 * tool in that gap is callable at a node whose prompt never mentions it. That gap is why
 * a reschedule on Aug 2 produced "attempted to call tool 'reschedule_appointment' which
 * was not in request.tools" and only completed through the rescue path.
 *
 * Loaded by agent_dashboard.html and agents.html. Mirrors escalation_panel.js: inject a
 * panel, wrap showPanel, so neither template needs a second copy of the markup.
 */
(function () {
    function _fetch(url, opts) {
        const f = window.apiFetch || window.authenticatedFetch;
        if (f) return f(url, opts || {});
        // The graph is public architecture, not call data — a plain fetch is fine if this
        // page never defined an auth helper.
        return fetch(url, opts || {});
    }
    const _esc = window.esc || function (s) {
        if (s == null) return '';
        const d = document.createElement('div'); d.textContent = String(s); return d.innerHTML;
    };

    // Intent -> colour. Same palette as prompt_graph.render_dot() so the DOT output and
    // this panel are recognisably the same graph.
    const COLORS = {
        UNKNOWN:    { bar: '#94a3b8', bg: '#f8fafc', text: '#475569', ring: '#cbd5e1' },
        BOOK:       { bar: '#3b82f6', bg: '#eff6ff', text: '#1d4ed8', ring: '#bfdbfe' },
        CANCEL:     { bar: '#ef4444', bg: '#fef2f2', text: '#b91c1c', ring: '#fecaca' },
        RESCHEDULE: { bar: '#f59e0b', bg: '#fffbeb', text: '#b45309', ring: '#fde68a' },
        UPDATE:     { bar: '#8b5cf6', bg: '#f5f3ff', text: '#6d28d9', ring: '#ddd6fe' },
        END:        { bar: '#64748b', bg: '#f8fafc', text: '#475569', ring: '#cbd5e1' },
    };
    const col = i => COLORS[i] || COLORS.UNKNOWN;

    const PANEL_HTML = `
<header class="bg-white rounded-[16px] shrink-0 px-4 py-3 flex items-center justify-between flex-wrap gap-3">
  <div>
    <h2 class="text-base font-semibold text-gray-900 flex items-center gap-2">
      <i class="fa-solid fa-diagram-project text-[#1f655d]"></i> Prompt Flow
    </h2>
    <p class="text-xs text-gray-500 mt-0.5">
      How a turn is built: the flat prompt gives global rules, the graph picks the node,
      the node is what the model actually receives.
    </p>
  </div>
  <div class="flex items-center gap-2">
    <span id="pf-mode" class="text-[11px] px-2 py-1 rounded-full bg-gray-100 text-gray-500">checking…</span>
    <button onclick="loadPromptFlow()" class="text-sm bg-[#1f655d] text-white px-3 py-1.5 rounded-md hover:opacity-90">
      <i class="fa-solid fa-rotate"></i> Refresh
    </button>
  </div>
</header>

<!-- the pipeline strip: TEXT PROMPT -> GRAPH -> NODES -->
<div id="pf-pipeline" class="bg-white rounded-[16px] p-4"></div>

<div id="pf-warn"></div>

<!-- one card per workflow, each holding its nodes -->
<div id="pf-body" class="flex flex-col gap-3">
  <div class="bg-white rounded-[16px] p-8 text-center text-gray-400 text-sm">Loading…</div>
</div>`;

    function ensurePanel() {
        let panel = document.getElementById('panel-promptflow');
        if (panel) return panel;
        const sibling = document.getElementById('panel-voice')
            || document.getElementById('panel-appointments')
            || document.getElementById('panel-settings')
            || document.getElementById('panel-agents');
        const parent = (sibling && sibling.parentNode)
            || document.querySelector('main > .flex-1') || document.querySelector('main') || document.body;
        panel = document.createElement('div');
        panel.id = 'panel-promptflow';
        panel.className = 'hidden h-full flex flex-col gap-3 p-4 overflow-y-auto';
        panel.innerHTML = PANEL_HTML;
        parent.appendChild(panel);
        ensureNavLink();
        // NOTE: 'promptflow' is not in showPanel's own allPanels array, so showPanel will
        // never hide this panel for us — the wrapper in hookShowPanel() does it. Injecting
        // the panel before first navigation also means showPanel finds the id and skips its
        // "under construction" placeholder.
        return panel;
    }

    // Add the sidebar link next to the other Console entries, so this ships without
    // editing two templates.
    function ensureNavLink() {
        if (document.getElementById('nav-promptflow')) return;
        const anchor = document.getElementById('nav-escalation') || document.getElementById('nav-history');
        if (!anchor || !anchor.parentNode) return;
        const a = document.createElement('a');
        a.id = 'nav-promptflow';
        a.href = '#';
        a.className = anchor.className;
        a.innerHTML = '<i class="fa-solid fa-diagram-project w-5 text-center"></i> Prompt Flow';
        a.onclick = function () { window.showPanel('promptflow'); return false; };
        anchor.parentNode.insertBefore(a, anchor.nextSibling);
    }

    function chip(text, cls) {
        return `<span class="text-[10px] px-1.5 py-0.5 rounded ${cls}">${_esc(text)}</span>`;
    }

    // ── stage 1/2/3 strip ────────────────────────────────────────────────
    function renderPipeline(d) {
        const nodeCount = (d.workflows || []).reduce((n, w) => n + w.nodes.length, 0);
        const wfCount = (d.workflows || []).length;
        const ruleCount = (d.global_rules || []).length;
        const arrow = `<div class="flex items-center justify-center text-gray-300 px-1 shrink-0">
            <i class="fa-solid fa-arrow-right text-lg"></i></div>`;
        const box = (n, title, sub, body, tint) => `
          <div class="flex-1 min-w-[180px] rounded-xl border p-3" style="border-color:${tint.ring};background:${tint.bg}">
            <div class="flex items-center gap-2">
              <span class="w-5 h-5 rounded-full text-white text-[10px] flex items-center justify-center shrink-0"
                    style="background:${tint.bar}">${n}</span>
              <span class="text-xs font-semibold" style="color:${tint.text}">${_esc(title)}</span>
            </div>
            <div class="text-[10px] text-gray-500 mt-1">${_esc(sub)}</div>
            <div class="text-[10px] text-gray-600 mt-2 leading-relaxed">${body}</div>
          </div>`;
        document.getElementById('pf-pipeline').innerHTML = `
          <div class="flex items-stretch gap-1 flex-wrap md:flex-nowrap">
            ${box(1, 'TEXT PROMPT', 'flat, every turn, cached',
                  `${ruleCount} global rules + your clinic system prompt.<br>
                   <span class="text-gray-400">Sent once as the static prefix.</span>`, col('UNKNOWN'))}
            ${arrow}
            ${box(2, 'GRAPH', `${wfCount} workflows · lookahead ${d.lookahead}`,
                  `Routes the call on <code class="bg-white/70 px-1 rounded">intent</code> +
                   <code class="bg-white/70 px-1 rounded">stage</code>, and gates which tools
                   are even sent.`, col('RESCHEDULE'))}
            ${arrow}
            ${box(3, 'NODES', `${nodeCount} nodes · 1 active per turn`,
                  `Only the current node's goal + rules reach the model
                   (~290 tok vs ~630 flat).`, col('BOOK'))}
          </div>`;
    }

    // ── one workflow card ────────────────────────────────────────────────
    function renderWorkflow(w) {
        const c = col(w.intent);
        const nodes = w.nodes.map(n => {
            const own = (n.tools || []).map(t =>
                chip(t, 'bg-emerald-50 text-emerald-700 border border-emerald-200')).join(' ');
            const extra = (n.via_lookahead || []).filter(
                t => t !== 'end_call' && t !== 'call_transfer');
            // The gap between what the node advertises and what the gate sends. Named
            // explicitly because this is the part that bites.
            const leak = extra.length
                ? `<div class="mt-1.5 text-[10px] text-amber-700 bg-amber-50 border border-amber-200 rounded px-1.5 py-1">
                     <i class="fa-solid fa-triangle-exclamation"></i>
                     +${extra.length} callable here via lookahead but not named in this node:
                     ${extra.map(_esc).join(', ')}
                   </div>` : '';
            const edges = (n.edges || []).map(e => `
                <div class="flex items-start gap-1.5 text-[10px] text-gray-500 mt-0.5">
                  <i class="fa-solid fa-arrow-turn-down rotate-90 text-gray-300 mt-0.5"></i>
                  <span class="italic">${_esc(e.outcome)}</span>
                  <span class="text-gray-300">→</span>
                  <span class="font-mono text-gray-700">${_esc(e.to)}</span>
                </div>`).join('');
            const terminal = !(n.edges || []).length
                ? `<div class="text-[10px] text-gray-400 mt-1 italic">terminal node</div>` : '';
            return `
              <div class="rounded-lg border bg-white p-3 ${n.active ? 'ring-2' : ''}"
                   style="border-color:${c.ring};${n.active ? 'ring-color:' + c.bar : ''}">
                <div class="flex items-center gap-2 flex-wrap">
                  <span class="font-mono text-[11px] font-semibold" style="color:${c.text}">${_esc(n.stage)}</span>
                  ${n.active ? chip('ACTIVE', 'bg-green-100 text-green-700') : ''}
                  ${!(n.tools || []).length ? chip('no tools of its own', 'bg-gray-100 text-gray-400') : ''}
                </div>
                <div class="text-[11px] text-gray-700 mt-1">${_esc(n.goal)}</div>
                <ul class="mt-1.5 space-y-0.5">
                  ${(n.rules || []).map(r =>
                      `<li class="text-[10px] text-gray-500 flex gap-1.5">
                         <span class="text-gray-300">•</span><span>${_esc(r)}</span></li>`).join('')}
                </ul>
                ${own ? `<div class="mt-2 flex flex-wrap gap-1">${own}</div>` : ''}
                ${leak}
                ${edges}${terminal}
              </div>`;
        }).join('');
        return `
          <div class="bg-white rounded-[16px] overflow-hidden">
            <div class="px-4 py-2.5 flex items-center gap-2 border-b" style="border-color:${c.ring};background:${c.bg}">
              <span class="w-2.5 h-2.5 rounded-full shrink-0" style="background:${c.bar}"></span>
              <span class="text-sm font-semibold" style="color:${c.text}">${_esc(w.intent)}</span>
              <span class="text-[11px] text-gray-500">${_esc(w.description)}</span>
              <span class="ml-auto text-[10px] text-gray-400">${w.nodes.length} nodes</span>
            </div>
            <div class="p-3 grid gap-2 md:grid-cols-2 xl:grid-cols-3">${nodes}</div>
          </div>`;
    }

    window.loadPromptFlow = async function (intent, stage) {
        const body = document.getElementById('pf-body');
        if (!body) return;
        try {
            const qs = (intent || stage)
                ? `?intent=${encodeURIComponent(intent || '')}&stage=${encodeURIComponent(stage || '')}` : '';
            const r = await _fetch('/api/prompt_graph' + qs);
            if (!r) return;
            const d = await r.json();
            if (d.error) {
                body.innerHTML = `<div class="bg-white rounded-[16px] p-8 text-center text-red-500 text-sm">
                    ${_esc(d.error)}</div>`;
                return;
            }

            // Whether the diagram describes what is RUNNING, or a mode that is off. Without
            // this the panel would happily describe a graph the flat path never consults.
            const mode = document.getElementById('pf-mode');
            if (mode) {
                if (d.graph_enabled) {
                    mode.className = 'text-[11px] px-2 py-1 rounded-full bg-green-100 text-green-700';
                    mode.innerHTML = '<i class="fa-solid fa-circle-check"></i> GRAPH_PROMPT=1 — live';
                } else {
                    mode.className = 'text-[11px] px-2 py-1 rounded-full bg-gray-100 text-gray-500';
                    mode.innerHTML = '<i class="fa-solid fa-circle-pause"></i> GRAPH_PROMPT=0 — flat prompt in use';
                }
            }

            renderPipeline(d);

            const warn = document.getElementById('pf-warn');
            const probs = d.schema_problems || [];
            // A node naming a tool with no schema silently DROPS it from request.tools.
            // Loud here, because it is invisible everywhere else until a call misbehaves.
            warn.innerHTML = probs.length
                ? `<div class="bg-red-50 border border-red-200 rounded-[16px] p-3">
                     <div class="text-xs font-semibold text-red-700 mb-1">
                       <i class="fa-solid fa-circle-exclamation"></i>
                       ${probs.length} tool/edge problem${probs.length > 1 ? 's' : ''} — these tools are silently dropped
                     </div>
                     ${probs.map(p => `<div class="text-[11px] text-red-600 font-mono">${_esc(p)}</div>`).join('')}
                   </div>`
                : '';

            body.innerHTML = (d.workflows || []).map(renderWorkflow).join('');
        } catch (e) {
            console.error('[PromptFlow]', e);
            body.innerHTML = `<div class="bg-white rounded-[16px] p-8 text-center text-red-500 text-sm">
                Failed to load: ${_esc(String(e))}</div>`;
        }
    };

    function hookShowPanel() {
        const orig = window.showPanel;
        if (typeof orig !== 'function' || orig.__pfHooked) return false;
        const wrapped = function (name) {
            const out = orig.apply(this, arguments);
            try {
                // showPanel's own allPanels list does not know about this panel, so hide it
                // here whenever we navigate elsewhere.
                const el = document.getElementById('panel-promptflow');
                if (el) {
                    if (name === 'promptflow') { el.classList.remove('hidden'); window.loadPromptFlow(); }
                    else el.classList.add('hidden');
                }
                // showPanel shows an "under construction" placeholder for ids it cannot
                // find; ours is injected, so clear it.
                if (name === 'promptflow') {
                    const ph = document.getElementById('panel-placeholder');
                    if (ph) ph.classList.add('hidden');
                    const nav = document.getElementById('nav-promptflow');
                    if (nav) { nav.classList.remove('text-gray-300'); nav.classList.add('bg-[#1f655d]', 'text-white'); }
                } else {
                    const nav = document.getElementById('nav-promptflow');
                    if (nav) { nav.classList.remove('bg-[#1f655d]', 'text-white'); nav.classList.add('text-gray-300'); }
                }
            } catch (e) { console.error('prompt flow panel:', e); }
            return out;
        };
        wrapped.__pfHooked = true;
        window.showPanel = wrapped;
        return true;
    }

    function init() {
        ensurePanel();
        if (!hookShowPanel()) {
            // showPanel is assigned late on these pages (and escalation_panel.js may
            // replace it after us) — retry briefly rather than losing the hook.
            let n = 0;
            const iv = setInterval(function () {
                if (hookShowPanel() || ++n > 40) clearInterval(iv);
            }, 250);
        }
    }
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
})();
