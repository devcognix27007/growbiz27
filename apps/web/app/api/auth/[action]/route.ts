// Backend-for-frontend auth. The refresh token lives ONLY in an httpOnly, SameSite=Strict
// cookie scoped to /api/auth, so page scripts can never read it. The short-lived access
// token (15 min) is returned to the browser and kept in memory.
import { NextRequest, NextResponse } from "next/server";

const API = process.env.API_INTERNAL_URL || process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000";
const COOKIE = "gb_rt";
const MAX_AGE = 60 * 60 * 24 * 30;

function withCookie(res: NextResponse, token: string | null) {
  res.cookies.set(COOKIE, token ?? "", {
    httpOnly: true,
    secure: process.env.NODE_ENV === "production",
    sameSite: "strict",
    path: "/api/auth",
    maxAge: token ? MAX_AGE : 0,
  });
  return res;
}

async function forward(path: string, body: unknown) {
  const r = await fetch(`${API}${path}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    cache: "no-store",
  });
  const data = r.status === 204 ? {} : await r.json().catch(() => ({}));
  return { status: r.status, data };
}

export async function POST(req: NextRequest, ctx: { params: Promise<{ action: string }> }) {
  const { action } = await ctx.params;
  // CSRF guard: only same-origin requests may touch the session.
  const origin = req.headers.get("origin");
  if (origin && origin !== req.nextUrl.origin) {
    return NextResponse.json({ detail: "Bad origin" }, { status: 403 });
  }
  if (action === "login" || action === "register") {
    const body = await req.json().catch(() => ({}));
    const { status, data } = await forward(`/auth/${action}`, body);
    if (status >= 400) return NextResponse.json(data, { status });
    return withCookie(NextResponse.json({ access_token: data.access_token }), data.refresh_token);
  }
  const rt = req.cookies.get(COOKIE)?.value;
  if (action === "refresh") {
    if (!rt) return NextResponse.json({ detail: "Not signed in" }, { status: 401 });
    const { status, data } = await forward("/auth/refresh", { refresh_token: rt });
    if (status >= 400) return withCookie(NextResponse.json(data, { status }), null);
    return withCookie(NextResponse.json({ access_token: data.access_token }), data.refresh_token);
  }
  if (action === "logout") {
    if (rt) await forward("/auth/logout", { refresh_token: rt }).catch(() => null);
    return withCookie(NextResponse.json({ ok: true }), null);
  }
  return NextResponse.json({ detail: "Not found" }, { status: 404 });
}
