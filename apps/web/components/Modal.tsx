"use client";
export default function Modal({ title, onClose, children }: { title: string; onClose: () => void; children: React.ReactNode }) {
  return (
    <div className="modal-bg" onClick={onClose}>
      <div className="card modal stack" onClick={(e) => e.stopPropagation()} role="dialog" aria-label={title}>
        <div className="row"><h2 className="grow" style={{ margin: 0 }}>{title}</h2><button className="btn ghost" onClick={onClose} aria-label="Close">x</button></div>
        {children}
      </div>
    </div>
  );
}
