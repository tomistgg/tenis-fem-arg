import { validDate } from "./entry-utils.mjs";

// Tennis Australia publishes a single PDFium page with two side-by-side tables.
// Only read its page and font streams. Images and embedded fonts are unnecessary.
const MAX_BYTES = 1000000;
const invalid = () => new Error("Unrecognized Australian Open qualifying PDF.");

export async function fetchQualifyingPdf(url) {
    const response = await fetch(url, {
        headers: { Accept: "application/pdf" }, redirect: "manual", cache: "no-store",
        signal: AbortSignal.timeout(12000),
    });
    if (!response.ok || !response.body || !response.headers.get("content-type")?.startsWith("application/pdf") ||
        Number(response.headers.get("content-length")) > MAX_BYTES) throw invalid();
    let size = 0;
    const bounded = response.body.pipeThrough(new TransformStream({ transform(chunk, controller) {
        size += chunk.byteLength;
        if (size > MAX_BYTES) throw invalid();
        controller.enqueue(chunk);
    } }));
    return new Uint8Array(await new Response(bounded).arrayBuffer());
}

async function readStream(bytes, pdf, id) {
    const header = new RegExp("(?:^|\\n)" + id + " 0 obj\\s*<<\\s*/Filter\\s*/FlateDecode\\s*/Length\\s+(\\d+)\\s*>>" +
        "\\s*stream\\r?\\n").exec(pdf);
    if (!header) throw invalid();
    const start = header.index + header[0].length;
    const end = start + Number(header[1]);
    if (!/^\s*endstream\b/.test(pdf.slice(end, end + 20))) throw invalid();
    const reader = new Blob([bytes.subarray(start, end)]).stream().pipeThrough(new DecompressionStream("deflate")).getReader();
    const decoder = new TextDecoder("latin1");
    let text = "";
    while (true) {
        const { done, value } = await reader.read();
        if (done) return text;
        text += decoder.decode(value);
        if (text.length > MAX_BYTES) {
            await reader.cancel();
            throw invalid();
        }
    }
}

function unicodeMap(cmap) {
    const codes = new Map();
    for (const [, start, end, values] of cmap.matchAll(/<(\w{4})>\s*<(\w{4})>\s*(\[[^\]]+\]|<\w{4}>)/g)) {
        const first = parseInt(start, 16), last = parseInt(end, 16);
        const chars = [...values.matchAll(/<(\w{4})>/g)].map(match => parseInt(match[1], 16));
        if (last - first > 255 || chars.length !== 1 && chars.length !== last - first + 1) throw invalid();
        for (let i = first; i <= last; i++) {
            const code = chars.length === 1 ? chars[0] + i - first : chars[i - first];
            codes.set(i, String.fromCharCode(code));
        }
    }
    return codes;
}

async function pageContent(bytes) {
    if (bytes.length > MAX_BYTES) throw invalid();
    const pdf = new TextDecoder("latin1").decode(bytes);
    if (!pdf.startsWith("%PDF-") || !/%%EOF\s*$/.test(pdf)) throw invalid();
    const page = pdf.match(/\/Contents\s+(\d+) 0 R[^]*?\/Font\s*<<([^>]+)>>/);
    if (!page || !/\/Count\s+1\b/.test(pdf)) throw invalid();
    const content = await readStream(bytes, pdf, page[1]);
    const fonts = new Map();
    for (const [, font, id] of page[2].matchAll(/\/(F\d+)\s+(\d+) 0 R/g)) {
        const object = pdf.match(new RegExp("\\n" + id + " 0 obj\\s*([^]*?)endobj"))?.[1];
        const map = object?.match(/\/ToUnicode\s+(\d+) 0 R/);
        if (map) fonts.set(font, unicodeMap(await readStream(bytes, pdf, map[1])));
    }
    const text = [];
    for (const [, font, x, y, chunks] of content.matchAll(
        /BT\s*\/(F\d+)\s+[\d.]+ Tf\s*1 0 0 1 ([\d.]+) ([\d.]+) Tm[^\[]*\[([^\]]*)\]\s*TJ\s*ET/g
    )) {
        const value = chunks.replace(/<([0-9A-Fa-f]+)>|\(([^)]*)\)|[-\d.\s]+/g, (_, hex, literal) => {
            if (!hex) return literal || "";
            return hex.match(/.{4}/g).map(code => fonts.get(font)?.get(parseInt(code, 16)) ?? "�").join("");
        });
        if (value.trim() || Number(y) > 745) text.push({ x: Number(x), y: Number(y), value });
    }
    const lines = [...content.matchAll(/([\d.]+) ([\d.]+) ([\d.]+) ([\d.]+) re\s*f\*/g)]
        .map(([, x, y, width, height]) => ({ x: +x, y: +y, width: +width, height: +height }))
        .filter(line => line.height <= 1.5 && line.width >= 10);
    return { text, lines };
}

