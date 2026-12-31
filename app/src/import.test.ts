import { describe, expect, it } from "vitest";
import {
  baseName, choiceName, clickTicks, effective, formatSize, formatWhen, inTab, matches, phoneNeedsSteps, progressText, pruneTicks, runRows,
  tabCounts, toggleAll, usbUnavailable, type Choice, type ImportRow,
} from "./importModel";

const row = (n: number, state: ImportRow["state"] = "new", extra: Partial<ImportRow> = {}): ImportRow => ({
  key: `k${n}`, name: `Voice ${n}.m4a`, recorded: `2026-12-0${n}T09:00:00+01:00`, day: `2026-12-0${n}`, length: "10:00",
  size: n * 1_000_000, state, vault_name: null, error: null, client: null, title: `Voice ${n}`, ...extra,
});
const rows = [row(5), row(4), row(3, "imported"), row(2, "recording"), row(1, "skipped")];

describe("the phone tab", () => {
  it("shows the steps until the phone can be read, and never over a scan or an error", () => {
    const phone = { configured: true, enabled: true };
    const list = (state: string, n = 0) => ({ state, rows: Array(n).fill(null) as unknown[] });
    expect(phoneNeedsSteps({ configured: false, enabled: false }, null)).toBe(true);
    expect(phoneNeedsSteps(phone, list("unavailable", 3))).toBe(true);
    expect(phoneNeedsSteps(phone, list("idle"))).toBe(true);
    for (const state of ["scanning", "error", "ready"]) expect(phoneNeedsSteps(phone, list(state))).toBe(false);
    expect(phoneNeedsSteps({ configured: true, enabled: false }, list("unavailable"))).toBe(false);
  });
});

describe("tabs", () => {
  it("puts what needs a decision in the first tab", () => {
    expect(rows.filter((r) => inTab(r, "new")).map((r) => r.key)).toEqual(["k5", "k4", "k2"]);
    expect(tabCounts(rows)).toEqual({ new: 3, imported: 1, skipped: 1, all: 5 });
  });
  it("filters by name, day and client", () => {
    expect(matches(row(5), "voice 5")).toBe(true);
    expect(matches(row(5), "2026-12-05")).toBe(true);
    expect(matches(row(5, "new", { client: "Acme" }), "acm")).toBe(true);
    expect(matches(row(5), "zzz")).toBe(false);
  });
});

describe("ticking", () => {
  it("ticks only new rows", () => {
    expect([...clickTicks(rows, new Set(), "k3", null, false)]).toEqual([]);
    expect([...clickTicks(rows, new Set(), "k5", null, false)]).toEqual(["k5"]);
    expect([...clickTicks(rows, new Set(["k5"]), "k5", null, false)]).toEqual([]);
  });
  it("ticks a range with Shift and skips what cannot be ticked", () => {
    const more = [row(6), ...rows];
    expect([...clickTicks(more, new Set(["k6"]), "k4", "k6", true)].sort()).toEqual(["k4", "k5", "k6"]);
    expect([...clickTicks(more, new Set(["k6"]), "k1", "k6", true)].sort()).toEqual(["k4", "k5", "k6"]);
  });
  it("toggles everything in view, and drops ticks the list no longer has", () => {
    expect([...toggleAll(rows, new Set())].sort()).toEqual(["k4", "k5"]);
    expect([...toggleAll(rows, new Set(["k4", "k5"]))]).toEqual([]);
    expect([...pruneTicks([row(5, "imported"), row(4)], new Set(["k5", "k4"]))]).toEqual(["k4"]);
  });
});

describe("the import request", () => {
  const picked: Record<string, Choice> = {
    k4: { kind: "client", client: "Acme" },
    k5: { kind: "create", client: "Globex", create: { name: "Globex", contact: null, company: null, note: null } },
  };
  it("lists ticked rows oldest first with a client each, and Unsorted when none is known", () => {
    const ticked = new Set(["k4", "k5", "k2"]);
    expect(runRows(rows, ticked, picked, { k4: " Kickoff " })).toEqual([
      { key: "k4", action: "import", client: "Acme", title: "Kickoff" },
      { key: "k5", action: "import", create: picked.k5 && (picked.k5 as { create: unknown }).create },
    ]);
    expect(runRows([row(4)], new Set(["k4"]), {}, {})).toEqual([{ key: "k4", action: "import", client: "Unsorted" }]);
  });
  it("uses the client a file name gives and sends skips as skips", () => {
    const named = row(4, "new", { client: "Acme" });
    expect(effective(named, {})).toEqual({ kind: "client", client: "Acme" });
    expect(runRows([named], new Set(["k4"]), { k4: { kind: "skip" } }, {})).toEqual([{ key: "k4", action: "skip" }]);
    expect(choiceName({ kind: "skip" })).toBe("Not a meeting");
  });
});

describe("words", () => {
  const now = new Date(2026, 11, 20, 12, 0);
  it("says when a recording was made", () => {
    expect(formatWhen(new Date(2026, 11, 20, 9, 12).toISOString(), now)).toBe("Today 09:12");
    expect(formatWhen(new Date(2026, 11, 19, 16, 40).toISOString(), now)).toBe("Yesterday 16:40");
    expect(formatWhen(new Date(2026, 10, 12, 10, 2).toISOString(), now)).toBe("12 Nov 10:02");
    expect(formatWhen(new Date(2025, 10, 12, 10, 2).toISOString(), now)).toBe("12 Nov 2025 10:02");
    expect(formatWhen("nonsense", now)).toBe("");
  });
  it("sizes, progress and folder names", () => {
    expect(formatSize(400)).toBe("1 KB");
    expect(formatSize(11_400_000)).toBe("11 MB");
    expect(formatSize(2_500_000_000)).toBe("2.5 GB");
    expect(progressText({ total: 12, done: 2, current: "a.m4a", stopping: false })).toBe("Copying 3 of 12: a.m4a");
    expect(progressText({ total: 12, done: 12, current: null, stopping: false })).toBe("Copied 12 of 12");
    expect(progressText({ total: 12, done: 2, current: "a.m4a", stopping: true })).toContain("Stopping");
    expect(baseName("C:\\Users\\x\\Recordings\\")).toBe("Recordings");
  });
  it("says plainly where USB import is not available", () => {
    expect(usbUnavailable("windows", true)).toBeNull();
    expect(usbUnavailable("macos", false)).toContain("macOS");
    expect(usbUnavailable("linux", false)).toContain("Folder");
  });
});
