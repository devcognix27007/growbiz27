"use client";
// API client: keeps the access token in memory, refreshes it through the BFF on 401.

const API = process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000";
let accessToken: string | null = null;
let refreshing: Promise<boolean> | null = null;

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

function detail(data: any, fallback: string): string {
  if (!data) return fallback;
  if (typeof data.detail === "string") return data.detail;
  if (Array.isArray(data.detail)) return data.detail.map((d: any) => d.msg?.replace(/^Value error, /, "")).join("; ");
  return fallback;
}

async function auth(action: string, body?: unknown): Promise<any> {
  const r = await fetch(`/api/auth/${action}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: body ? JSON.stringify(body) : undefined,
    credentials: "same-origin",
  });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new ApiError(r.status, detail(data, "Sign-in failed"));
  accessToken = data.access_token ?? null;
  return data;
}

export const login = (email: string, password: string) => auth("login", { email, password });
export const register = (body: Record<string, unknown>) => auth("register", body);
export async function logout() {
  await auth("logout").catch(() => null);
  accessToken = null;
}

export async function refresh(): Promise<boolean> {
  if (!refreshing) {
    refreshing = auth("refresh").then(() => true, () => false).finally(() => (refreshing = null));
  }
  return refreshing;
}

export async function api<T = any>(path: string, opts: { method?: string; body?: unknown; form?: FormData } = {}): Promise<T> {
  if (!accessToken) await refresh();
  const go = () =>
    fetch(`${API}${path}`, {
      method: opts.method || (opts.body || opts.form ? "POST" : "GET"),
      headers: {
        ...(accessToken ? { Authorization: `Bearer ${accessToken}` } : {}),
        ...(opts.body ? { "Content-Type": "application/json" } : {}),
      },
      body: opts.form ?? (opts.body ? JSON.stringify(opts.body) : undefined),
    });
  let r = await go();
  if (r.status === 401 && (await refresh())) r = await go();
  if (r.status === 401) {
    if (typeof window !== "undefined") window.location.href = "/login";
    throw new ApiError(401, "Please sign in");
  }
  if (r.status === 204) return undefined as T;
  const data = await r.json().catch(() => null);
  if (!r.ok) throw new ApiError(r.status, detail(data, `Request failed (${r.status})`));
  return data as T;
}

export const money = (v: number, cur = "INR") =>
  new Intl.NumberFormat("en-IN", { style: "currency", currency: cur, maximumFractionDigits: 0 }).format(v || 0);

export const when = (iso?: string | null) => {
  if (!iso) return "";
  const d = new Date(iso);
  const sameDay = d.toDateString() === new Date().toDateString();
  return sameDay ? d.toLocaleTimeString("en-IN", { hour: "numeric", minute: "2-digit" }) : d.toLocaleDateString("en-IN", { day: "numeric", month: "short" });
};
