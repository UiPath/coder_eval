import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, test } from "vitest";
import { nothingMeasured, unmeasuredVariants } from "../status";

// Parity guard: the pages must call a variant or a run unmeasured exactly when the
// roll-ups do, or they show a 0% where run.json has a null rate. Neither side owns
// the answers: fixtures/unmeasured_cases.json does, and
// tests/unit/pipeline/test_unmeasured_parity.py replays the same file.

const here = dirname(fileURLToPath(import.meta.url));
const fixture = resolve(here, "../../../fixtures/unmeasured_cases.json");

const { cases }: {
    cases: {
        name: string;
        rows: { variant_id: string; status: string; has_grade: boolean }[];
        unmeasured_variants: string[];
        unmeasured_run: boolean;
    }[];
} = JSON.parse(readFileSync(fixture, "utf8"));

describe("the unmeasured rule matches the shared cases", () => {
    test("the cases are there (a silently emptied file must not pass)", () => {
        expect(cases.length).toBeGreaterThan(10);
    });

    test.each(cases)("$name", (c) => {
        const rows = c.rows.map((r) => ({
            variantId: r.variant_id,
            status: r.status,
            hasGrade: r.has_grade,
        }));
        expect([...unmeasuredVariants(rows)]).toEqual(c.unmeasured_variants);
        expect(nothingMeasured(rows)).toBe(c.unmeasured_run);
    });
});
