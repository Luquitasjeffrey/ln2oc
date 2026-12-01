import { API_URL } from "./info";

/** Same rule as app/community.py (valid_name): a DNS label, since the community is also the
 * subdomain of the Lightning Address (<address>@<community>.<domain>). */
const NAME_RE = /^(?!..--)[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?$/;
export const NAME_RULE = "minúsculas, números y guiones (no al principio ni al final), hasta 32";

export function cleanCommunity(raw: string): string {
  return raw.trim().toLowerCase();
}

export function validCommunity(name: string): boolean {
  return NAME_RE.test(name);
}

export type CommunityCheck = "ok" | "unknown" | "unverified";

/** Asks the service whether the community exists, the way a wallet would find out: the
 * LNURL-pay metadata of this (already valid) address with ?community=. The answer is 400
 * "Unknown community" if it does not exist. Anything else unexpected: unverified. */
export async function checkCommunity(addr: string, name: string): Promise<CommunityCheck> {
  try {
    const r = await fetch(`${API_URL}/.well-known/lnurlp/${addr}?community=${name}`, {
      headers: { Accept: "application/json" },
    });
    const body = await r.json().catch(() => null);
    if (r.ok && body?.tag === "payRequest") return "ok";
    if (r.status === 400 && String(body?.reason ?? "").startsWith("Unknown community")) return "unknown";
    return "unverified";
  } catch {
    return "unverified";
  }
}
