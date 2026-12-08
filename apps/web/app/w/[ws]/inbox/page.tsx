"use client";
import { useCallback, useEffect, useRef, useState } from "react";
import Link from "next/link";
import { api, when } from "@/lib/api";
import { can, useWs } from "@/lib/workspace";

type Conv = { id: string; contact_name: string; phone?: string; email?: string; channel_type: string; channel_name: string; status: string;
  ai_mode: string; unread_count: number; last_message_at: string; preview?: string; subject?: string };
type Msg = { id: string; direction: string; body: string; status: string; subject?: string; ai_generated: boolean; actor_type: string;
  created_at: string; error?: string; kind: string; template?: any };

export default function Inbox() {
  const { ws } = useWs();
  const base = `/workspaces/${ws.id}/inbox`;
  const [filter, setFilter] = useState<"open" | "pending" | "closed">("open");
  const [convs, setConvs] = useState<Conv[]>([]);
  const [sel, setSel] = useState<string | null>(null);
  const [thread, setThread] = useState<(Conv & { messages: Msg[]; window_open: boolean }) | null>(null);
  const [text, setText] = useState("");
  const [tpl, setTpl] = useState("");
  const [edits, setEdits] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState("");
  const [err, setErr] = useState("");
  const end = useRef<HTMLDivElement>(null);

  const loadList = useCallback(() => api<Conv[]>(`${base}/conversations?status=${filter}`).then(setConvs).catch((e) => setErr(e.message)), [base, filter]);
  const loadThread = useCallback((id: string) => api(`${base}/conversations/${id}`).then((t) => { setThread(t); setTimeout(() => end.current?.scrollIntoView(), 0); }), [base]);

  useEffect(() => { loadList(); const t = setInterval(loadList, 15000); return () => clearInterval(t); }, [loadList]);
  useEffect(() => { if (!sel) return; loadThread(sel); const t = setInterval(() => loadThread(sel), 10000); return () => clearInterval(t); }, [sel, loadThread]);

  async function run(label: string, fn: () => Promise<unknown>) {
    setBusy(label); setErr("");
    try { await fn(); if (sel) await loadThread(sel); await loadList(); }
    catch (e: any) { setErr(e.message); } finally { setBusy(""); }
  }
  const conv = convs.find((c) => c.id === sel) || thread;
  const isWa = conv?.channel_type === "whatsapp";
  const visible = (thread?.messages || []).filter((m) => m.status !== "discarded");

  return (
    <div className="inbox">
      <aside className="convs">
        <div className="row" style={{ padding: 12, borderBottom: "1px solid var(--line)" }}>
          {(["open", "pending", "closed"] as const).map((s) => (
            <button key={s} className={`btn ${filter === s ? "primary" : "ghost"}`} onClick={() => setFilter(s)}>{s[0].toUpperCase() + s.slice(1)}</button>
          ))}
        </div>
        {convs.length === 0 && (
          <div style={{ padding: 16 }} className="muted small">
            No {filter} conversations. New WhatsApp and email enquiries appear here. <Link href={`/w/${ws.id}/settings`} style={{ color: "var(--brand)" }}>Connect a channel</Link>
          </div>
        )}
        {convs.map((c) => (
          <div key={c.id} className={`conv ${c.id === sel ? "on" : ""}`} onClick={() => setSel(c.id)}>
            <div className="row">
              <b className="grow">{c.contact_name?.trim() || c.phone || c.email}</b>
              <span className="small muted">{when(c.last_message_at)}</span>
            </div>
            <div className="row">
              <span className={`pill ${c.channel_type === "whatsapp" ? "brand" : ""}`}>{c.channel_type === "whatsapp" ? "WhatsApp" : "Email"}</span>
              <span className="preview grow small">{c.preview}</span>
              {c.unread_count > 0 && <span className="pill warn">{c.unread_count}</span>}
            </div>
          </div>
        ))}
      </aside>

      {!thread || !conv ? (
        <div className="thread" style={{ display: "grid", placeItems: "center" }}><span className="muted">Pick a conversation</span></div>
      ) : (
        <section className="thread">
          <div className="thread-head row wrap">
            <div className="grow">
              <b>{conv.contact_name?.trim() || conv.phone || conv.email}</b>
              <div className="small muted">{conv.phone || conv.email} - {conv.channel_name}{thread.subject ? ` - ${thread.subject}` : ""}</div>
            </div>
            <label className="small" style={{ margin: 0 }}>AI</label>
            <select style={{ width: 150 }} value={thread.ai_mode}
              onChange={(e) => run("mode", () => api(`${base}/conversations/${thread.id}`, { method: "PATCH", body: { ai_mode: e.target.value } }))}>
              <option value="off">Off</option>
              <option value="draft">Drafts replies</option>
              {can(ws.your_role, "admin") && <option value="auto">Replies on its own</option>}
              {!can(ws.your_role, "admin") && thread.ai_mode === "auto" && <option value="auto">Replies on its own</option>}
            </select>
            <select style={{ width: 120 }} value={thread.status}
              onChange={(e) => run("status", () => api(`${base}/conversations/${thread.id}`, { method: "PATCH", body: { status: e.target.value } }))}>
              <option value="open">Open</option><option value="pending">Pending</option><option value="closed">Closed</option>
            </select>
          </div>

          <div className="msgs">
            {visible.map((m) => m.status === "draft" ? (
              <div key={m.id} className="bubble draft stack">
                <div className="small" style={{ color: "var(--warn)" }}>AI draft - review before sending</div>
                <textarea rows={4} value={edits[m.id] ?? m.body} onChange={(e) => setEdits({ ...edits, [m.id]: e.target.value })} />
                <div className="row">
                  <button className="btn primary" disabled={!!busy}
                    onClick={() => run("approve", () => api(`${base}/messages/${m.id}/approve`, { body: { body: edits[m.id] ?? m.body } }))}>
                    {busy === "approve" ? "Sending..." : "Approve and send"}</button>
                  <button className="btn ghost" disabled={!!busy} onClick={() => run("discard", () => api(`${base}/messages/${m.id}/discard`, { method: "POST" }))}>Discard</button>
                </div>
              </div>
            ) : (
              <div key={m.id} className={`bubble ${m.direction === "out" ? "out" : ""}`}>
                {m.subject && m.kind === "email" && <div className="small"><b>{m.subject}</b></div>}
                {m.kind === "template" ? `Template: ${m.template?.name}` : m.body}
                <div className="meta">
                  {when(m.created_at)}{m.direction === "out" ? ` - ${m.status}` : ""}{m.ai_generated ? (m.actor_type === "agent" ? " - sent by AI" : " - AI drafted") : ""}
                  {m.error ? ` - ${m.error}` : ""}
                </div>
              </div>
            ))}
            <div ref={end} />
          </div>

          <div className="composer stack">
            {err && <div className="err">{err}</div>}
            {isWa && !thread.window_open ? (
              <div className="row">
                <span className="small muted grow">WhatsApp&apos;s 24-hour reply window is closed. Send an approved template to restart the chat.</span>
                <input style={{ width: 200 }} placeholder="Template name" value={tpl} onChange={(e) => setTpl(e.target.value)} />
                <button className="btn primary" disabled={!tpl || !!busy}
                  onClick={() => run("tpl", async () => { await api(`${base}/conversations/${thread.id}/messages`, { body: { template: { name: tpl, language: "en" } } }); setTpl(""); })}>Send template</button>
              </div>
            ) : (
              <>
                <textarea rows={3} placeholder={`Reply on ${isWa ? "WhatsApp" : "email"}...`} value={text} onChange={(e) => setText(e.target.value)}
                  onKeyDown={(e) => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey) && text.trim()) (document.getElementById("send") as HTMLButtonElement)?.click(); }} />
                <div className="row">
                  <button className="btn" disabled={!!busy} onClick={() => run("draft", () => api(`${base}/conversations/${thread.id}/ai-draft`, { method: "POST" }))}>
                    {busy === "draft" ? "Writing..." : "Draft with AI"}</button>
                  <span className="grow" />
                  <button id="send" className="btn primary" disabled={!text.trim() || !!busy}
                    onClick={() => run("send", async () => { await api(`${base}/conversations/${thread.id}/messages`, { body: { body: text } }); setText(""); })}>
                    {busy === "send" ? "Sending..." : "Send"}</button>
                </div>
              </>
            )}
          </div>
        </section>
      )}
    </div>
  );
}
