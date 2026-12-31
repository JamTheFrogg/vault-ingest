// First-run setup, Settings > General and bringing an old install over (plan/03-ux-shape.md section 5, 3.8):
// what the engine reports in /setup/* and /settings/general, and the words the screens show for it.
import type { Engine, Item } from "./ai";
import { bytes, missing } from "./ai";

export type StepId = "welcome" | "migrate" | "vault" | "you" | "sound" | "ai" | "test" | "done";
export type VaultProblem = "unset" | "missing" | "locked" | "error";
export type SetupState = {
  open: boolean; needs_vault: boolean; step: StepId; done: boolean;
  vault: { path: string | null; problem: VaultProblem | null; message: string | null };
  sound: "checked" | "skipped" | null; migrated: { from: string; at: string; copied: string[] } | null;
  suggest: string; home: string; os: string; restart_required?: boolean;
};
export type VaultCheck = {
  path: string; exists: boolean; empty: boolean; obsidian: boolean; clients: number; meetings: number;
  adds: string[]; problem: string | null;
};
export type Found = {
  folder: string; ok: boolean; problem: string | null; copies: { name: string; what: string }[]; notes: string[];
  vault: { path: string; exists: boolean; clients: number; meetings: number } | null;
  ai: { engine: Engine; model: string | null; address: string | null; has_key: boolean } | null;
  phone: { enabled: boolean; device_name: string; folder: string } | null;
  recordings_folder: string | null; ledger: { recordings: number | null } | null;
  you: { name: string | null; language: string | null; notes_language: string | null } | null;
  secrets: string[]; other_keys: string[]; models_bytes: number;
};
export type Candidate = { folder: string; vault: NonNullable<Found["vault"]> };
export type OldTask = {
  name: string; role: "companion" | "watcher" | "mcp" | "lmstudio"; conflict: boolean; about: string;
  enabled: boolean; folder: string | null; enable_command: string;
};
export type Tasks = { supported: boolean; tasks: OldTask[]; manual: string | null };
export type Disabled = { name: string; found: boolean; ended: boolean; disabled: boolean; error: string | null; enable_command?: string };
export type TestStage = "none" | "starting" | "recording" | "queued" | "waiting" | "transcribing" | "writing" | "review" | "failed" | "ready";
export type TestState = { state: TestStage; seconds: number; client: string | null; folder?: string; started_at?: string | null;
  note?: string | null; message?: string | null; wait?: string | null };
export type General = {
  vault: string; vault_after_restart: string | null; home: string; env_file: string; models_dir: string;
  recordings_folder: string; log_file: string; me_name: string; transcribe_language: string; notes_language: string;
  languages: [string, string][]; version: string; busy: boolean;
};
export type Tone = "muted" | "working" | "paused" | "failed" | "done";
export type Line = { tone: Tone; text: string };

const plural = (n: number, word: string) => `${n} ${word}${n === 1 ? "" : "s"}`;

// ------------------------------------------------------------------ the order of the steps
/** The numbered steps of this run. Someone who brought an old install over is not asked what it already holds;
 * the folder step comes back only when that install's vault folder is not there. */
export function steps(state: Pick<SetupState, "migrated" | "needs_vault" | "vault">): StepId[] {
  if (!state.migrated) return ["vault", "you", "sound", "ai", "test"];
  const lost = state.needs_vault && state.vault.problem === "missing";
  return ["migrate", ...(lost ? ["vault" as const] : []), "sound", "ai", "test"];
}

/** "2 of 5" for the step's corner; welcome and the last screen carry no number. */
export function counter(step: StepId, state: Pick<SetupState, "migrated" | "needs_vault" | "vault">): [number, number] | null {
  const list = steps(state);
  const at = list.indexOf(step);
  return at < 0 ? null : [at + 1, list.length];
}

export function nextStep(step: StepId, state: Pick<SetupState, "migrated" | "needs_vault" | "vault">): StepId {
  const list = steps(state);
  const at = list.indexOf(step);
  if (step === "welcome") return list[0];
  return at < 0 || at === list.length - 1 ? "done" : list[at + 1];
}

/** Where Back leads; null on the first screen. Back from the old-install branch is the welcome screen. */
export function previousStep(step: StepId, state: Pick<SetupState, "migrated" | "needs_vault" | "vault">): StepId | null {
  if (step === "welcome") return null;
  const list = steps(state);
  if (step === "done") return list[list.length - 1];
  const at = list.indexOf(step);
  return at <= 0 ? "welcome" : list[at - 1];
}

