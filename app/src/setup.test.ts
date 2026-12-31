import { describe, expect, it } from "vitest";
import type { Item } from "./ai";
import {
  addsLine, canDisable, counter, disableText, foundRows, guessLanguage, nextStep, previousStep, secondsLeft, steps, summary,
  taskLine, testBlocker, testLine, testPending, vaultLine, vaultProblemLine,
  type Found, type OldTask, type SetupState, type TestState, type VaultCheck,
} from "./setup";

const fresh = { migrated: null, needs_vault: true, vault: { path: null, problem: "unset" as const, message: null } };
const moved = { migrated: { from: "C:\\old", at: "", copied: [] }, needs_vault: false, vault: { path: "D:\\Notes", problem: null, message: null } };
const lost = { ...moved, needs_vault: true, vault: { path: "E:\\Notes", problem: "missing" as const, message: null } };
const task = (over: Partial<OldTask> = {}): OldTask => ({ name: "Meeting companion", role: "companion", conflict: true, about: "", enabled: true,
  folder: "C:\\old", enable_command: 'schtasks /Change /TN "Meeting companion" /ENABLE', ...over });

describe("the order of the steps", () => {
  it("walks a new install through folder, you, sound, AI and the test", () => {
    expect(steps(fresh)).toEqual(["vault", "you", "sound", "ai", "test"]);
    expect(nextStep("welcome", fresh)).toBe("vault");
    expect(nextStep("test", fresh)).toBe("done");
    expect(counter("sound", fresh)).toEqual([3, 5]);
    expect(counter("welcome", fresh)).toBeNull();
  });
  it("does not ask an old install what it already holds, unless its folder is gone", () => {
    expect(steps(moved)).toEqual(["migrate", "sound", "ai", "test"]);
    expect(steps(lost)).toEqual(["migrate", "vault", "sound", "ai", "test"]);
  });
  it("goes back to the welcome screen from the first step", () => {
    expect(previousStep("welcome", fresh)).toBeNull();
    expect(previousStep("vault", fresh)).toBe("welcome");
    expect(previousStep("ai", fresh)).toBe("sound");
    expect(previousStep("done", fresh)).toBe("test");
  });
});

describe("the notes folder", () => {
  const check = (over: Partial<VaultCheck> = {}): VaultCheck => ({ path: "D:\\Notes", exists: true, empty: true, obsidian: false, clients: 0, meetings: 0,
    adds: ["00_Inbox", "Clients", "_System"], problem: null, ...over });
  it("says what is there and what gets written", () => {
    expect(vaultLine(null)).toBeNull();
    expect(vaultLine(check({ exists: false }))?.text).toContain("does not exist yet");
    expect(vaultLine(check({ clients: 2, meetings: 1 }))?.text).toContain("2 clients and 1 meeting.");
    expect(vaultLine(check({ obsidian: true }))?.tone).toBe("done");
    expect(vaultLine(check({ problem: "No." }))).toEqual({ tone: "failed", text: "No." });
    expect(addsLine(check())).toContain("adds three folders here: 00_Inbox, Clients and _System");
    expect(addsLine(check({ adds: [] }))).toContain("already has the three folders");
  });
  it("explains a folder that went missing", () => {
    expect(vaultProblemLine({ path: "E:\\Notes", problem: "missing", message: null })?.text).toContain("E:\\Notes is not there");
    expect(vaultProblemLine({ path: null, problem: "unset", message: null })).toBeNull();
  });
  it("offers the system language when Whisper knows it", () => {
    expect(guessLanguage(["bs-BA", "en"], ["en", "bs"])).toBe("bs");
    expect(guessLanguage(["nb-NO"], ["en", "no"])).toBe("no");
    expect(guessLanguage(["xx"], ["en"])).toBe("en");
  });
});

