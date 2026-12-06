// Sheet-Free Document Automation & Sarvam Bounding-Box Panel Injection
(function () {
    const PANEL_HTML = `
        <div class="max-w-7xl mx-auto w-full h-full flex flex-col gap-5">
            <!-- Header -->
            <div class="flex flex-wrap items-center justify-between gap-3">
                <div>
                    <h2 class="text-2xl font-bold text-gray-900">Documents &amp; Triage</h2>
                    <p class="text-sm text-gray-500 mt-0.5">
                        Sheet-free intake via WhatsApp, Web Link &amp; Portal · Powered by Sarvam Vision Bounding Boxes &amp; Supabase Storage
                    </p>
                </div>
                <div class="flex flex-wrap items-center gap-2">
                    <a href="/api/docs/export.csv" target="_blank" id="docs-export-btn"
                       class="px-3 py-2 rounded-lg border border-gray-300 bg-white text-xs font-semibold text-gray-700 hover:bg-gray-50 inline-flex items-center gap-1.5">
                        <i class="fa-solid fa-file-csv text-emerald-600"></i> Export CSV
                    </a>
                    <button onclick="openRequestLinkModal()"
                            class="px-3 py-2 rounded-lg border border-gray-300 bg-white text-xs font-semibold text-gray-700 hover:bg-gray-50 inline-flex items-center gap-1.5">
                        <i class="fa-brands fa-whatsapp text-emerald-600"></i> Send Patient Upload Link
                    </button>
                    <button onclick="openDocUploadModal()"
                            class="px-3.5 py-2 rounded-lg bg-[#1f655d] text-white text-xs font-semibold hover:opacity-90 inline-flex items-center gap-1.5">
                        <i class="fa-solid fa-cloud-arrow-up"></i> Upload Document
                    </button>
                </div>
            </div>

            <!-- Filter Bar -->
            <div class="bg-white border border-gray-200 rounded-xl p-3 flex flex-wrap items-center justify-between gap-3">
                <div class="flex flex-wrap items-center gap-2">
                    <input id="docs-search" type="text" placeholder="Search patient, phone, brief..."
                           oninput="debounceDocsLoad()"
                           class="text-xs px-3 py-1.5 rounded-lg border border-gray-300 w-56 focus:outline-none focus:border-[#1f655d]" />
                    <select id="docs-status-filter" onchange="loadDocsQueue()"
                            class="text-xs px-2.5 py-1.5 rounded-lg border border-gray-300 bg-white">
                        <option value="all">All Statuses</option>
                        <option value="pending_doctor">Needs Doctor Review</option>
                        <option value="pending_patient">Pending Patient</option>
                        <option value="verified">Verified</option>
                        <option value="processing">Processing</option>
                        <option value="failed">Failed</option>
                    </select>
                    <select id="docs-type-filter" onchange="loadDocsQueue()"
                            class="text-xs px-2.5 py-1.5 rounded-lg border border-gray-300 bg-white">
                        <option value="all">All Document Types</option>
                        <option value="lab_report">Lab Report</option>
                        <option value="prescription">Prescription</option>
                        <option value="imaging_report">Imaging / Scan</option>
                        <option value="discharge_summary">Discharge Summary</option>
                        <option value="referral">Referral</option>
                        <option value="bill_invoice">Bill / Invoice</option>
                        <option value="other">Other</option>
                    </select>
                    <label class="text-xs flex items-center gap-1.5 text-gray-700 cursor-pointer ml-1">
                        <input id="docs-critical-only" type="checkbox" onchange="loadDocsQueue()" class="rounded" />
                        Critical Only
                    </label>
                </div>
                <button onclick="loadDocsQueue()" class="text-xs text-gray-500 hover:text-gray-800">
                    <i class="fa-solid fa-rotate-right mr-1"></i> Refresh
                </button>
            </div>

            <!-- Queue Table -->
            <div id="docs-loading" class="hidden py-12 text-center text-gray-400 text-sm">
                <i class="fa-solid fa-spinner fa-spin text-xl mb-2"></i>
                <p>Loading documents...</p>
            </div>

            <div id="docs-table-wrap" class="bg-white border border-gray-200 rounded-xl overflow-hidden shadow-sm">
                <div class="overflow-x-auto">
                    <table class="w-full text-left border-collapse text-xs">
                        <thead class="bg-gray-50 text-gray-500 uppercase tracking-wider text-[11px] border-b border-gray-200">
                            <tr>
                                <th class="py-3 px-4">Patient &amp; Source</th>
                                <th class="py-3 px-4">Type</th>
                                <th class="py-3 px-4">Sarvam Clinical Brief</th>
                                <th class="py-3 px-4">Status</th>
                                <th class="py-3 px-4">Uploaded</th>
                                <th class="py-3 px-4 text-right">Actions</th>
                            </tr>
                        </thead>
                        <tbody id="docs-tbody" class="divide-y divide-gray-100"></tbody>
                    </table>
                </div>
            </div>
        </div>

        <!-- Upload Modal -->
        <div id="doc-upload-modal" class="hidden fixed inset-0 z-50 bg-black/50 flex items-center justify-center p-4">
            <div class="bg-white rounded-2xl max-w-md w-full p-5 space-y-4 shadow-xl">
                <div class="flex items-center justify-between border-b pb-2.5">
                    <h3 class="text-sm font-bold text-gray-900">Upload Document for Sarvam OCR</h3>
                    <button onclick="document.getElementById('doc-upload-modal').classList.add('hidden')" class="text-gray-400 hover:text-gray-700">
                        <i class="fa-solid fa-xmark"></i>
                    </button>
                </div>
                <div class="space-y-3 text-xs">
                    <div>
                        <label class="font-medium text-gray-700">File (PDF, JPG, PNG)</label>
                        <input id="up-doc-file" type="file" accept="image/*,.pdf" class="mt-1 block w-full text-xs border border-gray-300 rounded-lg p-1.5" />
                    </div>
                    <div class="grid grid-cols-2 gap-2">
                        <div>
                            <label class="font-medium text-gray-700">Patient Name</label>
                            <input id="up-doc-name" type="text" placeholder="Optional" class="mt-1 w-full px-2.5 py-1.5 border border-gray-300 rounded-lg" />
                        </div>
                        <div>
                            <label class="font-medium text-gray-700">Patient Phone</label>
                            <input id="up-doc-phone" type="text" placeholder="+91..." class="mt-1 w-full px-2.5 py-1.5 border border-gray-300 rounded-lg" />
                        </div>
                    </div>
                    <div class="grid grid-cols-2 gap-2">
                        <div>
                            <label class="font-medium text-gray-700">Doctor Name</label>
                            <input id="up-doc-doctor" type="text" placeholder="Dr. Lakshmi Konduru" class="mt-1 w-full px-2.5 py-1.5 border border-gray-300 rounded-lg" />
                        </div>
                        <div>
                            <label class="font-medium text-gray-700">Document Language</label>
                            <select id="up-doc-lang" class="mt-1 w-full px-2.5 py-1.5 border border-gray-300 rounded-lg bg-white">
                                <option value="en-IN">English (en-IN)</option>
                                <option value="hi-IN">Hindi (hi-IN)</option>
                                <option value="te-IN">Telugu (te-IN)</option>
                                <option value="ta-IN">Tamil (ta-IN)</option>
                                <option value="kn-IN">Kannada (kn-IN)</option>
                            </select>
                        </div>
                    </div>
                </div>
                <div class="flex justify-end gap-2 pt-2">
                    <button onclick="document.getElementById('doc-upload-modal').classList.add('hidden')" class="px-3 py-1.5 rounded-lg border text-xs">Cancel</button>
                    <button id="up-doc-submit" onclick="submitDocUpload()" class="px-4 py-1.5 rounded-lg bg-[#1f655d] text-white text-xs font-semibold">Process with Sarvam</button>
                </div>
            </div>
        </div>

        <!-- Request Patient Upload Link Modal -->
        <div id="doc-req-modal" class="hidden fixed inset-0 z-50 bg-black/50 flex items-center justify-center p-4">
            <div class="bg-white rounded-2xl max-w-md w-full p-5 space-y-4 shadow-xl">
                <div class="flex items-center justify-between border-b pb-2.5">
                    <h3 class="text-sm font-bold text-gray-900">Send Pre-Visit Upload Link (WhatsApp)</h3>
                    <button onclick="document.getElementById('doc-req-modal').classList.add('hidden')" class="text-gray-400 hover:text-gray-700">
                        <i class="fa-solid fa-xmark"></i>
                    </button>
                </div>
                <div class="space-y-3 text-xs">
                    <div>
                        <label class="font-medium text-gray-700">Patient Phone *</label>
                        <input id="req-doc-phone" type="text" placeholder="+919849011223" class="mt-1 w-full px-2.5 py-1.5 border border-gray-300 rounded-lg" />
                    </div>
                    <div>
                        <label class="font-medium text-gray-700">Patient Name</label>
                        <input id="req-doc-name" type="text" placeholder="Ramesh Kumar" class="mt-1 w-full px-2.5 py-1.5 border border-gray-300 rounded-lg" />
                    </div>
                    <div>
                        <label class="font-medium text-gray-700">Doctor Name</label>
                        <input id="req-doc-doctor" type="text" placeholder="Dr. Lakshmi Konduru" class="mt-1 w-full px-2.5 py-1.5 border border-gray-300 rounded-lg" />
                    </div>
                    <div id="req-link-result" class="hidden p-2.5 rounded-lg bg-emerald-50 border border-emerald-200 text-emerald-800 break-all"></div>
                </div>
                <div class="flex justify-end gap-2 pt-2">
                    <button onclick="document.getElementById('doc-req-modal').classList.add('hidden')" class="px-3 py-1.5 rounded-lg border text-xs">Close</button>
                    <button onclick="submitRequestUploadLink()" class="px-4 py-1.5 rounded-lg bg-[#1f655d] text-white text-xs font-semibold">Generate &amp; Send WhatsApp</button>
                </div>
            </div>
        </div>

        <!-- Bounding-Box Validation Modal -->
        <div id="doc-bbox-modal" class="hidden fixed inset-0 z-50 bg-black/60 flex items-center justify-center p-3 sm:p-6">
            <div class="bg-white rounded-2xl max-w-6xl w-full max-h-[92vh] flex flex-col overflow-hidden shadow-2xl">
                <div class="px-5 py-3.5 border-b border-gray-200 flex flex-wrap items-center justify-between gap-2 bg-gray-50">
                    <div>
                        <h3 id="bbox-modal-title" class="text-sm font-bold text-gray-900">Sarvam Bounding-Box Validation</h3>
                        <p id="bbox-modal-sub" class="text-xs text-gray-500"></p>
                    </div>
                    <div class="flex items-center gap-2">
                        <button onclick="sendDocPatientLink()" class="px-3 py-1.5 rounded-lg border border-gray-300 bg-white text-xs font-medium hover:bg-gray-50">
                            <i class="fa-brands fa-whatsapp text-emerald-600 mr-1"></i> Send to Patient
                        </button>
                        <button onclick="approveDoctorDoc()" class="px-3.5 py-1.5 rounded-lg bg-[#1f655d] text-white text-xs font-semibold hover:opacity-90">
                            <i class="fa-solid fa-check mr-1"></i> Approve &amp; Save
                        </button>
                        <button onclick="document.getElementById('doc-bbox-modal').classList.add('hidden')" class="ml-1 text-gray-400 hover:text-gray-700 text-base">
                            <i class="fa-solid fa-xmark"></i>
                        </button>
                    </div>
                </div>

                <div class="p-4 overflow-y-auto grid grid-cols-1 lg:grid-cols-12 gap-4 flex-1">
                    <!-- Left: Supabase Storage Image + SVG Bounding Boxes -->
                    <div class="lg:col-span-7 bg-gray-100 border border-gray-200 rounded-xl p-3 flex flex-col gap-2">
                        <div class="flex items-center justify-between text-xs text-gray-600">
                            <span id="bbox-page-label">Page 1</span>
                            <div id="bbox-page-nav" class="flex items-center gap-1"></div>
                        </div>
                        <div class="relative w-full rounded-lg overflow-hidden border border-gray-300 bg-white">
                            <img id="bbox-doc-img" src="" alt="Document Page" class="w-full h-auto block" />
                            <svg id="bbox-doc-svg" class="absolute inset-0 w-full h-full" viewBox="0 0 1000 1000" preserveAspectRatio="none"></svg>
                        </div>
                    </div>

                    <!-- Right: Extracted Fields & Brief -->
                    <div class="lg:col-span-5 flex flex-col gap-3">
                        <div class="grid grid-cols-2 gap-2 text-xs">
                            <div>
                                <label class="text-[11px] font-medium text-gray-500">Patient Name</label>
                                <input id="bbox-inp-name" type="text" class="mt-0.5 w-full px-2.5 py-1.5 border border-gray-300 rounded-lg" />
                            </div>
                            <div>
                                <label class="text-[11px] font-medium text-gray-500">Phone</label>
                                <input id="bbox-inp-phone" type="text" class="mt-0.5 w-full px-2.5 py-1.5 border border-gray-300 rounded-lg" />
                            </div>
                        </div>
                        <div class="text-xs">
                            <label class="text-[11px] font-medium text-gray-500">Clinical Quick Brief (Calendar / Doctor View)</label>
                            <textarea id="bbox-inp-brief" rows="2" class="mt-0.5 w-full px-2.5 py-1.5 border border-gray-300 rounded-lg"></textarea>
                        </div>
                        <div class="text-[11px] font-semibold text-gray-500 uppercase tracking-wide">
                            Extracted Fields (Click to Highlight Source Box)
                        </div>
                        <div id="bbox-fields-list" class="space-y-2 overflow-y-auto max-h-[360px] pr-1"></div>
                    </div>
                </div>
            </div>
        </div>
    `;

    function ensurePanel() {
        if (document.getElementById('panel-docs')) return;
        const dashboardPanel = document.getElementById('panel-dashboard');
        const agentsPanel = document.getElementById('panel-agents');
        const parent = dashboardPanel ? dashboardPanel.parentNode : (agentsPanel ? agentsPanel.parentNode : document.querySelector('main'));
        if (!parent) return;

        const panel = document.createElement('div');
        panel.id = 'panel-docs';
        panel.className = 'hidden flex-1 overflow-y-auto bg-gray-50 p-4 md:p-8 w-full';
        panel.innerHTML = PANEL_HTML;
        parent.appendChild(panel);
        ensureNavLink();
    }

    function ensureNavLink() {
        if (document.getElementById('nav-docs')) return;
        const anchor = document.getElementById('nav-concierge') || document.getElementById('nav-appointments');
        if (!anchor || !anchor.parentNode) return;
        const a = document.createElement('a');
        a.id = 'nav-docs';
        a.href = '#';
        a.className = anchor.className;
        a.innerHTML = '<i class="fa-solid fa-file-medical w-5 text-center"></i> Docs &amp; OCR';
        a.onclick = function () { window.showPanel('docs'); return false; };
        anchor.parentNode.insertBefore(a, anchor.nextSibling);
    }

    function hookShowPanel() {
        if (!window.showPanel) return false;
        if (window.showPanel.__docsHooked) return true;
        const orig = window.showPanel;
        const wrapped = function (name) {
            const out = orig.apply(this, arguments);
            try {
                const el = document.getElementById('panel-docs');
                if (el) {
                    if (name === 'docs') {
                        el.classList.remove('hidden');
                        loadDocsQueue();
                    } else {
                        el.classList.add('hidden');
                    }
                }
                const nav = document.getElementById('nav-docs');
                if (nav) {
                    if (name === 'docs') {
                        nav.classList.remove('text-gray-300');
                        nav.classList.add('bg-[#1f655d]', 'text-white');
                    } else {
                        nav.classList.remove('bg-[#1f655d]', 'text-white');
                        nav.classList.add('text-gray-300');
                    }
                }
            } catch (e) { console.error('docs_panel:', e); }
            return out;
        };
        wrapped.__docsHooked = true;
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

    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
    else init();
})();

let _docsDebounce = null;
let _activeDoc = null;
let _bboxPage = 1;
let _bboxActiveField = -1;

function debounceDocsLoad() {
    clearTimeout(_docsDebounce);
    _docsDebounce = setTimeout(loadDocsQueue, 250);
}

async function _docsFetch(path, opts = {}) {
    if (typeof window.authenticatedFetch === 'function') return window.authenticatedFetch(path, opts);
    const token = localStorage.getItem('supabase_token');
    const headers = { ...(token ? { 'Authorization': 'Bearer ' + token } : {}), ...(opts.headers || {}) };
    return fetch(path, { ...opts, headers });
}

async function loadDocsQueue() {
    const loading = document.getElementById('docs-loading');
    const tbody = document.getElementById('docs-tbody');
    if (!tbody) return;
    loading.classList.remove('hidden');

    const qs = new URLSearchParams();
    const st = document.getElementById('docs-status-filter')?.value || 'all';
    const tp = document.getElementById('docs-type-filter')?.value || 'all';
    const q = document.getElementById('docs-search')?.value || '';
    const crit = document.getElementById('docs-critical-only')?.checked;
    if (st !== 'all') qs.set('status', st);
    if (tp !== 'all') qs.set('doc_type', tp);
    if (q) qs.set('q', q);
    if (crit) qs.set('critical_only', 'true');

    try {
        const res = await _docsFetch('/api/docs/queue?' + qs.toString());
        const data = await res.json();
        if (data.table_missing) {
            tbody.innerHTML = `<tr><td colspan="6" class="py-10 text-center text-gray-600">Run <code class="bg-gray-100 px-1.5 py-0.5 rounded">migrations/011_patient_documents.sql</code> in Supabase SQL editor to enable document storage.</td></tr>`;
            return;
        }
        const docs = data.documents || [];
        if (!docs.length) {
            tbody.innerHTML = `<tr><td colspan="6" class="py-12 text-center text-gray-400">No documents yet. Upload a prescription/lab report or send a WhatsApp upload link to get started.</td></tr>`;
            return;
        }

        tbody.innerHTML = docs.map(d => {
            const stColors = {
                verified: 'bg-emerald-100 text-emerald-700',
                pending_doctor: 'bg-amber-100 text-amber-800',
                pending_patient: 'bg-blue-100 text-blue-700',
                processing: 'bg-slate-100 text-slate-700',
                failed: 'bg-rose-100 text-rose-700'
            };
            const stCls = stColors[d.validation_status] || 'bg-gray-100 text-gray-700';
            const critBadge = d.critical_flag ? `<span class="ml-1 px-1.5 py-0.5 rounded bg-rose-600 text-white text-[10px] font-bold">CRITICAL</span>` : '';
            const created = d.created_at ? new Date(d.created_at).toLocaleString() : '';
            return `
                <tr class="hover:bg-gray-50">
                    <td class="py-3 px-4">
                        <div class="font-semibold text-gray-900">${d.patient_name || 'Unknown Patient'}${critBadge}</div>
                        <div class="text-gray-500">${d.patient_phone || '—'} · ${d.source_channel || 'portal'}</div>
                    </td>
                    <td class="py-3 px-4 capitalize">${(d.doc_type || 'other').replace(/_/g, ' ')}</td>
                    <td class="py-3 px-4 max-w-sm text-gray-700">${d.clinical_brief || d.error_message || 'Processing...'}</td>
                    <td class="py-3 px-4">
                        <span class="px-2 py-0.5 rounded-full text-[11px] font-semibold ${stCls}">${(d.validation_status || '').replace(/_/g, ' ')}</span>
                    </td>
                    <td class="py-3 px-4 text-gray-500 whitespace-nowrap">${created}</td>
                    <td class="py-3 px-4 text-right whitespace-nowrap">
                        <button onclick="openDocBboxModal('${d.id}')" class="px-2.5 py-1 rounded-md bg-[#1f655d] text-white font-semibold text-xs hover:opacity-90">
                            Inspect Boxes
                        </button>
                    </td>
                </tr>`;
        }).join('');
    } catch (e) {
        console.error('loadDocsQueue error:', e);
        tbody.innerHTML = `<tr><td colspan="6" class="py-8 text-center text-rose-600">Failed to load documents.</td></tr>`;
    } finally {
        loading.classList.add('hidden');
    }
}

function openDocUploadModal() { document.getElementById('doc-upload-modal').classList.remove('hidden'); }
function openRequestLinkModal() { document.getElementById('doc-req-modal').classList.remove('hidden'); }

async function submitDocUpload() {
    const fileInp = document.getElementById('up-doc-file');
    if (!fileInp.files || !fileInp.files[0]) return alert('Select a file first.');
    const btn = document.getElementById('up-doc-submit');
    btn.disabled = true; btn.textContent = 'Uploading...';

    const fd = new FormData();
    fd.append('file', fileInp.files[0]);
    fd.append('patient_name', document.getElementById('up-doc-name').value);
    fd.append('patient_phone', document.getElementById('up-doc-phone').value);
    fd.append('doctor_name', document.getElementById('up-doc-doctor').value);
    fd.append('language', document.getElementById('up-doc-lang').value);

    const res = await _docsFetch('/api/docs/upload', { method: 'POST', body: fd });
    btn.disabled = false; btn.textContent = 'Process with Sarvam';
    if (res.ok) {
        document.getElementById('doc-upload-modal').classList.add('hidden');
        loadDocsQueue();
        setTimeout(loadDocsQueue, 8000);
    } else {
        const err = await res.json().catch(() => ({}));
        alert('Upload failed: ' + (err.detail || res.statusText));
    }
}

async function submitRequestUploadLink() {
    const phone = document.getElementById('req-doc-phone').value.trim();
    if (!phone) return alert('Enter patient phone number.');
    const res = await _docsFetch('/api/docs/request-upload', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
            patient_phone: phone,
            patient_name: document.getElementById('req-doc-name').value.trim(),
            doctor_name: document.getElementById('req-doc-doctor').value.trim(),
            send_whatsapp: true
        })
    });
    const data = await res.json();
    const box = document.getElementById('req-link-result');
    box.classList.remove('hidden');
    box.textContent = res.ok
        ? `Link created (${data.whatsapp_sent ? 'Sent on WhatsApp' : 'Copy link'}): ${data.url}`
        : `Error: ${data.detail || 'Failed'}`;
    if (res.ok) loadDocsQueue();
}