// ------------------------------------------------------------------ the notes folder
/** What choosing this folder means, in one line under the path. */
export function vaultLine(check: VaultCheck | null): Line | null {
  if (!check) return null;
  if (check.problem) return { tone: "failed", text: check.problem };
  if (!check.exists) return { tone: "muted", text: "This folder does not exist yet. It is made when you continue." };
  if (check.clients > 0) {
    return { tone: "done", text: `Found ${plural(check.clients, "client")} and ${plural(check.meetings, "meeting")}. `
      + "They will appear as soon as setup is done." };
  }
  if (check.obsidian) return { tone: "done", text: "This is an Obsidian vault. Your notes in it stay as they are." };
  return check.empty ? { tone: "muted", text: "An empty folder." }
    : { tone: "muted", text: "This folder has files in it already. They stay as they are." };
}

/** The one line that says what gets written there. */
export function addsLine(check: VaultCheck | null): string {
  const adds = check && !check.problem ? check.adds : ["00_Inbox", "Clients", "_System"];
  if (!adds.length) return "It already has the three folders vault-ingest works in (00_Inbox, Clients, _System). "
    + "The app writes only inside them, and it never deletes anything.";
  const names = adds.length === 1 ? adds[0] : `${adds.slice(0, -1).join(", ")} and ${adds[adds.length - 1]}`;
  return `vault-ingest adds ${adds.length === 1 ? "one folder" : adds.length === 2 ? "two folders" : "three folders"} `
    + `here: ${names}. It writes only inside 00_Inbox, Clients and _System, and it never deletes anything.`;
}

/** What the folder step says first when the folder itself is the reason setup is open. */
export function vaultProblemLine(vault: SetupState["vault"]): Line | null {
  if (vault.problem === "missing") {
    return { tone: "paused", text: `The notes folder ${vault.path ?? ""} is not there. If it is on a drive that is not `
      + "connected, connect it and try again. Or choose the folder it is in now." };
  }
  if (vault.problem === "locked" || vault.problem === "error") {
    return { tone: "failed", text: vault.message ?? "The engine could not start in this folder." };
  }
  return null;
}

// ------------------------------------------------------------------ you
/** The language of the calls offered first: the system's own language when Whisper knows it, else English. */
export function guessLanguage(locales: readonly string[], known: readonly string[]): string {
  for (const locale of locales) {
    const code = locale.toLowerCase().split("-")[0];
    if (known.includes(code)) return code;
    if (code === "nb" && known.includes("no")) return "no";
  }
  return "en";
}

// ------------------------------------------------------------------ an old install
const ENGINE_NAMES: Record<Engine, string> = { builtin: "Built-in AI", lmstudio: "LM Studio", ollama: "Ollama or another local server", cloud: "Claude API" };

export function aiLine(ai: NonNullable<Found["ai"]>): string {
  const parts = [ENGINE_NAMES[ai.engine] ?? ai.engine];
  if (ai.address) parts.push(`at ${ai.address}`);
  if (ai.model && ai.model !== "auto") parts.push(`model ${ai.model}`);
  if (ai.engine === "cloud") parts.push(ai.has_key ? "with your saved key" : "no key saved");
  return parts.join(", ");
}

/** The rows of "what was found": label and value, in the order the task step names them. */
export function foundRows(found: Found): [string, string][] {
  const rows: [string, string][] = [];
  if (found.vault) {
    rows.push(["Notes folder", found.vault.exists ? found.vault.path : `${found.vault.path} (not there right now)`]);
    if (found.vault.exists) rows.push(["Clients", `${plural(found.vault.clients, "client")}, ${plural(found.vault.meetings, "meeting")}. They stay in the notes folder.`]);
  }
  if (found.ai) rows.push(["Who writes the notes", aiLine(found.ai)]);
  if (found.you?.name || found.you?.language) {
    rows.push(["You", [found.you.name ? `called ${found.you.name} in transcripts` : "", found.you.language ? `calls in "${found.you.language}"` : ""]
      .filter(Boolean).join(", ")]);
  }
  if (found.phone) {
    rows.push(["Phone", found.phone.enabled ? [found.phone.device_name, found.phone.folder].filter(Boolean).join(", ") : "Phone import is switched off"]);
  }
  if (found.recordings_folder) rows.push(["Recordings folder", found.recordings_folder]);
  if (found.ledger) {
    rows.push(["Phone recordings already imported", found.ledger.recordings === null ? "The list is copied as it is"
      : plural(found.ledger.recordings, "recording")]);
  }
  if (found.secrets.length) {
    rows.push(["Saved keys", `${plural(found.secrets.length, "key")} (${found.secrets.join(", ")}). Copied, never shown.`]);
  }
  if (found.other_keys.length) rows.push(["Other settings", `${found.other_keys.length} more, copied as they are`]);
  return rows;
}

