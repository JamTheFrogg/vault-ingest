import { CaretRight, CheckCircle, Circle, FolderOpen, Plus, Warning, X } from "@phosphor-icons/react";
import { useCallback, useEffect, useRef, useState, type KeyboardEvent } from "react";
import { ApiError, inApp, type Api } from "./engine";
import {
  phoneNeedsSteps, JOB_LABEL, STATE_LABEL, STEP_TEXT, TABS, baseName, choiceName, clickTicks, effective, formatSize, formatWhen, inTab,
  matches, progressText, pruneTicks, runRows, selectable, tabCounts, toggleAll, totalSize, usbUnavailable,
  type Choice, type Create, type ImportRow, type Step, type Tab,
} from "./importModel";
import { Swatch } from "./MeetingsList";

type PhoneStatus = { os: string; supported: boolean; enabled: boolean; configured: boolean; device: string | null; usb_id: string | null;
  folder: string; usb: boolean; access: string; new: number; steps: Step[] };
type Job = { id: number; source: string; state: "running" | "done" | "failed"; total: number; done: number; current: string | null;
  stopping: boolean; message: string | null; rows: Record<string, { state: string; detail: string }>;
  summary: { text: string; failed: { name: string; reason: string }[] } | null };
type Sources = { os: string; phone: PhoneStatus; folders: { source: string; path: string; name: string; there: boolean }[];
  mounted: { name: string; path: string; folders: string[] }[]; job: Job | null };
type Listing = { source: string; state: "idle" | "scanning" | "ready" | "unavailable" | "error"; message: string | null;
  progress: { done: number; total: number; name: string } | null; rows: ImportRow[]; refused: string[] };
type Where = "phone" | "folder" | "files";
type PickerRow = { kind: "client" | "create" | "personal" | "unsorted" | "skip"; label: string; client: string | null; via: string | null };
type PickerView = { rows: PickerRow[]; selected: number; mode: string; prompt: string; hint: string; field_value: string; query: string;
  done?: boolean; choice?: (Choice & { create?: Create }) | null };

const message = (e: unknown) => (e instanceof ApiError || e instanceof Error ? e.message : String(e));