async function openDocBboxModal(docId) {
    const res = await _docsFetch('/api/docs/' + docId);
    if (!res.ok) return alert('Could not load document.');
    const data = await res.json();
    _activeDoc = data.document;
    _bboxPage = 1;
    _bboxActiveField = -1;

    document.getElementById('bbox-modal-title').textContent =
        `${(_activeDoc.doc_type || 'Document').replace(/_/g, ' ').toUpperCase()} — ${_activeDoc.patient_name || 'Patient'}`;
    document.getElementById('bbox-modal-sub').textContent =
        `Status: ${_activeDoc.validation_status} · Confidence: ${Math.round((_activeDoc.confidence_score || 0) * 100)}%`;
    document.getElementById('bbox-inp-name').value = _activeDoc.patient_name || '';
    document.getElementById('bbox-inp-phone').value = _activeDoc.patient_phone || '';
    document.getElementById('bbox-inp-brief').value = _activeDoc.clinical_brief || '';

    renderBboxPage(1);
    renderBboxFields();
    document.getElementById('doc-bbox-modal').classList.remove('hidden');
}

function renderBboxPage(pnum) {
    _bboxPage = pnum;
    const urls = _activeDoc.page_urls || [];
    document.getElementById('bbox-doc-img').src = urls[pnum - 1] || '';
    document.getElementById('bbox-page-label').textContent = urls.length ? `Page ${pnum} of ${urls.length}` : 'No rendered page';
    document.getElementById('bbox-page-nav').innerHTML = urls.map((_, i) =>
        `<button onclick="renderBboxPage(${i+1})" class="px-2 py-0.5 rounded border text-xs ${i+1===pnum ? 'bg-gray-800 text-white' : 'bg-white'}">${i+1}</button>`
    ).join('');
    drawDoctorBoxes();
}

