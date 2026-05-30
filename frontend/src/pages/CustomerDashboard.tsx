import { useState } from 'react';
import { BarChart, Bar, XAxis, YAxis, CartesianGrid, Tooltip, ResponsiveContainer } from 'recharts';
import { customerApi, setApiKey, type UsageWindow, type Invoice } from '../api';

export default function CustomerDashboard() {
  const [apiKey, setKey] = useState(localStorage.getItem('api_key') || '');
  const [usage, setUsage] = useState<UsageWindow[]>([]);
  const [invoices, setInvoices] = useState<Invoice[]>([]);
  const [selectedInvoice, setSelectedInvoice] = useState<Invoice | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [dateFrom, setDateFrom] = useState('');
  const [dateTo, setDateTo] = useState('');

  const login = async () => {
    setApiKey(apiKey);
    await fetchData();
  };

  const fetchData = async () => {
    setLoading(true);
    setError('');
    try {
      const params: Record<string,string> = {};
      if (dateFrom) params.from = dateFrom;
      if (dateTo) params.to = dateTo;
      const [usageRes, invoicesRes] = await Promise.all([
        customerApi.get('/v1/usage', { params }),
        customerApi.get('/v1/invoices'),
      ]);
      setUsage(usageRes.data.results || []);
      setInvoices(invoicesRes.data.results || []);
    } catch (e: any) {
      setError(e.response?.data?.error || 'Authentication failed');
    } finally {
      setLoading(false);
    }
  };

  const fetchInvoice = async (id: string) => {
    const res = await customerApi.get(`/v1/invoices/${id}`);
    setSelectedInvoice(res.data);
  };

  // Aggregate usage by day for chart
  const chartData = Object.entries(
    usage.slice(0, 168).reduce((acc: Record<string, number>, w) => {
      const day = w.window_hour.slice(0, 10);
      acc[day] = (acc[day] || 0) + w.total_units;
      return acc;
    }, {})
  ).map(([date, units]) => ({ date, units })).reverse().slice(-14);

  return (
    <div style={{ fontFamily: 'monospace', padding: 24, maxWidth: 900, margin: '0 auto' }}>
      <h1 style={{ borderBottom: '2px solid #333', paddingBottom: 8 }}>Customer Dashboard</h1>

      <div style={{ marginBottom: 20 }}>
        <label><b>API Key: </b></label>
        <input
          value={apiKey}
          onChange={e => setKey(e.target.value)}
          style={{ width: 400, marginRight: 8, fontFamily: 'monospace', padding: '4px 8px' }}
          placeholder="sk_live_..."
        />
        <button onClick={login} style={{ padding: '4px 16px' }}>Load</button>
        {error && <span style={{ color: 'red', marginLeft: 12 }}>{error}</span>}
      </div>

      <div style={{ marginBottom: 16 }}>
        <label><b>Filter usage: </b></label>
        <input type="date" value={dateFrom} onChange={e => setDateFrom(e.target.value)} style={{ marginRight: 8 }} />
        <span>to </span>
        <input type="date" value={dateTo} onChange={e => setDateTo(e.target.value)} style={{ marginRight: 8 }} />
        <button onClick={fetchData} style={{ padding: '2px 12px', fontSize: 12 }}>Apply</button>
        <button onClick={() => { setDateFrom(''); setDateTo(''); }} style={{ padding: '2px 12px', fontSize: 12, marginLeft: 4 }}>Clear</button>
      </div>

      {loading && <p>Loading...</p>}

      {usage.length > 0 && (
        <section>
          <h2>Usage — Last 14 Days</h2>
          <ResponsiveContainer width="100%" height={200}>
            <BarChart data={chartData}>
              <CartesianGrid strokeDasharray="3 3" />
              <XAxis dataKey="date" tick={{ fontSize: 10 }} />
              <YAxis />
              <Tooltip />
              <Bar dataKey="units" fill="#4a90e2" />
            </BarChart>
          </ResponsiveContainer>
        </section>
      )}

      {invoices.length > 0 && (
        <section style={{ marginTop: 24 }}>
          <h2>Invoices</h2>
          <table style={{ width: '100%', borderCollapse: 'collapse' }}>
            <thead>
              <tr style={{ background: '#f0f0f0' }}>
                {['Period', 'Status', 'Total', 'Credits', 'Due', 'Actions'].map(h =>
                  <th key={h} style={{ padding: '6px 12px', textAlign: 'left', border: '1px solid #ccc' }}>{h}</th>
                )}
              </tr>
            </thead>
            <tbody>
              {invoices.map(inv => (
                <tr key={inv.id}>
                  <td style={{ padding: '6px 12px', border: '1px solid #ccc' }}>{inv.period_start} – {inv.period_end}</td>
                  <td style={{ padding: '6px 12px', border: '1px solid #ccc' }}>
                    <span style={{ color: inv.status === 'paid' ? 'green' : inv.status === 'issued' ? 'orange' : '#666' }}>
                      {inv.status}
                    </span>
                  </td>
                  <td style={{ padding: '6px 12px', border: '1px solid #ccc' }}>${inv.total_dollars}</td>
                  <td style={{ padding: '6px 12px', border: '1px solid #ccc' }}>${inv.credits_dollars}</td>
                  <td style={{ padding: '6px 12px', border: '1px solid #ccc' }}><b>${inv.total_due_dollars}</b></td>
                  <td style={{ padding: '6px 12px', border: '1px solid #ccc' }}>
                    <button onClick={() => fetchInvoice(inv.id)} style={{ fontSize: 12 }}>Detail</button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </section>
      )}

      {selectedInvoice && (
        <section style={{ marginTop: 24, border: '1px solid #ccc', padding: 16 }}>
          <h3>Invoice Detail — {selectedInvoice.period_start} to {selectedInvoice.period_end}</h3>
          <p>Status: <b>{selectedInvoice.status}</b> | Total Due: <b>${selectedInvoice.total_due_dollars}</b></p>
          <table style={{ width: '100%', borderCollapse: 'collapse' }}>
            <thead>
              <tr style={{ background: '#f0f0f0' }}>
                {['Description', 'Units', 'Amount', 'Overridden'].map(h =>
                  <th key={h} style={{ padding: '4px 8px', border: '1px solid #ccc', textAlign: 'left' }}>{h}</th>
                )}
              </tr>
            </thead>
            <tbody>
              {selectedInvoice.line_items.map(li => (
                <tr key={li.id}>
                  <td style={{ padding: '4px 8px', border: '1px solid #ccc' }}>{li.description}</td>
                  <td style={{ padding: '4px 8px', border: '1px solid #ccc' }}>{li.units.toLocaleString()}</td>
                  <td style={{ padding: '4px 8px', border: '1px solid #ccc' }}>${li.effective_amount_dollars}</td>
                  <td style={{ padding: '4px 8px', border: '1px solid #ccc' }}>{li.is_overridden ? '✓ Yes' : 'No'}</td>
                </tr>
              ))}
            </tbody>
          </table>
          <button onClick={() => setSelectedInvoice(null)} style={{ marginTop: 8 }}>Close</button>
        </section>
      )}
    </div>
  );
}
