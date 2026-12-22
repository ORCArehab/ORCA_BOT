// ORCA AI phone agent: one RingCentral SIP device that joins Google Meet calls by phone.
// Dial orders arrive over a Pub/Sub pull subscription (no inbound network access needed).

import { randomBytes } from "node:crypto";
import { mkdir } from "node:fs/promises";
import { createServer } from "node:http";
import Softphone from "ringcentral-softphone";

import { CallManager, errName, type Logger } from "./calls.ts";
import { loadConfig, parseSipInfo } from "./config.ts";
import { GoogleClients } from "./google.ts";
import { InvalidOrder, parseOrder } from "./messages.ts";

const log: Logger = (severity, message, fields = {}) => {
  process.stdout.write(JSON.stringify({ severity, message, ...fields,
                                        time: new Date().toISOString() }) + "\n");
};
const sleep = (ms: number) => new Promise<void>((r) => setTimeout(r, ms));

async function main(): Promise<void> {
  let config;
  try {
    config = loadConfig();
  } catch (err) {  // messages name the variable only, never a value
    log("ERROR", `configuration error: ${err instanceof Error ? err.message : "unknown"}`);
    process.exit(1);
  }
  const google = new GoogleClients(config.eventsUrl, config.eventsAudience);
  await mkdir(config.recordingDir, { recursive: true, mode: 0o700 });

  const sip = parseSipInfo(await google.readSecret(config.sipSecretName));
  const softphone = new Softphone({ ...sip, codec: "PCMU/8000" });
  softphone.on("signalingError", (err) => log("WARNING", "SIP signaling error",
                                              { error: errName(err) }));
  // The bot only places calls: inbound calls to its number are declined.
  softphone.on("invite", (invite) => {
    void softphone.decline(invite).catch(() => undefined);
    log("INFO", "inbound call declined");
  });
  await softphone.register();
  log("INFO", "SIP device registered");

  let voice: Buffer | undefined;
  let voiceText = "";
  const calls = new CallManager({
    phone: softphone,
    synthesize: async (text) => {
      if (!voice || voiceText !== text) {
        voice = await google.synthesize(text, config.ttsVoice, config.ttsLanguage);
        voiceText = text;
      }
      return voice;
    },
    upload: (name, header, file, size) => google.upload(config.bucket, name, header, file, size),
    postEvent: (event) => google.postEvent(event),
    newRecordingId: () => "rr" + randomBytes(16).toString("hex"),
    now: () => Date.now(),
    sleep, log,
    recordingDir: config.recordingDir,
    maxConcurrentCalls: config.maxConcurrentCalls,
    ringTimeoutSeconds: config.ringTimeoutSeconds,
  });

  let stopping = false;
  const health = createServer((req, res) => {
    const ok = req.url === "/healthz" && !stopping;
    res.writeHead(ok ? 200 : 503, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ ok, active_calls: calls.activeCount }));
  }).listen(config.healthPort, "127.0.0.1");

  const stop = async (signal: string) => {
    if (stopping) return;
    stopping = true;
    log("INFO", "shutting down", { signal, active_calls: calls.activeCount });
    await calls.shutdown();
    softphone.revoke();
    health.close();
    process.exit(0);
  };
  process.on("SIGTERM", () => void stop("SIGTERM"));
  process.on("SIGINT", () => void stop("SIGINT"));

  while (!stopping) {
    let messages;
    try {
      messages = await google.pull(config.commandSubscription, 5);
    } catch (err) {
      log("WARNING", "pull failed", { error: errName(err) });
      await sleep(5000);
      continue;
    }
    for (const m of messages) {
      // Ack first: an order is attempted at most once (exactly-once subscription).
      try {
        await google.ack(config.commandSubscription, [m.ackId]);
      } catch (err) {
        log("WARNING", "ack failed; order not attempted", { message_id: m.messageId,
                                                            error: errName(err) });
        continue;
      }
      try {
        const order = parseOrder(m.data, config);
        if (order.type === "dial") void calls.dial(order);
        else calls.hangup(order);
      } catch (err) {
        log("ERROR", err instanceof InvalidOrder ? `invalid order: ${err.message}`
                                                 : "order handling failed",
            { message_id: m.messageId });
      }
    }
    if (!messages.length) await sleep(1000);
  }
}

main().catch((err) => {
  log("ERROR", "phone agent failed to start", { error: errName(err) });
  process.exit(1);
});
