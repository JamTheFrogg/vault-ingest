import { describe, expect, it } from "vitest";
import { defaultModelLine, modelWarning, type Hardware } from "./ai";
import { statusLine } from "./Rail";
import { buildRows, type Status } from "./meetings";
import {
  canRunNow, floorChoices, floorLine, gbLabel, guardStop, idleAutoNote, idleMode, idleValue, pauseText, pickable, stateLine, waitText, withApps,
  withoutApp, type GpuSettings, type GpuStateData,
} from "./performanceModel";

const state = (over: Partial<GpuStateData> = {}): GpuStateData => ({ paused: false, reason: "", manual: false, until: null, phase: "idle",
  inbox: 0, recordings: 0, wait: "", run_now: false, ...over });
const settings = (over: Partial<GpuSettings> = {}): GpuSettings => ({ floor_mb: 2048, default_floor_mb: 2048, floor_step_mb: 256,
  idle_only: null, idle_default: true, idle_effective: true, idle_minutes: 3, priority_apps: [], games: true, fullscreen: true, notify: false,
  card_mb: 8192, small_card: true, floor_note: null, state: state(), ...over });
const hw = (over: Partial<Hardware> = {}): Hardware => ({ gpu: "nvidia", gpu_name: "RTX", vram_mb: 8192, ram_mb: 32768, backend: "cuda",
  whisper_device: "cuda", recommend: "gemma-4-e4b", reason: "RTX with 8 GB: Gemma 4 E4B is the default on cards with 8 GB or less.", os: "windows",
  builtin_default: "gemma-4-e4b", small_card: true, warnings: { "gemma-4-12b": "On this 8 GB card Gemma 4 12B is much slower." }, ...over });

