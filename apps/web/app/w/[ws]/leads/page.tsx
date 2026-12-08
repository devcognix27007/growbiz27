"use client";
import { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { api, when } from "@/lib/api";
import { can, useWs } from "@/lib/workspace";
import Modal from "@/components/Modal";

const TYPES = ["importer", "distributor", "wholesaler", "retailer", "manufacturer", "brand"];
const split = (s: string) => s.split(",").map((x) => x.trim()).filter(Boolean);

function ScoreBadge({ c }: { c: any }) {
  const cls = c.score >= 70 ? "brand" : c.score >= 40 ? "" : "warn";
  const tip = (c.score_reasons || []).map((r: any) => `${r.points > 0 ? "+" : ""}${r.points} ${r.reason}`).join("\n");
  return <span className={`pill ${cls}`} title={tip}>{c.score}</span>;
}

export default function Leads() {
  const { ws } = useWs();
  const base = `/workspaces/${ws.id}/leads`;
  const admin = can(ws.your_role, "admin");
  const manager = can(ws.your_role, "manager");
  const [icp, setIcp] = useState<any>(null);
  const [icpForm, setIcpForm] = useState({ keywords: "", countries: "", exclude: "", types: [] as string[] });
  const [searches, setSearches] = useState<any[]>([]);
  const [tab, setTab] = useState<"new" | "accepted" | "rejected">("new");
  const [filter, setFilter] = useState<string>("");
  const [cands, setCands] = useState<{ total: number; items: any[] }>({ total: 0, items: [] });
  const [open, setOpen] = useState<any>(null);
  const [newSearch, setNewSearch] = useState(false);
  const [editIcp, setEditIcp] = useState(false);
  const [adding, setAdding] = useState(false);
  const [site, setSite] = useState("");
  const [busy, setBusy] = useState("");
  const [err, setErr] = useState("");
  const [note, setNote] = useState("");

  const load = useCallback(async () => {
    const p = new URLSearchParams({ status: tab, limit: "100" });
    if (filter) p.set("search_id", filter);
    const [s, c] = await Promise.all([api(`${base}/searches`), api(`${base}/candidates?${p}`)]);
    setSearches(s); setCands(c);
  }, [base, tab, filter]);

  useEffect(() => {
    api(`${base}/icp`).then((i) => {
      setIcp(i);
      setIcpForm({ keywords: (i.keywords || []).join(", "), countries: (i.countries || []).join(", "), exclude: (i.exclude_keywords || []).join(", "), types: i.buyer_types || [] });
    }).catch((e) => setErr(e.message));
  }, [base]);
  useEffect(() => { load().catch((e) => setErr(e.message)); }, [load]);
  const working = searches.some((s) => s.status === "queued" || s.status === "running") || cands.items.some((c) => c.enrich_status === "queued");
  useEffect(() => { if (!working) return; const t = setInterval(() => load().catch(() => null), 4000); return () => clearInterval(t); }, [working, load]);

  async function run(label: string, fn: () => Promise<any>) {
    setBusy(label); setErr(""); setNote("");
    try { await fn(); await load(); } catch (e: any) { setErr(e.message); } finally { setBusy(""); }
  }
  const icpBody = () => ({ keywords: split(icpForm.keywords), countries: split(icpForm.countries), exclude_keywords: split(icpForm.exclude), buyer_types: icpForm.types, description: icp?.description || "" });
  const toggle = (t: string) => setIcpForm({ ...icpForm, types: icpForm.types.includes(t) ? icpForm.types.filter((x) => x !== t) : [...icpForm.types, t] });
  const hasIcp = icp && (icp.keywords?.length || icp.countries?.length);

  return (
    <div className="stack">
      <div className="row wrap">
        <h1 className="grow" style={{ margin: 0 }}>Find buyers</h1>
        <button className="btn" onClick={() => setAdding(true)}>Add by website</button>
        {manager && <button className="btn primary" onClick={() => setNewSearch(true)}>New search</button>}
      </div>

      <div className="card row wrap">
        <div className="grow">
          <b>Ideal customer</b>{" "}
          {hasIcp ? (
            <span className="muted">{[icp.buyer_types?.join(" / "), icp.keywords?.join(", "), icp.countries?.length ? `in ${icp.countries.join(", ")}` : ""].filter(Boolean).join(" - ")}</span>
          ) : <span className="muted">Not set yet. It decides how leads are scored.</span>}
        </div>
        {admin && <button className="btn" onClick={() => setEditIcp(true)}>{hasIcp ? "Edit" : "Set it up"}</button>}
      </div>

      {searches.length > 0 && (
        <div className="row wrap small">
          <span className="muted">Searches:</span>
          <button className={`btn ${!filter ? "primary" : "ghost"}`} onClick={() => setFilter("")}>All</button>
          {searches.slice(0, 6).map((s) => (
            <button key={s.id} className={`btn ${filter === s.id ? "primary" : "ghost"}`} onClick={() => setFilter(s.id)} title={s.error || ""}>
              {s.name} <span className="muted">{s.status === "done" ? `(${s.result_count})` : s.status === "failed" ? "(failed)" : "(searching...)"}</span>
            </button>
          ))}
        </div>
      )}
      {searches.find((s) => s.status === "failed" && (!filter || s.id === filter)) && (
        <div className="card small" style={{ borderColor: "#fcd34d" }}>
          A search failed: {searches.find((s) => s.status === "failed")?.error}
        </div>
      )}

      <div className="row">
        {(["new", "accepted", "rejected"] as const).map((t) => (
          <button key={t} className={`btn ${tab === t ? "primary" : "ghost"}`} onClick={() => setTab(t)}>{t === "new" ? "To review" : t[0].toUpperCase() + t.slice(1)}</button>
        ))}
        <span className="grow" />
        <span className="small muted">{cands.total} companies{working ? " - updating..." : ""}</span>
      </div>
      {err && <div className="err">{err}</div>}
      {note && <div className="small" style={{ color: "var(--brand)" }}>{note}</div>}

      <div className="card" style={{ padding: 0, overflowX: "auto" }}>
        <table>
          <thead><tr><th>Fit</th><th>Company</th><th>Country</th><th>What they do</th><th>Contacts found</th><th></th></tr></thead>
          <tbody>
            {cands.items.map((c) => {
              const e = c.enrichment || {};
              const counts = [e.emails?.length && `${e.emails.length} email`, e.phones?.length && `${e.phones.length} phone`, e.whatsapp?.length && "WhatsApp", e.social?.linkedin && "LinkedIn"].filter(Boolean);
              return (
                <tr key={c.id}>
                  <td><ScoreBadge c={c} /></td>
                  <td><a onClick={() => setOpen(c)} style={{ cursor: "pointer" }}><b>{c.name}</b></a><div className="small muted">{c.domain}</div></td>
                  <td>{c.country || e.country || ""}</td>
                  <td className="small" style={{ maxWidth: 380 }}>{e.summary || c.description}</td>
                  <td className="small">
                    {c.enrich_status === "queued" ? <span className="muted">Reading website...</span>
                      : c.enrich_status === "blocked" ? <span className="muted" title={e.blocked_reason}>Site does not allow bots</span>
                      : c.enrich_status === "failed" ? <span className="muted">Website unreachable</span>
                      : counts.length ? counts.join(", ") : <span className="muted">None public</span>}
                  </td>
                  <td style={{ whiteSpace: "nowrap" }}>
                    {tab === "new" && (
                      <>
                        <button className="btn primary" disabled={!!busy}
                          onClick={() => run(c.id, async () => { const r = await api(`${base}/candidates/${c.id}/accept`, { method: "POST" }); setNote(`${c.name} added to CRM with ${r.contacts_created} contact(s).`); })}>Add to CRM</button>{" "}
                        <button className="btn ghost" disabled={!!busy} onClick={() => run(c.id, () => api(`${base}/candidates/${c.id}/reject`, { method: "POST" }))}>Skip</button>
                      </>
                    )}
                    {tab === "accepted" && <Link className="btn ghost" href={`/w/${ws.id}/contacts?q=${encodeURIComponent(c.name)}`}>Contacts</Link>}
                  </td>
                </tr>
              );
            })}
            {cands.items.length === 0 && (
              <tr><td colSpan={6} className="muted">
                {tab === "new" ? (manager ? "No leads to review. Start a new search, or add a company by its website." : "No leads to review yet.") : "Nothing here yet."}
              </td></tr>
            )}
          </tbody>
        </table>
      </div>

      {open && (
        <Modal title={open.name} onClose={() => setOpen(null)}>
          <div className="small muted"><a href={open.website} target="_blank" rel="noopener noreferrer nofollow" style={{ color: "var(--brand)" }}>{open.domain}</a> - found via {open.source.replace("search:", "")} {when(open.created_at)}</div>
          {open.enrichment?.summary && <div>{open.enrichment.summary}</div>}
          {open.enrichment?.products?.length > 0 && <div className="small">Products: {open.enrichment.products.join(", ")}</div>}
          <div className="stack small">
            {(open.enrichment?.emails || []).map((e: any) => <div key={e.value}>{e.value} <span className="pill">{e.type === "role" ? "team" : "person"}</span></div>)}
            {(open.enrichment?.phones || []).map((p: any) => <div key={p.value}>{p.value}</div>)}
            {(open.enrichment?.whatsapp || []).map((p: any) => <div key={p.value}>WhatsApp {p.value}</div>)}
            {Object.entries(open.enrichment?.social || {}).map(([k, v]) => <div key={k}><a href={String(v)} target="_blank" rel="noopener noreferrer nofollow" style={{ color: "var(--brand)" }}>{k}</a></div>)}
          </div>
          <div className="card small">
            <b>Why this score ({open.score})</b>
            {(open.score_reasons || []).map((r: any, i: number) => <div key={i}>{r.points > 0 ? "+" : ""}{r.points} {r.reason}</div>)}
          </div>
          <div className="small muted">Every detail comes from the company&apos;s own public website. WhatsApp messages need their consent first.</div>
          <div className="row">
            <button className="btn" disabled={!!busy} onClick={() => run("enrich", async () => { await api(`${base}/candidates/${open.id}/enrich`, { method: "POST" }); setOpen(null); })}>Re-check website</button>
          </div>
        </Modal>
      )}

      {newSearch && <SearchModal base={base} icp={icp} onClose={() => setNewSearch(false)} onDone={() => { setNewSearch(false); setTab("new"); setFilter(""); load(); }} />}

      {editIcp && (
        <Modal title="Your ideal customer" onClose={() => setEditIcp(false)}>
          <form className="stack" onSubmit={(e) => { e.preventDefault(); run("icp", async () => { setIcp(await api(`${base}/icp`, { method: "PUT", body: icpBody() })); setEditIcp(false); }); }}>
            <div><label>Products or keywords they buy (comma separated)</label><input value={icpForm.keywords} onChange={(e) => setIcpForm({ ...icpForm, keywords: e.target.value })} placeholder="cotton yarn, grey fabric" /></div>
            <div><label>Target countries (2-letter codes)</label><input value={icpForm.countries} onChange={(e) => setIcpForm({ ...icpForm, countries: e.target.value.toUpperCase() })} placeholder="DE, AE, US" /></div>
            <div><label>Type of buyer</label>
              <div className="row wrap">{TYPES.map((t) => (
                <label key={t} className="row" style={{ color: "var(--ink)", margin: 0 }}><input type="checkbox" style={{ width: "auto" }} checked={icpForm.types.includes(t)} onChange={() => toggle(t)} />{t}</label>
              ))}</div></div>
            <div><label>Exclude companies mentioning</label><input value={icpForm.exclude} onChange={(e) => setIcpForm({ ...icpForm, exclude: e.target.value })} placeholder="recycled, second hand" /></div>
            {err && <div className="err">{err}</div>}
            <button className="btn primary" disabled={!!busy}>Save</button>
          </form>
        </Modal>
      )}

      {adding && (
        <Modal title="Add a company by website" onClose={() => setAdding(false)}>
          <form className="stack" onSubmit={(e) => { e.preventDefault(); run("add", async () => { await api(`${base}/candidates`, { body: { website: site } }); setSite(""); setAdding(false); setTab("new"); }); }}>
            <div className="small muted">For a buyer you met at a trade fair or saw in a directory. We read their public website for contacts and score the fit.</div>
            <input required placeholder="www.example-importer.de" value={site} onChange={(e) => setSite(e.target.value)} />
            {err && <div className="err">{err}</div>}
            <button className="btn primary" disabled={!!busy}>Add and check</button>
          </form>
        </Modal>
      )}
    </div>
  );
}

function SearchModal({ base, icp, onClose, onDone }: { base: string; icp: any; onClose: () => void; onDone: () => void }) {
  const [f, setF] = useState({ keywords: (icp?.keywords || []).slice(0, 2).join(", "), countries: (icp?.countries || []).slice(0, 3).join(", "), types: (icp?.buyer_types?.length ? icp.buyer_types : ["importer"]).slice(0, 2) as string[], limit: 30 });
  const [err, setErr] = useState("");
  const [busy, setBusy] = useState(false);
  async function submit(e: React.FormEvent) {
    e.preventDefault(); setBusy(true); setErr("");
    try { await api(`${base}/searches`, { body: { keywords: split(f.keywords), countries: split(f.countries), buyer_types: f.types, limit: f.limit } }); onDone(); }
    catch (x: any) { setErr(x.message); } finally { setBusy(false); }
  }
  return (
    <Modal title="Find new buyers" onClose={onClose}>
      <form className="stack" onSubmit={submit}>
        <div><label>What do they buy? (up to 4, comma separated)</label><input required value={f.keywords} onChange={(e) => setF({ ...f, keywords: e.target.value })} placeholder="cotton yarn" /></div>
        <div><label>Countries (up to 4 codes)</label><input value={f.countries} onChange={(e) => setF({ ...f, countries: e.target.value.toUpperCase() })} placeholder="DE, NL" /></div>
        <div><label>Type of buyer (up to 3)</label>
          <div className="row wrap">{TYPES.map((t) => (
            <label key={t} className="row" style={{ color: "var(--ink)", margin: 0 }}>
              <input type="checkbox" style={{ width: "auto" }} checked={f.types.includes(t)}
                onChange={() => setF({ ...f, types: f.types.includes(t) ? f.types.filter((x) => x !== t) : [...f.types, t].slice(-3) })} />{t}</label>
          ))}</div></div>
        <div><label>How many companies</label>
          <select value={f.limit} onChange={(e) => setF({ ...f, limit: Number(e.target.value) })}>{[10, 30, 50, 100].map((n) => <option key={n} value={n}>{n}</option>)}</select></div>
        {err && <div className="err">{err}</div>}
        <button className="btn primary" disabled={busy}>{busy ? "Starting..." : "Search"}</button>
      </form>
    </Modal>
  );
}
