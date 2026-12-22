// Dial orders published by the ORCA AI app (app/integrations/telephony/ringcentral.py).
// Every field is validated here: a malformed or stale order is never dialed.
// The number, DTMF digits (PIN) and announcement are never logged.

export const CALL_ID_RE = /^rc[0-9a-f]{32}$/;
const E164_RE = /^\+[1-9]\d{6,15}$/;
const DIGITS_RE = /^[0-9*#w]{1,64}$/;

export type DialOrder = {
  readonly type: "dial";
  readonly callId: string;
  readonly to: string;
  readonly sendDigits: string;
  readonly announcement: string;
  readonly announceDelaySeconds: number;
  readonly timeLimitSeconds: number;
  readonly notAfter: Date;
};

export type HangupOrder = {
  readonly type: "hangup";
  readonly callId: string;
  readonly notAfter: Date;
};

export type Order = DialOrder | HangupOrder;

export type OrderLimits = {
  readonly allowedPrefixes: readonly string[];
  readonly maxCallSeconds: number;
};

export class InvalidOrder extends Error {}

function int(value: unknown, min: number, max: number, field: string): number {
  if (typeof value !== "number" || !Number.isInteger(value) || value < min || value > max) {
    throw new InvalidOrder(`${field} out of range`);
  }
  return value;
}

function deadline(value: unknown): Date {
  if (typeof value !== "string" || !/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$/.test(value)) {
    throw new InvalidOrder("not_after is not an RFC 3339 UTC time");
  }
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) throw new InvalidOrder("not_after is invalid");
  return d;
}

/** Parse a Pub/Sub message body (base64 JSON) into a validated order. */
export function parseOrder(dataBase64: string, limits: OrderLimits): Order {
  let raw: unknown;
  try {
    raw = JSON.parse(Buffer.from(dataBase64, "base64").toString("utf8"));
  } catch {
    throw new InvalidOrder("message is not JSON");
  }
  if (typeof raw !== "object" || raw === null) throw new InvalidOrder("message is not an object");
  const m = raw as Record<string, unknown>;
  if (m.v !== 1) throw new InvalidOrder("unsupported schema version");
  const callId = m.call_id;
  if (typeof callId !== "string" || !CALL_ID_RE.test(callId)) {
    throw new InvalidOrder("invalid call_id");
  }
  const notAfter = deadline(m.not_after);
  if (m.type === "hangup") return { type: "hangup", callId, notAfter };
  if (m.type !== "dial") throw new InvalidOrder("unknown order type");

  const to = m.to;
  if (typeof to !== "string" || !E164_RE.test(to)) throw new InvalidOrder("to is not E.164");
  if (!limits.allowedPrefixes.some((p) => to.startsWith(p))) {
    throw new InvalidOrder("destination prefix not allowed");
  }
  const sendDigits = m.send_digits;
  if (typeof sendDigits !== "string" || !DIGITS_RE.test(sendDigits)) {
    throw new InvalidOrder("send_digits must be DTMF characters or w");
  }
  const announcement = m.announcement;
  if (typeof announcement !== "string" || announcement.length > 1000) {
    throw new InvalidOrder("announcement must be a string of at most 1000 characters");
  }
  return {
    type: "dial", callId, to, sendDigits, announcement, notAfter,
    announceDelaySeconds: int(m.announce_delay_seconds, 0, 120, "announce_delay_seconds"),
    timeLimitSeconds: int(m.time_limit_seconds, 60, limits.maxCallSeconds, "time_limit_seconds"),
  };
}
