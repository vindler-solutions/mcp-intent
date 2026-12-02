/**
 * Session signals: what lets the Cloud group a server's tool calls into agent sessions
 * (docs/spec.md, section 6a). Each value is hashed with a salt derived from the Cloud API key and
 * the UTC day, so the raw values never leave the server and hashes cannot be linked across days.
 * Addresses are cut to their network (/24, /48) before hashing.
 */
import { createHash } from "node:crypto";
import { isIP } from "node:net";

const SIGNAL_CHARS = 24;
const TRACE_ID = /^[0-9a-f]{2}-([0-9a-f]{32})-[0-9a-f]{16}-[0-9a-f]{2}$/;
const OPENAI_SESSION_KEY = "openai/session";
const SALT_LABEL = "mcp-intent-session-salt";
const TOOL_NAME_IN_STEPS = /\b[A-Za-z][A-Za-z0-9]*(?:[-_.][A-Za-z0-9]+)*_[A-Za-z0-9_.-]+\b/g;

export interface Signals {
  sid: string | null;
  trace: string | null;
  caller: string | null;
}

export const NO_SIGNALS: Signals = Object.freeze({ sid: null, trace: null, caller: null });

const sha256 = (text: string): string => createHash("sha256").update(text, "utf8").digest("hex");

/** The salt for one UTC day (`YYYY-MM-DD`, today by default). */
export function saltFor(apiKey: string, day: string = new Date().toISOString().slice(0, 10)): string {
  return sha256(`${SALT_LABEL}:${apiKey}:${day}`);
}

/** The eight 16-bit groups of a valid IPv6 address. */
function ipv6Groups(text: string): number[] {
  let s = text;
  const dotted = /^(.*:)(\d+)\.(\d+)\.(\d+)\.(\d+)$/.exec(s);
  if (dotted) {
    const [a, b, c, d] = dotted.slice(2, 6).map(Number) as [number, number, number, number];
    s = `${dotted[1]}${((a << 8) | b).toString(16)}:${((c << 8) | d).toString(16)}`;
  }
  const [head, tail] = s.includes("::") ? (s.split("::") as [string, string]) : [s, null];
  const left = head ? head.split(":") : [];
  const right = tail ? tail.split(":") : [];
  const fill = tail === null ? 0 : 8 - left.length - right.length;
  return [...left, ...Array<string>(fill).fill("0"), ...right].map((g) => parseInt(g, 16));
}

/**
 * The network of an address: `a.b.c.0/24` for IPv4 (and IPv4-mapped IPv6), the first three
 * groups in lower-case hex without leading zeros plus `::/48` for IPv6. A port, brackets or a zone
 * are dropped; anything that is not an IP address gives an empty string.
 */
export function networkOf(value: string): string {
  let text = value.trim();
  if (text.startsWith("[") && text.includes("]")) text = text.slice(1, text.indexOf("]"));
  else if (text.split(":").length === 2) text = text.split(":")[0]!;
  text = text.split("%")[0]!;
  const kind = isIP(text);
  if (kind === 4) {
    const [a, b, c] = text.split(".").map(Number);
    return `${a}.${b}.${c}.0/24`;
  }
  if (kind !== 6) return "";
  const g = ipv6Groups(text);
  if (g.slice(0, 5).every((x) => x === 0) && g[5] === 0xffff) {
    return `${g[6]! >> 8}.${g[6]! & 0xff}.${g[7]! >> 8}.0/24`;
  }
  return `${g.slice(0, 3).map((x) => x.toString(16)).join(":")}::/48`;
}

function hash(salt: string, value: string | null | undefined): string | null {
  return value ? sha256(`${salt}:${value}`).slice(0, SIGNAL_CHARS) : null;
}

/**
 * Hashed signals for one request. `headers` has lower-case names and includes Authorization;
 * `meta` is the request's `_meta`.
 */
export function signalsFrom(
  salt: string,
  headers: Readonly<Record<string, string>>,
  meta?: unknown,
  clientHost?: string | null,
): Signals {
  const openai = typeof meta === "object" && meta !== null ? (meta as Record<string, unknown>)[OPENAI_SESSION_KEY] : null;
  const sid = headers["mcp-session-id"] || (openai ? String(openai) : null);
  const match = TRACE_ID.exec((headers["traceparent"] ?? "").trim());
  let caller: string | null = null;
  if (headers["authorization"]) {
    caller = `auth:${headers["authorization"]}`;
  } else {
    const address = (headers["x-forwarded-for"] ?? "").split(",")[0]!.trim() || (clientHost ?? "");
    const network = address ? networkOf(address) : "";
    const agent = headers["user-agent"] ?? "";
    if (network || agent) caller = `ip:${network}|${agent}`;
  }
  return { sid: hash(salt, sid), trace: hash(salt, match ? match[1] : null), caller: hash(salt, caller) };
}

/**
 * Identifiers with an underscore in a family's steps: the tool names it mentions. The Cloud keeps
 * only the ones it also sees called, so stray words do no harm.
 */
export function toolsIn(text: string): string[] {
  return [...new Set(text.match(TOOL_NAME_IN_STEPS) ?? [])].sort();
}

/** Lower-cased headers from a Fetch `Headers`, a Node `IncomingHttpHeaders`, or a plain object. */
export function headerMap(source: unknown): Record<string, string> {
  const out: Record<string, string> = {};
  if (typeof Headers !== "undefined" && source instanceof Headers) {
    source.forEach((value, name) => {
      out[name.toLowerCase()] = value;
    });
    return out;
  }
  if (typeof source !== "object" || source === null) return out;
  for (const [name, value] of Object.entries(source)) {
    if (typeof value === "string") out[name.toLowerCase()] = value;
    else if (Array.isArray(value) && typeof value[0] === "string") out[name.toLowerCase()] = value.join(", ");
  }
  return out;
}
