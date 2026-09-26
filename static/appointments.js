    


let _agents = [];
let _leads = [];
let _selectedLeads = new Set();
let _currentTab = 'inbox';

function switchTab(name) {
    _currentTab = name;
    for (const t of ['inbox','campaigns','upcoming','templates']) {
        const btn = document.getElementById('tab-'+t);
        const panel = document.getElementById('panel-'+t);
        if (t === name) {
            btn.classList.add('active'); btn.classList.remove('text-gray-600','hover:bg-gray-50');
            panel.classList.remove('hidden'); panel.classList.add('flex','flex-col');
        } else {
            btn.classList.remove('active'); btn.classList.add('text-gray-600','hover:bg-gray-50');
            panel.classList.add('hidden'); panel.classList.remove('flex','flex-col');
        }
    }
    // Run button is only meaningful on Inbox
    document.getElementById('run-btn').style.display = name === 'inbox' ? '' : 'none';
    loadCurrentTab();
}

function loadCurrentTab() {
    if (_currentTab === 'inbox') loadInbox();
    else if (_currentTab === 'campaigns') loadCampaigns();
    else if (_currentTab === 'upcoming') loadUpcoming();
    else if (_currentTab === 'templates') loadTemplates();
}

// ── Init: set today's date in inbox filter ────────────────────────

// ── INBOX ───────────────────────────────────────────────────────
async function loadInbox() {
    const date = document.getElementById('inbox-date').value;
    const reason = document.getElementById('inbox-reason').value;
    const status = document.getElementById('inbox-status').value;
    const qs = new URLSearchParams();
    if (date) qs.set('date', date);
    if (reason) qs.set('reason', reason);
    if (status) qs.set('status', status);
    const r = await api('/api/follow_ups?' + qs.toString());
    if (!r) {
        document.getElementById('inbox-table').innerHTML = `<div class="text-center py-12 text-gray-400 text-sm">
            <i class="fa-solid fa-triangle-exclamation text-3xl text-yellow-500 mb-3"></i>
            <p class="text-gray-700">Leads table not ready yet.</p>
            <p class="text-xs mt-1">Run migration <code>006_follow_ups_campaigns.sql</code> in Supabase SQL editor.</p>
        </div>`;
        return null;
    }
    _leads = r.leads || [];
    // Drop any selections that no longer appear
    _selectedLeads = new Set([..._selectedLeads].filter(id => _leads.find(l => l.id === id)));
    document.getElementById('inbox-count').textContent = _leads.length;
    document.getElementById('inbox-summary').textContent = _leads.length === 0 ? 'No leads' : `${_leads.length} lead${_leads.length===1?'':'s'}`;
    renderInbox();
    updateRunButton();
}

function renderInbox() {
    const el = document.getElementById('inbox-table');
    if (!_leads.length) {
        el.innerHTML = `<div class="text-center py-12 text-gray-400 text-sm">
            <i class="fa-solid fa-inbox text-3xl text-gray-300 mb-3"></i>
            <p>No leads.</p>
            <p class="text-xs mt-1">Leads arrive when patients book via Cal.com, or via manual entry.</p>
        </div>`;
        return;
    }
    let html = `<div class="bg-white border border-gray-200 rounded-xl overflow-hidden">
        <table class="w-full text-sm">
            <thead class="bg-gray-50 text-gray-500 text-[11px] uppercase tracking-wide">
                <tr>
                    <th class="px-3 py-2 w-8"><input type="checkbox" id="select-all" onchange="toggleAll(this.checked)"></th>
                    <th class="px-3 py-2 text-left">Patient</th>
                    <th class="px-3 py-2 text-left">Phone</th>
                    <th class="px-3 py-2 text-left">Reason</th>
                    <th class="px-3 py-2 text-left">Appointment</th>
                    <th class="px-3 py-2 text-left">Status</th>
                    <th class="px-3 py-2 text-right">Actions</th>
                </tr>
            </thead>
            <tbody class="divide-y divide-gray-100">`;
    for (const l of _leads) {
        const reason = l.reason || '—';
        const checked = _selectedLeads.has(l.id) ? 'checked' : '';
        const isPending = l.status === 'pending';
        html += `<tr class="row-hover">
            <td class="px-3 py-2"><input type="checkbox" data-lead="${esc(l.id)}" ${checked}  onchange="toggleLead('${esc(l.id)}', this.checked)"></td>
            <td class="px-3 py-2 font-medium text-gray-900">${esc(l.patient_name || '—')}</td>
            <td class="px-3 py-2 font-mono text-xs text-gray-600">${esc(l.phone)}</td>
            <td class="px-3 py-2"><span class="reason-${esc(reason)} text-[10px] font-medium px-2 py-0.5 rounded uppercase">${esc(reason.replace('_',' '))}</span></td>
            <td class="px-3 py-2 text-xs text-gray-600">${esc(fmtTime(l.appointment_at))}</td>
            <td class="px-3 py-2"><span class="status-${esc(l.status)} text-[10px] font-medium px-2 py-0.5 rounded uppercase">${esc(l.status)}</span></td>
            <td class="px-3 py-2 text-right">
                <button onclick="showLeadDetail('${esc(l.id)}')" class="text-gray-500 hover:text-gray-800 text-xs"><i class="fa-solid fa-eye"></i></button>
                ${isPending ? `<button onclick="dismissLead('${esc(l.id)}')" class="text-gray-400 hover:text-red-600 text-xs ml-2">Dismiss</button>` : ''}
            </td>
        </tr>`;
    }
    html += '</tbody></table></div>';
    el.innerHTML = html;
}

