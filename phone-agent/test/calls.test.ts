import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import { mkdtempSync, readdirSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";

import { type AgentEvent, CallManager, type CallLike } from "../src/calls.ts";
import type { DialOrder } from "../src/messages.ts";

class FakeSession extends EventEmitter {
  dtmf: string[] = [];
  streamed: Buffer[] = [];
  hungUp = false;
  cancelled = false;
  sendDTMF(d: string) { this.dtmf.push(d); }
  streamAudio(b: Buffer) {
    this.streamed.push(b);
    const s = new EventEmitter() as EventEmitter & { stop(): void };
    s.stop = () => undefined;
    return s;
  }
  async hangup() { this.hungUp = true; this.emit("disposed"); }
  async cancel() { this.cancelled = true; this.emit("disposed"); }
}

function setup(over: { failCall?: boolean; failUpload?: number; now?: number } = {}) {
  const dir = mkdtempSync(join(tmpdir(), "orca-phone-test-"));
  const sessions: FakeSession[] = [];
  const callees: string[] = [];
  const events: AgentEvent[] = [];
  const uploads: Array<{ name: string; size: number }> = [];
  const logs: string[] = [];
  let uploadFailures = over.failUpload ?? 0;
  let now = over.now ?? Date.parse("2026-12-16T18:00:00Z");
  const mgr = new CallManager({
    phone: {
      async call(callee: string) {
        if (over.failCall) throw new Error("boom");
        callees.push(callee);
        const s = new FakeSession();
        sessions.push(s);
        return s as unknown as CallLike;
      },
    },
    synthesize: async () => Buffer.from("voice"),
    upload: async (name, header, _file, size) => {
      if (uploadFailures-- > 0) throw new Error("503");
      assert.equal(header.length, 44);
      uploads.push({ name, size });
      return `gs://bucket/${name}`;
    },
    postEvent: async (e) => { events.push(e); },
    newRecordingId: () => "rr" + "b".repeat(32),
    now: () => now,
    sleep: async () => undefined,
    log: (_sev, msg, fields) => logs.push(msg + " " + JSON.stringify(fields ?? {})),
    recordingDir: dir,
    maxConcurrentCalls: 1,
    ringTimeoutSeconds: 60,
  });
  return { mgr, dir, sessions, callees, events, uploads, logs,
           advance: (ms: number) => { now += ms; } };
}

const order = (over: Partial<DialOrder> = {}): DialOrder => ({
  type: "dial", callId: "rc" + "a".repeat(32), to: "+16505550199", sendDigits: "ww918273645#",
  announcement: "This meeting is being recorded.", announceDelaySeconds: 8,
  timeLimitSeconds: 3600, notAfter: new Date("2026-12-16T18:05:00Z"), ...over });

const flush = () => new Promise((r) => setImmediate(r));
async function until(cond: () => boolean): Promise<void> {
  for (let i = 0; i < 500 && !cond(); i++) await new Promise((r) => setTimeout(r, 2));
  assert.ok(cond(), "condition not reached");
}

test("dials, enters the PIN, announces, records and uploads", async () => {
  const t = setup();
  await t.mgr.dial(order());
  assert.deepEqual(t.callees, ["16505550199"]);
  const s = t.sessions[0]!;
  s.emit("audio", Buffer.from("early-media"));  // before answer: not recorded
  s.emit("answered");
  await flush(); await flush();
  assert.equal(s.dtmf.join(""), "918273645#");
  assert.deepEqual(s.streamed, [Buffer.from("voice")]);
  s.emit("audio", Buffer.alloc(160, 1));
  s.emit("audio", Buffer.alloc(160, 2));
  t.advance(1_800_000);
  s.emit("disposed");  // the meeting ended
  await until(() => t.mgr.activeCount === 0);
  assert.deepEqual(t.uploads, [{ name: `audio/rc/${"rc" + "a".repeat(32)}/rr${"b".repeat(32)}.wav`,
                                 size: 320 }]);
  assert.deepEqual(t.events.map((e) => e.event), ["answered", "completed", "recording"]);
  const completed = t.events[1] as { duration_seconds: number };
  assert.equal(completed.duration_seconds, 1800);
  assert.deepEqual(readdirSync(t.dir), [], "local recording not deleted");
  assert.equal(t.mgr.activeCount, 0);
  const allLogs = t.logs.join("\n");
  assert.ok(!allLogs.includes("918273645"), "PIN leaked into logs");
  assert.ok(!allLogs.includes("6505550199"), "number leaked into logs");
});

test("duplicate and expired orders are never dialed", async () => {
  const t = setup();
  await t.mgr.dial(order());
  await t.mgr.dial(order());
  assert.equal(t.callees.length, 1);
  const late = setup({ now: Date.parse("2026-12-16T18:06:00Z") });
  await late.mgr.dial(order());
  assert.equal(late.callees.length, 0);
  assert.deepEqual(late.events, [{ call_id: "rc" + "a".repeat(32), event: "failed",
                                   reason: "order_expired" }]);
});

test("capacity limit refuses a second concurrent call", async () => {
  const t = setup();
  await t.mgr.dial(order());
  await t.mgr.dial(order({ callId: "rc" + "c".repeat(32) }));
  assert.equal(t.callees.length, 1);
  assert.deepEqual(t.events.at(-1), { call_id: "rc" + "c".repeat(32), event: "failed",
                                      reason: "agent_at_capacity" });
});

test("busy / unanswered calls report the SIP failure and leave no file", async () => {
  const t = setup();
  await t.mgr.dial(order());
  const s = t.sessions[0]!;
  s.emit("non2xxResponse", { statusCode: 486, reasonPhrase: "Busy Here" });
  s.emit("disposed");
  await until(() => t.mgr.activeCount === 0);
  assert.deepEqual(t.events, [{ call_id: "rc" + "a".repeat(32), event: "failed",
                                reason: "sip_486" }]);
  assert.deepEqual(readdirSync(t.dir), []);
});

test("dial errors are reported", async () => {
  const t = setup({ failCall: true });
  await t.mgr.dial(order());
  assert.deepEqual(t.events.map((e) => (e as { reason?: string }).reason), ["dial_error"]);
  assert.equal(t.mgr.activeCount, 0);
});

test("upload retries, then reports upload_failed and still deletes the file", async () => {
  const t = setup({ failUpload: 10 });
  await t.mgr.dial(order());
  const s = t.sessions[0]!;
  s.emit("answered");
  await flush();
  s.emit("audio", Buffer.alloc(80));
  s.emit("disposed");
  await until(() => t.mgr.activeCount === 0);
  assert.deepEqual(t.events.map((e) => e.event), ["answered", "completed", "failed"]);
  assert.deepEqual(readdirSync(t.dir), []);
});

test("hang-up order and shutdown end active calls", async () => {
  const t = setup();
  await t.mgr.dial(order());
  const s = t.sessions[0]!;
  s.emit("answered");
  await flush();
  t.mgr.hangup({ type: "hangup", callId: "rc" + "a".repeat(32), notAfter: new Date() });
  assert.ok(s.hungUp);
  await until(() => t.mgr.activeCount === 0);

  const u = setup();
  await u.mgr.dial(order());
  await u.mgr.shutdown();
  assert.ok(u.sessions[0]!.cancelled);
  assert.equal(u.mgr.activeCount, 0);
});
