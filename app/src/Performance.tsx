// Settings > Performance: keep the computer usable while notes are written (plan 02-architecture 5, "GPU priority
// and pause"). Reads GET /settings/gpu and follows gpu.state and gpu.settings on /events.
import { Pause, Play, WarningCircle, X } from "@phosphor-icons/react";
import { useCallback, useEffect, useState } from "react";
import type { Api } from "./engine";
import { NoteMarkdown } from "./Reader";
import {
  IDLE_MINUTES, canRunNow, floorChoices, floorLine, gbLabel, guardStop, idleAutoNote, idleMode, idleValue, pickable, stateLine, withApps,
  withoutApp, type GpuChange, type GpuSettings, type GpuStateData, type IdleMode, type RunningApp,
} from "./performanceModel";

export function PerformanceSettings({ api }: { api: Api | null }) {
  const [s, setS] = useState<GpuSettings | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [running, setRunning] = useState<RunningApp[] | null>(null);
  const [query, setQuery] = useState("");

  const load = useCallback(() => api?.get<GpuSettings>("/settings/gpu").then((v) => { setS(v); setError(null); },
    (e) => setError(String((e as Error).message))), [api]);
  useEffect(() => {
    if (!api) return;
    load();
    const stream = api.events();
    stream.addEventListener("gpu.state", (e) => {
      const state = JSON.parse((e as MessageEvent).data) as GpuStateData;
      setS((v) => (v ? { ...v, state } : v));
      if (guardStop(state)) load();                       // the explanation is not in the event
    });
    stream.addEventListener("gpu.settings", (e) => setS(JSON.parse((e as MessageEvent).data) as GpuSettings));
    return () => stream.close();
  }, [api, load]);

  const change = (body: GpuChange) => api?.patch<GpuSettings>("/settings/gpu", body).then((v) => { setS(v); setError(null); },
    (e) => setError(`Could not save: ${(e as Error).message}`));
  const act = (path: string, body?: unknown) => api?.post<GpuStateData>(path, body).then((state) => setS((v) => (v ? { ...v, state } : v)),
    (e) => setError((e as Error).message));
  const showRunning = () => api?.get<{ apps: RunningApp[] }>("/gpu/processes").then((r) => setRunning(r.apps), (e) => setError((e as Error).message));
  const browse = async () => {
    try {
      const { open } = await import("@tauri-apps/plugin-dialog");
      const file = await open({ multiple: false, directory: false, title: "Choose a program", filters: [{ name: "Programs", extensions: ["exe", "app", "*"] }] });
      if (typeof file === "string" && s) await change({ priority_apps: withApps(s.priority_apps, [file]) });
    } catch (e) {
      setError((e as Error).message);
    }
  };

  if (!s) return error ? <p className="settings-error tone-failed" role="alert"><WarningCircle size={16} weight="fill" aria-hidden />{error}</p> : null;
  const floor = floorLine(s);
  const state = stateLine(s.state);
  const mode = idleMode(s);
  const choices = running ? pickable(running, s.priority_apps, query) : [];
  return (
    <>
      {error && <p className="settings-error tone-failed" role="alert"><WarningCircle size={16} weight="fill" aria-hidden />{error}</p>}
      <section className="sgroup" aria-labelledby="g-perf">
        <div className="group-head"><h2 id="g-perf">Keep the computer usable</h2><span className="muted">The built-in AI and speech to text</span></div>
        <label className="field"><span>Free video memory</span>
          <select className="select plain" value={s.floor_mb} onChange={(e) => change({ floor_mb: Number(e.target.value) })}>
            {floorChoices(s.floor_mb).map((mb) => <option key={mb} value={mb}>{gbLabel(mb)}{mb === s.default_floor_mb ? " (default)" : ""}</option>)}
          </select></label>
        <p className={`choice-note tone-${floor.tone}`}>{floor.text}</p>
        <p className="choice-note">The AI and speech to text never use the graphics card at the same time, and both run below normal priority.</p>
        <div className="row-actions">
          {state && <span className={`choice-note tone-${state.tone}`}>{state.text}</span>}
          {s.state.paused && <button className="button" onClick={() => act("/gpu/resume")}><Play size={14} aria-hidden /> Resume</button>}
          {!s.state.paused && <button className="button" onClick={() => act("/gpu/pause", {})}><Pause size={14} aria-hidden /> Pause AI work</button>}
          {canRunNow(s.state) && <button className="button" onClick={() => act("/gpu/run-now")}>Run now</button>}
        </div>
        {guardStop(s.state) && s.stop_note && <div className="stop-note"><NoteMarkdown body={s.stop_note} onOpen={() => {}} /></div>}
      </section>

      <section className="sgroup" aria-labelledby="g-idle">
        <div className="group-head"><h2 id="g-idle">Write notes only while the PC is idle</h2></div>
        {([["auto", "Automatic", idleAutoNote(s)], ["always", "Always", "Work waits until you have been away for a few minutes, and stops at a safe point when you come back."],
          ["never", "Never", "Notes are written as soon as a meeting is ready."]] as [IdleMode, string, string][]).map(([id, name, note]) => (
          <label key={id} className="choice">
            <input type="radio" name="idle" checked={mode === id} onChange={() => change({ idle_only: idleValue(id) })} />
            <span>{name}<span className="choice-note">{note}</span></span>
          </label>
        ))}
        <label className="field"><span>Away for</span>
          <select className="select plain" value={s.idle_minutes} onChange={(e) => change({ idle_minutes: Number(e.target.value) })}>
            {(IDLE_MINUTES.includes(s.idle_minutes) ? IDLE_MINUTES : [...IDLE_MINUTES, s.idle_minutes].sort((a, b) => a - b))
              .map((m) => <option key={m} value={m}>{m} min</option>)}
          </select></label>
      </section>

      <section className="sgroup" aria-labelledby="g-apps">
        <div className="group-head"><h2 id="g-apps">These apps come first</h2><span className="muted">AI work pauses while one is running</span></div>
        {s.priority_apps.length === 0 ? <p className="choice-note">No apps yet.</p> : (
          <ul className="plain-list">
            {s.priority_apps.map((name) => (
              <li key={name} className="keys-row"><span>{name}</span>
                <button className="icon-button" aria-label={`Remove ${name}`} title="Remove"
                  onClick={() => change({ priority_apps: withoutApp(s.priority_apps, name) })}><X size={14} aria-hidden /></button></li>
            ))}
          </ul>
        )}
        <div className="row-actions">
          <button className="button" onClick={showRunning}>Pick from running apps</button>
          <button className="button" onClick={browse}>Browse…</button>
        </div>
        {running && (
          <div className="engine-field">
            <label className="field"><span>Find</span>
              <input className="input" value={query} onChange={(e) => setQuery(e.target.value)} spellCheck={false} /></label>
            {choices.length === 0 ? <p className="choice-note">No other app found.</p> : (
              <ul className="plain-list">
                {choices.slice(0, 30).map((a) => (
                  <li key={a.name} className="keys-row"><span>{a.name}{a.window ? "" : " (no window)"}</span>
                    <button className="link-button" onClick={() => change({ priority_apps: withApps(s.priority_apps, [a.name]) })}>Add</button></li>
                ))}
              </ul>
            )}
          </div>
        )}
        <label className="choice"><input type="checkbox" checked={s.games} onChange={(e) => change({ games: e.target.checked })} />
          <span>Also pause for games<span className="choice-note">Known game folders and programs.</span></span></label>
        <label className="choice"><input type="checkbox" checked={s.fullscreen} onChange={(e) => change({ fullscreen: e.target.checked })} />
          <span>Also pause for a fullscreen app that uses the graphics card</span></label>
        <label className="choice"><input type="checkbox" checked={s.notify} onChange={(e) => change({ notify: e.target.checked })} />
          <span>Tell me when work pauses and resumes by itself<span className="choice-note">Off by default: the usual cause is a game.</span></span></label>
      </section>
    </>
  );
}
