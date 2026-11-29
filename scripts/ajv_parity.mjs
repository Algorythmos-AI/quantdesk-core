// Check that ajv (the TypeScript validator, `u` flag as production uses) gives the same verdict as quantdesk-core's
// Python validator on every case in tests/parity/pattern_cases.json.
//
//   node scripts/ajv_parity.mjs <path to an installed ajv package> [cases file]
//
// Exit 0 when every case agrees; 1 and a list of disagreements otherwise.
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";

const ajvDir = process.argv[2];
const casesFile = process.argv[3] ?? new URL("../tests/parity/pattern_cases.json", import.meta.url).pathname;
if (!ajvDir) {
  console.error("usage: node scripts/ajv_parity.mjs <ajv dir> [cases file]");
  process.exit(2);
}
const require = createRequire(path.join(path.resolve(ajvDir), "package.json"));
const Ajv = require(path.resolve(ajvDir)).default;
const ajv = new Ajv({ unicodeRegExp: true, strict: true });
const { cases } = JSON.parse(readFileSync(casesFile, "utf8"));
const compiled = new Map();
const bad = [];
for (const c of cases) {
  if (!compiled.has(c.pattern)) compiled.set(c.pattern, ajv.compile({ type: "string", pattern: c.pattern }));
  const got = compiled.get(c.pattern)(c.input);
  if (got !== c.match) bad.push({ pattern: c.pattern, input: JSON.stringify(c.input), python: c.match, ajv: got });
}
for (const b of bad) console.error("disagree:", b);
console.log(`${cases.length - bad.length}/${cases.length} cases agree`);
process.exit(bad.length ? 1 : 0);
