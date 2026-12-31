// Settings > Performance: what GET /settings/gpu reports and the words the screen shows for it
// (the rules are in vault_ingest/perf.py and gpu.py).

export type GpuStateData = {
  paused: boolean; reason: string; manual: boolean; until: number | null; phase: string; inbox: number; recordings: number;
  wait?: string; run_now?: boolean; load_note?: string;
};
export type GpuSettings = {
  floor_mb: number; default_floor_mb: number; floor_step_mb: number;
  idle_only: boolean | null; idle_default: boolean; idle_effective: boolean; idle_minutes: number;
  priority_apps: string[]; games: boolean; fullscreen: boolean; notify: boolean;
  card_mb: number | null; small_card: boolean; floor_note: string | null; state: GpuStateData;
  stop_note?: string | null;                 // the memory guard's page (Markdown) while its stop lasts
};
export type GpuChange = Partial<Pick<GpuSettings, "floor_mb" | "idle_only" | "idle_minutes" | "priority_apps" | "games" | "fullscreen" | "notify">>;
export type RunningApp = { name: string; exe: string; window: boolean };

export const FLOORS_MB = [1024, 2048, 3072, 4096];
export const IDLE_MINUTES = [1, 2, 3, 5, 10, 15, 30];

/** 2048 -> "2 GB", 1536 -> "1.5 GB", 512 -> "512 MB". */
export function gbLabel(mb: number): string {
  if (mb < 1024) return `${mb} MB`;
  const gb = mb / 1024;
  return `${Number.isInteger(gb) ? gb : gb.toFixed(1)} GB`;
}

/** The floor choices: the usual ones, and the current value when it is none of them. */
export function floorChoices(current: number): number[] {
  return FLOORS_MB.includes(current) ? FLOORS_MB : [...FLOORS_MB, current].sort((a, b) => a - b);
}

/** The sentence under the floor choice: what it does, and a warning below 1 GB or on a card too small for it. */
export function floorLine(s: GpuSettings): { tone: string; text: string } {
  if (s.floor_note) return { tone: "failed", text: s.floor_note };
  if (s.card_mb !== null && s.floor_mb >= s.card_mb) {
    return { tone: "failed", text: "This is as much as the card has, so the built-in AI and speech to text run on the processor, which is slow." };
  }
  const where = s.card_mb ? ` of the ${gbLabel(s.card_mb)} on this card` : "";
  return { tone: "muted", text: `${gbLabel(s.floor_mb)}${where} always stays free for Windows and your other apps while the built-in AI or speech to text runs. If that cannot be kept, the work runs partly or fully on the processor and the log says so.` };
}

export type IdleMode = "auto" | "always" | "never";
export const idleMode = (s: Pick<GpuSettings, "idle_only">): IdleMode => (s.idle_only === null ? "auto" : s.idle_only ? "always" : "never");
export const idleValue = (m: IdleMode): boolean | null => (m === "auto" ? null : m === "always");

/** What "automatic" means on this computer, in words. */
export function idleAutoNote(s: GpuSettings): string {
  return s.idle_default
    ? `On: this card has ${s.card_mb ? gbLabel(s.card_mb) : "8 GB or less"} and the built-in AI is in use.`
    : "Off: it is only on for the built-in AI on a card with 8 GB or less.";
}

const GUARD = "Memory guard: ";               // guard.py, REASON_PREFIX

/** Why the memory guard stopped the work, or null: its stop counts as a pause by hand, because only the user ends it. */
export function guardStop(st: Pick<GpuStateData, "paused" | "reason"> | undefined): string | null {
  return st?.paused && st.reason?.startsWith(GUARD) ? st.reason.slice(GUARD.length) : null;
}

/** Why nothing runs, in a few words: the memory guard, the user, or an app. */
export function pauseText(st: Pick<GpuStateData, "paused" | "reason" | "manual">): string {
  const stop = guardStop(st);
  if (stop) return `Stopped: ${stop}`;
  return st.manual ? "Paused by you" : `Paused${st.reason ? `: ${st.reason}` : ""}`;
}

/** The state of work in one line for the settings page; null when nothing needs saying. */
export function stateLine(st: GpuStateData): { tone: string; text: string } | null {
  if (st.paused) {
    const until = st.until ? ` until ${new Date(st.until * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}` : "";
    if (!st.manual && !st.reason) return { tone: "paused", text: "Paused: a listed app or a game is running" };
    return { tone: guardStop(st) ? "failed" : "paused", text: `${pauseText(st)}${st.manual ? until : ""}` };
  }
  const waiting = waitText(st);
  if (waiting) return { tone: "paused", text: waiting };
  if (st.run_now) return { tone: "working", text: "Running now, although the PC is in use" };
  return null;
}

const WAITS: Record<string, string> = { idle: "Waiting until the PC is idle", memory: "Waiting for free memory" };

/** What waiting work waits for, in a few words; null when it does not wait. */
export function waitReason(st: Pick<GpuStateData, "wait" | "paused"> | undefined): string | null {
  return !st || st.paused ? null : WAITS[st.wait ?? ""] ?? null;
}

/** The same with how much waits, and what helps. */
export function waitText(st: Pick<GpuStateData, "wait" | "inbox" | "recordings" | "paused"> | undefined): string | null {
  const reason = waitReason(st);
  if (!st || !reason) return null;
  const n = (st.inbox ?? 0) + (st.recordings ?? 0);
  return [st.wait === "memory" ? `${reason}: close programs you do not need` : reason,
    n > 0 ? `${n} ${n === 1 ? "note" : "notes"} to write` : ""].filter(Boolean).join(" · ");
}

/** Whether "Run now" does something: work waits for idleness or an automatic pause, not a pause by hand. */
export function canRunNow(st: GpuStateData): boolean {
  return !st.run_now && ((st.wait === "idle" && !st.paused) || (st.paused && !st.manual));
}

/** Add programs (file names or whole paths) to the list: names are compared without case, no repeats. */
export function withApps(list: string[], add: string[]): string[] {
  const out = [...list];
  for (const raw of add) {
    const name = raw.trim().split(/[\\/]/).pop()?.replace(/^"|"$/g, "").trim() ?? "";
    if (name && !out.some((x) => x.toLowerCase() === name.toLowerCase())) out.push(name);
  }
  return out;
}

export const withoutApp = (list: string[], name: string) => list.filter((x) => x.toLowerCase() !== name.toLowerCase());

/** The running programs still to pick from: not on the list yet, matching what was typed. */
export function pickable(apps: RunningApp[], list: string[], query = ""): RunningApp[] {
  const have = new Set(list.map((x) => x.toLowerCase()));
  const q = query.trim().toLowerCase();
  return apps.filter((a) => !have.has(a.name.toLowerCase()) && (!q || a.name.toLowerCase().includes(q)));
}
