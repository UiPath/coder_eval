import { describe, expect, test } from "vitest";
import { percentile } from "../stats";

describe("percentile", () => {
    test.each([
        ["no values", [], 0.5, null],
        ["an odd count", [9, 1, 2], 0.5, 2],
        ["an even count", [4, 1, 3, 2], 0.5, 2.5],
        ["the maximum", [9, 1, 10], 1, 10],
        ["one value", [7], 0.9, 7],
    ])("%s", (_name, values, p, expected) => {
        expect(percentile(values, p)).toBe(expected);
    });
});
