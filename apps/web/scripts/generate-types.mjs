import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { compile } from "json-schema-to-typescript";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const WEB_ROOT = path.resolve(__dirname, "..");
const SCHEMA_DIR = path.resolve(WEB_ROOT, "../../packages/contracts/schemas");
const OUT_FILE = path.resolve(WEB_ROOT, "lib/contracts.generated.ts");

async function main() {
  const files = fs
    .readdirSync(SCHEMA_DIR)
    .filter((name) => name.endsWith(".json"))
    .sort();

  const chunks = [
    "// Auto-generated from packages/contracts/schemas/*.json — do not edit.\n",
  ];
  const seenDefinitions = new Set();

  for (const file of files) {
    const raw = fs.readFileSync(path.join(SCHEMA_DIR, file), "utf8");
    const schema = JSON.parse(raw);
    const ts = await compile(schema, schema.title || file.replace(/\.json$/, ""), {
      bannerComment: "",
      additionalProperties: false,
      style: { singleQuote: false },
    });

    // Deduplicate shared $defs types (e.g. RunConfig, ToolCall, ToolResult) across files
    const lines = ts.split(/\r?\n/);
    const filtered = [];
    let skipBlock = false;
    let braceDepth = 0;

    for (const line of lines) {
      const exportMatch = line.match(/^export (?:interface|type) ([A-Za-z0-9_]+)/);
      if (!skipBlock && exportMatch) {
        const sym = exportMatch[1];
        if (seenDefinitions.has(sym)) {
          skipBlock = true;
          braceDepth =
            (line.match(/\{/g) || []).length - (line.match(/\}/g) || []).length;
          if (braceDepth <= 0 && (line.includes(";") || line.includes("}"))) {
            skipBlock = false;
          }
          continue;
        }
        seenDefinitions.add(sym);
      } else if (skipBlock) {
        braceDepth +=
          (line.match(/\{/g) || []).length - (line.match(/\}/g) || []).length;
        if (braceDepth <= 0) {
          skipBlock = false;
        }
        continue;
      }
      filtered.push(line);
    }

    chunks.push(filtered.join("\n").trim() + "\n");
  }

  fs.mkdirSync(path.dirname(OUT_FILE), { recursive: true });
  fs.writeFileSync(OUT_FILE, chunks.join("\n"), "utf8");
  console.log(`Generated ${path.relative(WEB_ROOT, OUT_FILE)} from ${files.length} schemas`);
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