/** One line about an old scheduled task: what it does now, or what just happened to it. */
export function taskLine(task: OldTask, result?: Disabled): Line {
  if (result?.disabled) return { tone: "done", text: "Disabled. It is still in Task Scheduler and no longer starts." };
  if (result && !result.disabled) return { tone: "failed", text: result.error ?? "Windows did not switch it off." };
  if (!task.enabled) return { tone: "done", text: "Already disabled." };
  return task.conflict ? { tone: "paused", text: "Starts at login. Disable it so it does not get in the app's way." }
    : { tone: "muted", text: "Starts at login." };
}

/** May this task be switched off from here? The LM Studio one stays: the imported settings may still need it. */
export function canDisable(task: OldTask, result?: Disabled): boolean {
  return task.enabled && !result?.disabled && task.role !== "lmstudio";
}

/** What the user agrees to, said before the yes. */
export function disableText(task: OldTask): string {
  return `“${task.name}” is stopped now and no longer starts when you log in. It is not deleted. `
    + `To turn it back on, open Task Scheduler, right-click it and choose Enable, or run: ${task.enable_command}`;
}

// ------------------------------------------------------------------ the test recording
/** What the note still waits for among the downloads: speech to text, then the built-in AI's own files. */
export function testBlocker(items: Item[] | null, engine: Engine | null, model: string | null): string | null {
  if (!items) return null;
  const speech = items.filter((i) => !i.optional && (i.kind === "whisper" || i.kind === "gpu-libs") && i.state !== "done");
  if (speech.length) return `Speech to text is not downloaded yet (${bytes(missing(speech))} to go).`;
  const ai = engine === "builtin" ? items.filter((i) => !i.optional && (i.kind === "llama-server" || i.id === model) && i.state !== "done") : [];
  return ai.length ? `The built-in AI is not downloaded yet (${bytes(missing(ai))} to go).` : null;
}

const TEST_WAITS: Record<string, string> = {
  idle: "The rest starts when nobody has used this PC for a few minutes, so that it stays fast for you.",
  memory: "Other programs use most of the memory. Close some, and it goes on by itself.",
  paused: "Work is paused. Resume it in Settings, AI engine.",
};

/** The test step's status line. `left`: seconds still to record. */
export function testLine(test: TestState | null, left: number, blocker: string | null): Line | null {
  if (!test || test.state === "none") return null;
  const wait = TEST_WAITS[test.wait ?? ""];
  if (wait && !blocker) return { tone: "paused", text: `Recorded. ${wait} You do not have to wait here.` };
  switch (test.state) {
    case "starting": return { tone: "working", text: "Starting the recorder…" };
    case "recording": return { tone: "working", text: left > 0 ? `Recording. Say a sentence or two. ${left} s left.` : "Finishing the recording…" };
    case "failed": return { tone: "failed", text: test.message ?? "The recording could not be turned into text. Try once more, a little louder and longer." };
    case "ready": return { tone: "done", text: `Your first note is ready: ${test.note ?? ""}` };
    case "review": return { tone: "paused", text: "The note needs a look: it waits under “Needs review” in Meetings." };
    case "writing": return { tone: "working", text: "The recording is text now. The AI is writing the note…" };
    case "transcribing": return { tone: "working", text: "Turning the recording into text…" };
    default: return blocker ? { tone: "paused", text: `Recorded. ${blocker} The note is written as soon as that is done; you do not have to wait here.` }
      : { tone: "working", text: "Recorded. Waiting for its turn to be turned into text…" };
  }
}

/** Seconds still to record, from the clock. */
export function secondsLeft(test: TestState | null, now: number): number {
  if (!test?.started_at) return test?.seconds ?? 0;
  return Math.max(0, Math.ceil(test.seconds - (now - new Date(test.started_at).getTime()) / 1000));
}

/** Is the test still on its way (worth asking again in a moment)? */
export function testPending(test: TestState | null): boolean {
  return !!test && !["none", "ready", "failed", "review"].includes(test.state);
}

// ------------------------------------------------------------------ the last screen
export type Summary = { label: string; tone: Tone; text: string };
export function summary(state: SetupState, test: TestState | null, downloads: string | null): Summary[] {
  const rows: Summary[] = [{ label: "Notes folder", tone: "done", text: state.vault.path ?? "" }];
  rows.push(state.sound === "checked" ? { label: "Sound", tone: "done", text: "The microphone was heard." }
    : { label: "Sound", tone: "paused", text: "Not checked. Settings, Recording has the same check." });
  rows.push(downloads ? { label: "AI", tone: "working", text: `${downloads}. Recordings wait for it.` }
    : { label: "AI", tone: "done", text: "Chosen. Change it any time in Settings, AI engine." });
  if (test && test.state !== "none") {
    rows.push({ label: "First note", tone: test.state === "ready" ? "done" : test.state === "failed" ? "failed" : "working",
      text: test.state === "ready" ? test.note ?? "Ready" : test.state === "failed" ? "The test did not work. Record one from Meetings."
        : "On its way. It appears in Meetings." });
  }
  return rows;
}