/** `dropped`: files dropped on the window (App listens, whatever screen is open); `onTaken` says they are on the list. */
export function ImportScreen({ api, colours, dropped, onTaken, onMeetings }: { api: Api; colours: Map<string, string>;
  dropped: string[] | null; onTaken: () => void; onMeetings: () => void }) {
  const [sources, setSources] = useState<Sources | null>(null);
  const [where, setWhere] = useState<Where>("phone");
  const [folder, setFolder] = useState<string | null>(null);                  // the folder source's id
  const [listing, setListing] = useState<Listing | null>(null);
  const [job, setJob] = useState<Job | null>(null);
  const [ticked, setTicked] = useState<Set<string>>(new Set());
  const [anchor, setAnchor] = useState<string | null>(null);
  const [choices, setChoices] = useState<Record<string, Choice>>({});
  const [titles, setTitles] = useState<Record<string, string>>({});
  const [tab, setTab] = useState<Tab>("new");
  const [filter, setFilter] = useState("");
  const [picking, setPicking] = useState<string | null>(null);                // a row's key, or * for every ticked row
  const [error, setError] = useState<string | null>(null);
  const [summaryShown, setSummaryShown] = useState<number | null>(null);      // the job whose summary was closed
  const sid = where === "folder" ? folder : where;
  const sidRef = useRef(sid);
  useEffect(() => { sidRef.current = sid; }, [sid]);

  const loadSources = useCallback(() => api.get<Sources>("/import/sources").then((s) => { setSources(s); setJob(s.job); }, (e) => setError(message(e))), [api]);
  const loadListing = useCallback((id: string) => api.get<Listing>("/import/list", { source: id }).then((l) => {
    if (id === sidRef.current) { setListing(l); setTicked((t) => pruneTicks(l.rows, t)); }
  }, () => {}), [api]);
  const scan = useCallback((id: string) => api.post<Listing>("/import/list", { source: id }).then((l) => {
    if (id === sidRef.current) setListing(l);
  }, (e) => { if (!(e instanceof ApiError && e.status === 404)) setError(message(e)); }), [api]);

  useEffect(() => { loadSources(); }, [loadSources]);
  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect -- a new source starts from an empty list
    setListing(null); setTicked(new Set()); setAnchor(null); setError(null);
    if (!sid) return;
    loadListing(sid).then(() => scan(sid));
  }, [sid, loadListing, scan]);

  useEffect(() => {
    const stream = api.events();
    const on = (name: string, fn: (data: Record<string, unknown>) => void) =>
      stream.addEventListener(name, (e) => fn(JSON.parse((e as MessageEvent).data)));
    on("import.list", (d) => { if (d.source === sidRef.current) loadListing(sidRef.current as string); });
    on("import.scan", (d) => setListing((l) => (l && d.source === sidRef.current ? { ...l, state: "scanning",
      progress: d as unknown as Listing["progress"] } : l)));
    on("import.progress", () => api.get<Job | null>("/import/job").then(setJob, () => {}));
    on("import.done", (d) => { setJob(d as unknown as Job); loadSources(); });
    on("phone.state", (d) => setSources((s) => (s ? { ...s, phone: d as unknown as PhoneStatus } : s)));
    return () => stream.close();
  }, [api, loadListing, loadSources]);

  const addFiles = useCallback((paths: string[]) => {
    if (!paths.length) return;
    setWhere("files");
    api.post<Listing>("/import/files", { paths }).then((l) => { if (sidRef.current === "files") setListing(l); else loadListing("files"); },
      (e) => setError(message(e)));
  }, [api, loadListing]);
  useEffect(() => {
    if (!dropped) return;
    // eslint-disable-next-line react-hooks/set-state-in-effect -- dropped files switch the screen to its Files source
    addFiles(dropped);
    onTaken();
  }, [dropped, addFiles, onTaken]);

  const rows = listing?.rows ?? [];
  const counts = tabCounts(rows);
  const visible = rows.filter((r) => inTab(r, tab) && matches(r, filter));
  const running = job?.state === "running";
  const mine = job && job.source === sid ? job : null;
  const phone = sources?.phone;
  // while a phone is read for the first time, or when that failed, the list below says so
  const steps = where === "phone" && phone && phoneNeedsSteps(phone, listing);

  const chosen = (row: ImportRow) => choiceName(effective(row, choices));
  const importNow = () => {
    if (!sid) return;
    setError(null);
    api.post<Job>("/import/run", { source: sid, rows: runRows(rows, ticked, choices, titles) }).then((j) => {
      setJob(j); setTicked(new Set()); setSummaryShown(null);
    }, (e) => setError(message(e)));
  };
  const applyChoice = (target: string, choice: Choice) => {
    const keys = target === "*" ? [...ticked] : [target];
    setChoices((c) => ({ ...c, ...Object.fromEntries(keys.map((k) => [k, choice])) }));
  };
  const gridKeys = (e: KeyboardEvent) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "a" && !(e.target instanceof HTMLInputElement && e.target.type === "text")) {
      e.preventDefault();
      setTicked(toggleAll(visible, ticked));
    }
  };
  const chooseFiles = async () => {
    if (!inApp) return;
    const { open } = await import("@tauri-apps/plugin-dialog");
    const paths = await open({ multiple: true, title: "Choose recordings or transcripts" });
    if (paths) addFiles(Array.isArray(paths) ? paths : [paths]);
  };
  const pickFolder = (path: string) => { setFolder(`folder:${path}`); setWhere("folder"); };
  const chooseFolder = async () => {
    if (!inApp) return;
    const { open } = await import("@tauri-apps/plugin-dialog");
    const path = await open({ directory: true, title: "Choose the folder with your recordings" });
    if (typeof path === "string") pickFolder(path);
  };

  const summary = mine && mine.state !== "running" && mine.id !== summaryShown ? mine : null;
  const ready = listing?.state === "ready";
  const nTicked = ticked.size;

  return (
    <section className="import" aria-label="Import" onKeyDown={gridKeys}>
      <header className="import-head">
        <h1 className="page-title">Import</h1>
        <div className="chips" role="group" aria-label="Where recordings come from">
          {(["phone", "folder", "files"] as Where[]).map((w) => (
            <button key={w} className="chip" aria-pressed={where === w} onClick={() => setWhere(w)}>
              {w === "phone" ? "Phone" : w === "folder" ? "Folder" : "Files"}
              {w === "phone" && phone && phone.new > 0 && <span className="chip-count"> {phone.new}</span>}
            </button>
          ))}
        </div>
      </header>

      {error && <div className="banner" role="alert"><span><strong>Could not do that.</strong> {error}</span>
        <button className="button" onClick={() => setError(null)}>Close</button></div>}
      {running && mine && <ProgressBar job={mine} onStop={() => api.post("/import/stop")} />}
      {running && !mine && job && <div className="banner import-note" role="status">
        <span>An import from another source is running ({progressText(job)}).</span></div>}
      {summary && <Summary job={summary} onClose={() => setSummaryShown(summary.id)} onMeetings={onMeetings} />}

      {where === "phone" && phone && <PhoneHead api={api} phone={phone} listing={listing} showSteps={!!steps}
        onChanged={(p) => { setSources((s) => (s ? { ...s, phone: p } : s)); if (p.configured) scan("phone"); }} onRefresh={() => scan("phone")} />}
      {where === "folder" && <FolderHead sources={sources} current={folder} onUse={pickFolder} onChoose={chooseFolder}
        onForget={(path) => api.post<Sources>("/import/folders", { forget: path }).then((s) => { setSources(s); if (`folder:${path}` === folder) setFolder(null); })}
        onRefresh={() => folder && scan(folder)} />}
      {where === "files" && <FilesHead refused={listing?.refused ?? []} onChoose={chooseFiles} onPaths={addFiles} />}

      {sid && listing && !steps && (
        <>
          {listing.state === "scanning" && <p className="muted import-note" role="status">
            {listing.progress ? `Checking recordings: ${listing.progress.done} of ${listing.progress.total}` : "Checking recordings…"}</p>}
          {(listing.state === "unavailable" || listing.state === "error") && <p className="import-note" role="alert"><Warning size={14} aria-hidden /> {listing.message}</p>}
          {rows.length > 0 && (
            <>
              <div className="import-bar">
                <div className="chips" role="group" aria-label="Show">
                  {TABS.map((t) => <button key={t.id} className="chip" aria-pressed={tab === t.id} onClick={() => setTab(t.id)}>
                    {t.label} <span className="chip-count">{counts[t.id]}</span></button>)}
                </div>
                <input className="input import-filter" value={filter} onChange={(e) => setFilter(e.target.value)} placeholder="Filter by name or date" aria-label="Filter" />
              </div>
              <div className="import-table" role="table" aria-label="Recordings">
                <div className="import-row import-header" role="row">
                  <span role="columnheader"><input type="checkbox" aria-label="Tick all" disabled={running}
                    checked={visible.some(selectable) && visible.filter(selectable).every((r) => ticked.has(r.key))}
                    onChange={() => setTicked(toggleAll(visible, ticked))} /></span>
                  <span role="columnheader">Recording</span><span role="columnheader">Recorded</span><span role="columnheader">Length</span>
                  <span role="columnheader">Size</span><span role="columnheader">Client</span><span role="columnheader">Title</span>
                  <span role="columnheader">State</span>
                </div>
                {visible.map((row) => {
                  const step = mine?.rows[row.key];
                  return (
                    <div key={row.key} className="import-row" role="row" data-state={row.state} aria-selected={ticked.has(row.key)}>
                      <span role="cell"><input type="checkbox" aria-label={`Tick ${row.name}`} checked={ticked.has(row.key)}
                        disabled={!selectable(row) || running}
                        onChange={() => undefined}
                        onClick={(e) => { setTicked(clickTicks(visible, ticked, row.key, anchor, e.shiftKey)); setAnchor(row.key); }} /></span>
                      <span role="cell" className="import-name"><span className="import-ellipsis" title={row.name}>{row.name}</span>
                        {row.error && <span className="muted">{row.error}</span>}</span>
                      <span role="cell">{formatWhen(row.recorded)}</span>
                      <span role="cell">{row.length}</span>
                      <span role="cell" className="muted">{formatSize(row.size)}</span>
                      <span role="cell">{row.state === "new" ? (
                        <button className="chip-client" disabled={running} onClick={() => setPicking(row.key)} aria-label={`Client for ${row.name}`}>
                          <Swatch client={choices[row.key]?.kind === "skip" ? null : (effective(row, choices) as { client: string }).client} colours={colours} />
                          <span className="chip-name">{chosen(row)}</span></button>
                      ) : <span className="muted">{row.vault_name ? row.vault_name.replace(/\.[^.]+$/, "") : ""}</span>}</span>
                      <span role="cell">{row.state === "new" && <input className="input" value={titles[row.key] ?? ""} placeholder={row.title}
                        aria-label={`Title for ${row.name}`} disabled={running} onChange={(e) => setTitles((t) => ({ ...t, [row.key]: e.target.value }))} />}</span>
                      <span role="cell" className={`import-state state-${step?.state ?? row.state}`}>
                        {step ? <>{JOB_LABEL[step.state] ?? step.state}{step.detail && <span className="muted"> {step.detail}</span>}</>
                          : STATE_LABEL[row.state]}</span>
                    </div>
                  );
                })}
                {visible.length === 0 && <p className="muted import-note">{filter ? "No recording matches." : tab === "new" ? "Nothing new here." : "Nothing in this list."}</p>}
              </div>
              <div className="import-actions" role="toolbar" aria-label="Import">
                <span className="muted">{nTicked ? `${nTicked} selected · ${formatSize(totalSize(rows, ticked))}` : "Tick the recordings to bring in."}</span>
                <button className="button" disabled={!nTicked || running} onClick={() => setPicking("*")}>Client for all ticked…</button>
                <button className="button" disabled={!nTicked || running}
                  onClick={() => applyChoice("*", { kind: "skip" })}>Not meetings</button>
                {where === "files" && <button className="button" disabled={!nTicked || running}
                  onClick={() => api.post<Listing>("/import/files", { paths: [], remove: [...ticked] }).then(setListing, (e) => setError(message(e)))}>Remove</button>}
                <button className="button primary" disabled={!nTicked || running || !ready} onClick={importNow}>
                  {nTicked ? `Import ${nTicked}` : "Import"}</button>
              </div>
            </>
          )}
          {ready && rows.length === 0 && <p className="muted import-note">{where === "files" ? "No files yet. Choose or drop some above." : "No recordings found here."}</p>}
        </>
      )}
      {picking && <RowPicker api={api} target={picking} colours={colours}
        preselect={picking === "*" ? null : (effective(rows.find((r) => r.key === picking) ?? ({ key: "", client: null } as ImportRow), choices) as { client: string }).client ?? null}
        title={picking === "*" ? "Client for all ticked recordings" : "Who is this recording with?"}
        onClose={() => setPicking(null)} onChoice={(choice) => { applyChoice(picking, choice); setPicking(null); }} />}
    </section>
  );
}