function toggleAll(checked) {
    _selectedLeads.clear();
    if (checked) for (const l of _leads) _selectedLeads.add(l.id);
    renderInbox();
    updateRunButton();
}

function toggleLead(id, checked) {
    if (checked) _selectedLeads.add(id);
    else _selectedLeads.delete(id);
    updateRunButton();
}

function updateRunButton() {
    const btn = document.getElementById('run-btn');
    const n = _selectedLeads.size;
    btn.disabled = n === 0;
    document.getElementById('run-btn-text').textContent = n === 0 ? 'Run' : `Run ${n}`;
}

async function dismissLead(id) {
    const r = await api(`/api/follow_ups/${id}/dismiss`, {method:'POST'});
    if (r) { showToast('Dismissed', 'success', 1500); loadInbox(); }
}

async function showLeadDetail(id) {
    const lead = _leads.find(l => l.id === id);
    if (!lead) return;
    const ctx = lead.context_json || {};
    let ctxHtml = '';
    for (const k of Object.keys(ctx).filter(k => !k.startsWith('_'))) {
        ctxHtml += `<div class="flex gap-2 py-1"><span class="text-gray-500 w-32 text-xs">${esc(k)}</span><span class="text-gray-900 text-xs">${esc(String(ctx[k]))}</span></div>`;
    }
    document.getElementById('detail-body').innerHTML = `
        <div class="space-y-3">
            <div class="grid grid-cols-2 gap-2 text-xs">
                <div><span class="text-gray-500">Patient:</span> ${esc(lead.patient_name || '—')}</div>
                <div><span class="text-gray-500">Phone:</span> <span class="font-mono">${esc(lead.phone)}</span></div>
                <div><span class="text-gray-500">Reason:</span> ${esc(lead.reason)}</div>
                <div><span class="text-gray-500">Status:</span> <span class="status-${esc(lead.status)} text-[10px] font-medium px-2 py-0.5 rounded uppercase">${esc(lead.status)}</span></div>
                <div class="col-span-2"><span class="text-gray-500">Appointment at:</span> ${esc(fmtTime(lead.appointment_at))}</div>
                ${lead.source_uid ? `<div class="col-span-2"><span class="text-gray-500">Source UID:</span> <span class="font-mono text-[10px]">${esc(lead.source_uid)}</span></div>` : ''}
            </div>
            <div class="border-t border-gray-200 pt-3">
                <h4 class="text-xs font-semibold text-gray-700 mb-2">Context</h4>
                ${ctxHtml || '<p class="text-xs text-gray-400">No context</p>'}
            </div>
        </div>`;
    document.getElementById('detail-modal').classList.remove('hidden');
    document.getElementById('detail-modal').classList.add('flex');
}

// ── RUN MODAL ───────────────────────────────────────────────────
async function openRunModal() {
    if (_selectedLeads.size === 0) return;

    // Lazy-load agents if not yet
    if (!_agents.length) {
        const a = await api('/api/agents');
        _agents = (a && a.agents) || [];
    }
    const agentSel = document.getElementById('run-agent');
    agentSel.innerHTML = _agents.map(a => `<option value="${esc(a.id)}">${esc(a.name)}</option>`).join('');

    // Default agent: first selected lead's agent_id
    const firstLead = _leads.find(l => _selectedLeads.has(l.id));
    if (firstLead) agentSel.value = firstLead.agent_id;

    // Reset fields
    document.getElementById('run-mode').value = 'sequential';
    document.querySelectorAll('input[name="run-when"]').forEach(r => { r.checked = r.value === 'now'; });
    document.getElementById('run-when-at').disabled = true;
    const now = new Date();
    document.getElementById('run-name').value = 'Campaign ' + now.toLocaleDateString('en-IN') + ' ' + now.toLocaleTimeString('en-IN', {hour:'2-digit', minute:'2-digit'});
    document.getElementById('run-greeting').value = '';
    document.getElementById('run-instructions').value = '';
    const _cat = document.getElementById('run-category'); if (_cat) { _cat.value = 'reminder'; loadCategoryPrompt(); }

    document.getElementById('run-modal-subtitle').textContent = `${_selectedLeads.size} patient${_selectedLeads.size===1?'':'s'} selected`;
    document.getElementById('run-leadcount').textContent = `${_selectedLeads.size} call${_selectedLeads.size===1?'':'s'} will be queued`;
    updatePreview();

    document.getElementById('run-modal').classList.remove('hidden');
    document.getElementById('run-modal').classList.add('flex');
}