describe("Settings > Performance", () => {
  it("writes the floor and its choices", () => {
    expect(gbLabel(2048)).toBe("2 GB");
    expect(gbLabel(1536)).toBe("1.5 GB");
    expect(gbLabel(512)).toBe("512 MB");
    expect(floorChoices(2048)).toEqual([1024, 2048, 3072, 4096]);
    expect(floorChoices(2560)).toEqual([1024, 2048, 2560, 3072, 4096]);
    expect(floorLine(settings()).text).toContain("2 GB of the 8 GB on this card always stays free");
    expect(floorLine(settings({ floor_mb: 512, floor_note: "Less than 1 GB can freeze." })).tone).toBe("failed");
    expect(floorLine(settings({ floor_mb: 8192 })).tone).toBe("failed");
  });

  it("maps the idle choice to the setting and back", () => {
    expect(idleMode(settings())).toBe("auto");
    expect(idleMode(settings({ idle_only: true }))).toBe("always");
    expect(idleMode(settings({ idle_only: false }))).toBe("never");
    expect(["auto", "always", "never"].map((m) => idleValue(m as never))).toEqual([null, true, false]);
    expect(idleAutoNote(settings())).toMatch(/^On:/);
    expect(idleAutoNote(settings({ idle_default: false, card_mb: 24576 }))).toMatch(/^Off:/);
  });

  it("says why work waits and when Run now does something", () => {
    const waiting = state({ wait: "idle", inbox: 2 });
    expect(waitText(waiting)).toBe("Waiting until the PC is idle · 2 notes to write");
    expect(waitText(state({ wait: "idle", inbox: 1 }))).toContain("1 note to write");
    expect(waitText(state({ wait: "idle", paused: true }))).toBeNull();
    const memory = state({ wait: "memory", recordings: 1 });
    expect(stateLine(memory)?.text).toBe("Waiting for free memory: close programs you do not need · 1 note to write");
    expect(canRunNow(memory)).toBe(false);                                         // it would not help
    expect(canRunNow(waiting)).toBe(true);
    expect(canRunNow({ ...waiting, run_now: true })).toBe(false);
    expect(canRunNow(state({ paused: true, manual: true }))).toBe(false);          // Resume does that
    expect(canRunNow(state({ paused: true, reason: "Editor.exe is running" }))).toBe(true);
    expect(canRunNow(state())).toBe(false);
    expect(stateLine(state({ paused: true, manual: true }))?.text).toBe("Paused by you");
    expect(stateLine(state({ paused: true, reason: "Editor.exe is running" }))?.text).toBe("Paused: Editor.exe is running");
    expect(stateLine(state({ run_now: true }))?.tone).toBe("working");
    expect(stateLine(state())).toBeNull();
  });

  it("says that the memory guard stopped the work, not the user", () => {
    const stop = state({ paused: true, manual: true, reason: "Memory guard: the graphics card was full", inbox: 1 });
    expect(guardStop(stop)).toBe("the graphics card was full");
    expect(guardStop({ ...stop, paused: false })).toBeNull();
    expect(guardStop(state({ paused: true, manual: true, reason: "until you resume" }))).toBeNull();
    expect(pauseText(stop)).toBe("Stopped: the graphics card was full");
    expect(pauseText(state({ paused: true, manual: true, reason: "until you resume" }))).toBe("Paused by you");
    expect(stateLine(stop)).toEqual({ tone: "failed", text: "Stopped: the graphics card was full" });
    const status = { vault: "", mode: "local", model: "", inbox: ["Acme - 2026-12-26 - Call.m4a"], review: [], job: { file: "", step: "", last_error: "" },
      gpu: stop, watcher: 1 } as Status;
    const rows = buildRows({ calls: [], sessions: [], waiting: status.inbox }, status, new Date());
    expect(rows[0].line).toBe("Stopped: the graphics card was full");
    expect(statusLine({ state: "ready", api: null as never }, status, rows)).toMatchObject({ tone: "failed",
      state: "Stopped: the graphics card was full", detail: "See Settings, AI engine · 1 waiting" });
  });

  it("shows the waiting state in the status line", () => {
    const status = { vault: "", mode: "local", model: "", inbox: [], review: [], job: { file: "", step: "", last_error: "" },
      gpu: state({ wait: "idle", inbox: 1 }), watcher: 1 } as Status;
    const line = statusLine({ state: "ready", api: null as never }, status, []);
    expect(line.state).toBe("Waiting until the PC is idle");
    expect(statusLine({ state: "ready", api: null as never }, { ...status, gpu: state({ wait: "memory", inbox: 1 }) }, []).state)
      .toBe("Waiting for free memory");
    const paused = statusLine({ state: "ready", api: null as never }, { ...status, gpu: state({ paused: true, manual: true }) }, []);
    expect(paused.state).toBe("Paused by you");
  });

  it("keeps the priority list tidy", () => {
    expect(withApps(["Editor.exe"], ["C:\\Tools\\Resolve.exe", "editor.EXE", " ", '"/opt/blender"'])).toEqual(["Editor.exe", "Resolve.exe", "blender"]);
    expect(withoutApp(["Editor.exe", "Resolve.exe"], "editor.exe")).toEqual(["Resolve.exe"]);
    const apps = [{ name: "Editor.exe", exe: "", window: true }, { name: "Blender.exe", exe: "", window: false }];
    expect(pickable(apps, ["editor.exe"]).map((a) => a.name)).toEqual(["Blender.exe"]);
    expect(pickable(apps, [], "edit").map((a) => a.name)).toEqual(["Editor.exe"]);
  });

  it("explains the default model and warns about the 12B on a small card", () => {
    expect(defaultModelLine(hw(), { "gemma-4-e4b": "Gemma 4 E4B" })).toContain("Default on this computer: Gemma 4 E4B.");
    expect(defaultModelLine(hw({ builtin_default: undefined }), {})).toBeNull();
    expect(modelWarning(hw(), "gemma-4-12b")).toContain("much slower");
    expect(modelWarning(hw(), "gemma-4-e4b")).toBeNull();
    expect(modelWarning(hw({ warnings: undefined }), "gemma-4-12b")).toBeNull();
  });
});