function ProgressBar({ job, onStop }: { job: Job; onStop: () => void }) {
  return (
    <div className="banner import-progress" role="status">
      <span>{progressText(job)}</span>
      <progress max={Math.max(1, job.total)} value={job.done} aria-label="Copied" />
      <button className="button" disabled={job.stopping} onClick={onStop}>Stop after this one</button>
    </div>
  );
}

function Summary({ job, onClose, onMeetings }: { job: Job; onClose: () => void; onMeetings: () => void }) {
  const failed = job.state === "failed";
  return (
    <div className={`banner import-summary${failed ? " bad" : ""}`} role="status">
      <span>{failed ? <><strong>The import stopped.</strong> {job.message}</> : job.summary?.text}
        {!failed && ". Notes appear in Meetings as they are written."}</span>
      {!failed && <button className="button" onClick={onMeetings}>Go to Meetings</button>}
      <button className="icon-button" aria-label="Close" onClick={onClose}><X size={14} aria-hidden /></button>
    </div>
  );
}

function PhoneHead({ api, phone, listing, showSteps, onChanged, onRefresh }: { api: Api; phone: PhoneStatus; listing: Listing | null;
  showSteps: boolean; onChanged: (p: PhoneStatus) => void; onRefresh: () => void }) {
  const [setup, setSetup] = useState(false);
  const off = usbUnavailable(phone.os, phone.supported);
  if (off) return <div className="import-panel"><p>{off}</p><p className="muted">Nothing on a phone is ever changed.</p></div>;
  const state = listing?.state;
  if (phone.configured && !phone.enabled) {
    return (
      <div className="import-panel"><div className="import-phone-line"><span>Phone import is switched off.</span>
        <button className="button" onClick={() => api.patch<PhoneStatus>("/phone", { enabled: true }).then(onChanged, () => onRefresh())}>Turn on</button></div></div>
    );
  }
  return (
    <div className="import-panel">
      <div className="import-phone-line">
        <span>{phone.device ? <strong>{phone.device}</strong> : "No phone chosen yet"}
          {phone.configured && <span className="muted"> · {phone.access === "ready" ? "connected" : phone.usb ? "connected, no file access yet" : "not connected"}</span>}</span>
        {phone.configured && <button className="button" disabled={state === "scanning"} onClick={onRefresh}>Refresh</button>}
        <button className="button" onClick={() => setSetup((s) => !s)}>{phone.configured ? "Change phone or folder…" : "Choose phone…"}</button>
      </div>
      {showSteps && <>
        <h2 className="import-sub">Bring recordings in from your phone</h2>
        <p className="muted">Nothing on the phone is changed, moved or deleted.</p>
        <ol className="import-steps">
          {phone.steps.map((step, i) => (
            <li key={step.id} data-state={step.state} aria-current={step.state === "current" ? "step" : undefined}>
              <span className="import-step-mark" aria-label={step.state === "done" ? "done" : step.state === "current" ? "now" : "to do"}>
                {step.state === "done" ? <CheckCircle size={18} weight="fill" /> : step.state === "current" ? <CaretRight size={18} /> : <Circle size={18} />}</span>
              <span><strong>{i + 1}. {STEP_TEXT[step.id].title}</strong>
                {step.state !== "done" && <span className="muted import-help">{STEP_TEXT[step.id].help}</span>}
                {step.id === "plug" && phone.device && step.state === "done" && <span className="muted import-help">Found: {phone.device}</span>}
                {step.id === "folder" && phone.folder && <span className="muted import-help">Now: {phone.folder}</span>}</span>
            </li>
          ))}
        </ol>
        <p className="muted">{phone.configured ? "Waiting for the phone to allow file access…" : "Choose your phone to begin."} An iPhone cannot be read this way; use Folder or Files.</p>
      </>}
      {setup && <PhoneSetup api={api} phone={phone} onChanged={(p) => { setSetup(false); onChanged(p); }} />}
    </div>
  );
}

