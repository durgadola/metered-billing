import { useState } from 'react';
import { opsApi, setOpsToken, type Customer, type Invoice } from '../api';

export default function OpsDashboard() {
  const [token, setToken] = useState(localStorage.getItem('ops_token') || '');
  const [customers, setCustomers] = useState<Customer[]>([]);
  const [total, setTotal] = useState(0);
  const [selectedCustomer, setSelectedCustomer] = useState<any>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [search, setSearch] = useState('');

  // Credit form
  const [creditForm, setCreditForm] = useState({ amount: '', reason: '', invoiceId: '' });
  const [creditMsg, setCreditMsg] = useState('');

  // Line item override form  
  const [overrideForm, setOverrideForm] = useState({ invoiceId: '', lineItemId: '', amount: '', reason: '' });
  const [overrideMsg, setOverrideMsg] = useState('');

  const login = async () => {
    setOpsToken(token);
    await fetchCustomers();
  };

  const fetchCustomers = async () => {
    setLoading(true);
    setError('');
    try {
      const res = await opsApi.get('/ops/customers', { params: { q: search } });
      setCustomers(res.data.results);
      setTotal(res.data.count);
    } catch (e: any) {
      setError(e.response?.data?.error || 'Failed');
    } finally {
      setLoading(false);
    }
  };

  const fetchCustomer = async (id: string) => {
    const res = await opsApi.get(`/ops/customers/${id}`);
    setSelectedCustomer(res.data);
  };

  const issueCredit = async () => {
    if (!selectedCustomer) return;
    const amountMc = Math.round(parseFloat(creditForm.amount) * 100_000);
    if (!amountMc || !creditForm.reason) { setCreditMsg('Amount and reason required'); return; }
    const confirmed = window.confirm(`Issue credit of $${creditForm.amount} to ${selectedCustomer.customer.name}?`);
    if (!confirmed) return;
    try {
      await opsApi.post(`/ops/customers/${selectedCustomer.customer.id}/credits`, {
        amount_millicents: amountMc,
        reason: creditForm.reason,
        invoice_id: creditForm.invoiceId || undefined,
        actor: 'ops_console',
        idempotency_key: `credit-${Date.now()}-${Math.random()}`,
      });
      setCreditMsg('Credit issued successfully');
      setCreditForm({ amount: '', reason: '', invoiceId: '' });
      fetchCustomer(selectedCustomer.customer.id);
    } catch (e: any) {
      setCreditMsg(e.response?.data?.error || 'Failed');
    }
  };

  const overrideLineItem = async () => {
    if (!overrideForm.invoiceId || !overrideForm.lineItemId || !overrideForm.amount) {
      setOverrideMsg('All fields required'); return;
    }
    const amountMc = Math.round(parseFloat(overrideForm.amount) * 100_000);
    const confirmed = window.confirm(`Override line item to $${overrideForm.amount}?`);
    if (!confirmed) return;
    try {
      await opsApi.patch(`/ops/invoices/${overrideForm.invoiceId}/line-items/${overrideForm.lineItemId}`, {
        override_amount_millicents: amountMc,
        reason: overrideForm.reason,
        actor: 'ops_console',
      });
      setOverrideMsg('Override applied');
      setOverrideForm({ invoiceId: '', lineItemId: '', amount: '', reason: '' });
      if (selectedCustomer) fetchCustomer(selectedCustomer.customer.id);
    } catch (e: any) {
      setOverrideMsg(e.response?.data?.error || 'Failed');
    }
  };

  const inp = (style?: any) => ({ padding: '4px 8px', fontFamily: 'monospace', ...style });

  return (
    <div style={{ fontFamily: 'monospace', padding: 24, maxWidth: 1100, margin: '0 auto' }}>
      <h1 style={{ borderBottom: '2px solid #c00', paddingBottom: 8, color: '#c00' }}>⚙ Ops Console</h1>

      <div style={{ marginBottom: 20 }}>
        <label><b>Ops Token: </b></label>
        <input value={token} onChange={e => setToken(e.target.value)} style={inp({ width: 300, marginRight: 8 })} />
        <input value={search} onChange={e => setSearch(e.target.value)} placeholder="Search..." style={inp({ marginRight: 8 })} />
        <button onClick={login} style={{ padding: '4px 16px' }}>Load</button>
        {error && <span style={{ color: 'red', marginLeft: 12 }}>{error}</span>}
      </div>

      <div style={{ display: 'grid', gridTemplateColumns: '1fr 2fr', gap: 24 }}>
        {/* Customer list */}
        <div>
          <h2>Customers ({total})</h2>
          {loading && <p>Loading...</p>}
          <table style={{ width: '100%', borderCollapse: 'collapse' }}>
            <thead><tr style={{ background: '#f0f0f0' }}>
              <th style={{ padding: '4px 8px', border: '1px solid #ccc', textAlign: 'left' }}>Name / Email</th>
              <th style={{ padding: '4px 8px', border: '1px solid #ccc' }}>Status</th>
            </tr></thead>
            <tbody>
              {customers.map(c => (
                <tr key={c.id} style={{ cursor: 'pointer', background: selectedCustomer?.customer?.id === c.id ? '#e8f4ff' : 'white' }}
                    onClick={() => fetchCustomer(c.id)}>
                  <td style={{ padding: '4px 8px', border: '1px solid #ccc' }}>
                    <div><b>{c.name}</b></div>
                    <div style={{ fontSize: 11, color: '#666' }}>{c.email}</div>
                  </td>
                  <td style={{ padding: '4px 8px', border: '1px solid #ccc', textAlign: 'center' }}>
                    <span style={{ color: c.is_active ? 'green' : 'red' }}>{c.is_active ? '●' : '○'}</span>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>

        {/* Customer detail */}
        {selectedCustomer && (
          <div>
            <h2>{selectedCustomer.customer.name}</h2>
            <p style={{ color: '#666', marginTop: -8 }}>{selectedCustomer.customer.email}</p>

            {selectedCustomer.anomaly.flagged && (
              <div style={{ background: '#fff3cd', border: '1px solid #f0ad4e', padding: 8, marginBottom: 12 }}>
                ⚠ <b>Anomaly:</b> {selectedCustomer.anomaly.last_24h_units.toLocaleString()} units in last 24h
                ({selectedCustomer.anomaly.ratio}× daily avg)
              </div>
            )}

            {/* Invoices */}
            <h3>Invoices</h3>
            {selectedCustomer.invoices.map((inv: Invoice) => (
              <div key={inv.id} style={{ border: '1px solid #ccc', padding: 8, marginBottom: 8 }}>
                <div style={{ display: 'flex', justifyContent: 'space-between' }}>
                  <span>{inv.period_start} – {inv.period_end}</span>
                  <span style={{ color: inv.status === 'paid' ? 'green' : 'orange' }}>{inv.status}</span>
                  <span><b>${inv.total_due_dollars}</b></span>
                </div>
                {inv.line_items.map(li => (
                  <div key={li.id} style={{ fontSize: 11, color: '#555', marginLeft: 8, marginTop: 4, display: 'flex', gap: 8, alignItems: 'center' }}>
                    <span>{li.description} → <b>${li.effective_amount_dollars}</b></span>
                    {li.is_overridden && <span style={{ color: 'orange' }}>(overridden)</span>}
                    <button
                      style={{ fontSize: 10, padding: '1px 6px', cursor: 'pointer' }}
                      onClick={() => setOverrideForm(f => ({ ...f, invoiceId: inv.id, lineItemId: li.id }))}
                      title={`Line item ID: ${li.id}`}
                    >
                      Override
                    </button>
                    <span style={{ color: '#aaa', fontSize: 10 }} title="Click to copy">li:{li.id.slice(0,8)}…</span>
                  </div>
                ))}
              </div>
            ))}

            {/* Issue Credit */}
            <div style={{ border: '1px solid #4a90e2', padding: 12, marginTop: 16 }}>
              <h4 style={{ margin: '0 0 8px' }}>Issue Credit</h4>
              <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 8 }}>
                <div>
                  <label style={{ fontSize: 12 }}>Amount ($)</label><br/>
                  <input value={creditForm.amount} onChange={e => setCreditForm(f => ({...f, amount: e.target.value}))} style={inp({ width: '100%' })} placeholder="10.00" />
                </div>
                <div>
                  <label style={{ fontSize: 12 }}>Invoice ID (optional)</label><br/>
                  <input value={creditForm.invoiceId} onChange={e => setCreditForm(f => ({...f, invoiceId: e.target.value}))} style={inp({ width: '100%' })} placeholder="uuid..." />
                </div>
                <div style={{ gridColumn: '1/-1' }}>
                  <label style={{ fontSize: 12 }}>Reason *</label><br/>
                  <input value={creditForm.reason} onChange={e => setCreditForm(f => ({...f, reason: e.target.value}))} style={inp({ width: '100%' })} />
                </div>
              </div>
              <button onClick={issueCredit} style={{ marginTop: 8, padding: '4px 16px', background: '#4a90e2', color: 'white', border: 'none', cursor: 'pointer' }}>
                Issue Credit (requires confirmation)
              </button>
              {creditMsg && <span style={{ marginLeft: 8, fontSize: 12 }}>{creditMsg}</span>}
            </div>

            {/* Line item override */}
            <div style={{ border: '1px solid #e8a000', padding: 12, marginTop: 12 }}>
              <h4 style={{ margin: '0 0 8px' }}>Override Line Item</h4>
              <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 8 }}>
                <div>
                  <label style={{ fontSize: 12 }}>Invoice ID *</label><br/>
                  <input value={overrideForm.invoiceId} onChange={e => setOverrideForm(f => ({...f, invoiceId: e.target.value}))} style={inp({ width: '100%' })} />
                </div>
                <div>
                  <label style={{ fontSize: 12 }}>Line Item ID *</label><br/>
                  <input value={overrideForm.lineItemId} onChange={e => setOverrideForm(f => ({...f, lineItemId: e.target.value}))} style={inp({ width: '100%' })} />
                </div>
                <div>
                  <label style={{ fontSize: 12 }}>New Amount ($) *</label><br/>
                  <input value={overrideForm.amount} onChange={e => setOverrideForm(f => ({...f, amount: e.target.value}))} style={inp({ width: '100%' })} />
                </div>
                <div>
                  <label style={{ fontSize: 12 }}>Reason *</label><br/>
                  <input value={overrideForm.reason} onChange={e => setOverrideForm(f => ({...f, reason: e.target.value}))} style={inp({ width: '100%' })} />
                </div>
              </div>
              <button onClick={overrideLineItem} style={{ marginTop: 8, padding: '4px 16px', background: '#e8a000', color: 'white', border: 'none', cursor: 'pointer' }}>
                Apply Override (requires confirmation)
              </button>
              {overrideMsg && <span style={{ marginLeft: 8, fontSize: 12 }}>{overrideMsg}</span>}
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
