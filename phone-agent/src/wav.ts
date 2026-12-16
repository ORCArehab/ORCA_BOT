// WAV helpers. Calls are recorded as 8 kHz mono G.711 mu-law (the SDK's "PCMU/8000" codec
// delivers mu-law bytes as-is), which Speech-to-Text v2 accepts in a WAV container.

export const SAMPLE_RATE = 8000;
const FORMAT_MULAW = 7;

/** 44-byte RIFF header for `dataBytes` of 8 kHz mono mu-law audio. */
export function mulawWavHeader(dataBytes: number): Buffer {
  const h = Buffer.alloc(44);
  h.write("RIFF", 0, "ascii");
  h.writeUInt32LE(36 + dataBytes, 4);
  h.write("WAVE", 8, "ascii");
  h.write("fmt ", 12, "ascii");
  h.writeUInt32LE(16, 16);
  h.writeUInt16LE(FORMAT_MULAW, 20);
  h.writeUInt16LE(1, 22); // mono
  h.writeUInt32LE(SAMPLE_RATE, 24);
  h.writeUInt32LE(SAMPLE_RATE, 28); // byte rate: 1 byte per sample
  h.writeUInt16LE(1, 32); // block align
  h.writeUInt16LE(8, 34); // bits per sample
  h.write("data", 36, "ascii");
  h.writeUInt32LE(dataBytes, 40);
  return h;
}

/** Return the payload of a WAV file's "data" chunk (e.g. Text-to-Speech MULAW output). */
export function wavData(wav: Buffer): Buffer {
  if (wav.length < 12 || wav.toString("ascii", 0, 4) !== "RIFF"
      || wav.toString("ascii", 8, 12) !== "WAVE") {
    return wav; // already raw audio
  }
  let offset = 12;
  while (offset + 8 <= wav.length) {
    const id = wav.toString("ascii", offset, offset + 4);
    const size = wav.readUInt32LE(offset + 4);
    if (id === "data") return wav.subarray(offset + 8, Math.min(wav.length, offset + 8 + size));
    offset += 8 + size + (size % 2);
  }
  throw new Error("WAV has no data chunk");
}
