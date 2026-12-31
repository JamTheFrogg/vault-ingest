// First-run setup (plan/03-ux-shape.md section 5): welcome, the notes folder, you, sound, the AI, a test recording.
// Also the way in for someone who already uses vault-ingest from a folder. The rules of each step live in setup.ts.
// `SetupGate` sits over the whole app while the engine says setup is open and goes away when it is done.
import { CheckCircle, FolderOpen, Microphone, WarningCircle } from "@phosphor-icons/react";
import { useCallback, useEffect, useState } from "react";
import { AiSetup, useAi } from "./AiEngine";
import type { Api } from "./engine";
import { MicrophoneGroup, type RecordingSettings } from "./Settings";
import { Mark } from "./Rail";
import { HEARD } from "./recording";
import { micDevices, micLevels, micSelect, type Device, type MicChoice } from "./shell";
import {
  addsLine, canDisable, counter, disableText, foundRows, guessLanguage, nextStep, previousStep, secondsLeft, summary,
  taskLine, testBlocker, testLine, testPending, vaultLine, vaultProblemLine,
  type Candidate, type Disabled, type Found, type General, type Line, type SetupState, type StepId, type Tasks, type TestState,
  type VaultCheck,
} from "./setup";
import { chooseFolder, inApp } from "./setupShell";

// the languages Whisper is told to listen for; the engine checks the code again and ignores one it does not know
const COMMON = ["en", "bs", "hr", "sr", "sl", "mk", "de", "fr", "es", "it", "pt", "nl", "pl", "cs", "sk", "hu", "ro", "bg", "sq",
  "el", "tr", "ru", "uk", "sv", "da", "no", "fi", "ja", "ko", "zh", "ar", "hi"];

function Say({ line }: { line: Line | null }) {
  if (!line) return null;
  const Icon = line.tone === "failed" || line.tone === "paused" ? WarningCircle : line.tone === "done" ? CheckCircle : null;
  return <p className={`choice-note tone-${line.tone}`} role={line.tone === "failed" ? "alert" : undefined} aria-live="polite">
    {Icon && <Icon size={14} weight="fill" aria-hidden />} {line.text}</p>;
}

function Frame({ title, step, children, foot }: { title: string; step: [number, number] | null; children: React.ReactNode;
  foot: React.ReactNode }) {
  return (
    <section className="setup" aria-labelledby="setup-title">
      <header className="setup-head">
        <div className="setup-mark"><span><Mark />vault-ingest</span>{step && <span className="muted num">{step[0]} of {step[1]}</span>}</div>
        <h1 id="setup-title" className="page-title">{title}</h1>
      </header>
      <div className="setup-body">{children}</div>
      <footer className="setup-foot">{foot}</footer>
    </section>
  );
}

const message = (e: unknown) => (e instanceof Error ? e.message : String(e));

// ------------------------------------------------------------------ the gate
/** Covers the app while setup is open. When it is finished the window loads again, so every screen starts on the real vault. */
export function SetupGate({ api }: { api: Api | null }) {
  const [state, setState] = useState<SetupState | null>(null);
  useEffect(() => {
    if (!api) return;
    api.get<SetupState>("/setup/state").then(setState, () => setState(null));
  }, [api]);
  if (!api || !state?.open) return null;
  return <div className="setup-screen setup-gate"><Onboarding api={api} initial={state} onDone={() => location.reload()} /></div>;
}

