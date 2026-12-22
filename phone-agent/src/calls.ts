// Runs dial orders: call the Meet dial-in number, enter the PIN, announce the recording,
// record silently until the meeting ends (remote hang-up) or the time limit, then upload the
// audio to the transcription bucket and report events to the ORCA AI app.
//
// Safety:
// * at most one call per call_id (the app also guarantees one order per meeting);
// * expired orders (not_after) are reported as failed, never dialed late;
// * the local recording is written with mode 0600 and deleted after upload (or failure);
// * the number, PIN and announcement are never logged.

import { createWriteStream, type WriteStream } from "node:fs";
import { unlink } from "node:fs/promises";
import { join } from "node:path";
import type { OutboundCallSession } from "ringcentral-softphone";

import { dtmfPlan } from "./dtmf.ts";
import type { DialOrder, HangupOrder } from "./messages.ts";
import { mulawWavHeader } from "./wav.ts";

export type CallLike = Pick<OutboundCallSession,
  "on" | "once" | "sendDTMF" | "streamAudio" | "hangup" | "cancel">;

export type AgentEvent =
  | { call_id: string; event: "answered" }
  | { call_id: string; event: "completed"; duration_seconds: number }
  | { call_id: string; event: "failed"; reason: string }
  | { call_id: string; event: "recording"; recording_id: string; audio_uri: string };

export type Logger = (severity: "INFO" | "WARNING" | "ERROR", message: string,
                      fields?: Record<string, string | number | boolean>) => void;

export type CallDeps = {
  readonly phone: { call(callee: string): Promise<CallLike> };
  /** Text -> raw 8 kHz mu-law audio. */
  synthesize(text: string): Promise<Buffer>;
  /** Upload header + file as `objectName` in the transcription bucket; returns gs:// URI. */
  upload(objectName: string, header: Buffer, filePath: string, size: number): Promise<string>;
  postEvent(event: AgentEvent): Promise<void>;
  newRecordingId(): string;
  now(): number;
  sleep(ms: number): Promise<void>;
  readonly log: Logger;
  readonly recordingDir: string;
  readonly maxConcurrentCalls: number;
  readonly ringTimeoutSeconds: number;
};

type ActiveCall = {
  readonly callId: string;
  readonly filePath: string;
  readonly stream: WriteStream;
  session?: CallLike;
  bytes: number;
  answered: boolean;
  answeredAt?: number;
  disposed: boolean;
  failure?: string;
  timers: NodeJS.Timeout[];
  done: Promise<void>;
};

const SEEN_TTL_MS = 6 * 60 * 60 * 1000;

export class CallManager {
  private readonly active = new Map<string, ActiveCall>();
  private readonly seen = new Map<string, number>();
  private readonly deps: CallDeps;

  constructor(deps: CallDeps) {
    this.deps = deps;
  }

  get activeCount(): number {
    return this.active.size;
  }

  private remember(callId: string): boolean {
    const now = this.deps.now();
    for (const [id, at] of this.seen) if (now - at > SEEN_TTL_MS) this.seen.delete(id);
    if (this.seen.has(callId)) return false;
    this.seen.set(callId, now);
    return true;
  }

  async dial(order: DialOrder): Promise<void> {
    const { callId } = order;
    const log = this.deps.log;
    if (!this.remember(callId)) {
      log("INFO", "duplicate dial order ignored", { call_id: callId });
      return;
    }
    if (this.deps.now() > order.notAfter.getTime()) {
      log("WARNING", "expired dial order not dialed", { call_id: callId });
      await this.report({ call_id: callId, event: "failed", reason: "order_expired" });
      return;
    }
    if (this.active.size >= this.deps.maxConcurrentCalls) {
      log("WARNING", "agent at capacity; dial order refused", { call_id: callId });
      await this.report({ call_id: callId, event: "failed", reason: "agent_at_capacity" });
      return;
    }

    const filePath = join(this.deps.recordingDir, `${callId}.ulaw`);
    const call: ActiveCall = {
      callId, filePath, bytes: 0, answered: false, disposed: false, timers: [],
      stream: createWriteStream(filePath, { mode: 0o600 }),
      done: Promise.resolve(),
    };
    this.active.set(callId, call);

    let session: CallLike;
    try {
      session = await this.deps.phone.call(order.to.slice(1)); // SDK: country code, no "+"
    } catch (err) {
      log("ERROR", "call could not be placed", { call_id: callId, error: errName(err) });
      call.failure = "dial_error";
      await this.finish(call);
      return;
    }
    call.session = session;
    let resolveDone!: () => void;
    call.done = new Promise((r) => { resolveDone = r; });

    session.on("audio", (audio: Buffer) => {
      if (!call.answered || call.disposed) return;
      call.bytes += audio.length;
      call.stream.write(audio);
    });
    session.on("non2xxResponse", (response) => {
      call.failure = `sip_${response.statusCode}`;
    });
    session.once("answered", () => {
      call.answered = true;
      call.answeredAt = this.deps.now();
      log("INFO", "call answered", { call_id: callId });
      void this.report({ call_id: callId, event: "answered" });
      void this.join(call, session, order).catch((err) =>
        log("ERROR", "joining failed", { call_id: callId, error: errName(err) }));
    });
    session.once("disposed", () => {
      call.disposed = true;
      void this.finish(call).finally(resolveDone);
    });

    call.timers.push(setTimeout(() => {
      if (!call.answered && !call.disposed) {
        call.failure = "no_answer";
        void session.cancel().catch(() => undefined);
      }
    }, this.deps.ringTimeoutSeconds * 1000).unref());
    call.timers.push(setTimeout(() => {
      if (!call.disposed) {
        log("INFO", "time limit reached; hanging up", { call_id: callId });
        void session.hangup().catch(() => undefined);
      }
    }, order.timeLimitSeconds * 1000).unref());
    log("INFO", "call placed", { call_id: callId, time_limit_seconds: order.timeLimitSeconds });
  }

