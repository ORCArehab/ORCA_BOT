// Environment configuration. Secrets are never in the environment: the SIP credentials are
// read from Secret Manager (SIP_SECRET_NAME) with the VM's service account.

export type Config = {
  readonly commandSubscription: string;
  readonly eventsUrl: string;
  readonly eventsAudience: string;
  readonly bucket: string;
  readonly sipSecretName: string;
  readonly ttsVoice: string;
  readonly ttsLanguage: string;
  readonly allowedPrefixes: readonly string[];
  readonly maxCallSeconds: number;
  readonly maxConcurrentCalls: number;
  readonly ringTimeoutSeconds: number;
  readonly recordingDir: string;
  readonly healthPort: number;
};

function required(env: NodeJS.ProcessEnv, name: string, re: RegExp): string {
  const value = env[name]?.trim() ?? "";
  if (!re.test(value)) throw new Error(`${name} is missing or invalid`);
  return value;
}

function num(env: NodeJS.ProcessEnv, name: string, fallback: number, min: number,
             max: number): number {
  const raw = env[name];
  const value = raw === undefined || raw === "" ? fallback : Number(raw);
  if (!Number.isInteger(value) || value < min || value > max) {
    throw new Error(`${name} must be an integer in ${min}..${max}`);
  }
  return value;
}

export function loadConfig(env: NodeJS.ProcessEnv = process.env): Config {
  const prefixes = (env.ALLOWED_PREFIXES ?? "+1").split(",").map((p) => p.trim()).filter(Boolean);
  if (!prefixes.length || !prefixes.every((p) => /^\+\d{1,6}$/.test(p))) {
    throw new Error("ALLOWED_PREFIXES must be like +1 or +1,+44");
  }
  const eventsUrl = required(env, "EVENTS_URL", /^https:\/\/[^\s]+\/webhooks\/ringcentral\/events$/);
  return {
    commandSubscription: required(env, "COMMAND_SUBSCRIPTION",
                                  /^projects\/[a-z][a-z0-9-]{4,28}[a-z0-9]\/subscriptions\/[\w.~+%-]{3,255}$/),
    eventsUrl,
    eventsAudience: required(env, "EVENTS_AUDIENCE", /^https?:\/\/\S+$/),
    bucket: required(env, "TRANSCRIPTION_BUCKET", /^[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]$/),
    sipSecretName: required(env, "SIP_SECRET_NAME",
                            /^projects\/[^/]+\/secrets\/[\w-]+\/versions\/(latest|\d+)$/),
    ttsVoice: env.TTS_VOICE?.trim() || "en-US-Neural2-F",
    ttsLanguage: env.TTS_LANGUAGE?.trim() || "en-US",
    allowedPrefixes: prefixes,
    maxCallSeconds: num(env, "MAX_CALL_SECONDS", 4 * 3600, 120, 8 * 3600),
    maxConcurrentCalls: num(env, "MAX_CONCURRENT_CALLS", 2, 1, 10),
    ringTimeoutSeconds: num(env, "RING_TIMEOUT_SECONDS", 60, 15, 300),
    recordingDir: env.RECORDING_DIR?.trim() || "/var/lib/orca-phone/calls",
    healthPort: num(env, "HEALTH_PORT", 8080, 1, 65535),
  };
}

export type SipInfo = {
  domain: string;
  outboundProxy: string;
  username: string;
  password: string;
  authorizationId: string;
};

/** Secret JSON: {"domain","outboundProxy","username","password","authorizationId"}. */
export function parseSipInfo(json: string): SipInfo {
  let raw: unknown;
  try {
    raw = JSON.parse(json);
  } catch {
    throw new Error("SIP secret is not JSON");
  }
  const r = (raw ?? {}) as Record<string, unknown>;
  const fields = ["domain", "outboundProxy", "username", "password", "authorizationId"] as const;
  for (const f of fields) {
    if (typeof r[f] !== "string" || !(r[f] as string).trim()) {
      throw new Error(`SIP secret is missing "${f}"`);
    }
  }
  if (/:\d+$/.test(r.domain as string)) throw new Error("SIP domain must not include a port");
  return {
    domain: r.domain as string, outboundProxy: r.outboundProxy as string,
    username: r.username as string, password: r.password as string,
    authorizationId: r.authorizationId as string,
  };
}