export function Onboarding({ api, initial, onDone }: { api: Api; initial: SetupState; onDone: () => void }) {
  const [state, setState] = useState(initial);
  const [step, setStep] = useState<StepId>(initial.step);
  const [error, setError] = useState<string | null>(null);

  /** Remember where setup is, so closing the window comes back to the same step. */
  const go = useCallback(async (to: StepId, extra: Record<string, unknown> = {}) => {
    try {
      setState(await api.post<SetupState>("/setup/step", { step: to, ...extra }));
      setStep(to);
      setError(null);
    } catch (e) {
      setError(message(e));
    }
  }, [api]);
  const forward = (extra?: Record<string, unknown>) => go(nextStep(step, state), extra);
  const back = () => go(previousStep(step, state) ?? "welcome");
  const num = counter(step, state);
  const problem = error && <p className="settings-error tone-failed" role="alert"><WarningCircle size={16} weight="fill" aria-hidden />{error}</p>;
  const links = { api, state, setState, setError, forward, back, go, num };

  return (
    <>
      {step === "welcome" ? <Welcome {...links} />
        : step === "migrate" ? <Migrate {...links} />
        : step === "vault" ? <VaultStep {...links} />
        : step === "you" ? <YouStep {...links} />
        : step === "sound" ? <SoundStep {...links} />
        : step === "ai" ? <AiSetup api={api} step={num ?? [4, 5]} onBack={back} onFinish={() => forward()} saveLabel="Continue" doneLabel="Continue" />
        : step === "test" ? <TestStep {...links} />
        : <Done {...links} onDone={onDone} />}
      {problem}
    </>
  );
}

type Links = { api: Api; state: SetupState; setState: (s: SetupState) => void; setError: (e: string | null) => void;
  forward: (extra?: Record<string, unknown>) => void; back: () => void; go: (to: StepId, extra?: Record<string, unknown>) => void;
  num: [number, number] | null };

// ------------------------------------------------------------------ welcome
function Welcome({ go, state }: Links) {
  return (
    <Frame title="Welcome to vault-ingest" step={null}
      foot={<>
        <button className="link-button" onClick={() => go("migrate")}>I already use vault-ingest</button>
        <button className="button primary" onClick={() => go(state.needs_vault ? "vault" : "you")}>Set up</button>
      </>}>
      <p>vault-ingest records your calls on this computer, turns them into text, and writes notes about them into a folder of Markdown files.
        A few short steps get you to your first note. Nothing is downloaded without a button that says how big it is.</p>
    </Frame>
  );
}

// ------------------------------------------------------------------ the notes folder
function VaultStep({ api, state, setState, setError, forward, back, num }: Links) {
  const [path, setPath] = useState(state.vault.path ?? state.suggest);
  const [check, setCheck] = useState<VaultCheck | null>(null);
  const [busy, setBusy] = useState(false);
  const [tries, setTries] = useState(0);                     // "Check again": the drive is back, the path is the same
  useEffect(() => {
    const timer = window.setTimeout(() => {
      api.post<VaultCheck>("/setup/vault/check", { path }).then(setCheck, () => setCheck(null));
    }, 250);
    return () => window.clearTimeout(timer);
  }, [api, path, tries]);

  const browse = async () => {
    const picked = await chooseFolder("Choose the notes folder", path);
    if (picked) setPath(picked);
  };
  const use = async () => {
    setBusy(true);
    try {
      const language = guessLanguage(navigator.languages ?? [navigator.language], COMMON);
      const next = await api.post<SetupState & { restart_required?: boolean }>("/setup/vault", { path, create: !check?.exists, language });
      setState(next);
      setError(null);
      forward();
    } catch (e) {
      setError(message(e));
    } finally {
      setBusy(false);
    }
  };
  return (
    <Frame title="Where should your notes go?" step={num}
      foot={<>
        <button className="link-button" onClick={back}>Back</button>
        <button className="button primary" onClick={use} disabled={busy || !path.trim() || !!check?.problem}>Continue</button>
      </>}>
      <p>Choose an Obsidian vault you already have, or a new empty folder. Both work.</p>
      <Say line={vaultProblemLine(state.vault)} />
      <label className="field">
        <span>Folder</span>
        <input className="input" value={path} onChange={(e) => setPath(e.target.value)} spellCheck={false} aria-label="Notes folder" />
        {inApp && <button className="button" onClick={browse}><FolderOpen size={16} aria-hidden />Browse</button>}
      </label>
      {path !== state.suggest && <button className="link-button" onClick={() => setPath(state.suggest)}>Use {state.suggest}</button>}
      <Say line={vaultLine(check)} />
      {check?.problem && <button className="link-button" onClick={() => setTries((n) => n + 1)}>Check again</button>}
      <p className="choice-note">{addsLine(check)}</p>
    </Frame>
  );
}

