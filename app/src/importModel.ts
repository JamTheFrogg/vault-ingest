// The Import screen's logic without the screen: what a row shows, which rows can be ticked, what a click with
// Shift does, and the body of the import request. The engine (vault_ingest/api_import.py) decides everything else.

export type RowState = "new" | "queued" | "imported" | "skipped" | "recording" | "unreadable";
export type ImportRow = {
  key: string; name: string; recorded: string; day: string; length: string; size: number; state: RowState;
  vault_name: string | null; error: string | null; client: string | null; title: string;
};
export type Create = { name: string; contact: string | null; company: string | null; note: string | null };
/** What the client picker answered for a row. */
export type Choice =
  | { kind: "client"; client: string; label?: string }
  | { kind: "create"; client: string; create: Create; label?: string }
  | { kind: "skip"; label?: string };
export type RunRow = { key: string; action: "import" | "skip"; client?: string; create?: Create; title?: string };

export type Tab = "new" | "imported" | "skipped" | "all";
export const TABS: { id: Tab; label: string }[] = [
  { id: "new", label: "Not imported" }, { id: "imported", label: "Imported" },
  { id: "skipped", label: "Skipped" }, { id: "all", label: "All" },
];

export const STATE_LABEL: Record<RowState, string> = {
  new: "New", queued: "Queued", imported: "Imported", skipped: "Skipped", recording: "Still being recorded",
  unreadable: "Could not read",
};
/** What the job reports per row, in the row's own words. */
export const JOB_LABEL: Record<string, string> = {
  waiting: "Waiting", copying: "Copying", imported: "Copied", skipped: "Skipped", later: "Left for later",
  failed: "Failed", already: "Already in the vault",
};

/** Only a new recording can be ticked: the rest are already decided, still being written, or cannot be read. */
export const selectable = (row: ImportRow) => row.state === "new";

export function inTab(row: ImportRow, tab: Tab): boolean {
  if (tab === "all") return true;
  if (tab === "new") return row.state === "new" || row.state === "recording" || row.state === "unreadable";
  if (tab === "imported") return row.state === "imported" || row.state === "queued";
  return row.state === "skipped";
}

export function tabCounts(rows: ImportRow[]): Record<Tab, number> {
  return { new: rows.filter((r) => inTab(r, "new")).length, imported: rows.filter((r) => inTab(r, "imported")).length,
    skipped: rows.filter((r) => inTab(r, "skipped")).length, all: rows.length };
}

export function matches(row: ImportRow, filter: string): boolean {
  const q = filter.trim().toLowerCase();
  return !q || row.name.toLowerCase().includes(q) || row.day.includes(q) || (row.client ?? "").toLowerCase().includes(q);
}

/** The keys a click ticks: just this row, or with Shift everything between the last click and this row. */
export function clickTicks(visible: ImportRow[], ticked: Set<string>, key: string, anchor: string | null, shift: boolean): Set<string> {
  const next = new Set(ticked);
  const here = visible.findIndex((r) => r.key === key);
  const from = anchor ? visible.findIndex((r) => r.key === anchor) : -1;
  if (shift && from >= 0 && here >= 0) {
    const [a, b] = from < here ? [from, here] : [here, from];
    const on = !ticked.has(key);
    for (const row of visible.slice(a, b + 1)) {
      if (!selectable(row)) continue;
      if (on) next.add(row.key);
      else next.delete(row.key);
    }
  } else if (next.has(key)) next.delete(key);
  else if (visible[here] && selectable(visible[here])) next.add(key);
  return next;
}

/** The header box and Ctrl+A: everything selectable in view, or nothing when it is all ticked already. */
export function toggleAll(visible: ImportRow[], ticked: Set<string>): Set<string> {
  const keys = visible.filter(selectable).map((r) => r.key);
  return keys.length > 0 && keys.every((k) => ticked.has(k)) ? new Set() : new Set(keys);
}

/** Keeps only ticks that still name a new row of the list (the list changes under an import). */
export function pruneTicks(rows: ImportRow[], ticked: Set<string>): Set<string> {
  const keep = new Set(rows.filter(selectable).map((r) => r.key));
  const next = new Set([...ticked].filter((k) => keep.has(k)));
  return next.size === ticked.size ? ticked : next;
}

/** The client a row goes to: the one chosen, else the one its file name gives, else Unsorted. */
export function effective(row: ImportRow, choices: Record<string, Choice>): Choice {
  return choices[row.key] ?? { kind: "client", client: row.client ?? "Unsorted" };
}

