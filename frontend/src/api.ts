import axios from 'axios';

const API_BASE = import.meta.env.VITE_API_URL || 'http://localhost:8000';

export const customerApi = axios.create({ baseURL: API_BASE });
export const opsApi = axios.create({ baseURL: API_BASE });

export function setApiKey(key: string) {
  customerApi.defaults.headers.common['Authorization'] = `Bearer ${key}`;
  localStorage.setItem('api_key', key);
}

export function setOpsToken(token: string) {
  opsApi.defaults.headers.common['Authorization'] = `Bearer ${token}`;
  localStorage.setItem('ops_token', token);
}

// Restore saved creds
const savedKey = localStorage.getItem('api_key');
if (savedKey) setApiKey(savedKey);
const savedOps = localStorage.getItem('ops_token');
if (savedOps) setOpsToken(savedOps);

export type UsageWindow = { window_hour: string; total_units: number; event_count: number; status: string };
export type LineItem = { id: string; description: string; units: number; effective_amount_dollars: string; amount_dollars: string; is_overridden: boolean; override_amount_millicents: number | null };
export type Invoice = { id: string; period_start: string; period_end: string; status: string; total_dollars: string; credits_dollars: string; total_due_dollars: string; issued_at: string | null; paid_at: string | null; line_items: LineItem[] };
export type Customer = { id: string; name: string; email: string; created_at: string; is_active: boolean; api_keys: { id: string; name: string; key_prefix: string; created_at: string; revoked_at: string | null }[] };