// ------------------------------------------------------------------ you
function YouStep({ api, setError, forward, back, num }: Links) {
  const [general, setGeneral] = useState<General | null>(null);
  const [name, setName] = useState("");
  const [language, setLanguage] = useState("en");
  const [notes, setNotes] = useState("");
  useEffect(() => {
    api.get<General>("/settings/general").then((g) => {
      setGeneral(g);
      setName(g.me_name);
      setLanguage(g.transcribe_language);
      setNotes(g.notes_language);
    }, (e) => setError(message(e)));
  }, [api, setError]);
  const save = async () => {
    try {
      await api.patch<General>("/settings/general", { me_name: name, transcribe_language: language, notes_language: notes });
      setError(null);
      forward();
    } catch (e) {
      setError(message(e));
    }
  };
  return (
    <Frame title="About you" step={num}
      foot={<>
        <button className="link-button" onClick={back}>Back</button>
        <button className="button primary" onClick={save} disabled={!general || !name.trim()}>Continue</button>
      </>}>
      <label className="field"><span>Your name</span>
        <input className="input" value={name} onChange={(e) => setName(e.target.value)} aria-label="Your name" /></label>
      <p className="choice-note">How you appear in transcripts. The microphone is you; the call is everyone else.</p>
      <label className="field"><span>Calls</span>
        <select className="select" value={language} onChange={(e) => setLanguage(e.target.value)} aria-label="Language of your calls">
          {(general?.languages ?? [[language, language]]).map(([code, label]) => <option key={code} value={code}>{label}</option>)}
        </select></label>
      <label className="field"><span>Notes</span>
        <input className="input" value={notes} placeholder="The same language as the call" onChange={(e) => setNotes(e.target.value)}
          aria-label="Language of the notes" /></label>
    </Frame>
  );
}

// ------------------------------------------------------------------ sound
function SoundStep({ api, forward, back, num }: Links) {
  const [settings, setSettings] = useState<RecordingSettings | null>(null);
  const [devices, setDevices] = useState<Device[]>([]);
  const [communications, setCommunications] = useState(false);
  const [heard, setHeard] = useState(false);
  useEffect(() => {
    api.get<RecordingSettings>("/settings/recording").then(setSettings, () => undefined);
    micDevices().then((d) => { setDevices(d.devices); setCommunications(d.communications); });
  }, [api]);
  useEffect(() => {
    const timer = window.setInterval(async () => {
      const meters = await micLevels().catch(() => null);
      if (meters && meters[0].level >= HEARD) setHeard(true);
    }, 150);
    return () => window.clearInterval(timer);
  }, []);
  const choose = (mic: MicChoice) => {
    micSelect(mic);
    api.patch<RecordingSettings>("/settings/recording", { mic }).then(setSettings, () => undefined);
  };
  return (
    <Frame title="Can it hear you?" step={num}
      foot={<>
        <button className="link-button" onClick={back}>Back</button>
        <button className="button primary" onClick={() => forward({ sound: heard ? "checked" : "skipped" })}>{heard ? "Continue" : "Skip for now"}</button>
      </>}>
      <p>Say something. The bar moves when the microphone hears you. Recording at call time works the same way.</p>
      {settings && <MicrophoneGroup choice={settings.mic} devices={devices} communications={communications} onChoose={choose} />}
      {!heard && <button className="link-button" onClick={() => api.post("/setup/microphone-settings").catch(() => undefined)}>
        <Microphone size={16} aria-hidden />Nothing moves? Open the system's microphone settings</button>}
    </Frame>
  );
}

// ------------------------------------------------------------------ the test recording
function TestStep({ api, forward, back, num, setError }: Links) {
  const { ai } = useAi(api);
  const [test, setTest] = useState<TestState | null>(null);
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    api.get<TestState>("/setup/test").then(setTest, () => undefined);
  }, [api]);
  const pending = testPending(test);
  useEffect(() => {
    if (!pending) return;
    const timer = window.setInterval(() => {
      setNow(Date.now());
      api.get<TestState>("/setup/test").then(setTest, () => undefined);
    }, 1000);
    return () => window.clearInterval(timer);
  }, [api, pending]);
  const start = async () => {
    try {
      setTest(await api.post<TestState>("/setup/test/start", {}));
      setError(null);
    } catch (e) {
      setError(message(e));
    }
  };
  const runNow = async () => {
    try {
      await api.post("/gpu/run-now", {});
      setTest(await api.get<TestState>("/setup/test"));
      setError(null);
    } catch (e) {
      setError(message(e));
    }
  };
  const blocker = testBlocker(ai?.items ?? null, ai?.engine ?? null, ai?.model ?? null);
  const recording = test?.state === "starting" || test?.state === "recording";
  return (
    <Frame title="Make your first note" step={num}
      foot={<>
        <button className="link-button" onClick={back}>Back</button>
        <button className="button primary" onClick={() => forward()}>{test && test.state !== "none" ? "Continue" : "Skip"}</button>
      </>}>
      <p>Record ten seconds of you talking. It is turned into text and written as a real note, the same way every call will be. You can skip this.</p>
      <div>
        <button className="button" onClick={start} disabled={recording || pending}>
          <Microphone size={16} aria-hidden />{test && test.state !== "none" ? "Record again" : "Record 10 seconds"}</button>
      </div>
      <Say line={testLine(test, secondsLeft(test, now), blocker)} />
      {test?.wait === "idle" && !blocker && <div><button className="button" onClick={runNow}>Write it now</button></div>}
    </Frame>
  );
}

