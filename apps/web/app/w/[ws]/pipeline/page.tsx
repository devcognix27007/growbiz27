"use client";
import { useCallback, useEffect, useState } from "react";
import { api, money, when } from "@/lib/api";
import { can, useWs } from "@/lib/workspace";
import Modal from "@/components/Modal";

export default function Pipeline() {
  const { ws } = useWs();
  const base = `/workspaces/${ws.id}/crm`;
  const [board, setBoard] = useState<any>(null);
  const [adding, setAdding] = useState(false);
  const [lost, setLost] = useState<{ deal: any; stage: string } | null>(null);
  const [reason, setReason] = useState("");
  const [f, setF] = useState({ title: "", value: "", currency: "INR", expected_close: "" });
  const [err, setErr] = useState("");
  const load = useCallback(() => api(`${base}/deals/board`).then(setBoard).catch((e) => setErr(e.message)), [base]);
  useEffect(() => { load(); }, [load]);

  async function move(deal: any, stage_id: string, lost_reason?: string) {
    setErr("");
    const st = board.stages.find((s: any) => s.id === stage_id);
    if (st.kind === "lost" && !lost_reason && !deal.lost_reason) { setLost({ deal, stage: stage_id }); return; }
    try { await api(`${base}/deals/${deal.id}`, { method: "PATCH", body: { stage_id, ...(lost_reason ? { lost_reason } : {}) } }); setLost(null); setReason(""); load(); }
    catch (x: any) { setErr(x.message); }
  }
  async function add(e: React.FormEvent) {
    e.preventDefault(); setErr("");
    const body: any = { title: f.title, value: Number(f.value || 0), currency: f.currency, pipeline_id: board.pipeline_id };
    if (f.expected_close) body.expected_close = f.expected_close;
    try { await api(`${base}/deals`, { body }); setAdding(false); setF({ title: "", value: "", currency: "INR", expected_close: "" }); load(); }
    catch (x: any) { setErr(x.message); }
  }
  if (!board) return <div className="muted">{err || "Loading..."}</div>;
  const write = can(ws.your_role, "agent");
  return (
    <div>
      <div className="row" style={{ marginBottom: 16 }}>
        <h1 className="grow" style={{ margin: 0 }}>Pipeline</h1>
        {write && <button className="btn primary" onClick={() => setAdding(true)}>New deal</button>}
      </div>
      <div className="stats">
        <div className="card stat"><span className="muted small">Open pipeline</span><b>{money(board.open_pipeline_value)}</b></div>
        <div className="card stat"><span className="muted small">Weighted forecast</span><b>{money(board.forecast)}</b></div>
        <div className="card stat"><span className="muted small">Open deals</span><b>{board.stages.filter((s: any) => s.kind === "open").reduce((a: number, s: any) => a + s.count, 0)}</b></div>
      </div>
      {err && <div className="err" style={{ marginBottom: 8 }}>{err}</div>}
      <div className="board">
        {board.stages.map((s: any) => (
          <div key={s.id} className="col">
            <h3>{s.name}</h3>
            <div className="small muted">{s.count} - {money(s.total_value)}{s.kind === "open" ? ` - ${s.probability}%` : ""}</div>
            {s.deals.map((d: any) => (
              <div key={d.id} className="deal">
                <b>{d.title}</b>
                <div className="small muted">{[d.company_name, d.contact_name?.trim()].filter(Boolean).join(" - ")}</div>
                <div className="row small" style={{ marginTop: 4 }}>
                  <span className="grow">{money(d.value, d.currency)}</span>
                  {d.expected_close && <span className="muted">{when(d.expected_close)}</span>}
                </div>
                {write && (
                  <select value={s.id} onChange={(e) => move(d, e.target.value)} style={{ marginTop: 6, padding: "3px 6px" }} aria-label="Move to stage">
                    {board.stages.map((x: any) => <option key={x.id} value={x.id}>{x.name}</option>)}
                  </select>
                )}
              </div>
            ))}
          </div>
        ))}
      </div>
      {adding && (
        <Modal title="New deal" onClose={() => setAdding(false)}>
          <form className="stack" onSubmit={add}>
            <div><label>Deal</label><input required placeholder="20 MT cotton yarn - Hamburg" value={f.title} onChange={(e) => setF({ ...f, title: e.target.value })} /></div>
            <div className="row">
              <div className="grow"><label>Value</label><input type="number" min={0} value={f.value} onChange={(e) => setF({ ...f, value: e.target.value })} /></div>
              <div style={{ width: 110 }}><label>Currency</label>
                <select value={f.currency} onChange={(e) => setF({ ...f, currency: e.target.value })}>{["INR", "USD", "EUR", "GBP", "AED"].map((c) => <option key={c}>{c}</option>)}</select></div>
            </div>
            <div><label>Expected close</label><input type="date" value={f.expected_close} onChange={(e) => setF({ ...f, expected_close: e.target.value })} /></div>
            {err && <div className="err">{err}</div>}
            <button className="btn primary">Create</button>
          </form>
        </Modal>
      )}
      {lost && (
        <Modal title="Why was it lost?" onClose={() => setLost(null)}>
          <form className="stack" onSubmit={(e) => { e.preventDefault(); move(lost.deal, lost.stage, reason); }}>
            <input required placeholder="Price too high, went with competitor..." value={reason} onChange={(e) => setReason(e.target.value)} />
            <button className="btn primary">Mark lost</button>
          </form>
        </Modal>
      )}
    </div>
  );
}
