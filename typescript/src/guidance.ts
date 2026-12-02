/**
 * The guidance an entry tool hands out: task families with their steps, and tagged rules.
 * Same file format as the Python package (docs/spec.md, section 4).
 */
import { readFileSync } from "node:fs";
import { parse } from "yaml";
import { z } from "zod";

export const DEFAULT_FALLBACK =
  "Read the relevant records before changing anything, make the change with the matching tool, " +
  "and confirm the result before you finish.";
const RULES_HEADING = "Rules that apply:";

export class GuidanceError extends Error {
  override name = "GuidanceError";
}

export interface Family {
  readonly name: string;
  readonly when: string;
  readonly steps: string;
  readonly keywords: readonly string[];
}

export interface Rule {
  readonly text: string;
  readonly families: readonly string[];
}

const nonEmpty = z.union([z.string(), z.number()]).transform(String).pipe(z.string().min(1));

const FamilySchema = z.object({
  when: nonEmpty,
  steps: nonEmpty,
  keywords: z.array(z.union([z.string(), z.number()]).transform(String)).nullish(),
});

const RuleSchema = z.object({
  text: nonEmpty,
  families: z.array(z.union([z.string(), z.number()]).transform(String)).min(1),
});

const GuidanceSchema = z.object({
  families: z.record(z.string(), z.unknown()),
  rules: z.array(z.unknown()).nullish(),
  fallback: z.string().nullish(),
});

export class Guidance {
  readonly families: ReadonlyMap<string, Family>;
  readonly rules: readonly Rule[];
  readonly fallback: string;
  private readonly byFamily: ReadonlyMap<string, readonly string[]>;

  constructor(families: Iterable<Family>, rules: readonly Rule[] = [], fallback = DEFAULT_FALLBACK) {
    this.families = new Map([...families].map((f) => [f.name, f]));
    this.rules = rules;
    this.fallback = fallback;
    if (this.families.size === 0) throw new GuidanceError("guidance needs at least one family");
    for (const rule of rules) {
      const unknown = rule.families.filter((f) => !this.families.has(f));
      if (unknown.length > 0) {
        throw new GuidanceError(
          `rule tagged with unknown families ${JSON.stringify(unknown)}: ${JSON.stringify(rule.text)}`,
        );
      }
    }
    this.byFamily = new Map(
      [...this.families.keys()].map((name) => [
        name,
        rules.filter((r) => r.families.includes(name)).map((r) => r.text),
      ]),
    );
  }

  /** The answer the entry tool returns for a family (or the fallback for null). */
  /** The answer for one family, several (in order), or none (the fallback). */
  textFor(family: string | readonly string[] | null): string {
    const names = family === null ? [] : typeof family === "string" ? [family] : [...family];
    if (names.length === 0) return this.fallback.trim();
    const steps = names.map((name) => {
      const found = this.families.get(name);
      if (found === undefined) throw new GuidanceError(`unknown family ${JSON.stringify(name)}`);
      return names.length === 1 ? found.steps.trim() : `${name}:\n${found.steps.trim()}`;
    });
    const rules =
      names.length === 1
        ? [...(this.byFamily.get(names[0]!) ?? [])]
        : this.rules.filter((r) => r.families.some((f) => names.includes(f))).map((r) => r.text);
    const text = steps.join("\n\n");
    if (rules.length === 0) return text;
    return `${text}\n\n${RULES_HEADING}\n${rules.map((r) => `- ${r}`).join("\n")}`;
  }

  static fromObject(data: unknown): Guidance {
    const top = GuidanceSchema.safeParse(data);
    if (!top.success) throw new GuidanceError(`'families' must be a non-empty mapping`);
    const entries = Object.entries(top.data.families);
    if (entries.length === 0) throw new GuidanceError("'families' must be a non-empty mapping");
    const families = entries.map(([name, spec]) => {
      const parsed = FamilySchema.safeParse(spec);
      if (!parsed.success) throw new GuidanceError(`family ${JSON.stringify(name)} needs 'when' and 'steps'`);
      const keywords = (parsed.data.keywords ?? []).map((k) => k.toLowerCase());
      return { name, when: parsed.data.when, steps: parsed.data.steps, keywords };
    });
    const rules = (top.data.rules ?? []).map((item) => {
      const parsed = RuleSchema.safeParse(item);
      if (!parsed.success) throw new GuidanceError(`each rule needs 'text' and 'families': ${JSON.stringify(item)}`);
      return parsed.data;
    });
    return new Guidance(families, rules, top.data.fallback || DEFAULT_FALLBACK);
  }

  static fromYaml(path: string): Guidance {
    const data: unknown = parse(readFileSync(path, "utf8"));
    if (data === null || typeof data !== "object" || Array.isArray(data)) {
      throw new GuidanceError(`${path}: expected a mapping at the top level`);
    }
    return Guidance.fromObject(data);
  }
}
