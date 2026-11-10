import { readdirSync, readFileSync } from "node:fs";
import * as path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(HERE, "../..");
const ROOTS = ["frontend/src", "backend/app", "backend/tests", "scripts"];
const EXTENSIONS = new Set([".ts", ".tsx", ".css", ".py", ".ps1", ".bat", ".md"]);
const MOJIBAKE = /[\u00C3\u00C2]|[\u00E2][\u0080-\u00BF]|[\u00F0][\u009F]/;

function listFiles(dir: string, files: string[] = []): string[] {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    if (entry.name === "node_modules" || entry.name === "dist") {
      continue;
    }
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      listFiles(full, files);
    } else if (entry.isFile() && EXTENSIONS.has(path.extname(entry.name).toLowerCase())) {
      files.push(full);
    }
  }
  return files;
}

describe("source encoding", () => {
  it("contains no cp1252-mojibake markers", () => {
    const hits: string[] = [];
    for (const root of ROOTS) {
      for (const file of listFiles(path.join(REPO_ROOT, root))) {
        const lines = readFileSync(file, "utf8").split(/\r?\n/);
        lines.forEach((line, index) => {
          if (MOJIBAKE.test(line)) {
            hits.push(`${path.relative(REPO_ROOT, file)}:${index + 1}: ${line.trim()}`);
          }
        });
      }
    }
    expect(hits).toEqual([]);
  });
});
