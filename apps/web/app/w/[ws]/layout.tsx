"use client";
import { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { useParams, usePathname, useRouter } from "next/navigation";
import { api, logout } from "@/lib/api";
import { Me, Ws, WsCtx } from "@/lib/workspace";

const NAV = [["inbox", "Inbox"], ["leads", "Find buyers"], ["contacts", "Contacts"], ["pipeline", "Pipeline"], ["settings", "Settings"]];

export default function WorkspaceLayout({ children }: { children: React.ReactNode }) {
  const { ws: wsId } = useParams<{ ws: string }>();
  const path = usePathname();
  const router = useRouter();
  const [me, setMe] = useState<Me | null>(null);
  const [ws, setWs] = useState<Ws | null>(null);
  const [err, setErr] = useState("");
  const load = useCallback(() => {
    Promise.all([api<Me>("/auth/me"), api<Ws>(`/workspaces/${wsId}`)])
      .then(([m, w]) => { setMe(m); setWs(w); })
      .catch((e) => setErr(e.message));
  }, [wsId]);
  useEffect(load, [load]);
  if (err) return <div className="auth"><div className="card">{err} <Link href="/" style={{ color: "var(--brand)" }}>Go back</Link></div></div>;
  if (!me || !ws) return <div className="auth muted">Loading...</div>;
  const section = path.split("/")[3];
  return (
    <WsCtx.Provider value={{ me, ws, reload: load }}>
      <div className="shell">
        <nav className="side">
          <div className="logo">GrowBiz</div>
          <select value={wsId} onChange={(e) => router.push(`/w/${e.target.value}/${section || "inbox"}`)} aria-label="Workspace">
            {me.workspaces.map((w) => <option key={w.id} value={w.id}>{w.via_agency ? "  - " : ""}{w.name}</option>)}
          </select>
          {NAV.map(([k, l]) => <Link key={k} href={`/w/${wsId}/${k}`} className={section === k ? "on" : ""}>{l}</Link>)}
          <div className="grow" />
          <div className="small" style={{ padding: "0 10px", opacity: .7 }}>{me.name}<br />{ws.your_role}</div>
          <button className="btn ghost" style={{ color: "#cfe3e0", textAlign: "left" }} onClick={async () => { await logout(); router.replace("/login"); }}>Sign out</button>
        </nav>
        <main className={section === "inbox" ? "main flush" : "main"}>{children}</main>
      </div>
    </WsCtx.Provider>
  );
}
