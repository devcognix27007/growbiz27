"use client";
import { useCallback, useEffect, useState } from "react";
import { useSearchParams } from "next/navigation";
import { api, when } from "@/lib/api";
import { can, useWs } from "@/lib/workspace";
import Modal from "@/components/Modal";

const STAGES = ["lead", "prospect", "customer", "partner", "lost"];

export default function Contacts() {
  const { ws } = useWs();
  const base = `/workspaces/${ws.id}/crm`;
  const params = useSearchParams();
  const [q, setQ] = useState(params.get("q") || "");
  const [life, setLife] = useState("");
  const [data, setData] = useState<{ total: number; items: any[] }>({ total: 0, items: [] });
  const [adding, setAdding] = useState(false);
  const [importing, setImporting] = useState(false);
  const [f, setF] = useState({ first_name: "", last_name: "", phone: "", email: "", title: "", whatsapp_opt_in: false });
  const [err, setErr] = useState("");
  const [result, setResult] = useState<any>(null);

  const load = useCallback(() => {
    const p = new URLSearchParams({ limit: "100" });
    if (q) p.set("q", q);
    if (life) p.set("lifecycle", life);
    api(`${base}/contacts?${p}`).then(setData).catch((e) => setErr(e.message));
  }, [base, q, life]);
  useEffect(() => { const t = setTimeout(load, 250); return () => clearTimeout(t); }, [load]);

  async function add(e: React.FormEvent) {
    e.preventDefault(); setErr("");
    const body: any = { ...f };
    for (const k of ["last_name", "phone", "email", "title"]) if (!body[k]) delete body[k];
    try { await api(`${base}/contacts`, { body }); setAdding(false); setF({ first_name: "", last_name: "", phone: "", email: "", title: "", whatsapp_opt_in: false }); load(); }
    catch (x: any) { setErr(x.message); }
  }
  async function upload(e: React.FormEvent<HTMLFormElement>) {
    e.preventDefault(); setErr(""); setResult(null);
    const fd = new FormData(e.currentTarget);
    const dup = fd.get("on_duplicate"); fd.delete("on_duplicate");
    try { setResult(await api(`${base}/import/contacts?on_duplicate=${dup}`, { form: fd })); load(); }
    catch (x: any) { setErr(x.message); }
  }
  async function setStage(id: string, lifecycle: string) {
    await api(`${base}/contacts/${id}`, { method: "PATCH", body: { lifecycle } }).catch((e) => setErr(e.message));
    load();
  }

  return (
    <div className="stack">
      <div className="row wrap">
        <h1 className="grow" style={{ margin: 0 }}>Contacts <span className="muted small">{data.total}</span></h1>
        {can(ws.your_role, "manager") && <button className="btn" onClick={() => { setResult(null); setImporting(true); }}>Import CSV</button>}
        {can(ws.your_role, "agent") && <button className="btn primary" onClick={() => setAdding(true)}>Add contact</button>}
      </div>
      <div className="row">
        <input placeholder="Search name, email or phone" value={q} onChange={(e) => setQ(e.target.value)} />
        <select style={{ width: 160 }} value={life} onChange={(e) => setLife(e.target.value)}>
          <option value="">All stages</option>{STAGES.map((s) => <option key={s} value={s}>{s}</option>)}
        </select>
      </div>
      {err && <div className="err">{err}</div>}
      <div className="card" style={{ padding: 0, overflowX: "auto" }}>
        <table>
          <thead><tr><th>Name</th><th>Phone</th><th>Email</th><th>Title</th><th>Source</th><th>Stage</th><th>Added</th></tr></thead>
          <tbody>
            {data.items.map((c) => (
              <tr key={c.id}>
                <td><b>{c.first_name} {c.last_name}</b>{c.whatsapp_opt_in && <span className="pill brand" style={{ marginLeft: 6 }}>WA</span>}</td>
                <td>{c.phone}</td><td>{c.email}</td><td>{c.title}</td><td className="muted">{c.source}</td>
                <td>
                  <select value={c.lifecycle} disabled={!can(ws.your_role, "agent")} onChange={(e) => setStage(c.id, e.target.value)} style={{ padding: "3px 6px" }}>
                    {STAGES.map((s) => <option key={s} value={s}>{s}</option>)}
                  </select>
                </td>
                <td className="muted">{when(c.created_at)}</td>
              </tr>
            ))}
            {data.items.length === 0 && <tr><td colSpan={7} className="muted">No contacts yet. Add one, import a CSV, or connect WhatsApp so enquiries arrive as leads.</td></tr>}
          </tbody>
        </table>
      </div>

      {adding && (
        <Modal title="Add contact" onClose={() => setAdding(false)}>
          <form className="stack" onSubmit={add}>
            <div className="row">
              <div className="grow"><label>First name</label><input required value={f.first_name} onChange={(e) => setF({ ...f, first_name: e.target.value })} /></div>
              <div className="grow"><label>Last name</label><input value={f.last_name} onChange={(e) => setF({ ...f, last_name: e.target.value })} /></div>
            </div>
            <div><label>Mobile / WhatsApp</label><input placeholder="98450 12345" value={f.phone} onChange={(e) => setF({ ...f, phone: e.target.value })} /></div>
            <div><label>Email</label><input type="email" value={f.email} onChange={(e) => setF({ ...f, email: e.target.value })} /></div>
            <div><label>Designation</label><input value={f.title} onChange={(e) => setF({ ...f, title: e.target.value })} /></div>
            <label className="row" style={{ color: "var(--ink)" }}><input type="checkbox" style={{ width: "auto" }} checked={f.whatsapp_opt_in}
              onChange={(e) => setF({ ...f, whatsapp_opt_in: e.target.checked })} /> They agreed to receive WhatsApp messages</label>
            {err && <div className="err">{err}</div>}
            <button className="btn primary">Save</button>
          </form>
        </Modal>
      )}
      {importing && (
        <Modal title="Import contacts from CSV" onClose={() => setImporting(false)}>
          <form className="stack" onSubmit={upload}>
            <div className="small muted">Columns like Name, Mobile, WhatsApp, Email, Company, Designation, City are matched automatically. Up to 10,000 rows, 5 MB.</div>
            <input type="file" name="file" accept=".csv,text/csv" required />
            <div><label>If a contact already exists</label>
              <select name="on_duplicate"><option value="skip">Skip it</option><option value="update">Update it</option></select></div>
            {err && <div className="err">{err}</div>}
            {result && (
              <div className="card small">
                Created {result.created}, updated {result.updated}, skipped {result.skipped}{result.errors?.length ? `, ${result.errors.length} rows with errors` : ""}.
                {result.errors?.slice(0, 5).map((x: any) => <div key={x.row} className="err">Row {x.row}: {x.error}</div>)}
              </div>
            )}
            <button className="btn primary">Import</button>
          </form>
        </Modal>
      )}
    </div>
  );
}
