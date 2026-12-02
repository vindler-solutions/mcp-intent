/**
 * Routers pick the guidance family, or the families in the order the task asks for them, for an
 * agent's stated task. Any object with `route(task, guidance)` works.
 */
import type { Guidance } from "./guidance.js";

/** Most families one stated task is routed to. */
export const MAX_FAMILIES = 3;

export interface Router {
  route(task: string, guidance: Guidance): Promise<string | readonly string[] | null>;
}

/** Known family names in a model's comma-separated answer: first mention kept, at most MAX_FAMILIES. */
export function parseFamilies(answer: string, names: ReadonlySet<string> | ReadonlyMap<string, unknown>): string[] {
  const picked: string[] = [];
  for (const part of answer.toLowerCase().replaceAll("\n", ",").split(",")) {
    const name = part.trim().replace(/^[.:'"`]+|[.:'"`]+$/g, "");
    if (names.has(name) && !picked.includes(name)) picked.push(name);
  }
  return picked.slice(0, MAX_FAMILIES);
}

const WORD = /[a-z0-9]+/g;
// Same list as the Python package; the shared routing cases depend on it.
const STOPWORDS = new Set([
  "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "has", "have", "i", "in", "is",
  "it", "its", "of", "on", "or", "our", "please", "the", "their", "them", "they", "this", "to",
  "was", "we", "were", "with", "you", "your",
]);
const KEYWORD_WEIGHT = 3; // a configured keyword counts for more than a word shared with `when`

function words(text: string): Set<string> {
  return new Set((text.toLowerCase().match(WORD) ?? []).filter((w) => !STOPWORDS.has(w)));
}

/**
 * Scores each family by its configured keywords (phrases found in the task text) and by the words
 * the task shares with the family's name and `when`, each weighted by how few families use it.
 * Returns null when nothing scores, so the caller falls back.
 */
export class KeywordRouter implements Router {
  async route(task: string, guidance: Guidance): Promise<string | null> {
    const text = task.toLowerCase();
    const taskWords = words(task);
    const vocab = new Map<string, Set<string>>();
    for (const [name, f] of guidance.families) {
      vocab.set(name, new Set([...words(f.when), ...words(name.replaceAll("_", " "))]));
    }
    const count = new Map<string, number>();
    for (const ws of vocab.values()) for (const w of ws) count.set(w, (count.get(w) ?? 0) + 1);
    const n = vocab.size;
    let best: string | null = null;
    let bestScore = 0;
    for (const [name, family] of guidance.families) {
      let score = KEYWORD_WEIGHT * family.keywords.filter((k) => text.includes(k)).length;
      for (const w of taskWords) {
        if (vocab.get(name)?.has(w)) score += Math.log((n + 1) / (count.get(w) ?? 1));
      }
      if (score > bestScore) {
        best = name;
        bestScore = score;
      }
    }
    return best;
  }
}
