import assert from "node:assert/strict";
import { test } from "node:test";

import { loadConfig, parseSipInfo } from "../src/config.ts";
import { dtmfPlan } from "../src/dtmf.ts";
import { InvalidOrder, parseOrder } from "../src/messages.ts";
import { mulawWavHeader, wavData } from "../src/wav.ts";

const LIMITS = { allowedPrefixes: ["+1"], maxCallSeconds: 14400 };
const CALL_ID = "rc" + "a".repeat(32);
const enc = (o: unknown) => Buffer.from(JSON.stringify(o)).toString("base64");
const dial = (over: Record<string, unknown> = {}) => enc({
  v: 1, type: "dial", call_id: CALL_ID, to: "+16505550199", send_digits: "ww123#",
  announcement: "Hello.", announce_delay_seconds: 8, time_limit_seconds: 3600,
  not_after: "2026-12-16T18:05:00Z", ...over });

test("parses a valid dial order", () => {
  const o = parseOrder(dial(), LIMITS);
  assert.equal(o.type, "dial");
  if (o.type !== "dial") return;
  assert.equal(o.to, "+16505550199");
  assert.equal(o.timeLimitSeconds, 3600);
  assert.equal(o.notAfter.toISOString(), "2026-12-16T18:05:00.000Z");
});

test("rejects unsafe or malformed dial orders", () => {
  const bad: Array<Record<string, unknown>> = [
    { v: 2 }, { call_id: "CA" + "a".repeat(32) }, { to: "+447700900123" }, { to: "6505550199" },
    { send_digits: "123#;rm" }, { time_limit_seconds: 99999 }, { time_limit_seconds: 1.5 },
    { not_after: "tomorrow" }, { announcement: "x".repeat(1001) }, { type: "transfer" },
  ];
  for (const over of bad) assert.throws(() => parseOrder(dial(over), LIMITS), InvalidOrder);
  assert.throws(() => parseOrder("not base64 json", LIMITS), InvalidOrder);
});

test("parses hang-up orders", () => {
  const o = parseOrder(enc({ v: 1, type: "hangup", call_id: CALL_ID,
                             not_after: "2026-12-16T18:05:00Z" }), LIMITS);
  assert.deepEqual(o.type, "hangup");
});

test("DTMF plan waits for w and spaces digits", () => {
  assert.deepEqual(dtmfPlan("w1#"), [{ waitMs: 500 }, { digit: "1" }, { waitMs: 250 },
                                     { digit: "#" }, { waitMs: 250 }]);
  assert.throws(() => dtmfPlan("12a"));
});

test("WAV header describes 8 kHz mono mu-law and round-trips through wavData", () => {
  const data = Buffer.from([1, 2, 3, 4, 5]);
  const wav = Buffer.concat([mulawWavHeader(data.length), data]);
  assert.equal(wav.readUInt16LE(20), 7);
  assert.equal(wav.readUInt32LE(24), 8000);
  assert.equal(wav.readUInt32LE(40), 5);
  assert.deepEqual(wavData(wav), data);
  assert.deepEqual(wavData(data), data);
});

test("config requires the essentials and validates them", () => {
  const env = {
    COMMAND_SUBSCRIPTION: "projects/orca-ai-staging/subscriptions/orca-phone-agent",
    EVENTS_URL: "https://orca.example.test/webhooks/ringcentral/events",
    EVENTS_AUDIENCE: "https://orca.example.test",
    TRANSCRIPTION_BUCKET: "orca-ai-stg-transcripts-123",
    SIP_SECRET_NAME: "projects/orca-ai-staging/secrets/orca-ai-stg-ringcentral-sip/versions/latest",
  };
  const c = loadConfig(env);
  assert.deepEqual(c.allowedPrefixes, ["+1"]);
  assert.equal(c.maxConcurrentCalls, 2);
  assert.throws(() => loadConfig({ ...env, EVENTS_URL: "http://insecure/webhooks/ringcentral/events" }));
  assert.throws(() => loadConfig({ ...env, ALLOWED_PREFIXES: "1" }));
});

test("SIP secret must be complete and the domain portless", () => {
  const ok = { domain: "sip.ringcentral.com", outboundProxy: "sip20.ringcentral.com:5096",
               username: "u", password: "p", authorizationId: "a" };
  assert.equal(parseSipInfo(JSON.stringify(ok)).domain, "sip.ringcentral.com");
  assert.throws(() => parseSipInfo(JSON.stringify({ ...ok, password: "" })));
  assert.throws(() => parseSipInfo(JSON.stringify({ ...ok, domain: "sip.ringcentral.com:5060" })));
});