function closeRunModal() {
    document.getElementById('run-modal').classList.add('hidden');
    document.getElementById('run-modal').classList.remove('flex');
}

document.querySelectorAll('input[name="run-when"]').forEach(r => {
    r.addEventListener('change', () => {
        document.getElementById('run-when-at').disabled = r.value !== 'later' || !r.checked;
    });
});

function updatePreview() {
    const tmpl = document.getElementById('run-greeting').value || '';
    const firstLead = _leads.find(l => _selectedLeads.has(l.id));
    const ctx = (firstLead && firstLead.context_json) || {};
    const merged = Object.assign({patient_name: firstLead?.patient_name, phone: firstLead?.phone, reason: firstLead?.reason}, ctx);
    let out = tmpl;
    for (const k of Object.keys(merged)) {
        out = out.replace(new RegExp('\\{'+k+'\\}', 'gi'), String(merged[k] ?? ''));
    }
    out = out.replace(/\{[^}]*\}/g, '');
    document.getElementById('run-preview').textContent = out || '(type the greeting above to see preview)';
}

async function loadCategoryPrompt() {
    const kind = document.getElementById('run-category').value;
    const lang = (document.getElementById('run-lang') || {}).value || 'en';
    if (!kind) return;  // Custom — leave fields as-is
    try {
        const res = await api('/api/scheduled_call_prompts?kind=' + encodeURIComponent(kind) + '&lang=' + encodeURIComponent(lang));
        if (res && res.greeting !== undefined) {
            document.getElementById('run-greeting').value = res.greeting || '';
            document.getElementById('run-instructions').value = res.instructions || '';
            updatePreview();
        }
    } catch (e) {
        showToast('Could not load prompt for ' + kind, 'error');
    }
}

async function submitRun() {
    const greeting = document.getElementById('run-greeting').value.trim();
    if (!greeting) return showToast('Greeting is required', 'error');
    const agent_id = document.getElementById('run-agent').value;
    const mode = document.getElementById('run-mode').value;
    const instructions = document.getElementById('run-instructions').value.trim();
    const name = document.getElementById('run-name').value.trim();
    if (!name) return showToast('Campaign Name is required', 'error');
    const whenRadio = document.querySelector('input[name="run-when"]:checked').value;
    let trigger_at = null;
    if (whenRadio === 'later') {
        const v = document.getElementById('run-when-at').value;
        if (!v) return showToast('Pick a date/time for scheduled run', 'error');
        trigger_at = new Date(v).toISOString();
    }

    const btn = document.getElementById('run-submit');
    btn.disabled = true;
    const r = await api('/api/follow_ups/run', {
        method:'POST',
        body: JSON.stringify({
            lead_ids: [..._selectedLeads],
            agent_id, mode, trigger_at, greeting, instructions,
            campaign_name: name,
            campaign_type: (document.getElementById('run-category') || {}).value || null,
        })
    });
    btn.disabled = false;
    if (r) {
        showToast(`Campaign created — ${r.scheduled} calls queued`, 'success');
        _selectedLeads.clear();
        closeRunModal();
        switchTab('campaigns');
    }
}

// ── CAMPAIGNS ───────────────────────────────────────────────────
async function loadCampaigns() {
    const r = await api('/api/scheduled_call_campaigns');
    if (!r) return;
    renderCampaigns(r.campaigns || []);
}

