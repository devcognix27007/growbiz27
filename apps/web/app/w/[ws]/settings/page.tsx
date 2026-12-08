"use client";
import { useEffect, useState } from "react";
import { api } from "@/lib/api";
import { can, useWs } from "@/lib/workspace";

const METERS: Record<string, string> = { messages: "Messages sent", llm_tokens: "AI tokens", lead_searches: "Lead searches", enrichments: "Companies enriched" };

export default function Settings() {
  const { ws, reload } = useWs();
  const admin = can(ws.your_role, "admin");
  const [profile, setProfile] = useState(ws.settings?.business_profile || "");
  const [auto, setAuto] = useState(!!ws.settings?.inbox?.auto_reply_enabled);
  const [channels, setChannels] = useState<any[]>([]);
  const [usage, setUsage] = useState<Record<string, number>>({});
  const [c, setC] = useState({ type: "whatsapp", name: "", address: "", mode: "sandbox", secret_ref: "", smtp_host: "", smtp_port: "587", from_name: "" });
  const [msg, setMsg] = useState("");
  const [err, setErr] = useState("");
  const [hook, setHook] = useState("");

  const loadChannels = () => api(`/workspaces/${ws.id}/inbox/channels`).then(setChannels).catch(() => null);
  useEffect(() => {
    loadChannels();
    api(`/workspaces/${ws.id}/usage`).then(setUsage).catch(() => null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ws.id]);

  async function save() {
    setErr(""); setMsg("");
    const settings = { ...(ws.settings || {}), business_profile: profile, inbox: { ...(ws.settings?.inbox || {}), auto_reply_enabled: auto } };
    try { await api(`/workspaces/${ws.id}/settings`, { method: "PUT", body: { settings } }); setMsg("Saved"); reload(); }
    catch (x: any) { setErr(x.message); }
  }
  async function addChannel(e: React.FormEvent) {
    e.preventDefault(); setErr(""); setHook("");
    const config: any = c.type === "email" ? { smtp_host: c.smtp_host, smtp_port: Number(c.smtp_port), from_name: c.from_name } : {};
    const body: any = { type: c.type, name: c.name, address: c.address, mode: c.mode, config };
    if (c.secret_ref) body.secret_ref = c.secret_ref;
    try {
      const r = await api(`/workspaces/${ws.id}/inbox/channels`, { body });
      if (r.inbound_webhook_path) setHook(r.inbound_webhook_path);
      setC({ ...c, name: "", address: "", secret_ref: "" }); loadChannels();
    } catch (x: any) { setErr(x.message); }
  }

  return (
    <div className="stack" style={{ maxWidth: 820 }}>
      <h1>Settings</h1>
      <div className="card stack">
        <h2>Business profile for AI replies</h2>
        <div className="small muted">What you make, MOQ, lead times, payment terms, certifications, ports you ship from. The AI only quotes facts written here and says it will confirm anything else.</div>
        <textarea rows={7} value={profile} disabled={!admin} onChange={(e) => setProfile(e.target.value)}
          placeholder="We manufacture 20s-60s combed cotton yarn in Coimbatore. MOQ 5 MT. Lead time 3-4 weeks. FOB Chennai or Tuticorin. OEKO-TEX certified..." />
        <label className="row" style={{ color: "var(--ink)" }}>
          <input type="checkbox" style={{ width: "auto" }} checked={auto} disabled={!admin} onChange={(e) => setAuto(e.target.checked)} />
          Allow AI to reply on its own in conversations set to &quot;Replies on its own&quot;
        </label>
        {admin && <div className="row"><button className="btn primary" onClick={save}>Save</button><span className="small muted">{msg}</span></div>}
      </div>

      <div className="card stack">
        <h2>Channels</h2>
        <table>
          <thead><tr><th>Name</th><th>Type</th><th>Address</th><th>Mode</th></tr></thead>
          <tbody>
            {channels.map((ch) => (
              <tr key={ch.id}><td>{ch.name}</td><td>{ch.type === "whatsapp" ? "WhatsApp" : "Email"}</td><td>{ch.address}</td>
                <td><span className={`pill ${ch.mode === "live" ? "brand" : "warn"}`}>{ch.mode === "live" ? "Live" : "Test mode"}</span></td></tr>
            ))}
            {channels.length === 0 && <tr><td colSpan={4} className="muted">No channels yet.</td></tr>}
          </tbody>
        </table>
        {admin && (
          <form className="stack" onSubmit={addChannel} style={{ borderTop: "1px solid var(--line)", paddingTop: 12 }}>
            <div className="row wrap">
              <div style={{ width: 140 }}><label>Type</label>
                <select value={c.type} onChange={(e) => setC({ ...c, type: e.target.value })}><option value="whatsapp">WhatsApp</option><option value="email">Email</option></select></div>
              <div className="grow"><label>Name</label><input required placeholder="Sales" value={c.name} onChange={(e) => setC({ ...c, name: e.target.value })} /></div>
              <div style={{ width: 140 }}><label>Mode</label>
                <select value={c.mode} onChange={(e) => setC({ ...c, mode: e.target.value })}><option value="sandbox">Test mode</option><option value="live">Live</option></select></div>
            </div>
            <div className="row wrap">
              <div className="grow"><label>{c.type === "whatsapp" ? "Phone number ID (from Meta)" : "Email address"}</label>
                <input required value={c.address} onChange={(e) => setC({ ...c, address: e.target.value })} /></div>
              <div className="grow"><label>Vault secret name{c.mode === "live" ? "" : " (optional)"}</label>
                <input placeholder={c.type === "whatsapp" ? "WA_TOKEN_MAIN" : "SMTP_PASS_SALES"} required={c.mode === "live"} value={c.secret_ref}
                  onChange={(e) => setC({ ...c, secret_ref: e.target.value.toUpperCase() })} /></div>
            </div>
            {c.type === "email" && (
              <div className="row wrap">
                <div className="grow"><label>SMTP host</label><input placeholder="smtp.gmail.com" value={c.smtp_host} onChange={(e) => setC({ ...c, smtp_host: e.target.value })} /></div>
                <div style={{ width: 100 }}><label>Port</label><input value={c.smtp_port} onChange={(e) => setC({ ...c, smtp_port: e.target.value })} /></div>
                <div className="grow"><label>From name</label><input value={c.from_name} onChange={(e) => setC({ ...c, from_name: e.target.value })} /></div>
              </div>
            )}
            <div className="small muted">Tokens and passwords never go here: store them in your vault and enter only the secret&apos;s name.</div>
            <div><button className="btn primary">Add channel</button></div>
            {hook && <div className="card small">Inbound email webhook (shown once, copy it now): <code>{process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000"}{hook}</code></div>}
          </form>
        )}
        {err && <div className="err">{err}</div>}
      </div>

      <div className="card">
        <h2>Usage this month</h2>
        <div className="row wrap">
          {Object.keys(usage).length === 0 && <span className="muted">Nothing yet.</span>}
          {Object.entries(usage).map(([k, v]) => <div key={k} className="stat" style={{ minWidth: 160 }}><span className="muted small">{METERS[k] || k}</span><b>{v.toLocaleString("en-IN")}</b></div>)}
        </div>
      </div>
    </div>
  );
}