export function choiceName(choice: Choice): string {
  return choice.kind === "skip" ? "Not a meeting" : choice.client;
}

/** The body of POST /import/run: ticked rows oldest first, each with its client and title. */
export function runRows(rows: ImportRow[], ticked: Set<string>, choices: Record<string, Choice>, titles: Record<string, string>): RunRow[] {
  return rows.filter((r) => ticked.has(r.key) && selectable(r))
    .sort((a, b) => a.recorded.localeCompare(b.recorded))
    .map((row) => {
      const choice = effective(row, choices);
      if (choice.kind === "skip") return { key: row.key, action: "skip" as const };
      const title = (titles[row.key] ?? "").trim();
      return { key: row.key, action: "import" as const, ...(choice.kind === "create" ? { create: choice.create } : { client: choice.client }),
        ...(title ? { title } : {}) };
    });
}

/** `Today 09:12`, `Yesterday 16:40`, `12 Nov 10:02`, with the year for another year. */
export function formatWhen(iso: string, now: Date = new Date()): string {
  const at = new Date(iso);
  if (Number.isNaN(at.getTime())) return "";
  const day = (d: Date) => new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
  const time = `${String(at.getHours()).padStart(2, "0")}:${String(at.getMinutes()).padStart(2, "0")}`;
  const gap = Math.round((day(now) - day(at)) / 86_400_000);
  if (gap === 0) return `Today ${time}`;
  if (gap === 1) return `Yesterday ${time}`;
  const month = at.toLocaleString("en-GB", { month: "short" });
  return `${at.getDate()} ${month}${at.getFullYear() === now.getFullYear() ? "" : ` ${at.getFullYear()}`} ${time}`;
}

export function formatSize(bytes: number): string {
  if (bytes < 1_000_000) return `${Math.max(1, Math.round(bytes / 1000))} KB`;
  if (bytes < 1_000_000_000) return `${Math.round(bytes / 1_000_000)} MB`;
  return `${(bytes / 1_000_000_000).toFixed(1)} GB`;
}

export const totalSize = (rows: ImportRow[], ticked: Set<string>) =>
  rows.filter((r) => ticked.has(r.key)).reduce((sum, r) => sum + r.size, 0);

/** Whether the Phone tab shows the "plug it in, unlock it" steps: until a phone is chosen, and while it cannot be read. */
export function phoneNeedsSteps(phone: { configured: boolean; enabled: boolean }, listing: { state: string; rows: unknown[] } | null): boolean {
  if (!phone.configured) return true;
  if (!phone.enabled) return false;
  return listing?.state === "unavailable" || (listing?.state === "idle" && !listing.rows.length);
}

export type Step = { id: "plug" | "unlock" | "transfer" | "folder"; state: "done" | "current" | "todo" };
export const STEP_TEXT: Record<Step["id"], { title: string; help: string }> = {
  plug: { title: "Plug the phone in with a USB cable that carries data",
    help: "A cable that only charges does not work. Try another cable or port if the phone is not found." },
  unlock: { title: "Unlock the phone", help: "A locked phone shows no files." },
  transfer: { title: "On the phone, tap the USB notification and choose \"File transfer\"",
    help: "It is usually set to \"Charging only\". The name differs by brand: \"File transfer\", \"Transferring files\", \"MTP\"." },
  folder: { title: "Choose the folder with your recordings", help: "The recorder app's folder, for example Recordings." },
};

/** Plain words for a system where the phone cannot be read over USB, or null where it can. */
export function usbUnavailable(os: string, supported: boolean): string | null {
  if (supported) return null;
  if (os === "macos") return "Reading an Android phone over USB is not available on macOS yet. Use Folder (a synced or copied folder) or Files instead.";
  if (os === "linux") return "USB import is not built in on Linux. If your desktop shows the phone as a folder, pick it under Folder; otherwise copy the recordings to the computer and use Files.";
  return "USB import is not available on this system. Use Folder or Files instead.";
}

/** A recording summary line for the job: `3 of 12 copied`. */
export function progressText(job: { total: number; done: number; current: string | null; stopping: boolean }): string {
  const base = `${Math.min(job.done + (job.current ? 1 : 0), job.total)} of ${job.total}`;
  return job.stopping ? `Stopping after this one (${base})` : job.current ? `Copying ${base}: ${job.current}` : `Copied ${job.done} of ${job.total}`;
}

/** The last path part of a folder, either slash. */
export const baseName = (path: string) => path.split(/[\\/]/).filter(Boolean).pop() ?? path;