function drawDoctorBoxes() {
    const svg = document.getElementById('bbox-doc-svg');
    svg.innerHTML = '';
    const fields = (_activeDoc.extracted_json && _activeDoc.extracted_json.fields) || [];
    fields.forEach((f, idx) => {
        (f.boxes || []).filter(b => (b.page || 1) === _bboxPage && Array.isArray(b.bbox_norm)).forEach(b => {
            const [x1, y1, x2, y2] = b.bbox_norm;
            const color = f.flag === 'critical' ? '#e11d48' : (f.flag === 'check' ? '#d97706' : '#059669');
            const active = idx === _bboxActiveField;
            const rect = document.createElementNS('http://www.w3.org/2000/svg', 'rect');
            rect.setAttribute('x', x1 * 1000);
            rect.setAttribute('y', y1 * 1000);
            rect.setAttribute('width', Math.max((x2 - x1) * 1000, 8));
            rect.setAttribute('height', Math.max((y2 - y1) * 1000, 8));
            rect.setAttribute('rx', '4');
            rect.setAttribute('fill', color);
            rect.setAttribute('fill-opacity', active ? '0.30' : '0.10');
            rect.setAttribute('stroke', color);
            rect.setAttribute('stroke-width', active ? '4' : '2');
            rect.style.cursor = 'pointer';
            rect.onclick = () => selectDoctorField(idx);
            svg.appendChild(rect);
        });
    });
}