function PhoneSetup({ api, phone, onChanged }: { api: Api; phone: PhoneStatus; onChanged: (p: PhoneStatus) => void }) {
  const [devices, setDevices] = useState<{ name: string; usb_id: string }[] | null>(null);
  const [device, setDevice] = useState(phone.device ?? "");
  const [folders, setFolders] = useState<string[] | null>(null);
  const [suggested, setSuggested] = useState<string[]>([]);
  const [path, setPath] = useState<string[]>([]);
  const [error, setError] = useState<string | null>(null);
  const load = useCallback(() => api.get<{ devices: { name: string; usb_id: string }[] }>("/phone/devices").then((d) => {
    setDevices(d.devices); setError(null);
    setDevice((now) => now || d.devices[0]?.name || "");
  }, (e) => setError(message(e))), [api]);
  useEffect(() => { load(); }, [load]);
  useEffect(() => {
    if (!device) return;
    api.get<{ folders: string[] | null; suggested: string[] }>("/phone/folders", { device, path: path.join("/") })
      .then((f) => { setFolders(f.folders); if (!path.length) setSuggested(f.suggested); }, (e) => setError(message(e)));
  }, [api, device, path]);
  const save = (folder: string) => {
    const found = devices?.find((d) => d.name === device);
    api.patch<PhoneStatus>("/phone", { device_name: device, ...(found ? { usb_id: found.usb_id } : {}), folder, enabled: true })
      .then(onChanged, (e) => setError(message(e)));
  };
  return (
    <div className="import-setup">
      {error && <p role="alert"><Warning size={14} aria-hidden /> {error}</p>}
      <label className="field"><span>Phone</span>
        <select className="select plain" value={device} onChange={(e) => { setDevice(e.target.value); setPath([]); }}>
          {!devices?.length && <option value="">{devices ? "No phone found" : "Looking…"}</option>}
          {devices?.map((d) => <option key={d.usb_id} value={d.name}>{d.name}</option>)}
        </select>
        <button className="button" onClick={load}>My phone is not listed</button></label>
      {devices && !devices.length && <p className="muted">A phone that is only charging is not listed. Unlock it and choose "File transfer", try another cable or port, then look again. Android only.</p>}
      {suggested.length > 0 && <div><p className="muted">Suggested recorder folders</p>
        {suggested.map((s) => <button key={s} className="pbutton" onClick={() => save(s)}>{s}</button>)}</div>}
      {folders && <div><p className="muted">{path.length ? path.join(" / ") : "Storage"}</p>
        <ul className="import-folders">
          {path.length > 0 && <li><button className="link-button" onClick={() => setPath(path.slice(0, -1))}>Up</button></li>}
          {folders.map((f) => <li key={f}><button className="link-button" onClick={() => setPath([...path, f])}>{f}</button></li>)}
        </ul>
        {path.length > 0 && <button className="button primary" onClick={() => save(path.join("/"))}>Use this folder</button>}</div>}
    </div>
  );
}

