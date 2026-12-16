// "wwww123#" (Twilio-style SendDigits) -> timed DTMF steps. "w" = wait 500 ms.

export type DtmfDigit = "0" | "1" | "2" | "3" | "4" | "5" | "6" | "7" | "8" | "9" | "*" | "#";
export type DtmfStep = { readonly waitMs: number } | { readonly digit: DtmfDigit };

const DIGITS = new Set("0123456789*#");
export const WAIT_MS = 500;
export const INTER_DIGIT_MS = 250;

export function dtmfPlan(sendDigits: string): DtmfStep[] {
  const steps: DtmfStep[] = [];
  for (const ch of sendDigits) {
    if (ch === "w") steps.push({ waitMs: WAIT_MS });
    else if (DIGITS.has(ch)) steps.push({ digit: ch as DtmfDigit }, { waitMs: INTER_DIGIT_MS });
    else throw new Error("invalid DTMF character");
  }
  return steps;
}