function renderBboxFields() {
    const list = document.getElementById('bbox-fields-list');
    const fields = (_activeDoc.extracted_json && _activeDoc.extracted_json.fields) || [];
    list.innerHTML = fields.map((f, idx) => {
        const ring = idx === _bboxActiveField ? 'border-[#1f655d] ring-2 ring-[#1f655d]/20' : 'border-gray-200';
        const pill = f.flag === 'critical' ? 'bg-rose-100 text-rose-700' : (f.flag === 'check' ? 'bg-amber-100 text-amber-800' : 'bg-emerald-100 text-emerald-700');
        return `
            <div onclick="selectDoctorField(${idx})" class="p-2.5 rounded-xl border ${ring} bg-gray-50 cursor-pointer text-xs">
                <div class="flex items-center justify-between mb-1">
                    <span class="font-semibold text-gray-700">${f.label || f.key}</span>
                    <span class="px-1.5 py-0.5 rounded text-[10px] font-semibold ${pill}">${Math.round((f.confidence||0.8)*100)}%</span>
                </div>
                <input type="text" value="${String(f.value||'').replace(/"/g, '&quot;')}"
                       oninput="_activeDoc.extracted_json.fields[${idx}].value = this.value"
                       class="w-full px-2 py-1 rounded border border-gray-300 bg-white" />
            </div>`;
    }).join('') || '<div class="text-xs text-gray-400">No extracted fields.</div>';
}

