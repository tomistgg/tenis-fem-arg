// Refresh both offline snapshots from Tennis Australia or two downloaded copies of the official PDFs.
import { readFile, rename, writeFile } from "node:fs/promises";
import manual from "../../web/manual-tournaments.json" with { type: "json" };
import { fetchEntryPdf, readEntryPdfs } from "./ao-qualifying.mjs";

const key = "https://www.wtatennis.com/tournaments/901/australian-open/2027/player-list";
const files = process.argv.slice(2);
if (files.length && files.length !== 2) throw new Error("Provide both PDFs in singles, qualifying order.");
const lists = await Promise.all([key, key + "#qual"].map(async (url, index) => {
    const config = manual.entryLists[url];
    const path = new URL("../../web/" + config.snapshot, import.meta.url);
    const saved = { ...config, ...JSON.parse(await readFile(path, "utf8")) };
    const bytes = files.length ? await readFile(files[index]) : await fetchEntryPdf(config.source);
    return { path, saved, bytes };
}));
const [main, qualifying] = lists;
const latest = await readEntryPdfs(main.bytes, qualifying.bytes, main.saved, qualifying.saved);
const rows = records => records.map(row => "    " + JSON.stringify(row)).join(",\n");
for (const [side, list] of [["main", main], ["qualifying", qualifying]]) {
    const data = latest[side];
    const output = [
        "{", '  "asOf": ' + JSON.stringify(data.asOf) + ",",
        '  "' + side + '": [', rows(data[side]), "  ],",
        '  "withdrawals": [', rows(data.withdrawals), "  ]", "}", "",
    ].join("\n");
    const temp = new URL(list.path.href + ".tmp");
    await writeFile(temp, output);
    await rename(temp, list.path);
    console.log(side, data.asOf, data[side].length, "active,", data.withdrawals.length, "withdrawals");
}
