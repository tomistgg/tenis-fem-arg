// Refresh the offline snapshot from Tennis Australia or a downloaded copy of the same PDF.
import { readFile, rename, writeFile } from "node:fs/promises";
import manual from "../../web/manual-tournaments.json" with { type: "json" };
import { fetchQualifyingPdf, readQualifyingPdf } from "./ao-qualifying.mjs";

const key = "https://www.wtatennis.com/tournaments/901/australian-open/2027/player-list#qual";
const list = manual.entryLists[key];
const path = new URL("../../web/" + list.snapshot, import.meta.url);
const saved = { ...list, ...JSON.parse(await readFile(path, "utf8")) };
const bytes = process.argv[2] ? await readFile(process.argv[2]) : await fetchQualifyingPdf(list.source);
const { asOf, qualifying, withdrawals } = await readQualifyingPdf(bytes, saved);
const rows = records => records.map(row => "    " + JSON.stringify(row)).join(",\n");
const output = [
    "{", '  "asOf": ' + JSON.stringify(asOf) + ",",
    '  "qualifying": [', rows(qualifying), "  ],",
    '  "withdrawals": [', rows(withdrawals), "  ]", "}", "",
].join("\n");
const temp = new URL(path.href + ".tmp");
await writeFile(temp, output);
await rename(temp, path);
console.log(asOf, qualifying.length, "qualifiers,", withdrawals.length, "withdrawals");
