// Concierge Timeline Panel Injection
(function () {
    const PANEL_HTML = `
        <div class="max-w-7xl mx-auto w-full h-full flex flex-col">
            <div class="mb-8 flex-shrink-0">
                <h2 class="text-2xl font-bold text-gray-900">Concierge</h2>
                <p class="text-sm text-gray-500 mt-1">Track patient interactions, completed tasks, and scheduled follow-ups.</p>
            </div>

            <div id="concierge-loading" class="text-center py-12 text-gray-400 flex-shrink-0">
                <i class="fa-solid fa-spinner fa-spin text-2xl mb-3"></i>
                <p>Loading concierge data...</p>
            </div>

            <div id="concierge-content" class="hidden grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-6 pb-12">
                <!-- Patient Cards will be injected here -->
            </div>
        </div>
    `;

    function ensurePanel() {
        if (document.getElementById('panel-concierge')) return;
        const dashboardPanel = document.getElementById('panel-dashboard');
        const agentsPanel = document.getElementById('panel-agents');
        // Safely find the exact wrapper so it fits perfectly in the block
        const parent = dashboardPanel ? dashboardPanel.parentNode : (agentsPanel ? agentsPanel.parentNode : document.querySelector('main'));
        if (!parent) return;

        const panel = document.createElement('div');
        panel.id = 'panel-concierge';
        panel.className = 'hidden flex-1 overflow-y-auto bg-gray-50 p-4 md:p-8 w-full';
        panel.innerHTML = PANEL_HTML;
        parent.appendChild(panel);
        ensureNavLink();
    }

    function ensureNavLink() {
        if (document.getElementById('nav-concierge')) return;
        const anchor = document.getElementById('nav-appointments') || document.getElementById('nav-history');
        if (!anchor || !anchor.parentNode) return;
        const a = document.createElement('a');
        a.id = 'nav-concierge';
        a.href = '#';
        a.className = anchor.className;
        a.innerHTML = '<i class="fa-solid fa-concierge-bell w-5 text-center"></i> Concierge';
        a.onclick = function () { window.showPanel('concierge'); return false; };
        anchor.parentNode.insertBefore(a, anchor.nextSibling);
    }

    function hookShowPanel() {
        if (!window.showPanel) return false;
        if (window.showPanel.__conciergeHooked) return true;

        const originalShowPanel = window.showPanel;
        const wrapped = function (name) {
            const out = originalShowPanel.apply(this, arguments);
            try {
                const el = document.getElementById('panel-concierge');
                if (el) {
                    if (name === 'concierge') {
                        el.classList.remove('hidden');
                        loadConciergeData();
                    } else {
                        el.classList.add('hidden');
                    }
                }

                if (name === 'concierge') {
                    const nav = document.getElementById('nav-concierge');
                    if (nav) { nav.classList.remove('text-gray-300'); nav.classList.add('bg-[#1f655d]', 'text-white'); }
                } else {
                    const nav = document.getElementById('nav-concierge');
                    if (nav) { nav.classList.remove('bg-[#1f655d]', 'text-white'); nav.classList.add('text-gray-300'); }
                }
            } catch (e) { console.error('concierge panel:', e); }
            return out;
        };
        wrapped.__conciergeHooked = true;
        window.showPanel = wrapped;
        return true;
    }

    function init() {
        ensurePanel();
        if (!hookShowPanel()) {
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

// Data Loading and Rendering
async function loadConciergeData() {
    const loading = document.getElementById("concierge-loading");
    const content = document.getElementById("concierge-content");

    loading.classList.remove("hidden");
    content.classList.add("hidden");

    try {
        let data = null;
        if (typeof window.api === 'function') {
            data = await window.api("/api/concierge/timeline");
        } else {
            const token = localStorage.getItem('supabase_token');
            const res = await fetch("/api/concierge/timeline", {
                headers: { 'Authorization': 'Bearer ' + token }
            });
            data = await res.json();
        }

        if (data && data.status === "success" && data.patients) {
            renderConciergeTimeline(data.patients);
        } else {
            content.innerHTML = `<div class="p-12 text-center bg-red-50 text-red-700 rounded-xl col-span-full border border-red-200">Failed to load data.</div>`;
        }
    } catch (e) {
        console.error("Error fetching concierge timeline:", e);
        content.innerHTML = `<div class="p-12 text-center bg-red-50 text-red-700 rounded-xl col-span-full border border-red-200">Network error occurred.</div>`;
    } finally {
        loading.classList.add("hidden");
        content.classList.remove("hidden");
        content.classList.add("grid");
    }
}

function renderConciergeTimeline(patients) {
    const content = document.getElementById("concierge-content");

    if (patients.length === 0) {
        content.innerHTML = `
            <div class="col-span-full py-16 flex flex-col items-center justify-center bg-white rounded-2xl border border-gray-200 shadow-sm">
                <div class="w-16 h-16 bg-gray-50 rounded-full flex items-center justify-center mb-4">
                    <i class="fa-solid fa-concierge-bell text-2xl text-gray-300"></i>
                </div>
                <h3 class="text-lg font-bold text-gray-900 mb-1">No concierge tasks found</h3>
                <p class="text-sm text-gray-500 max-w-sm text-center">When you schedule or run follow-up campaigns from the Appointments tab, they will appear here.</p>
            </div>
        `;
        return;
    }

    let html = "";
    patients.forEach(patient => {
        let eventsHtml = "";

        patient.events.forEach((ev) => {
            const dateStr = window.fmtTime ? window.fmtTime(ev.created_at) : new Date(ev.created_at).toLocaleString();

            let statusBadge = "";
            if (ev.status === "completed") statusBadge = `<span class="bg-green-100 text-green-700 text-[10px] font-bold px-2 py-0.5 rounded-full uppercase tracking-wide border border-green-200"><i class="fa-solid fa-check mr-1"></i>Completed</span>`;
            else if (ev.status === "failed") statusBadge = `<span class="bg-red-100 text-red-700 text-[10px] font-bold px-2 py-0.5 rounded-full uppercase tracking-wide border border-red-200"><i class="fa-solid fa-xmark mr-1"></i>Failed</span>`;
            else if (ev.status === "pending") statusBadge = `<span class="bg-amber-100 text-amber-700 text-[10px] font-bold px-2 py-0.5 rounded-full uppercase tracking-wide border border-amber-200"><i class="fa-solid fa-clock mr-1"></i>Scheduled</span>`;
            else statusBadge = `<span class="bg-gray-100 text-gray-700 text-[10px] font-bold px-2 py-0.5 rounded-full uppercase tracking-wide border border-gray-200">${ev.status}</span>`;

            let iconBox = "";
            let callLabel = "";
            if (ev.type === "scheduled_call") {
                iconBox = `<div class="w-8 h-8 rounded-full bg-amber-50 text-amber-500 flex items-center justify-center shrink-0 border border-amber-100"><i class="fa-regular fa-calendar-check text-sm"></i></div>`;
                callLabel = `<span class="text-xs font-semibold text-gray-900 block leading-tight">Dispatch Scheduled</span><span class="text-[10px] text-gray-500 block leading-tight">${dateStr}</span>`;
            } else {
                iconBox = `<div class="w-8 h-8 rounded-full bg-blue-50 text-blue-500 flex items-center justify-center shrink-0 border border-blue-100"><i class="fa-solid fa-phone-arrow-up-right text-sm"></i></div>`;
                callLabel = `<span class="text-xs font-semibold text-gray-900 block leading-tight">Call Made</span><span class="text-[10px] text-gray-500 block leading-tight">${dateStr}</span>`;
            }

            eventsHtml += `
            <div class="bg-gray-50 rounded-xl p-3 border border-gray-200/60 mb-3 last:mb-0 transition hover:bg-gray-100/50">
                <div class="flex items-center justify-between mb-2">
                    <div class="flex items-center gap-2.5">
                        ${iconBox}
                        <div>${callLabel}</div>
                    </div>
                    ${statusBadge}
                </div>
                ${ev.summary ? `
                    <div class="mt-2 text-sm text-gray-700 bg-white p-2.5 rounded-lg border border-gray-200 shadow-sm leading-relaxed">
                        <span class="font-semibold text-xs text-gray-400 block mb-1 uppercase tracking-wider">Response Summary</span>
                        ${ev.summary}
                    </div>
                ` : ''}
                ${ev.transcript && !ev.summary ? `
                    <details class="mt-2 text-sm">
                        <summary class="text-blue-600 cursor-pointer hover:underline text-xs font-medium">View Raw Transcript</summary>
                        <div class="mt-2 p-2.5 bg-white rounded-lg border border-gray-200 text-gray-600 font-mono text-[10px] max-h-32 overflow-y-auto whitespace-pre-wrap">${ev.transcript}</div>
                    </details>
                ` : ''}
            </div>`;
        });

        html += `
        <div class="bg-white rounded-2xl shadow-sm border border-gray-200 flex flex-col overflow-hidden hover:shadow-md transition-shadow">
            <div class="px-5 py-4 border-b border-gray-200 bg-white flex items-center justify-between">
                <div class="flex items-center gap-3">
                    <div class="w-10 h-10 rounded-full bg-gradient-to-br from-blue-500 to-indigo-600 text-white flex items-center justify-center font-bold text-lg shadow-inner">
                        ${patient.name.charAt(0).toUpperCase()}
                    </div>
                    <div>
                        <h3 class="font-bold text-gray-900 leading-tight">${patient.name}</h3>
                        <p class="text-xs text-gray-500 mt-0.5 font-medium">${patient.phone}</p>
                    </div>
                </div>
                <div class="bg-gray-100 text-gray-600 text-[10px] font-bold px-2 py-1 rounded-md">
                    ${patient.events.length} ${patient.events.length === 1 ? 'Event' : 'Events'}
                </div>
            </div>
            <div class="p-4 flex-1 bg-gray-50/30 overflow-y-auto max-h-[400px]">
                ${eventsHtml}
            </div>
        </div>`;
    });

    content.innerHTML = html;
}
