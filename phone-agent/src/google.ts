// Google Cloud REST calls with the VM's service account (metadata server / ADC).
// Response bodies are never logged.

import { createReadStream } from "node:fs";
import { Readable } from "node:stream";
import { GoogleAuth, type IdTokenClient } from "google-auth-library";

import type { AgentEvent } from "./calls.ts";
import { wavData } from "./wav.ts";

const SCOPE = "https://www.googleapis.com/auth/cloud-platform";

export type PulledMessage = { ackId: string; data: string; messageId: string };

export class GoogleClients {
  private readonly auth = new GoogleAuth({ scopes: [SCOPE] });
  private idClient?: IdTokenClient;
  private readonly eventsUrl: string;
  private readonly audience: string;

  constructor(eventsUrl: string, audience: string) {
    this.eventsUrl = eventsUrl;
    this.audience = audience;
  }

  private async request<T>(opts: { url: string; method: "GET" | "POST"; data?: unknown;
                                   params?: Record<string, string>; timeout?: number;
                                   headers?: Record<string, string> }): Promise<T> {
    const client = await this.auth.getClient();
    const res = await client.request<T>({ timeout: 30_000, ...opts });
    return res.data;
  }

  async readSecret(name: string): Promise<string> {
    const r = await this.request<{ payload?: { data?: string } }>({
      url: `https://secretmanager.googleapis.com/v1/${name}:access`, method: "GET" });
    if (!r.payload?.data) throw new Error("secret has no payload");
    return Buffer.from(r.payload.data, "base64").toString("utf8");
  }

  async pull(subscription: string, maxMessages: number): Promise<PulledMessage[]> {
    const r = await this.request<{ receivedMessages?: Array<{ ackId: string;
      message: { data?: string; messageId: string } }> }>({
      url: `https://pubsub.googleapis.com/v1/${subscription}:pull`, method: "POST",
      data: { maxMessages }, timeout: 60_000 });
    return (r.receivedMessages ?? []).map((m) => ({
      ackId: m.ackId, data: m.message.data ?? "", messageId: m.message.messageId }));
  }

  /** Exactly-once subscription: a successful response means the message will not return. */
  async ack(subscription: string, ackIds: string[]): Promise<void> {
    await this.request({ url: `https://pubsub.googleapis.com/v1/${subscription}:acknowledge`,
                         method: "POST", data: { ackIds } });
  }

  /** Text -> raw 8 kHz mu-law (Cloud Text-to-Speech returns it in a WAV container). */
  async synthesize(text: string, voice: string, languageCode: string): Promise<Buffer> {
    const r = await this.request<{ audioContent?: string }>({
      url: "https://texttospeech.googleapis.com/v1/text:synthesize", method: "POST",
      data: { input: { text }, voice: { languageCode, name: voice },
              audioConfig: { audioEncoding: "MULAW", sampleRateHertz: 8000 } } });
    if (!r.audioContent) throw new Error("Text-to-Speech returned no audio");
    return wavData(Buffer.from(r.audioContent, "base64"));
  }

  /** Simple media upload; ifGenerationMatch=0 never overwrites an existing object. */
  async upload(bucket: string, objectName: string, header: Buffer, filePath: string,
               size: number): Promise<string> {
    async function* body(): AsyncGenerator<Buffer> {
      yield header;
      for await (const chunk of createReadStream(filePath)) yield chunk as Buffer;
    }
    await this.request({
      url: `https://storage.googleapis.com/upload/storage/v1/b/${bucket}/o`, method: "POST",
      params: { uploadType: "media", name: objectName, ifGenerationMatch: "0" },
      headers: { "Content-Type": "audio/wav", "Content-Length": String(header.length + size) },
      data: Readable.from(body()), timeout: 15 * 60_000 });
    return `gs://${bucket}/${objectName}`;
  }

  /** POST to the app with a Google-signed ID token for this service account. */
  async postEvent(event: AgentEvent): Promise<void> {
    this.idClient ??= await this.auth.getIdTokenClient(this.audience);
    await this.idClient.request({ url: this.eventsUrl, method: "POST", data: event,
                                  timeout: 30_000 });
  }
}
