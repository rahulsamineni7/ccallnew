// ============================================================
// BILLING / WALLET MODULE (V11 - Razorpay INR)
// ============================================================
'use strict';

let selectedTopUpAmount = 0;

async function loadBalance() {
    try {
        if (typeof authenticatedFetch !== 'function') return;
        const resp = await authenticatedFetch('/api/billing/balance');
        if (!resp.ok) return;
        const data = await resp.json();
        const bal = parseFloat(data.balance || 0);
        const balStr = 'Rs. ' + bal.toLocaleString('en-IN', { minimumFractionDigits: 2 });
        const badgeEl = document.getElementById('wallet-balance-badge');
        const displayEl = document.getElementById('billing-balance-display');
        if (badgeEl) badgeEl.textContent = balStr;
        if (displayEl) displayEl.textContent = balStr;
        // Color the badge red if low
        const badgeBtn = badgeEl ? badgeEl.closest('button') : null;
        if (badgeBtn) {
            const isLow = bal <= 10;
            badgeBtn.classList.toggle('bg-red-50', isLow);
            badgeBtn.classList.toggle('border-red-300', isLow);
            badgeBtn.classList.toggle('text-red-700', isLow);
            badgeBtn.classList.toggle('bg-emerald-50', !isLow);
            badgeBtn.classList.toggle('border-emerald-200', !isLow);
            badgeBtn.classList.toggle('text-emerald-800', !isLow);
        }
    } catch(e) { console.warn('[Billing] loadBalance', e); }
}

function selectTopUpAmount(amount) {
    selectedTopUpAmount = amount;
    const customEl = document.getElementById('topup-custom-amount');
    if (customEl) customEl.value = '';
    document.querySelectorAll('.topup-btn').forEach(b => {
        b.classList.remove('border-emerald-500', 'bg-emerald-50', 'ring-2', 'ring-emerald-300');
    });
    const target = document.querySelector('.topup-btn[data-amount="' + amount + '"]');
    if (target) target.classList.add('border-emerald-500', 'bg-emerald-50', 'ring-2', 'ring-emerald-300');
    const lbl = document.getElementById('topup-btn-label');
    if (lbl) lbl.textContent = 'Pay Rs. ' + amount.toLocaleString('en-IN') + ' with Razorpay';
}

async function initiateTopUp() {
    const customVal = (document.getElementById('topup-custom-amount') || {}).value;
    const amount = customVal ? parseFloat(customVal) : selectedTopUpAmount;
    if (!amount || amount < 50) {
        alert('Please select or enter a minimum amount of Rs. 50.');
        return;
    }
    const btn = document.getElementById('topup-btn');
    const lbl = document.getElementById('topup-btn-label');
    btn.disabled = true;
    lbl.innerHTML = '<i class="fa-solid fa-spinner fa-spin mr-2"></i> Creating order...';

    try {
        if (typeof authenticatedFetch !== 'function') throw new Error("Authentication module missing");
        const resp = await authenticatedFetch('/api/billing/create-order', {
            method: 'POST',
            body: JSON.stringify({ amount })
        });
        const order = await resp.json();
        if (!resp.ok || !order.order_id) {
            alert('Failed to create order: ' + (order.detail || 'Server error'));
            btn.disabled = false;
            lbl.textContent = 'Pay with Razorpay';
            return;
        }

        const rzp = new Razorpay({
            key: order.key,
            amount: order.amount,
            currency: 'INR',
            name: 'CCall AI Platform',
            description: 'Wallet Top-Up',
            order_id: order.order_id,
            theme: { color: '#059669' },
            handler: async function(response) {
                lbl.innerHTML = '<i class="fa-solid fa-spinner fa-spin mr-2"></i> Verifying...';
                try {
                    const vResp = await authenticatedFetch('/api/billing/verify-payment', {
                        method: 'POST',
                        body: JSON.stringify({
                            razorpay_payment_id: response.razorpay_payment_id,
                            razorpay_order_id: response.razorpay_order_id,
                            razorpay_signature: response.razorpay_signature,
                            amount
                        })
                    });
                    const vData = await vResp.json();
                    if (vData.status === 'success') {
                        lbl.innerHTML = '<i class="fa-solid fa-circle-check mr-2"></i> Balance Updated!';
                        setTimeout(() => {
                            lbl.textContent = 'Pay with Razorpay';
                            btn.disabled = false;
                            selectedTopUpAmount = 0;
                        }, 2500);
                        loadBalance();
                        loadTransactionHistory();
                    } else {
                        alert('Verification issue: ' + (vData.message || 'Contact support.'));
                        btn.disabled = false;
                        lbl.textContent = 'Pay with Razorpay';
                    }
                } catch(ve) {
                    console.error('[Billing] verify', ve);
                    btn.disabled = false;
                    lbl.textContent = 'Pay with Razorpay';
                }
            },
            modal: {
                ondismiss: function() {
                    btn.disabled = false;
                    lbl.textContent = 'Pay with Razorpay';
                }
            }
        });
        rzp.open();
    } catch(e) {
        alert('Error: ' + e.message);
        btn.disabled = false;
        lbl.textContent = 'Pay with Razorpay';
    }
}

