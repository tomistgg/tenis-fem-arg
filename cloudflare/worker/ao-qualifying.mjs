import { validDate } from "./entry-utils.mjs";

// Tennis Australia publishes two side-by-side tables on the first PDFium page.
// Only read its page and font streams. Images and embedded fonts are unnecessary.
const MAX_BYTES = 1000000;
const invalid = () => new Error("Unrecognized Australian Open entry list PDF.");

export async function fetchEntryPdf(url) {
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
    const pages = [...pdf.matchAll(/\/Contents\s+(\d+) 0 R[^]*?\/Font\s*<<([^>]+)>>/g)];
    const [page, extra] = pages;
    if (!page || pages.length > 2 || !new RegExp("/Count\\s+" + pages.length + "\\b").test(pdf)) throw invalid();
    // The main list can have a second, blank page. Never drop a continuation of the field.
    if (extra) {
        const tail = await readStream(bytes, pdf, extra[1]);
        if (/<[0-9A-Fa-f]+>|\([^\s)]/.test(tail)) throw invalid();
    }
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

async function entryRows(bytes, side) {
    const { text, lines } = await pageContent(bytes);
    const header = text.filter(cell => cell.y > 745).map(cell => cell.value).join("").replace(/\s+/g, " ");
    const main = side === "main";
    if (!header.includes(main ? "Singles Main Draw Entry List" : "Qualifying Entry List")) throw invalid();
    const asOf = dateFromHeader(header);
    const wildcards = main && text.find(cell => cell.value.trim() === "Wildcards");
    const rows = new Map();
    for (const cell of text) {
        if (cell.y < 30 || cell.y >= 735) continue;
        if (main && wildcards && cell.y <= wildcards.y && cell.y > wildcards.y - 23) continue;
        const column = cell.x < 300 ? 0 : 1;
        const key = column + ":" + cell.y;
        if (!rows.has(key)) rows.set(key, { column, y: cell.y, rank: "", name: "", country: "", withdrawn: false });
        const row = rows.get(key);
        const nameX = column ? (main ? 350 : 365) : 80;
        const countryX = column ? (main ? 500 : 518) : (main ? 230 : 249);
        const field = cell.x < nameX ? "rank" : cell.x < countryX ? "name" : "country";
        row[field] += cell.value;
        // The PDF draws a thin filled rectangle through the name, above its text baseline.
        if (field === "name" && lines.some(line => Math.abs(line.y - cell.y - 1.5) < 1 &&
            line.x <= cell.x + 1 && line.x + line.width > cell.x + 10)) row.withdrawn = true;
    }
    const inWildcardTable = row => Boolean(wildcards && row.y < wildcards.y);
    const players = [...rows.values()].sort((a, b) => Number(inWildcardTable(a)) - Number(inWildcardTable(b)) ||
        a.column - b.column || b.y - a.y).map(row => {
        const rank = row.rank.trim().match(/^(\*?)([1-9]\d{0,3})$/);
        const name = row.name.trim().replace(/\s+/g, " ");
        const wildcard = inWildcardTable(row) || /^WC\s*-\s*/.test(name);
        const country = row.country.trim();
        if (!rank || !name || name.includes("�") || country && !/^[A-Z]{3}$/.test(country) || wildcard && rank[1]) {
            throw invalid();
        }
        return { name: name.replace(/^WC\s*-\s*/, ""), country, rank: rank[2] +
            (wildcard ? " (WC)" : rank[1] ? " (SR)" : ""), withdrawn: row.withdrawn };
    });
    const active = players.filter(row => !row.withdrawn);
    const validField = main ? active.filter(row => !row.rank.endsWith(" (WC)")).length === 104 && active.length <= 112
        : active.length === 128;
    if (!validField) throw invalid();
    return { asOf, players };
}

const nameKey = name => name.normalize("NFKD").replace(/\p{M}/gu, "").toLowerCase().replace(/[^\p{L}]/gu, "");

export async function readEntryPdfs(mainBytes, qualifyingBytes, main, qualifying, previous = {}, loadRankings) {
    const [singles, qualifiers] = await Promise.all([entryRows(mainBytes, "main"), entryRows(qualifyingBytes, "qualifying")]);
    for (const [pdf, saved, last] of [[singles, main, previous.mainAsOf], [qualifiers, qualifying, previous.qualifyingAsOf]]) {
        if (!validDate(pdf.asOf) || pdf.asOf < saved.asOf || pdf.asOf < last || pdf.asOf > saved.endDate) throw invalid();
    }

    // Only the PDFs determine membership, position, rank and status. Reuse IDs and singles WTNs across both fields.
    const identities = new Map();
    const remember = (name, country, id, wtn) => {
        const key = nameKey(name);
        const prior = identities.get(key);
        if (!/^\d+$/.test(id) || prior && prior.id !== id) throw invalid();
        identities.set(key, { id, country, wtn: wtn ?? prior?.wtn });
    };
    for (const [name, country, , wtn, id] of [...main.main, ...qualifying.qualifying, ...qualifying.alternates]) {
        remember(name, country, id, wtn);
    }
    for (const row of [...(main.withdrawals || []), ...qualifying.withdrawals,
        ...(previous.mainWithdrawals || []), ...(previous.withdrawals || [])]) {
        remember(row.name, row.country, row.player_id);
    }
    for (const row of [...(previous.main || []), ...(previous.qualifying || []), ...(previous.alternates || [])]) {
        remember(row.name, row.country, row.id);
    }
    const missing = new Set([...singles.players, ...qualifiers.players].map(row => nameKey(row.name))
        .filter(key => !identities.has(key)));
    if (missing.size) {
        for (const row of await loadRankings?.() || []) {
            if (missing.has(nameKey(row.name))) remember(row.name, row.country, row.id);
        }
    }

    const active = new Set(), listed = new Set();
    function field(pdf, saved, old, withdrawals) {
        const history = new Map([...(saved.withdrawals || []), ...(withdrawals || [])].map(row => [row.player_id, row]));
        const players = [], ids = new Set();
        for (const [index, row] of pdf.players.entries()) {
            const identity = identities.get(nameKey(row.name));
            if (!identity || ids.has(identity.id)) throw invalid();
            const { id, wtn } = identity;
            const country = row.country || identity.country;
            ids.add(id);
            listed.add(id);
            if (row.withdrawn) {
                const prior = history.get(id);
                const position = old?.findIndex(player => player.id === id) ?? -1;
                history.set(id, { player_id: id, name: row.name, country, rank: row.rank,
                    pos: prior?.pos ?? (position >= 0 ? position + 1 : index + 1), date: prior?.date || pdf.asOf });
            } else {
                if (active.has(id)) throw invalid();
                active.add(id);
                players.push([row.name, country, row.rank, wtn ?? null, id]);
            }
        }
        return { asOf: pdf.asOf, players, history };
    }
    const md = field(singles, main, previous.main, previous.mainWithdrawals);
    const qs = field(qualifiers, qualifying, previous.qualifying, previous.withdrawals);
    // A crossed-out qualifier now listed in singles was promoted, not withdrawn.
    const withdrawals = field => [...field.history.values()].filter(row => !active.has(row.player_id));
    return {
        main: { asOf: md.asOf, main: md.players, withdrawals: withdrawals(md) },
        qualifying: { asOf: qs.asOf, qualifying: qs.players, withdrawals: withdrawals(qs),
            alternates: qualifying.alternates.filter(([, , , , id]) => !listed.has(id)) },
    };
}