  /** PIN entry, then the recording announcement; afterwards the bot stays silent. */
  private async join(call: ActiveCall, session: CallLike, order: DialOrder): Promise<void> {
    for (const step of dtmfPlan(order.sendDigits)) {
      if (call.disposed) return;
      if ("digit" in step) session.sendDTMF(step.digit);
      else await this.deps.sleep(step.waitMs);
    }
    await this.deps.sleep(order.announceDelaySeconds * 1000);
    if (call.disposed || !order.announcement.trim()) return;
    const audio = await this.deps.synthesize(order.announcement);
    if (!call.disposed) session.streamAudio(audio);
  }

  hangup(order: HangupOrder): void {
    const call = this.active.get(order.callId);
    if (!call?.session || call.disposed) return;
    this.deps.log("INFO", "hang-up requested", { call_id: order.callId });
    const session = call.session;
    void (call.answered ? session.hangup() : session.cancel()).catch(() => undefined);
  }

  /** Hang up every call (SIGTERM) and wait for the uploads. */
  async shutdown(): Promise<void> {
    const pending = [...this.active.values()];
    for (const call of pending) {
      if (call.session && !call.disposed) {
        call.failure ??= "agent_shutdown";
        void (call.answered ? call.session.hangup() : call.session.cancel())
          .catch(() => undefined);
      }
    }
    await Promise.all(pending.map((c) => c.done));
  }

  private async finish(call: ActiveCall): Promise<void> {
    const { callId } = call;
    for (const t of call.timers) clearTimeout(t);
    await new Promise<void>((resolve) => call.stream.end(resolve));
    try {
      if (call.answered && call.bytes > 0) {
        const duration = Math.round((this.deps.now() - (call.answeredAt ?? this.deps.now())) / 1000);
        await this.report({ call_id: callId, event: "completed", duration_seconds: duration });
        const recordingId = this.deps.newRecordingId();
        const objectName = `audio/rc/${callId}/${recordingId}.wav`;
        const uri = await this.uploadWithRetry(objectName, call);
        if (uri) {
          await this.report({ call_id: callId, event: "recording", recording_id: recordingId,
                              audio_uri: uri });
        } else {
          await this.report({ call_id: callId, event: "failed", reason: "upload_failed" });
        }
      } else {
        const reason = call.failure ?? (call.answered ? "no_audio" : "not_answered");
        this.deps.log("WARNING", "call ended without audio", { call_id: callId, reason });
        await this.report({ call_id: callId, event: "failed", reason });
      }
    } finally {
      await unlink(call.filePath).catch(() => undefined);
      this.active.delete(callId);
    }
  }

  private async uploadWithRetry(objectName: string, call: ActiveCall): Promise<string | null> {
    const header = mulawWavHeader(call.bytes);
    for (let attempt = 1; attempt <= 4; attempt++) {
      try {
        return await this.deps.upload(objectName, header, call.filePath, call.bytes);
      } catch (err) {
        this.deps.log("WARNING", "audio upload failed", {
          call_id: call.callId, attempt, error: errName(err) });
        await this.deps.sleep(2000 * 2 ** attempt);
      }
    }
    return null;
  }

  /** Events are idempotent on the app side; retry with backoff, never throw. */
  private async report(event: AgentEvent): Promise<void> {
    for (let attempt = 1; attempt <= 6; attempt++) {
      try {
        await this.deps.postEvent(event);
        return;
      } catch (err) {
        this.deps.log("WARNING", "event delivery failed", {
          call_id: event.call_id, event: event.event, attempt, error: errName(err) });
        await this.deps.sleep(1000 * 2 ** attempt);
      }
    }
    this.deps.log("ERROR", "event dropped", { call_id: event.call_id, event: event.event });
  }
}

export function errName(err: unknown): string {
  return err instanceof Error ? err.name : "unknown";
}
