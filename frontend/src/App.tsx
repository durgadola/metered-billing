import { useState } from 'react';
import CustomerDashboard from './pages/CustomerDashboard';
import OpsDashboard from './pages/OpsDashboard';

export default function App() {
  const [view, setView] = useState<'customer' | 'ops'>('customer');
  const btn = (v: typeof view) => ({
    padding: '8px 20px',
    background: view === v ? '#333' : '#eee',
    color: view === v ? 'white' : '#333',
    border: 'none',
    cursor: 'pointer',
    fontFamily: 'monospace',
  });
  return (
    <div>
      <nav style={{ background: '#222', padding: '8px 24px', display: 'flex', gap: 4 }}>
        <button style={btn('customer')} onClick={() => setView('customer')}>Customer Portal</button>
        <button style={btn('ops')} onClick={() => setView('ops')}>Ops Console</button>
      </nav>
      {view === 'customer' ? <CustomerDashboard /> : <OpsDashboard />}
    </div>
  );
}