function FolderHead({ sources, current, onUse, onChoose, onForget, onRefresh }: { sources: Sources | null; current: string | null;
  onUse: (path: string) => void; onChoose: () => void; onForget: (path: string) => void; onRefresh: () => void }) {
  const [text, setText] = useState("");
  const recent = sources?.folders ?? [];
  const mounted = (sources?.mounted ?? []).flatMap((m) => (m.folders.length ? m.folders : [m.path]).map((p) => ({ path: p, label: `${m.name}: ${baseName(p)}` })));
  return (
    <div className="import-panel">
      <p>Any folder: a phone your file manager shows, a memory card, or a synced folder. Files are copied; the originals stay.</p>
      <div className="import-phone-line">
        {inApp ? <button className="button" onClick={onChoose}><FolderOpen size={14} aria-hidden /> Choose folder…</button>
          : <><input className="input" value={text} onChange={(e) => setText(e.target.value)} placeholder="Absolute path of a folder" aria-label="Folder path" />
            <button className="button" disabled={!text.trim()} onClick={() => onUse(text.trim())}>Use</button></>}
        {current && <button className="button" onClick={onRefresh}>Refresh</button>}
      </div>
      <ul className="import-folders">
        {[...recent.map((f) => ({ path: f.path, label: f.name, there: f.there, forget: true })),
          ...mounted.filter((m) => !recent.some((f) => f.path === m.path)).map((m) => ({ ...m, there: true, forget: false }))].map((f) => (
          <li key={f.path}>
            <button className="link-button" aria-current={current === `folder:${f.path}` ? "true" : undefined} onClick={() => onUse(f.path)} title={f.path}>{f.label}</button>
            {!f.there && <span className="muted"> not there right now</span>}
            {f.forget && <button className="icon-button" aria-label={`Forget ${f.label}`} onClick={() => onForget(f.path)}><X size={12} aria-hidden /></button>}
          </li>))}
      </ul>
    </div>
  );
}