describe("an old install", () => {
  const found: Found = { folder: "C:\\old", ok: true, problem: null, copies: [{ name: ".env", what: "" }], notes: [],
    vault: { path: "D:\\Notes", exists: true, clients: 3, meetings: 9 }, ai: { engine: "cloud", model: null, address: null, has_key: true },
    phone: null, recordings_folder: null, ledger: { recordings: null }, you: null, secrets: ["ANTHROPIC_API_KEY"], other_keys: [], models_bytes: 0 };
  it("lists what was found, and names a key without its value", () => {
    const text = JSON.stringify(foundRows(found));
    expect(text).toContain("3 clients, 9 meetings");
    expect(text).toContain("Claude API, with your saved key");
    expect(text).toContain("Copied, never shown");
    expect(foundRows({ ...found, vault: { ...found.vault!, exists: false } })[0][1]).toContain("not there right now");
  });
});

describe("the old scheduled tasks", () => {
  it("is disabled only on request, and the words say it is not deleted and how to undo it", () => {
    expect(canDisable(task())).toBe(true);
    expect(canDisable(task({ enabled: false }))).toBe(false);
    expect(canDisable(task({ role: "lmstudio" }))).toBe(false);
    expect(canDisable(task(), { name: "x", found: true, ended: true, disabled: true, error: null })).toBe(false);
    expect(disableText(task())).toContain("not deleted");
    expect(disableText(task())).toContain("/ENABLE");
  });
  it("says what happened to a task", () => {
    expect(taskLine(task()).tone).toBe("paused");
    expect(taskLine(task({ enabled: false })).text).toBe("Already disabled.");
    expect(taskLine(task(), { name: "x", found: true, ended: false, disabled: false, error: "Access is denied." }).text).toBe("Access is denied.");
    expect(taskLine(task(), { name: "x", found: true, ended: true, disabled: true, error: null }).tone).toBe("done");
  });
});

describe("the test recording", () => {
  const item = (over: Partial<Item>): Item => ({ id: "w", kind: "whisper", title: "", note: "", size: 100, licence: "", checked: "size", state: "missing",
    done: 0, total: 100, speed: 0, message: null, ...over });
  const test = (over: Partial<TestState>): TestState => ({ state: "none", seconds: 10, client: "Test", ...over });
  it("says what the note waits for", () => {
    expect(testBlocker(null, "builtin", "m")).toBeNull();
    expect(testBlocker([item({})], "builtin", "m")).toContain("Speech to text is not downloaded");
    expect(testBlocker([item({ state: "done" }), item({ id: "m", kind: "chat" })], "builtin", "m")).toContain("built-in AI");
    expect(testBlocker([item({ state: "done" }), item({ id: "m", kind: "chat" })], "cloud", null)).toBeNull();
  });
  it("counts down from the clock and follows the stages", () => {
    const started = new Date(1_000_000).toISOString();
    expect(secondsLeft(test({ started_at: started }), 1_004_000)).toBe(6);
    expect(secondsLeft(test({ started_at: started }), 2_000_000)).toBe(0);
    expect(testLine(test({}), 0, null)).toBeNull();
    expect(testLine(test({ state: "recording" }), 6, null)?.text).toContain("6 s left");
    expect(testLine(test({ state: "queued" }), 0, "Speech to text is not downloaded yet (1 GB to go).")?.tone).toBe("paused");
    expect(testLine(test({ state: "ready", note: "Test/x.md" }), 0, null)?.text).toContain("Test/x.md");
    expect(testLine(test({ state: "waiting", wait: "idle" }), 0, null)).toMatchObject({ tone: "paused", text: expect.stringContaining("nobody has used this PC") });
    expect(testLine(test({ state: "waiting", wait: "idle" }), 0, "Speech to text is not downloaded yet.")?.text).toContain("not downloaded yet");
    expect(testLine(test({ state: "waiting", wait: null }), 0, null)?.tone).toBe("working");
    expect(testPending(test({ state: "writing" }))).toBe(true);
    expect(testPending(test({ state: "ready" }))).toBe(false);
  });
  it("sums up the last screen", () => {
    const state = { vault: { path: "D:\\Notes" }, sound: "skipped" } as SetupState;
    const rows = summary(state, test({ state: "ready", note: "n.md" }), "2 downloads still running");
    expect(rows.map((r) => r.label)).toEqual(["Notes folder", "Sound", "AI", "First note"]);
    expect(rows[1].tone).toBe("paused");
    expect(rows[2].tone).toBe("working");
  });
});