function renderCampaigns(camps) {
    const c = document.getElementById('campaigns-list');
    if (!camps.length) {
        c.innerHTML = `<div class="text-center py-12 text-gray-400 text-sm">No campaigns yet.</div>`;
        return;
    }
    let html = `<div class="space-y-3">`;
    for (const cm of camps) {
        const pct = cm.total ? Math.round(((cm.dialed||0)+(cm.failed||0))/cm.total*100) : 0;
        html += `<div class="bg-white border border-gray-200 rounded-xl p-4">
            <div class="flex items-center justify-between mb-2">
                <div>
                    <h3 class="text-sm font-medium text-gray-900">${esc(cm.name)}</h3>
                    <p class="text-xs text-gray-500">Mode: ${esc(cm.mode)} · Start: ${esc(fmtTime(cm.start_at))}</p>
                </div>
                <span class="status-${esc(cm.status)} text-[10px] font-medium px-2 py-0.5 rounded uppercase">${esc(cm.status)}</span>
            </div>
            <div class="flex items-center gap-3 mt-2">
                <div class="flex-1">
                    <div class="bg-gray-100 rounded-full h-2 overflow-hidden">
                        <div class="bg-green-500 h-full" style="width:${pct}%"></div>
                    </div>
                </div>
                <span class="text-xs text-gray-600 whitespace-nowrap">${cm.dialed||0} dialed · ${cm.failed||0} failed · ${cm.total} total</span>
                ${cm.status==='running' || cm.status==='pending' ? `<button onclick="cancelCampaign('${esc(cm.id)}')" class="text-red-600 hover:text-red-800 text-xs">Cancel</button>` : ''}
            </div>
        </div>`;
    }
    html += `</div>`;
    c.innerHTML = html;
}

async function cancelCampaign(id) {
    if (!confirm('Cancel this campaign and all pending calls in it?')) return;
    const r = await api(`/api/scheduled_call_campaigns/${id}/cancel`, {method:'POST'});
    if (r) { showToast('Cancelled', 'success'); loadCampaigns(); }
}

// ── UPCOMING ────────────────────────────────────────────────────
async function loadUpcoming() {
    const status = document.getElementById('upcoming-filter').value;
    const qs = status ? '?status='+encodeURIComponent(status) : '';
    const r = await api('/api/scheduled_calls' + qs);
    if (!r) return;
    renderUpcoming(r.rows || []);
}

function renderUpcoming(rows) {
    const el = document.getElementById('upcoming-table');
    if (!rows.length) {
        el.innerHTML = `<div class="text-center py-12 text-gray-400 text-sm">No scheduled calls.</div>`;
        return;
    }
    let html = `<div class="bg-white border border-gray-200 rounded-xl overflow-hidden">
        <table class="w-full text-sm">
            <thead class="bg-gray-50 text-gray-500 text-[11px] uppercase tracking-wide">
                <tr>
                    <th class="px-4 py-2 text-left">Patient</th>
                    <th class="px-4 py-2 text-left">Phone</th>
                    <th class="px-4 py-2 text-left">When</th>
                    <th class="px-4 py-2 text-left">Status</th>
                    <th class="px-4 py-2 text-right"></th>
                </tr>
            </thead>
            <tbody class="divide-y divide-gray-100">`;
    for (const r of rows) {
        const patient = (r.context_json && r.context_json.patient_name) || '—';
        html += `<tr class="row-hover">
            <td class="px-4 py-2.5 text-gray-900 font-medium">${esc(patient)}</td>
            <td class="px-4 py-2.5 text-gray-600 font-mono text-xs">${esc(r.phone)}</td>
            <td class="px-4 py-2.5 text-gray-600 text-xs">${esc(fmtTime(r.trigger_at))}</td>
            <td class="px-4 py-2.5"><span class="status-${esc(r.status)} text-[10px] font-medium px-2 py-0.5 rounded uppercase">${esc(r.status)}</span></td>
            <td class="px-4 py-2.5 text-right">
                ${r.status==='pending' ? `<button onclick="cancelRow('${esc(r.id)}')" class="text-red-600 hover:text-red-800 text-xs">Cancel</button>` : ''}
                ${r.status==='failed' ? `<button onclick="retryRow('${esc(r.id)}')" class="text-blue-600 hover:text-blue-800 text-xs">Retry</button>` : ''}
            </td>
        </tr>`;
    }
    html += '</tbody></table></div>';
    el.innerHTML = html;
}

async function cancelRow(id) {
    if (!confirm('Cancel this scheduled call?')) return;
    const r = await api(`/api/scheduled_calls/${id}/cancel`, {method:'POST'});
    if (r) { showToast('Cancelled', 'success'); loadUpcoming(); }
}

async function retryRow(id) {
    const r = await api(`/api/scheduled_calls/${id}/retry`, {method:'POST'});
    if (r) { showToast('Re-queued', 'success'); loadUpcoming(); }
}