function FilesHead({ refused, onChoose, onPaths }: { refused: string[]; onChoose: () => void; onPaths: (paths: string[]) => void }) {
  const [text, setText] = useState("");
  return (
    <div className="import-panel import-drop">
      <p><strong>Drop recordings or transcripts here</strong>{inApp && <>, or <button className="link-button" onClick={onChoose}>Choose files…</button></>}</p>
      <p className="muted">Audio and video: wav mp3 m4a mp4 mkv webm ogg flac. Text: txt md vtt srt docx.</p>
      {!inApp && <div className="import-phone-line"><input className="input" value={text} onChange={(e) => setText(e.target.value)} aria-label="File path"
        placeholder="Absolute path of a file" /><button className="button" disabled={!text.trim()} onClick={() => { onPaths([text.trim()]); setText(""); }}>Add</button></div>}
      {refused.length > 0 && <p role="alert"><Warning size={14} aria-hidden /> Not taken: {refused.join(", ")} (not a supported file).</p>}
    </div>
  );
}

/** The client picker (picker.py, over /import/picker/*) for one row, or for every ticked row. */
function RowPicker({ api, target, preselect, title, colours, onClose, onChoice }: { api: Api; target: string; preselect: string | null;
  title: string; colours: Map<string, string>; onClose: () => void; onChoice: (choice: Choice) => void }) {
  const [view, setView] = useState<PickerView | null>(null);
  const [text, setText] = useState("");
  const seq = useRef(0);
  const input = useRef<HTMLInputElement>(null);
  const finish = useCallback((v: PickerView) => {
    if (!v.done) return false;
    if (v.choice) onChoice(v.choice); else onClose();
    return true;
  }, [onChoice, onClose]);
  const apply = (next: PickerView, typed?: string) => {
    if (finish(next)) return;
    setView((old) => { if (!old || old.mode !== next.mode) setText(typed ?? next.field_value ?? ""); return next; });
  };
  useEffect(() => {
    api.post<PickerView>("/import/picker/open", { target, title: "", client: preselect }).then((v) => apply(v), onClose);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [api, target]);
  useEffect(() => { input.current?.focus(); }, [view?.mode]);
  const send = (type: string, value?: unknown) => {
    const mine = ++seq.current;
    return api.post<PickerView>("/import/picker/event", { target, type, value }).then((v) => {
      if (mine === seq.current || v.done) apply(v, type === "query" ? String(value) : undefined);
    }, onClose);
  };
  const browse = view?.mode === "browse";
  const enter = () => {
    if (!view) return;
    if (view.mode === "duplicate") send("answer_duplicate", true);
    else if (browse) send("confirm");
    else send("submit_field", text);
  };
  const onKey = (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.key === "ArrowDown" || e.key === "ArrowUp") { e.preventDefault(); send("move", e.key === "ArrowDown" ? 1 : -1); }
    else if (e.key === "Enter") { e.preventDefault(); enter(); }
    else if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); if (browse) send("cancel"); else send("back"); }
  };
  const label = (row: PickerRow) => {
    const q = view?.query.trim();
    if (row.kind === "create") return <><Plus size={14} aria-hidden />{q ? `New client: ${q}` : "New client…"}</>;
    if (row.kind === "personal") return <>{q ? `Personal call: ${q}` : "Personal call (not a client)…"}</>;
    if (row.kind === "client") return <><Swatch client={row.client} colours={colours} />{row.client}</>;
    return <>{row.label}</>;
  };
  return (
    <div className="import-modal" role="dialog" aria-modal="true" aria-labelledby="import-picker-title" onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}>
      <div className="import-picker">
        <h2 className="card-title" id="import-picker-title">{browse || !view ? title : view.prompt}</h2>
        <input ref={input} className="input" value={text} autoComplete="off" spellCheck={false} aria-label="Client"
          role={browse ? "combobox" : undefined} aria-expanded={browse ? true : undefined} aria-controls={browse ? "import-picker-rows" : undefined}
          onChange={(e) => { setText(e.target.value); if (browse) send("query", e.target.value); }} onKeyDown={onKey}
          placeholder={browse ? "Type a client, alias or contact" : ""} />
        {view?.mode === "duplicate" ? (
          <div className="card-choice">
            <button className="pbutton" onClick={() => send("answer_duplicate", true)}>Yes, that one</button>
            <button className="pbutton" onClick={() => send("answer_duplicate", false)}>No, a new client</button>
          </div>
        ) : browse && view ? (
          <ul className="picker-rows" id="import-picker-rows" role="listbox" aria-label="Clients">
            {view.rows.map((row, i) => (
              <li key={`${row.kind}${row.label}`} role="option" aria-selected={i === view.selected} className={`picker-row kind-${row.kind}`}
                onPointerDown={(e) => e.preventDefault()} onClick={() => send("select", i).then(() => send("confirm"))}>{label(row)}</li>
            ))}
          </ul>
        ) : <p className="card-note">{view && ["contact", "company", "note"].includes(view.mode) ? "Enter skips this." : ""}</p>}
        <p className="card-hint">{view?.hint ? `${view.hint} · ` : ""}{browse ? "Up/Down choose · Enter confirm · Esc cancel" : "Enter next · Esc back"}</p>
      </div>
    </div>
  );
}
