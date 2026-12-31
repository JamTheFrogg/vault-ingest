// Settings > General (plan/03-ux-shape.md 3.8): the notes folder, who you are, start at login, where files are kept.
import { FolderOpen, WarningCircle } from "@phosphor-icons/react";
import { useEffect, useState } from "react";
import type { Api } from "./engine";
import type { General } from "./setup";
import { appVersion, chooseFolder, inApp, restartForVault, setStartAtLogin, startsAtLogin } from "./setupShell";

const FOLDERS: [string, string, keyof General][] = [
  ["settings", "Settings and state", "home"], ["models", "Models", "models_dir"],
  ["recordings", "Recordings", "recordings_folder"], ["logs", "Log files", "log_file"],
];

export function GeneralSettings({ api }: { api: Api | null }) {
  const [g, setG] = useState<General | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [login, setLogin] = useState<boolean | null>(null);
  const [version, setVersion] = useState<string | null>(null);
  const [vault, setVault] = useState("");
  const [asked, setAsked] = useState(false);

  useEffect(() => {
    startsAtLogin().then(setLogin);
    appVersion().then(setVersion);
  }, []);
  useEffect(() => {
    api?.get<General>("/settings/general").then((x) => { setG(x); setVault(x.vault); }, (e) => setError(String(e.message)));
  }, [api]);

  const change = async (body: Partial<General>) => {
    try {
      const next = await api!.patch<General>("/settings/general", body);
      setG(next);
      setError(null);
    } catch (e) {
      setError(`Could not save: ${(e as Error).message}`);
    }
  };
  const open = (folder: string) => api?.post("/settings/general/open", { folder }).catch((e) => setError((e as Error).message));
  const moveVault = async () => {
    try {
      await api!.post("/setup/vault", { path: vault, create: false });
      setG(await api!.get<General>("/settings/general"));
      setError(null);
    } catch (e) {
      setError((e as Error).message);
    }
  };
  const browse = async () => {
    const picked = await chooseFolder("Choose the notes folder", vault);
    if (picked) setVault(picked);
  };
  const toggleLogin = async (on: boolean) => {
    try {
      setLogin(await setStartAtLogin(on));
    } catch (e) {
      setError(`Could not change start at login: ${(e as Error).message}`);
    }
  };

  if (!g) return <>{error && <p className="settings-error tone-failed" role="alert">{error}</p>}
    <div className="skeleton detail-skeleton" aria-label="Loading settings"><div /><div /><div /></div></>;
  return (
    <>
      {error && <p className="settings-error tone-failed" role="alert"><WarningCircle size={16} weight="fill" aria-hidden />{error}</p>}
      <section className="sgroup" aria-labelledby="g-vault">
        <div className="group-head"><h2 id="g-vault">Notes folder</h2></div>
        <label className="field"><span>Folder</span>
          <input className="input" value={vault} onChange={(e) => setVault(e.target.value)} spellCheck={false} aria-label="Notes folder" />
          {inApp ? <button className="button" onClick={browse}><FolderOpen size={16} aria-hidden />Browse</button> : <span />}</label>
        <div className="general-row">
          <button className="button" onClick={() => open("vault")}>Open folder</button>
          {vault !== (g.vault_after_restart ?? g.vault) && (
            <button className="button" onClick={moveVault} disabled={g.busy}>Use this folder</button>)}
        </div>
        {g.vault_after_restart && (
          <p className="choice-note tone-paused">The app uses {g.vault_after_restart} after it restarts. Notes already in {g.vault} are not moved or deleted.
            {!asked ? <button className="link-button" onClick={() => setAsked(true)} disabled={g.busy}>Restart now</button>
              : <button className="button primary" onClick={() => restartForVault()}>Yes, restart the engine</button>}</p>)}
        {g.busy && <p className="choice-note">A recording or a note is being worked on. Changing the folder waits until it is done.</p>}
      </section>
      <section className="sgroup" aria-labelledby="g-you">
        <div className="group-head"><h2 id="g-you">You and your language</h2></div>
        <label className="field"><span>Name</span>
          <input className="input" defaultValue={g.me_name} aria-label="Your name"
            onBlur={(e) => e.target.value.trim() && e.target.value !== g.me_name && change({ me_name: e.target.value })} /></label>
        <label className="field"><span>Calls</span>
          <select className="select" value={g.transcribe_language} aria-label="Language of your calls"
            onChange={(e) => change({ transcribe_language: e.target.value })}>
            {g.languages.map(([code, name]) => <option key={code} value={code}>{name}</option>)}</select></label>
        <label className="field"><span>Notes</span>
          <input className="input" defaultValue={g.notes_language} placeholder="The same language as the call" aria-label="Language of the notes"
            onBlur={(e) => e.target.value !== g.notes_language && change({ notes_language: e.target.value })} /></label>
      </section>
      <section className="sgroup" aria-labelledby="g-login">
        <div className="group-head"><h2 id="g-login">Start at login</h2></div>
        <label className={`choice${login === null ? " disabled" : ""}`}>
          <input type="checkbox" checked={!!login} disabled={login === null} onChange={(e) => toggleLogin(e.target.checked)} />
          <span>Start vault-ingest when I log in
            <span className="choice-note">{login === null ? "Not available here." : "It starts hidden in the tray, so calls are caught without a window in the way."}</span></span>
        </label>
      </section>
      <section className="sgroup" aria-labelledby="g-where">
        <div className="group-head"><h2 id="g-where">Where things are kept</h2></div>
        {FOLDERS.map(([id, label, key]) => (
          <div key={id} className="general-row"><strong>{label}</strong>
            <span className="path">{String(g[key])}</span>
            <button className="link-button" onClick={() => open(id)} aria-label={`Open folder: ${label}`}>Open folder</button></div>
        ))}
      </section>
      <section className="sgroup" aria-labelledby="g-about">
        <div className="group-head"><h2 id="g-about">About</h2></div>
        <p>vault-ingest {version ?? g.version}</p>
      </section>
    </>
  );
}
