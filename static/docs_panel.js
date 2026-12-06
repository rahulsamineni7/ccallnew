// Sheet-Free Document Automation & Sarvam Bounding-Box Panel Injection
(function () {
    const PANEL_HTML = `
        <div class="max-w-7xl mx-auto w-full h-full flex flex-col gap-5">
            <!-- Header -->
            <div class="flex flex-wrap items-center justify-between gap-3">
                <div>
                    <h2 class="text-2xl font-bold text-gray-900">Documents &amp; Triage</h2>
                    <p class="text-sm text-gray-500 mt-0.5">
                        Sheet-free intake via WhatsApp, Email, Web Link &amp; Portal · Powered by Sarvam Vision Bounding Boxes &amp; Agentic Appointment Matching
                    </p>
                </div>
                <div class="flex flex-wrap items-center gap-2">
                    <span id="docs-email-pill" class="hidden px-2.5 py-1.5 rounded-lg bg-slate-100 border border-slate-200 text-[11px] font-medium text-slate-700 inline-flex items-center gap-1.5">
                        <i class="fa-solid fa-envelope text-[#1f655d]"></i>
                        <span id="docs-email-addr">Email</span>
                    </span>
                    <button id="docs-email-btn" onclick="syncEmailDocs()"
                            class="px-3 py-2 rounded-lg border border-gray-300 bg-white text-xs font-semibold text-gray-700 hover:bg-gray-50 inline-flex items-center gap-1.5">
                        <i class="fa-solid fa-envelope-open-text text-blue-600"></i>
                        <span id="docs-email-btn-text">Sync Email Inbox</span>
                    </button>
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
                        <option value="prescription">Prescription</option>
                        <option value="bill_invoice">Bill / Invoice</option>
                        <option value="id_insurance">Insurance / ID</option>
                        <option value="lab_report">Lab Report</option>
                        <option value="imaging_report">Imaging / Scan</option>
                        <option value="discharge_summary">Discharge Summary</option>
                        <option value="referral">Referral</option>
                        <option value="consent_form">Consent Form</option>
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
    `;

    // Global modals live outside panel-docs so they can be opened from Appointments OR Docs tab
    const MODALS_HTML = `
        <!-- Manual Upload Modal (with Patient / Appointment Picker) -->
        <div id="doc-upload-modal" class="hidden fixed inset-0 z-[70] bg-black/50 flex items-center justify-center p-4">
            <div class="bg-white rounded-2xl max-w-lg w-full p-5 space-y-4 shadow-xl">
                <div class="flex items-center justify-between border-b pb-2.5">
                    <div>
                        <h3 class="text-sm font-bold text-gray-900">Upload Document for Sarvam OCR</h3>
                        <p class="text-[11px] text-gray-500">Specify the patient / appointment or let the agentic matcher link automatically.</p>
                    </div>
                    <button onclick="document.getElementById('doc-upload-modal').classList.add('hidden')" class="text-gray-400 hover:text-gray-700">
                        <i class="fa-solid fa-xmark"></i>
                    </button>
                </div>
                <div class="space-y-3 text-xs">
                    <div>
                        <label class="font-semibold text-gray-700">Select Person / Appointment *</label>
                        <select id="up-doc-lead" onchange="onSelectUploadLead(this.value)"
                                class="mt-1 w-full px-2.5 py-1.5 border border-gray-300 rounded-lg bg-white">
                            <option value="">— Manual entry (type name/phone below) —</option>
                        </select>
                        <input id="up-doc-lead-id" type="hidden" value="" />
                        <input id="up-doc-cal-id" type="hidden" value="" />
                    </div>
                    <div>
                        <label class="font-medium text-gray-700">File (PDF, JPG, PNG) *</label>
                        <input id="up-doc-file" type="file" accept="image/*,.pdf" class="mt-1 block w-full text-xs border border-gray-300 rounded-lg p-1.5" />
                    </div>
                    <div class="grid grid-cols-2 gap-2">
                        <div>
                            <label class="font-medium text-gray-700">Patient Name *</label>
                            <input id="up-doc-name" type="text" placeholder="e.g. Ajay Kumar" class="mt-1 w-full px-2.5 py-1.5 border border-gray-300 rounded-lg" />
                        </div>
                        <div>
                            <label class="font-medium text-gray-700">Patient Phone *</label>
                            <input id="up-doc-phone" type="text" placeholder="+91..." class="mt-1 w-full px-2.5 py-1.5 border border-gray-300 rounded-lg" />
                        </div>
                    </div>
                    <div class="grid grid-cols-2 gap-2">
                        <div>
                            <label class="font-medium text-gray-700">Patient Email (Optional)</label>
                            <input id="up-doc-email" type="email" placeholder="patient@email.com" class="mt-1 w-full px-2.5 py-1.5 border border-gray-300 rounded-lg" />
                        </div>
                        <div>
                            <label class="font-medium text-gray-700">Doctor Name</label>
                            <input id="up-doc-doctor" type="text" placeholder="Dr. Lakshmi Konduru" class="mt-1 w-full px-2.5 py-1.5 border border-gray-300 rounded-lg" />
                        </div>
                    </div>
                    <div class="grid grid-cols-2 gap-2">
                        <div>
                            <label class="font-medium text-gray-700">Document Type</label>
                            <select id="up-doc-type" class="mt-1 w-full px-2.5 py-1.5 border border-gray-300 rounded-lg bg-white">
                                <option value="">Auto-detect (Sarvam AI)</option>
                                <option value="prescription">Prescription</option>
                                <option value="bill_invoice">Bill / Invoice</option>
                                <option value="id_insurance">Insurance / ID</option>
                                <option value="lab_report">Lab Report</option>
                                <option value="imaging_report">Imaging / Scan</option>
                                <option value="discharge_summary">Discharge Summary</option>
                                <option value="referral">Referral</option>
                                <option value="consent_form">Consent Form</option>
                                <option value="other">Other</option>
                            </select>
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
        <div id="doc-req-modal" class="hidden fixed inset-0 z-[70] bg-black/50 flex items-center justify-center p-4">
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
                        <input id="req-doc-name" type="text" placeholder="Ajay Kumar" class="mt-1 w-full px-2.5 py-1.5 border border-gray-300 rounded-lg" />
                    </div>
                    <div>
                        <label class="font-medium text-gray-700">Doctor Name</label>
                        <input id="req-doc-doctor" type="text" placeholder="Dr. Lakshmi Konduru" class="mt-1 w-full px-2.5 py-1.5 border border-gray-300 rounded-lg" />
                    </div>
                    <input id="req-doc-cal-id" type="hidden" value="" />
                    <div id="req-link-result" class="hidden p-2.5 rounded-lg bg-emerald-50 border border-emerald-200 text-emerald-800 break-all"></div>
                </div>
                <div class="flex justify-end gap-2 pt-2">
                    <button onclick="document.getElementById('doc-req-modal').classList.add('hidden')" class="px-3 py-1.5 rounded-lg border text-xs">Close</button>
                    <button onclick="submitRequestUploadLink()" class="px-4 py-1.5 rounded-lg bg-[#1f655d] text-white text-xs font-semibold">Generate &amp; Send WhatsApp</button>
                </div>
            </div>
        </div>

        <!-- Side-by-Side Bounding-Box Validation Modal (Left: Zoom/Paginated Scan + Right-click menu | Right: Typed Info & Handwritten Validation) -->
        <div id="doc-bbox-modal" class="hidden fixed inset-0 z-[75] bg-black/65 flex items-center justify-center p-2 sm:p-5">
            <div id="bbox-modal-card" class="bg-white rounded-2xl max-w-6xl w-full max-h-[94vh] flex flex-col overflow-hidden shadow-2xl transition-all">
                <div class="px-4 sm:px-5 py-3 border-b border-gray-200 flex flex-wrap items-center justify-between gap-2 bg-gray-50">
                    <div class="min-w-0">
                        <div class="flex items-center gap-2 flex-wrap">
                            <h3 id="bbox-modal-title" class="text-sm font-bold text-gray-900">Sarvam Bounding-Box Validation</h3>
                            <span id="bbox-match-badge" class="hidden px-2 py-0.5 rounded-full text-[10px] font-semibold bg-blue-50 text-blue-700 border border-blue-200"></span>
                        </div>
                        <p id="bbox-modal-sub" class="text-xs text-gray-500 mt-0.5"></p>
                    </div>
                    <div class="flex items-center gap-2 flex-wrap">
                        <button onclick="sendDocPatientLink()" class="px-2.5 py-1.5 rounded-lg border border-gray-300 bg-white text-xs font-medium hover:bg-gray-50">
                            <i class="fa-brands fa-whatsapp text-emerald-600 mr-1"></i> Send to Patient
                        </button>
                        <button id="bbox-approve-btn" onclick="approveDoctorDoc()" class="px-3.5 py-1.5 rounded-lg bg-[#1f655d] text-white text-xs font-semibold hover:opacity-90">
                            <i class="fa-solid fa-check mr-1"></i> Validate &amp; Save
                        </button>
                        <button onclick="closeDocBboxModal()" class="ml-1 text-gray-400 hover:text-gray-700 text-base px-1">
                            <i class="fa-solid fa-xmark"></i>
                        </button>
                    </div>
                </div>

                <div class="p-3 sm:p-4 overflow-y-auto grid grid-cols-1 lg:grid-cols-12 gap-4 flex-1">
                    <!-- Left: Paginated + Zoomable Document Image + SVG Bounding Boxes + Right-Click Menu -->
                    <div id="bbox-left-pane" class="lg:col-span-7 bg-gray-100 border border-gray-200 rounded-xl p-3 flex flex-col gap-2">
                        <div class="flex flex-wrap items-center justify-between gap-2 text-xs text-gray-600">
                            <div class="flex items-center gap-1.5">
                                <button id="bbox-prev-btn" onclick="stepBboxPage(-1)" title="Previous Page (Left Arrow)"
                                        class="px-2 py-1 rounded border border-gray-300 bg-white hover:bg-gray-50 disabled:opacity-40">
                                    <i class="fa-solid fa-chevron-left"></i>
                                </button>
                                <span id="bbox-page-label" class="font-semibold text-gray-700">Page 1</span>
                                <button id="bbox-next-btn" onclick="stepBboxPage(1)" title="Next Page (Right Arrow)"
                                        class="px-2 py-1 rounded border border-gray-300 bg-white hover:bg-gray-50 disabled:opacity-40">
                                    <i class="fa-solid fa-chevron-right"></i>
                                </button>
                                <div id="bbox-page-nav" class="flex items-center gap-1 ml-1"></div>
                            </div>
                            <div class="flex items-center gap-1">
                                <button onclick="setBboxZoom(_bboxZoom - 0.25)" title="Zoom Out" class="px-2 py-1 rounded border border-gray-300 bg-white hover:bg-gray-50">
                                    <i class="fa-solid fa-magnifying-glass-minus"></i>
                                </button>
                                <span id="bbox-zoom-label" class="text-[11px] font-mono w-10 text-center">100%</span>
                                <button onclick="setBboxZoom(_bboxZoom + 0.25)" title="Zoom In" class="px-2 py-1 rounded border border-gray-300 bg-white hover:bg-gray-50">
                                    <i class="fa-solid fa-magnifying-glass-plus"></i>
                                </button>
                                <button onclick="toggleBboxExpand()" id="bbox-expand-btn" title="Bigger View"
                                        class="px-2 py-1 rounded border border-gray-300 bg-white hover:bg-gray-50 font-medium text-[11px]">
                                    <i class="fa-solid fa-up-right-and-down-left-from-center mr-1"></i>Bigger
                                </button>
                                <a id="bbox-open-raw" href="#" target="_blank" title="Open Original"
                                   class="hidden px-2 py-1 rounded border border-gray-300 bg-white hover:bg-gray-50 text-[11px]">
                                    <i class="fa-solid fa-arrow-up-right-from-square"></i>
                                </a>
                            </div>
                        </div>

                        <div id="bbox-canvas-scroll"
                             oncontextmenu="openBboxContextMenu(event)"
                             class="relative w-full flex-1 min-h-[340px] max-h-[68vh] overflow-auto rounded-lg border border-gray-300 bg-white flex items-start justify-center p-1">
                            <div id="bbox-canvas-inner" class="relative origin-top-left transition-transform duration-150" style="width: 100%;">
                                <img id="bbox-doc-img" src="" alt="Document Page" class="w-full h-auto block select-none" />
                                <svg id="bbox-doc-svg" class="absolute inset-0 w-full h-full" viewBox="0 0 1000 1000" preserveAspectRatio="none"></svg>
                            </div>
                            <!-- Floating Next/Prev Page Buttons for Multi-page Docs -->
                            <button id="bbox-float-prev" onclick="stepBboxPage(-1)"
                                    class="hidden absolute left-2 top-1/2 -translate-y-1/2 w-8 h-8 rounded-full bg-black/60 text-white hover:bg-black/80 items-center justify-center shadow">
                                <i class="fa-solid fa-chevron-left text-xs"></i>
                            </button>
                            <button id="bbox-float-next" onclick="stepBboxPage(1)"
                                    class="hidden absolute right-2 top-1/2 -translate-y-1/2 w-8 h-8 rounded-full bg-black/60 text-white hover:bg-black/80 items-center justify-center shadow">
                                <i class="fa-solid fa-chevron-right text-xs"></i>
                            </button>
                        </div>
                        <div class="flex items-center justify-between text-[11px] text-gray-500 px-0.5">
                            <span><span class="inline-block w-2 h-2 rounded-full bg-emerald-600 mr-1"></span>Verified/Printed
                                  <span class="inline-block w-2 h-2 rounded-full bg-amber-500 ml-2 mr-1"></span>Handwritten / Check
                                  <span class="inline-block w-2 h-2 rounded-full bg-rose-600 ml-2 mr-1"></span>Critical</span>
                            <span>Right-click image for zoom &amp; page options</span>
                        </div>
                    </div>

                    <!-- Right: Doc Type Validation + Handwritten / Important Info + Extracted Fields -->
                    <div id="bbox-right-pane" class="lg:col-span-5 flex flex-col gap-3">
                        <div class="grid grid-cols-2 gap-2 text-xs">
                            <div>
                                <label class="text-[11px] font-semibold text-gray-600">Document Type (Validate)</label>
                                <select id="bbox-inp-doctype" class="mt-0.5 w-full px-2.5 py-1.5 border border-gray-300 rounded-lg bg-white font-medium">
                                    <option value="prescription">Prescription</option>
                                    <option value="bill_invoice">Bill / Invoice</option>
                                    <option value="id_insurance">Insurance / ID</option>
                                    <option value="lab_report">Lab Report</option>
                                    <option value="imaging_report">Imaging / Scan</option>
                                    <option value="discharge_summary">Discharge Summary</option>
                                    <option value="referral">Referral</option>
                                    <option value="consent_form">Consent Form</option>
                                    <option value="other">Other</option>
                                </select>
                            </div>
                            <div class="flex items-end pb-1">
                                <label class="flex items-center gap-2 text-xs font-semibold text-rose-700 bg-rose-50 border border-rose-200 rounded-lg px-2.5 py-1.5 w-full cursor-pointer">
                                    <input id="bbox-inp-critical" type="checkbox" class="rounded text-rose-600" />
                                    Critical / Urgent Flag
                                </label>
                            </div>
                        </div>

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

                        <div id="bbox-handwritten-box" class="bg-amber-50/70 border border-amber-200 rounded-xl p-2.5 text-xs space-y-1.5">
                            <div class="flex items-center justify-between">
                                <span class="text-[11px] font-bold text-amber-900">
                                    <i class="fa-solid fa-pen-nib mr-1"></i> Handwritten &amp; Important Highlights
                                </span>
                            </div>
                            <ul id="bbox-highlights-list" class="list-disc pl-4 text-[11px] text-amber-900 space-y-0.5"></ul>
                            <textarea id="bbox-inp-handwritten" rows="2" placeholder="Handwritten notes / dosage remarks..."
                                      class="w-full px-2 py-1 text-xs border border-amber-200 rounded-lg bg-white"></textarea>
                        </div>

                        <div class="text-xs">
                            <label class="text-[11px] font-medium text-gray-500">Clinical / Billing Quick Brief</label>
                            <textarea id="bbox-inp-brief" rows="2" class="mt-0.5 w-full px-2.5 py-1.5 border border-gray-300 rounded-lg"></textarea>
                        </div>

                        <div class="text-[11px] font-semibold text-gray-500 uppercase tracking-wide">
                            Extracted Fields (Click to Highlight Box)
                        </div>
                        <div id="bbox-fields-list" class="space-y-2 overflow-y-auto max-h-[300px] pr-1"></div>
                    </div>
                </div>
            </div>
        </div>

        <!-- Right-Click Context Menu for Document Viewer -->
        <div id="bbox-context-menu" class="hidden fixed z-[90] w-48 bg-white border border-gray-200 rounded-xl shadow-xl py-1.5 text-xs text-gray-700">
            <button onclick="stepBboxPage(1); hideBboxContextMenu()" class="w-full text-left px-3 py-1.5 hover:bg-gray-100 flex items-center justify-between">
                <span>Next Page</span><i class="fa-solid fa-chevron-right text-[10px] text-gray-400"></i>
            </button>
            <button onclick="stepBboxPage(-1); hideBboxContextMenu()" class="w-full text-left px-3 py-1.5 hover:bg-gray-100 flex items-center justify-between">
                <span>Previous Page</span><i class="fa-solid fa-chevron-left text-[10px] text-gray-400"></i>
            </button>
            <div class="my-1 border-t border-gray-100"></div>
            <button onclick="setBboxZoom(_bboxZoom + 0.35); hideBboxContextMenu()" class="w-full text-left px-3 py-1.5 hover:bg-gray-100">Zoom In (+35%)</button>
            <button onclick="setBboxZoom(_bboxZoom - 0.35); hideBboxContextMenu()" class="w-full text-left px-3 py-1.5 hover:bg-gray-100">Zoom Out (-35%)</button>
            <button onclick="setBboxZoom(1); hideBboxContextMenu()" class="w-full text-left px-3 py-1.5 hover:bg-gray-100">Reset Zoom (100%)</button>
            <button onclick="toggleBboxExpand(); hideBboxContextMenu()" class="w-full text-left px-3 py-1.5 hover:bg-gray-100">Toggle Bigger View</button>
            <div class="my-1 border-t border-gray-100"></div>
            <button onclick="openCurrentPageInTab(); hideBboxContextMenu()" class="w-full text-left px-3 py-1.5 hover:bg-gray-100 text-[#1f655d] font-medium">Open Page Full Size ↗</button>
        </div>
    `;

    function ensurePanel() {
        if (!document.getElementById('doc-bbox-modal')) {
            const modalHost = document.createElement('div');
            modalHost.id = 'docs-global-modals';
            modalHost.innerHTML = MODALS_HTML;
            document.body.appendChild(modalHost);
            document.addEventListener('click', () => hideBboxContextMenu());
            document.addEventListener('keydown', (e) => {
                const modal = document.getElementById('doc-bbox-modal');
                if (!modal || modal.classList.contains('hidden')) return;
                if (e.target && ['INPUT', 'TEXTAREA', 'SELECT'].includes(e.target.tagName)) return;
                if (e.key === 'ArrowRight') stepBboxPage(1);
                else if (e.key === 'ArrowLeft') stepBboxPage(-1);
                else if (e.key === 'Escape') closeDocBboxModal();
            });
        }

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
                        loadEmailIntakeStatus();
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
let _bboxZoom = 1.0;
let _bboxExpanded = false;
let _uploadLeadsCache = [];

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

function formatDocTypeLabel(docType) {
    const map = {
        prescription: 'Prescription',
        bill_invoice: 'Bill / Invoice',
        id_insurance: 'Insurance / ID',
        lab_report: 'Lab Report',
        imaging_report: 'Imaging / Scan',
        discharge_summary: 'Discharge Summary',
        referral: 'Referral',
        consent_form: 'Consent Form',
        other: 'Other Doc',
    };
    return map[docType] || (docType || 'Other').replace(/_/g, ' ');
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
            tbody.innerHTML = `<tr><td colspan="6" class="py-12 text-center text-gray-400">No documents yet. Upload a prescription/bill/report or send a WhatsApp upload link to get started.</td></tr>`;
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
            const apptBadge = d.calendar_event_id ? `<span class="ml-1 px-1.5 py-0.5 rounded bg-blue-50 text-blue-700 text-[10px] font-semibold">Appt Linked</span>` : '';
            const created = d.created_at ? new Date(d.created_at).toLocaleString() : '';
            return `
                <tr class="hover:bg-gray-50">
                    <td class="py-3 px-4">
                        <div class="font-semibold text-gray-900">${d.patient_name || 'Unknown Patient'}${critBadge}${apptBadge}</div>
                        <div class="text-gray-500">${d.patient_phone || '—'} · ${d.source_channel || 'portal'}</div>
                    </td>
                    <td class="py-3 px-4 font-medium">${formatDocTypeLabel(d.doc_type)}</td>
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

async function _populateUploadLeadsDropdown(preselect = null) {
    const sel = document.getElementById('up-doc-lead');
    if (!sel) return;
    try {
        const res = await _docsFetch('/api/follow_ups?status=all&limit=100');
        const data = await res.json();
        _uploadLeadsCache = data.leads || [];
    } catch (e) {
        _uploadLeadsCache = Array.isArray(window._tableLeads) ? window._tableLeads : [];
    }
    const opts = ['<option value="">— Manual entry (type name &amp; phone below) —</option>'];
    for (const l of _uploadLeadsCache) {
        const when = l.appointment_at ? new Date(l.appointment_at).toLocaleString('en-IN', { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }) : '';
        const label = `${l.patient_name || 'Patient'} (${l.phone || 'No phone'})${when ? ' · ' + when : ''}`;
        opts.push(`<option value="${l.id}">${label.replace(/</g, '&lt;')}</option>`);
    }
    sel.innerHTML = opts.join('');
    if (preselect && preselect.lead_id) {
        sel.value = preselect.lead_id;
    }
}

function onSelectUploadLead(leadId) {
    const lead = _uploadLeadsCache.find(l => String(l.id) === String(leadId));
    document.getElementById('up-doc-lead-id').value = lead ? lead.id : '';
    if (lead) {
        const ctx = lead.context_json || {};
        document.getElementById('up-doc-name').value = lead.patient_name || '';
        document.getElementById('up-doc-phone').value = lead.phone || '';
        document.getElementById('up-doc-email').value = ctx.email || ctx.patient_email || '';
        document.getElementById('up-doc-doctor').value = ctx.doctor_name || '';
        document.getElementById('up-doc-cal-id').value = lead.source_uid || ctx.calendar_event_id || '';
    } else {
        document.getElementById('up-doc-cal-id').value = '';
    }
}

async function openDocUploadModal(preselect = null) {
    document.getElementById('up-doc-file').value = '';
    document.getElementById('up-doc-lead-id').value = preselect?.lead_id || '';
    document.getElementById('up-doc-cal-id').value = preselect?.calendar_event_id || '';
    document.getElementById('up-doc-name').value = preselect?.patient_name || '';
    document.getElementById('up-doc-phone').value = preselect?.patient_phone || '';
    document.getElementById('up-doc-email').value = preselect?.patient_email || '';
    document.getElementById('up-doc-doctor').value = preselect?.doctor_name || '';
    document.getElementById('up-doc-type').value = preselect?.doc_type_hint || '';
    document.getElementById('doc-upload-modal').classList.remove('hidden');
    await _populateUploadLeadsDropdown(preselect);
}

window.openDocUploadForAppointment = function (info) {
    openDocUploadModal(info || {});
};

function openRequestLinkModal(preselect = null) {
    document.getElementById('req-doc-phone').value = preselect?.patient_phone || '';
    document.getElementById('req-doc-name').value = preselect?.patient_name || '';
    document.getElementById('req-doc-doctor').value = preselect?.doctor_name || '';
    document.getElementById('req-doc-cal-id').value = preselect?.calendar_event_id || '';
    document.getElementById('req-link-result').classList.add('hidden');
    document.getElementById('doc-req-modal').classList.remove('hidden');
}

window.openDocRequestForAppointment = function (info) {
    openRequestLinkModal(info || {});
};

async function submitDocUpload() {
    const fileInp = document.getElementById('up-doc-file');
    if (!fileInp.files || !fileInp.files[0]) return alert('Select a file first.');
    const pName = document.getElementById('up-doc-name').value.trim();
    const pPhone = document.getElementById('up-doc-phone').value.trim();
    const leadId = document.getElementById('up-doc-lead-id').value.trim();
    if (!leadId && !pName && !pPhone) {
        return alert('Please select an appointment or enter the patient name / phone number.');
    }

    const btn = document.getElementById('up-doc-submit');
    btn.disabled = true; btn.textContent = 'Uploading...';

    const fd = new FormData();
    fd.append('file', fileInp.files[0]);
    fd.append('patient_name', pName);
    fd.append('patient_phone', pPhone);
    fd.append('patient_email', document.getElementById('up-doc-email').value.trim());
    fd.append('doctor_name', document.getElementById('up-doc-doctor').value.trim());
    fd.append('doc_type_hint', document.getElementById('up-doc-type').value);
    fd.append('language', document.getElementById('up-doc-lang').value);
    fd.append('calendar_event_id', document.getElementById('up-doc-cal-id').value.trim());
    fd.append('lead_id', leadId);

    const res = await _docsFetch('/api/docs/upload', { method: 'POST', body: fd });
    btn.disabled = false; btn.textContent = 'Process with Sarvam';
    if (res.ok) {
        document.getElementById('doc-upload-modal').classList.add('hidden');
        loadDocsQueue();
        if (typeof window.loadGoogleSyncedTable === 'function') {
            setTimeout(() => window.loadGoogleSyncedTable(), 4000);
            setTimeout(() => window.loadGoogleSyncedTable(), 10000);
        }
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
            calendar_event_id: document.getElementById('req-doc-cal-id').value.trim() || null,
            send_whatsapp: true
        })
    });
    const data = await res.json();
    const box = document.getElementById('req-link-result');
    box.classList.remove('hidden');
    box.textContent = res.ok
        ? `Link created (${data.whatsapp_sent ? 'Sent on WhatsApp' : 'Copy link'}): ${data.url}`
        : `Error: ${data.detail || 'Failed'}`;
    if (res.ok) {
        loadDocsQueue();
        if (typeof window.loadGoogleSyncedTable === 'function') window.loadGoogleSyncedTable();
    }
}

async function openDocBboxModal(docId) {
    const res = await _docsFetch('/api/docs/' + docId);
    if (!res.ok) return alert('Could not load document.');
    const data = await res.json();
    _activeDoc = data.document;
    _bboxPage = 1;
    _bboxActiveField = -1;
    _bboxZoom = 1.0;

    const ex = _activeDoc.extracted_json || {};
    const match = ex.agentic_match || {};
    const docType = _activeDoc.doc_type || ex.doc_type || 'other';

    document.getElementById('bbox-modal-title').textContent =
        `${formatDocTypeLabel(docType).toUpperCase()} — ${_activeDoc.patient_name || 'Patient'}`;
    document.getElementById('bbox-modal-sub').textContent =
        `Status: ${_activeDoc.validation_status} · Source: ${_activeDoc.source_channel || 'portal'} · Confidence: ${Math.round((_activeDoc.confidence_score || 0) * 100)}%`;

    const matchBadge = document.getElementById('bbox-match-badge');
    if (match.matched || _activeDoc.calendar_event_id) {
        const via = match.matched_via ? `Linked via ${match.matched_via}` : 'Linked to appointment';
        matchBadge.textContent = via;
        matchBadge.classList.remove('hidden');
    } else {
        matchBadge.classList.add('hidden');
    }

    document.getElementById('bbox-inp-doctype').value = docType;
    document.getElementById('bbox-inp-critical').checked = !!_activeDoc.critical_flag;
    document.getElementById('bbox-inp-name').value = _activeDoc.patient_name || '';
    document.getElementById('bbox-inp-phone').value = _activeDoc.patient_phone || '';
    document.getElementById('bbox-inp-brief').value = _activeDoc.clinical_brief || '';
    document.getElementById('bbox-inp-handwritten').value = ex.handwritten_notes || '';

    const hwList = document.getElementById('bbox-highlights-list');
    const highlights = Array.isArray(ex.important_highlights) ? ex.important_highlights : [];
    hwList.innerHTML = highlights.map(h => `<li>${String(h).replace(/</g, '&lt;')}</li>`).join('');
    hwList.classList.toggle('hidden', highlights.length === 0);

    const rawLink = document.getElementById('bbox-open-raw');
    if (_activeDoc.raw_url) {
        rawLink.href = _activeDoc.raw_url;
        rawLink.classList.remove('hidden');
    } else {
        rawLink.classList.add('hidden');
    }

    setBboxZoom(1.0);
    renderBboxPage(1);
    renderBboxFields();
    document.getElementById('doc-bbox-modal').classList.remove('hidden');
}

window.openDocBboxModal = openDocBboxModal;

function closeDocBboxModal() {
    hideBboxContextMenu();
    document.getElementById('doc-bbox-modal').classList.add('hidden');
}

function setBboxZoom(nextZoom) {
    _bboxZoom = Math.min(2.6, Math.max(0.75, Number(nextZoom) || 1));
    const inner = document.getElementById('bbox-canvas-inner');
    const lbl = document.getElementById('bbox-zoom-label');
    if (inner) {
        inner.style.width = `${Math.round(_bboxZoom * 100)}%`;
    }
    if (lbl) lbl.textContent = `${Math.round(_bboxZoom * 100)}%`;
}

function toggleBboxExpand() {
    _bboxExpanded = !_bboxExpanded;
    const card = document.getElementById('bbox-modal-card');
    const btn = document.getElementById('bbox-expand-btn');
    if (card) {
        card.classList.toggle('max-w-6xl', !_bboxExpanded);
        card.classList.toggle('max-w-[97vw]', _bboxExpanded);
    }
    if (btn) {
        btn.innerHTML = _bboxExpanded
            ? '<i class="fa-solid fa-down-left-and-up-right-to-center mr-1"></i>Normal'
            : '<i class="fa-solid fa-up-right-and-down-left-from-center mr-1"></i>Bigger';
    }
}

function stepBboxPage(delta) {
    if (!_activeDoc) return;
    const total = (_activeDoc.page_urls || []).length || 1;
    const target = Math.min(total, Math.max(1, _bboxPage + delta));
    if (target !== _bboxPage) renderBboxPage(target);
}

function openBboxContextMenu(e) {
    e.preventDefault();
    const menu = document.getElementById('bbox-context-menu');
    if (!menu) return;
    menu.style.left = `${Math.min(e.clientX, window.innerWidth - 205)}px`;
    menu.style.top = `${Math.min(e.clientY, window.innerHeight - 220)}px`;
    menu.classList.remove('hidden');
}

function hideBboxContextMenu() {
    const menu = document.getElementById('bbox-context-menu');
    if (menu) menu.classList.add('hidden');
}

function openCurrentPageInTab() {
    const url = (_activeDoc?.page_urls || [])[_bboxPage - 1] || _activeDoc?.raw_url;
    if (url) window.open(url, '_blank');
}

function renderBboxPage(pnum) {
    _bboxPage = pnum;
    const urls = _activeDoc.page_urls || [];
    const total = urls.length;
    document.getElementById('bbox-doc-img').src = urls[pnum - 1] || '';
    document.getElementById('bbox-page-label').textContent = total ? `Page ${pnum} of ${total}` : 'No rendered page';
    document.getElementById('bbox-page-nav').innerHTML = total > 1 ? urls.map((_, i) =>
        `<button onclick="renderBboxPage(${i+1})" class="px-2 py-0.5 rounded border text-xs ${i+1===pnum ? 'bg-gray-800 text-white' : 'bg-white'}">${i+1}</button>`
    ).join('') : '';

    const prevBtn = document.getElementById('bbox-prev-btn');
    const nextBtn = document.getElementById('bbox-next-btn');
    const fPrev = document.getElementById('bbox-float-prev');
    const fNext = document.getElementById('bbox-float-next');
    if (prevBtn) prevBtn.disabled = pnum <= 1;
    if (nextBtn) nextBtn.disabled = pnum >= total;
    if (fPrev) {
        fPrev.classList.toggle('hidden', total <= 1 || pnum <= 1);
        fPrev.classList.toggle('flex', total > 1 && pnum > 1);
    }
    if (fNext) {
        fNext.classList.toggle('hidden', total <= 1 || pnum >= total);
        fNext.classList.toggle('flex', total > 1 && pnum < total);
    }
    drawDoctorBoxes();
}

function drawDoctorBoxes() {
    const svg = document.getElementById('bbox-doc-svg');
    svg.innerHTML = '';
    const fields = (_activeDoc.extracted_json && _activeDoc.extracted_json.fields) || [];
    fields.forEach((f, idx) => {
        (f.boxes || []).filter(b => (b.page || 1) === _bboxPage && Array.isArray(b.bbox_norm)).forEach(b => {
            const [x1, y1, x2, y2] = b.bbox_norm;
            const color = f.flag === 'critical' ? '#e11d48' : ((f.flag === 'check' || f.is_handwritten) ? '#d97706' : '#059669');
            const active = idx === _bboxActiveField;
            const rect = document.createElementNS('http://www.w3.org/2000/svg', 'rect');
            rect.setAttribute('x', x1 * 1000);
            rect.setAttribute('y', y1 * 1000);
            rect.setAttribute('width', Math.max((x2 - x1) * 1000, 8));
            rect.setAttribute('height', Math.max((y2 - y1) * 1000, 8));
            rect.setAttribute('rx', '4');
            rect.setAttribute('fill', color);
            rect.setAttribute('fill-opacity', active ? '0.32' : '0.12');
            rect.setAttribute('stroke', color);
            rect.setAttribute('stroke-width', active ? '4.5' : '2');
            if (f.is_handwritten) rect.setAttribute('stroke-dasharray', '6 3');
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
        const ring = idx === _bboxActiveField ? 'border-[#1f655d] ring-2 ring-[#1f655d]/20 bg-emerald-50/40' : 'border-gray-200 bg-gray-50';
        const pill = f.flag === 'critical' ? 'bg-rose-100 text-rose-700' : ((f.flag === 'check' || f.is_handwritten) ? 'bg-amber-100 text-amber-800' : 'bg-emerald-100 text-emerald-700');
        const hwTag = f.is_handwritten ? `<span class="px-1.5 py-0.5 rounded bg-amber-100 text-amber-800 text-[10px] font-semibold">Handwritten</span>` : '';
        const pgTag = f.boxes?.[0]?.page ? `<span class="text-[10px] text-gray-400">p.${f.boxes[0].page}</span>` : '';
        return `
            <div onclick="selectDoctorField(${idx})" class="p-2.5 rounded-xl border ${ring} cursor-pointer text-xs">
                <div class="flex items-center justify-between gap-1 mb-1">
                    <span class="font-semibold text-gray-700">${String(f.label || f.key).replace(/</g, '&lt;')}</span>
                    <div class="flex items-center gap-1">
                        ${pgTag}
                        ${hwTag}
                        <span class="px-1.5 py-0.5 rounded text-[10px] font-semibold ${pill}">${Math.round((f.confidence||0.8)*100)}%</span>
                    </div>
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
    const btn = document.getElementById('bbox-approve-btn');
    if (btn) { btn.disabled = true; btn.textContent = 'Saving...'; }
    const res = await _docsFetch(`/api/docs/${_activeDoc.id}/verify`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
            doc_type: document.getElementById('bbox-inp-doctype').value,
            critical_flag: document.getElementById('bbox-inp-critical').checked,
            patient_name: document.getElementById('bbox-inp-name').value,
            patient_phone: document.getElementById('bbox-inp-phone').value,
            handwritten_notes: document.getElementById('bbox-inp-handwritten').value,
            clinical_brief: document.getElementById('bbox-inp-brief').value,
            fields: _activeDoc.extracted_json?.fields || [],
            sync_calendar: true
        })
    });
    if (btn) { btn.disabled = false; btn.innerHTML = '<i class="fa-solid fa-check mr-1"></i> Validate &amp; Save'; }
    if (res.ok) {
        closeDocBboxModal();
        loadDocsQueue();
        if (typeof window.loadGoogleSyncedTable === 'function') window.loadGoogleSyncedTable();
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

let _emailConnectUrl = null;

async function loadEmailIntakeStatus() {
    try {
        const res = await _docsFetch('/api/docs/email/status');
        if (!res.ok) return;
        const data = await res.json();
        _emailConnectUrl = data.connect_url || null;
        const pill = document.getElementById('docs-email-pill');
        const addr = document.getElementById('docs-email-addr');
        const btnTxt = document.getElementById('docs-email-btn-text');
        if (pill && addr && data.email_address) {
            addr.textContent = data.email_address + (data.gmail_scope_granted || data.imap_configured ? ' · Live' : ' · Needs Gmail Read');
            pill.classList.remove('hidden');
        }
        if (btnTxt) {
            btnTxt.textContent = (data.gmail_scope_granted || data.imap_configured) ? 'Sync Email Inbox' : 'Connect Current Email';
        }
    } catch (e) {
        console.warn('loadEmailIntakeStatus:', e);
    }
}

function _openGmailConsentPopup(url) {
    const popup = window.open(url, 'zyphra-gmail-connect', 'width=540,height=660');
    const onMsg = (ev) => {
        if (ev.data && ev.data.type === 'google-connected') {
            window.removeEventListener('message', onMsg);
            if (ev.data.token) localStorage.setItem('supabase_token', ev.data.token);
            setTimeout(() => {
                loadEmailIntakeStatus();
                syncEmailDocs();
            }, 600);
        }
    };
    window.addEventListener('message', onMsg);
    if (!popup) {
        window.location.href = url;
    }
}

async function syncEmailDocs() {
    const btn = document.getElementById('docs-email-btn');
    const txt = document.getElementById('docs-email-btn-text');
    const origLabel = txt ? txt.textContent : 'Sync Email Inbox';
    if (btn) btn.disabled = true;
    if (txt) txt.textContent = 'Checking inbox...';
    try {
        const res = await _docsFetch('/api/docs/email/sync', { method: 'POST' });
        const data = await res.json().catch(() => ({}));
        if (data.needs_reauth) {
            const url = data.connect_url || _emailConnectUrl;
            if (url) {
                if (confirm(`Allow Zyphra to read attachments sent to your current email (${data.email_address || 'Google account'})?`)) {
                    _openGmailConsentPopup(url);
                }
            } else {
                alert('Please connect your Google account first to read email attachments.');
            }
            return;
        }
        if (data.ok) {
            loadDocsQueue();
            loadEmailIntakeStatus();
            if (typeof window.loadGoogleSyncedTable === 'function') {
                setTimeout(() => window.loadGoogleSyncedTable(), 4000);
            }
            if (typeof showToast === 'function') {
                showToast(`Email sync: ${data.queued || 0} new doc(s) queued from ${data.email_address || 'inbox'}`, 'success');
            } else {
                alert(`Email sync complete (${data.email_address || 'inbox'}): ${data.queued || 0} new document(s) queued, ${data.skipped_duplicates || 0} already synced.`);
            }
        } else {
            alert('Email sync failed: ' + (data.reason || res.statusText));
        }
    } finally {
        if (btn) btn.disabled = false;
        if (txt) txt.textContent = origLabel;
    }
}
