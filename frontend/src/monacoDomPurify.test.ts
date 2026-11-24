import { expect, it } from "vitest";
import workspacePurifier from "dompurify";

import monacoPurifier from "./monacoDomPurify";

it("uses an isolated instance of the pinned sanitizer for Monaco", () => {
  expect(monacoPurifier).not.toBe(workspacePurifier);
  expect(monacoPurifier.version).toBe(workspacePurifier.version);
  expect(monacoPurifier.sanitize("<b>Monaco</b>")).toBe("<b>Monaco</b>");
});