async function loadTransactionHistory() {
    const loading = document.getElementById('billing-txn-loading');
    const empty   = document.getElementById('billing-txn-empty');
    const table   = document.getElementById('billing-txn-table');
    const tbody   = document.getElementById('billing-txn-tbody');
    if (!tbody) return;
    if (loading) loading.classList.remove('hidden');
    if (empty) empty.classList.add('hidden');
    if (table) table.style.display = 'none';

    try {
        if (typeof authenticatedFetch !== 'function') return;
        const resp = await authenticatedFetch('/api/billing/transactions');
        const txns = await resp.json();
        if (loading) loading.classList.add('hidden');

        if (!txns || txns.length === 0) {
            if (empty) empty.classList.remove('hidden');
            return;
        }

        tbody.innerHTML = '';
        txns.forEach(t => {
            const isRecharge = t.transaction_type === 'recharge';
            const amtCls    = isRecharge ? 'text-emerald-700 font-bold' : 'text-red-600 font-bold';
            const amtPfx    = isRecharge ? '+' : '-';
            const typeBadge = isRecharge
                ? '<span class="px-2 py-0.5 rounded-full text-xs font-semibold bg-emerald-100 text-emerald-700">Recharge</span>'
                : '<span class="px-2 py-0.5 rounded-full text-xs font-semibold bg-blue-100 text-blue-700">Usage</span>';

            const statusMap = {
                completed: 'bg-green-100 text-green-800',
                captured:  'bg-green-100 text-green-800',
                pending:   'bg-yellow-100 text-yellow-800'
            };
            const statusCls = statusMap[t.status] || 'bg-gray-100 text-gray-600';
            const statusBadge = '<span class="px-2 py-0.5 rounded-full text-xs font-semibold ' + statusCls + '">' + (t.status || 'unknown') + '</span>';

            const date  = t.created_at ? new Date(t.created_at).toLocaleString('en-IN', { dateStyle: 'medium', timeStyle: 'short' }) : '\u2014';
            const txnId = (t.razorpay_payment_id || t.razorpay_order_id || '\u2014').substring(0, 20);
            const amt   = 'Rs. ' + parseFloat(t.amount || 0).toLocaleString('en-IN', { minimumFractionDigits: 2 });

            const row = document.createElement('tr');
            row.innerHTML = [
                '<td class="px-5 py-3 text-xs text-gray-500">' + date + '</td>',
                '<td class="px-5 py-3">' + typeBadge + '</td>',
                '<td class="px-5 py-3 ' + amtCls + '">' + amtPfx + amt + '</td>',
                '<td class="px-5 py-3">' + statusBadge + '</td>',
                '<td class="px-5 py-3 text-xs text-gray-400 font-mono">' + txnId + '</td>'
            ].join('');
            tbody.appendChild(row);
        });
        if (table) table.style.display = '';
    } catch(e) {
        if (loading) loading.classList.add('hidden');
        if (empty) empty.classList.remove('hidden');
        console.warn('[Billing] loadTransactionHistory', e);
    }
}

// Auto-init on page load
document.addEventListener('DOMContentLoaded', function() {
    // 1. Load balance badge immediately
    loadBalance();

    // 2. Wrap showSection to trigger billing data load
    if (typeof window.showSection === 'function') {
        const _orig = window.showSection;
        window.showSection = function(name) {
            _orig(name);
            if (name === 'billing') {
                loadBalance();
                loadTransactionHistory();
            }
        };
    }
});