function dateFromHeader(text) {
    const date = text.match(/As of \w+ (\d{1,2}) (\w+) (\d{4})/i);
    if (!date) throw invalid();
    const value = new Date(Date.parse(date[1] + " " + date[2] + " " + date[3] + " UTC"));
    if (value.getUTCDate() !== Number(date[1])) throw invalid();
    return value.toISOString().slice(0, 10);
}

async function qualifyingRows(bytes) {
    const { text, lines } = await pageContent(bytes);
    const header = text.filter(cell => cell.y > 745).map(cell => cell.value).join("").replace(/\s+/g, " ");
    if (!/Qualifying Entry List/.test(header)) throw invalid();
    const asOf = dateFromHeader(header);
    const rows = new Map();
    for (const cell of text) {
        if (cell.y < 60 || cell.y >= 735) continue;
        const column = cell.x < 300 ? 0 : 1;
        const key = column + ":" + cell.y;
        if (!rows.has(key)) rows.set(key, { column, y: cell.y, rank: "", name: "", country: "", withdrawn: false });
        const row = rows.get(key);
        const field = cell.x < (column ? 365 : 80) ? "rank" : cell.x < (column ? 518 : 249) ? "name" : "country";
        row[field] += cell.value;
        // The PDF draws a thin filled rectangle through the name, above its text baseline.
        if (field === "name" && lines.some(line => Math.abs(line.y - cell.y - 1.5) < 1 &&
            line.x <= cell.x + 1 && line.x + line.width > cell.x + 10)) row.withdrawn = true;
    }
    const players = [...rows.values()].sort((a, b) => a.column - b.column || b.y - a.y).map(row => {
        const rank = row.rank.trim().match(/^(\*?)([1-9]\d{0,3})$/);
        const name = row.name.trim().replace(/\s+/g, " ");
        const wildcard = /^WC\s*-\s*/.test(name);
        const country = row.country.trim();
        if (!rank || !name || name.includes("�") || country && !/^[A-Z]{3}$/.test(country) || wildcard && rank[1]) {
            throw invalid();
        }
        return { name: name.replace(/^WC\s*-\s*/, ""), country, rank: rank[2] +
            (wildcard ? " (WC)" : rank[1] ? " (SR)" : ""), withdrawn: row.withdrawn };
    });
    if (players.filter(row => !row.withdrawn).length !== 128) throw invalid();
    return { asOf, players };
}

const nameKey = name => name.normalize("NFKD").replace(/\p{M}/gu, "").toLowerCase().replace(/[^\p{L}]/gu, "");

export async function readQualifyingPdf(bytes, saved, previous = {}, loadRankings) {
    const { asOf, players } = await qualifyingRows(bytes);
    if (!validDate(asOf) || asOf < saved.asOf || asOf < previous.qualifyingAsOf || asOf > saved.endDate) throw invalid();
    // The PDF has no player IDs or WTNs. Use prior identities only to enrich the rows it supplies.
    const identities = new Map();
    const remember = (name, country, id, wtn) => {
        const key = nameKey(name);
        const prior = identities.get(key);
        if (prior && prior.id !== id) throw invalid();
        identities.set(key, { id, country, wtn: wtn ?? prior?.wtn });
    };
    for (const [name, country, , wtn, id] of [...saved.qualifying, ...saved.alternates]) {
        remember(name, country, id, wtn);
    }
    const history = new Map();
    for (const row of [...saved.withdrawals, ...(previous.withdrawals || [])]) {
        remember(row.name, row.country, row.player_id);
        history.set(row.player_id, row);
    }
    for (const row of previous.qualifying || []) remember(row.name, row.country, row.id);
    const missing = new Set(players.map(row => nameKey(row.name)).filter(key => !identities.has(key)));
    if (missing.size) {
        for (const row of await loadRankings?.() || []) {
            if (missing.has(nameKey(row.name))) remember(row.name, row.country, row.id);
        }
    }
    const qualifying = [], ids = new Set();
    for (const [index, row] of players.entries()) {
        const identity = identities.get(nameKey(row.name));
        if (!identity || ids.has(identity.id)) throw invalid();
        const { id, wtn } = identity;
        const country = row.country || identity.country;
        ids.add(id);
        if (row.withdrawn) {
            const prior = history.get(id);
            const position = previous.qualifying?.findIndex(player => player.id === id) ?? -1;
            history.set(id, { player_id: id, name: row.name, country, rank: row.rank,
                pos: prior?.pos ?? (position >= 0 ? position + 1 : index + 1), date: prior?.date || asOf });
        } else {
            history.delete(id);
            qualifying.push([row.name, country, row.rank, wtn ?? null, id]);
        }
    }
    const alternates = saved.alternates.filter(([, , , , id]) => !ids.has(id));
    return { asOf, qualifying, alternates, withdrawals: [...history.values()] };
}