// ------------------------------------------------------------------ done
function Done({ api, state, back, onDone, setError }: Links & { onDone: () => void }) {
  const { ai } = useAi(api);
  const [test, setTest] = useState<TestState | null>(null);
  useEffect(() => {
    api.get<TestState>("/setup/test").then(setTest, () => undefined);
  }, [api]);
  const pending = (ai?.items ?? []).filter((i) => !i.optional && i.state !== "done" && ["queued", "downloading", "waiting", "verifying", "installing"].includes(i.state));
  const finish = async () => {
    try {
      await api.post("/setup/finish", {});
      onDone();
    } catch (e) {
      setError(message(e));
    }
  };
  return (
    <Frame title="You are set" step={null}
      foot={<><button className="link-button" onClick={back}>Back</button><button className="button primary" onClick={finish}>Open vault-ingest</button></>}>
      <ul className="setup-summary">
        {summary(state, test, pending.length ? `${pending.length} download${pending.length === 1 ? "" : "s"} still running` : null)
          .map((row) => <li key={row.label}><strong>{row.label}</strong> <span className={`tone-${row.tone}`}>{row.text}</span></li>)}
      </ul>
    </Frame>
  );
}

// ------------------------------------------------------------------ an old install
function Migrate({ api, state, setState, setError, go, back, num }: Links) {
  const [candidates, setCandidates] = useState<Candidate[] | null>(null);
  const [folder, setFolder] = useState("");
  const [found, setFound] = useState<Found | null>(null);
  const [tasks, setTasks] = useState<Tasks | null>(null);
  const [asked, setAsked] = useState<string | null>(null);
  const [results, setResults] = useState<Record<string, Disabled>>({});
  const [locked, setLocked] = useState<Line | null>(null);
  const copied = !!state.migrated;

  useEffect(() => {
    if (copied) return;
    api.get<{ candidates: Candidate[] }>("/setup/migrate/candidates").then((c) => setCandidates(c.candidates), () => setCandidates([]));
  }, [api, copied]);
  useEffect(() => {
    if (copied) api.get<Tasks>("/setup/migrate/tasks").then(setTasks, (e) => setError(message(e)));
  }, [api, copied, setError]);

  const look = async (path: string) => {
    setFolder(path);
    setFound(null);
    try {
      setFound(await api.post<Found>("/setup/migrate/inspect", { folder: path }));
      setError(null);
    } catch (e) {
      setError(message(e));
    }
  };
  const browse = async () => {
    const picked = await chooseFolder("Choose the old vault-ingest folder", folder);
    if (picked) look(picked);
  };
  const copy = async () => {
    try {
      const done = await api.post<{ state: SetupState }>("/setup/migrate/apply", { folder });
      setState(done.state);
      setError(null);
    } catch (e) {
      setError(message(e));
    }
  };
  const disable = async (name: string) => {
    setAsked(null);
    try {
      const result = await api.post<Disabled>("/setup/migrate/tasks/disable", { name, confirm: true });
      setResults((r) => ({ ...r, [name]: result }));
      setTasks(await api.get<Tasks>("/setup/migrate/tasks"));
    } catch (e) {
      setResults((r) => ({ ...r, [name]: { name, found: true, ended: false, disabled: false, error: message(e) } }));
    }
  };
  const carryOn = async () => {
    try {
      const next = await api.post<SetupState>("/setup/open", {});
      setState(next);
      if (next.needs_vault) {
        if (next.vault.problem === "missing") return go("vault");
        return setLocked(vaultProblemLine(next.vault) ?? { tone: "failed", text: "The engine could not start with the old settings." });
      }
      go("sound");
    } catch (e) {
      setError(message(e));
    }
  };

  if (!copied) {
    return (
      <Frame title="Bring your old setup over" step={num}
        foot={<>
          <button className="link-button" onClick={back}>Back</button>
          <button className="button primary" onClick={copy} disabled={!found?.ok}>Copy these settings</button>
        </>}>
        <p>Point at the folder you ran vault-ingest from: the one with <code>.env</code>, <code>companion.toml</code> and <code>state</code> in it.
          Nothing in it is changed.</p>
        {candidates && candidates.length > 0 && (
          <div className="others" role="group" aria-label="Folders found">
            {candidates.map((c) => (
              <button key={c.folder} className="button" onClick={() => look(c.folder)}>{c.folder}</button>
            ))}
          </div>
        )}
        <label className="field"><span>Folder</span>
          <input className="input" value={folder} onChange={(e) => { setFolder(e.target.value); setFound(null); }} onBlur={() => folder.trim() && !found && look(folder.trim())}
            spellCheck={false} aria-label="Old folder" />
          {inApp ? <button className="button" onClick={browse}><FolderOpen size={16} aria-hidden />Browse</button>
            : <button className="button" onClick={() => look(folder.trim())} disabled={!folder.trim()}>Look</button>}</label>
        {found && !found.ok && <Say line={{ tone: "failed", text: found.problem ?? "Nothing to bring over was found there." }} />}
        {found?.ok && (
          <>
            <dl className="found">
              {foundRows(found).map(([label, value]) => <div key={label}><dt className="muted">{label}</dt><dd>{value}</dd></div>)}
            </dl>
            <p className="choice-note">Copied into this app's own settings folder: {found.copies.map((c) => c.name).join(", ")}.
              The old folder stays exactly as it is.</p>
            {found.notes.map((n) => <p key={n} className="choice-note">{n}</p>)}
          </>
        )}
      </Frame>
    );
  }
  return (
    <Frame title="Your old setup is copied" step={num}
      foot={<>
        <button className="button primary" onClick={carryOn}>Continue</button>
      </>}>
      <p>The old folder was not changed. If its scheduled tasks are still on, they can get in this app's way, so you can switch them off here.
        Nothing is deleted.</p>
      {tasks && !tasks.supported && tasks.manual && <p className="choice-note">{tasks.manual}</p>}
      {tasks?.supported && tasks.tasks.length === 0 && <p className="choice-note">No old scheduled tasks were found.</p>}
      {tasks?.tasks.map((task) => (
        <div key={task.name} className="tool-confirm" data-task={task.name}>
          <strong>{task.name}</strong>
          <Say line={taskLine(task, results[task.name])} />
          <p className="choice-note">{task.about}</p>
          {canDisable(task, results[task.name]) && asked !== task.name && (
            <button className="button" onClick={() => setAsked(task.name)}>Disable…</button>
          )}
          {asked === task.name && (
            <>
              <p className="choice-note">{disableText(task)}</p>
              <div className="tool-actions">
                <button className="button primary" onClick={() => disable(task.name)}>Yes, disable it</button>
                <button className="link-button" onClick={() => setAsked(null)}>Not now</button>
              </div>
            </>
          )}
        </div>
      ))}
      <Say line={locked} />
      {locked && <button className="link-button" onClick={carryOn}>Try again</button>}
    </Frame>
  );
}
