// Dashboard Panel Management
window.showPanel = function(name) {
    // 1. Execute data loading logic if it exists (from old scripts)
    try {
        if (name === 'analytics' && typeof loadAnalytics === 'function') loadAnalytics();
        if (name === 'numbers' && typeof loadAllPhones === 'function') {
            if(!window._panelCache) window._panelCache={};
            if(!window._panelCache.numbers) {
                window._panelCache.numbers=true;
                loadAllPhones();
            }
        }
        if (name === 'knowledge' && typeof populateKbAgentSelect === 'function') populateKbAgentSelect();
        if (name === 'history' && typeof loadHistory === 'function') {
            if(!window._panelCache) window._panelCache={};
            if(!window._panelCache.history) {
                window._panelCache.history=true;
                loadHistory();
            }
        }
        if (name === 'billing' && typeof loadBilling === 'function') {
            if(!window._panelCache) window._panelCache={};
            if(!window._panelCache.billing) {
                window._panelCache.billing=true;
                loadBilling();
            }
        }
        if (name === 'chat' && typeof initChat === 'function') initChat();
        if (name === 'appointments' && typeof loadCurrentTab === 'function') {
            const d = document.getElementById('inbox-date');
            if(!d.value && typeof todayISO === 'function') d.value = todayISO();
            loadCurrentTab();
        }
    } catch(e) {
        console.error("Error loading panel data:", e);
    }

    // 2. Toggle panels manually to cover all unified tabs
    const allPanels = ['agents','analytics','numbers','knowledge','history','billing','chat','voice','escalation','appointments','settings','concierge','docs','outbound'];
    allPanels.forEach(p => {
        const el = document.getElementById('panel-'+p);
        if (el) {
            if (p === name) {
                el.classList.remove('hidden');
            } else {
                el.classList.add('hidden');
            }
        }
    });

    // 3. Handle missing panels gracefully
    const targetPanel = document.getElementById('panel-'+name);
    if (!targetPanel) {
        const main = document.querySelector('main > .flex-1') || document.querySelector('main');
        if (main) {
            // Find placeholder or create it
            let placeholder = document.getElementById('panel-placeholder');
            if (!placeholder) {
                placeholder = document.createElement('div');
                placeholder.id = 'panel-placeholder';
                placeholder.className = 'p-8 flex items-center justify-center h-full text-gray-400';
                main.appendChild(placeholder);
            }
            if (name === 'voice' && window.location.pathname === '/agents') {
                placeholder.innerHTML = '<div class="text-center"><i class="fa-solid fa-microphone text-4xl mb-4 opacity-50"></i><p>Please select an agent from the Dashboard first to configure voice settings.</p></div>';
            } else {
                placeholder.innerHTML = '<div class="text-center"><i class="fa-solid fa-wrench text-4xl mb-4 opacity-50"></i><p>This section is under construction.</p></div>';
            }
            placeholder.classList.remove('hidden');
        }
    } else {
        const placeholder = document.getElementById('panel-placeholder');
        if (placeholder) placeholder.classList.add('hidden');
    }

    // 4. Update Sidebar visual states
    document.querySelectorAll('.sidebar-link').forEach(el => {
        el.classList.remove('bg-[#1f655d]', 'text-white');
        el.classList.add('text-gray-300', 'hover:bg-white/10', 'hover:text-white');
    });
    const activeNav = document.getElementById('nav-' + name);
    if (activeNav) {
        activeNav.classList.remove('text-gray-300', 'hover:bg-white/10', 'hover:text-white');
        activeNav.classList.add('bg-[#1f655d]', 'text-white');
    }
};

// Call on load - Appointments is the default landing page
if (window.location.pathname === '/agents' && typeof loadAgents === 'function') {
    setTimeout(() => { loadAgents(); window.showPanel('appointments'); }, 100);
} else {
    setTimeout(() => { window.showPanel('appointments'); }, 100);
}