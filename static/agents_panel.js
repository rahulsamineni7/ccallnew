// Agents Panel Management
function showPanel(name) {
    ['agents','analytics','numbers','knowledge','history','billing','chat'].forEach(p => {
        document.getElementById('panel-'+p).classList.toggle('hidden', p !== name);
        document.getElementById('nav-'+p)?.classList.toggle('active', p === name);
    });
    if (name === 'analytics') { loadAnalytics(); }
    if (name === 'numbers' && !window._panelCache) window._panelCache = {};
    if (name === 'numbers' && !window._panelCache.numbers) { window._panelCache.numbers = true; loadAllPhones(); }
    if (name === 'knowledge') populateKbAgentSelect();
    if (name === 'history' && !window._panelCache) window._panelCache = {};
    if (name === 'history' && !window._panelCache.history) { window._panelCache.history = true; loadHistory(); }
    if (name === 'billing' && !window._panelCache) window._panelCache = {};
    if (name === 'billing' && !window._panelCache.billing) { window._panelCache.billing = true; loadBilling(); }
    if (name === 'chat') initChat();
}