import { readFile } from "node:fs/promises";
import { build } from "esbuild";
import { Miniflare } from "miniflare";
import { calculateTournamentStrength } from "./tournament-strength.mjs";

const cases = JSON.parse(await readFile(process.argv[2], "utf8"));
const bundled = await build({ bundle: true, format: "esm", platform: "browser", write: false,
    stdin: { resolveDir: import.meta.dirname, contents: `
        import { calculateTournamentStrength } from './tournament-strength.mjs';
        export default { async fetch(request) {
            return Response.json(calculateTournamentStrength(await request.json()));
        } };`,
    },
});
const worker = new Miniflare({ modules: true, script: bundled.outputFiles[0].text, compatibilityDate: "2026-07-30" });
const results = [];
try {
    for (const { key, input } of cases) {
        const request = () => worker.dispatchFetch("https://tournament-strength.test/", {
            method: "POST", body: JSON.stringify(input), headers: { "Content-Type": "application/json" },
        });
        const first = await request(), second = await request();
        if (!first.ok || !second.ok) throw new Error(`Local Worker request failed for ${key}.`);
        const text = await first.text();
        if (text !== await second.text()) throw new Error(`Repeated evaluation changed the result for ${key}.`);
        results.push({ key, result: JSON.parse(text) });
    }
} finally {
    await worker.dispose();
}

// Measure warm calculation CPU locally. Cloudflare's deployed CPU meter is separate.
const completeKeys = new Set(results.filter(item => item.result.status === "complete").map(item => item.key));
const largest = cases.filter(item => completeKeys.has(item.key)).reduce((best, item) =>
    !best || item.input.officialRoster.length > best.input.officialRoster.length ? item : best, null);
let localCpuMs = null;
if (largest) {
    for (let run = 0; run < 10; run++) calculateTournamentStrength(largest.input);
    const start = process.cpuUsage();
    const count = 100;
    for (let run = 0; run < count; run++) calculateTournamentStrength(largest.input);
    const used = process.cpuUsage(start);
    localCpuMs = (used.user + used.system) / count / 1000;
}
process.stdout.write(JSON.stringify({ results, localCpuMs }));