// ── TEMPLATES ───────────────────────────────────────────────────
let _templates = [];
async function loadTemplates() {
    const [tRes, aRes] = await Promise.all([
        api('/api/scheduled_call_templates'),
        api('/api/agents'),
    ]);
    if (!tRes) return;
    _templates = tRes.templates || [];
    _agents = (aRes && aRes.agents) || _agents;
    renderTemplates();
}

function renderTemplates() {
    const byAgent = {};
    for (const t of _templates) {
        if (!byAgent[t.agent_id]) byAgent[t.agent_id] = [];
        byAgent[t.agent_id].push(t);
    }
    const c = document.getElementById('templates-container');
    if (!Object.keys(byAgent).length) {
        c.innerHTML = `<div class="text-center py-12 text-gray-400 text-sm">No templates yet.</div>`;
        return;
    }
    let html = '';
    for (const agentId of Object.keys(byAgent)) {
        const agent = _agents.find(a => a.id === agentId) || {name: 'Unknown agent'};
        html += `<div class="mb-6">
            <h2 class="text-sm font-semibold text-gray-900 mb-2">${esc(agent.name)}</h2>
            <div class="grid gap-3">`;
        for (const t of byAgent[agentId]) html += renderTemplateCard(t);
        html += `</div></div>`;
    }
    c.innerHTML = html;
}

function renderTemplateCard(t) {
    const kindLabel = {reminder:'Reminder', followup:'Follow-up', no_show:'No-show', custom:'Custom'}[t.kind] || t.kind;
    const kindIcon = {reminder:'fa-bell', followup:'fa-comments', no_show:'fa-circle-exclamation', custom:'fa-pen-to-square'}[t.kind] || 'fa-file';
    return `<div class="bg-white border border-gray-200 rounded-xl overflow-hidden">
        <div class="px-4 py-3 border-b border-gray-100 flex items-center justify-between">
            <div class="flex items-center gap-2">
                <i class="fa-solid ${kindIcon} text-gray-400 text-sm"></i>
                <span class="font-medium text-sm text-gray-900">${esc(kindLabel)}</span>
            </div>
            <label class="flex items-center gap-2 text-xs text-gray-600 cursor-pointer">
                <input type="checkbox" ${t.enabled?'checked':''} onchange="updateTemplate('${esc(t.id)}', {enabled: this.checked})" class="rounded">
                Enabled
            </label>
        </div>
        <div class="p-4 space-y-3">
            <div class="grid grid-cols-2 gap-3">
                <div>
                    <label class="block text-[11px] font-medium text-gray-600 uppercase tracking-wide mb-1">Offset value</label>
                    <input type="number" value="${esc(t.offset_value??'')}" onchange="updateTemplate('${esc(t.id)}', {offset_value: parseInt(this.value)})"
                        class="w-full border border-gray-200 rounded-lg text-sm px-3 py-2">
                </div>
                <div>
                    <label class="block text-[11px] font-medium text-gray-600 uppercase tracking-wide mb-1">Offset unit</label>
                    <select onchange="updateTemplate('${esc(t.id)}', {offset_unit: this.value})" class="w-full border border-gray-200 rounded-lg text-sm px-3 py-2">
                        <option value="minutes_before" ${t.offset_unit==='minutes_before'?'selected':''}>Minutes before</option>
                        <option value="hours_before" ${t.offset_unit==='hours_before'?'selected':''}>Hours before</option>
                        <option value="days_before" ${t.offset_unit==='days_before'?'selected':''}>Days before</option>
                        <option value="days_after" ${t.offset_unit==='days_after'?'selected':''}>Days after</option>
                    </select>
                </div>
            </div>
            <div>
                <label class="block text-[11px] font-medium text-gray-600 uppercase tracking-wide mb-1">Greeting (spoken first)</label>
                <textarea rows="2" onchange="updateTemplate('${esc(t.id)}', {greeting: this.value})"
                    class="w-full border border-gray-200 rounded-lg text-sm px-3 py-2 font-mono">${esc(t.greeting)}</textarea>
            </div>
            <div>
                <label class="block text-[11px] font-medium text-gray-600 uppercase tracking-wide mb-1">Instructions for the AI</label>
                <textarea rows="3" onchange="updateTemplate('${esc(t.id)}', {instructions: this.value})"
                    class="w-full border border-gray-200 rounded-lg text-sm px-3 py-2">${esc(t.instructions)}</textarea>
            </div>
        </div>
    </div>`;
}

async function updateTemplate(id, patch) {
    const r = await api(`/api/scheduled_call_templates/${id}`, {method:'PATCH', body: JSON.stringify(patch)});
    if (r) showToast('Saved', 'success', 1500);
}

// Initial load