function selectDoctorField(idx) {
    _bboxActiveField = idx;
    const f = (_activeDoc.extracted_json?.fields || [])[idx];
    if (f?.boxes?.[0]?.page && f.boxes[0].page !== _bboxPage) renderBboxPage(f.boxes[0].page);
    else drawDoctorBoxes();
    renderBboxFields();
}

async function approveDoctorDoc() {
    if (!_activeDoc) return;
    const res = await _docsFetch(`/api/docs/${_activeDoc.id}/verify`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
            patient_name: document.getElementById('bbox-inp-name').value,
            patient_phone: document.getElementById('bbox-inp-phone').value,
            clinical_brief: document.getElementById('bbox-inp-brief').value,
            fields: _activeDoc.extracted_json?.fields || [],
            sync_calendar: true
        })
    });
    if (res.ok) {
        document.getElementById('doc-bbox-modal').classList.add('hidden');
        loadDocsQueue();
    } else {
        alert('Failed to approve document.');
    }
}

async function sendDocPatientLink() {
    if (!_activeDoc) return;
    const res = await _docsFetch(`/api/docs/${_activeDoc.id}/send-patient-link`, { method: 'POST' });
    const data = await res.json();
    alert(res.ok ? `Link: ${data.url}\nWhatsApp sent: ${data.whatsapp_sent}` : (data.detail || 'Failed'));
}

