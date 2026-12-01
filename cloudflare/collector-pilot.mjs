// Isolated development probe: no database, storage, schedule or production routes.
const WTA_API = "https://api.wtatennis.com";
const ITF_API = "https://www.world.tennis/tennis/api/TournamentApi";
const target = (url, kind = "json") => Object.freeze({ url, kind });
export const TARGETS = Object.freeze({
    "wta-calendar": target(`${WTA_API}/tennis/tournaments/?from=2026-11-09&to=2026-11-22&excludeLevels=ITF&page=0&pageSize=100`),
    "wta-rankings": target(`${WTA_API}/tennis/players/ranked?metric=SINGLES&type=rankSingles&sort=asc&at=2026-11-09&page=0&pageSize=2000`),
    "wta-pagination-p1-100": target(`${WTA_API}/tennis/players/ranked?metric=SINGLES&type=rankSingles&sort=asc&at=2026-11-09&page=1&pageSize=100`),
    "wta-pagination-p1-2000": target(`${WTA_API}/tennis/players/ranked?metric=SINGLES&type=rankSingles&sort=asc&at=2026-11-09&page=1&pageSize=2000`),
    "wta-pagination-p15": target(`${WTA_API}/tennis/players/ranked?metric=SINGLES&type=rankSingles&sort=asc&at=2026-11-09&page=15&pageSize=100`),
    "wta-pagination-p16": target(`${WTA_API}/tennis/players/ranked?metric=SINGLES&type=rankSingles&sort=asc&at=2026-11-09&page=16&pageSize=100`),
    "wta-matches": target(`${WTA_API}/tennis/tournaments/1181/2026/matches?states=C`),
    "wta-history": target(`${WTA_API}/tennis/players/318480/matches?year=2026&type=S&page=0&pageSize=100`),
    "wta-entry-list": target("https://www.wtatennis.com/tournaments/2076/colina-125/2026/player-list", "html"),
    "wta-pdf-mds": target("https://wtafiles.wtatennis.com/pdf/draws/2026/1181/MDS.pdf", "pdf"),
    "wta-pdf-qs": target("https://wtafiles.wtatennis.com/pdf/draws/2026/1181/QS.pdf", "pdf"),
    "wta-pdf-mdd": target("https://wtafiles.wtatennis.com/pdf/draws/2026/1181/MDD.pdf", "pdf"),
    "itf-calendar": target(`${ITF_API}/GetCalendar?circuitCode=WT&searchString=&skip=0&take=250&dateFrom=2026-11-09&dateTo=2026-11-22&isOrderAscending=true&orderField=startDate`),
    "itf-legacy-calendar": target("https://www.itftennis.com/tennis/api/TournamentApi/GetCalendar?circuitCode=WT&searchString=&skip=0&take=250&dateFrom=2026-11-09&dateTo=2026-11-22&isOrderAscending=true&orderField=startDate"),
    "itf-filters": target(`${ITF_API}/GetEventFilters?tournamentKey=w-itf-bra-2026-019`),
    "itf-acceptance": target(`${ITF_API}/GetAcceptanceList?tournamentKey=w-itf-bra-2026-014&circuitCode=WT`),
    "itf-mds": target(`${ITF_API}/GetDrawsheet?eventClassificationCode=M&matchTypeCode=S&tourType=N&tournamentId=1100205596&weekNumber=0`),
    "itf-qs": target(`${ITF_API}/GetDrawsheet?eventClassificationCode=Q&matchTypeCode=S&tourType=N&tournamentId=1100205596&weekNumber=0`),
    "itf-wtn": target("https://www.world.tennis/en/players/victoria-bosio/800158403/arg/wt/s/overview/", "html"),
    "itf-details": target("https://www.world.tennis/tennis/api/PlayerApi/GetHeadToHeadPlayerDetails?circuitCode=WT&playerId=800158403"),
});

const MAX_BYTES = 8_000_000;
const responseJSON = (value, status = 200) => Response.json(value, {
    status, headers: { "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff" },
});

function authorized(request, env) {
    const expected = env.PILOT_TOKEN;
    const actual = request.headers.get("x-pilot-token") || "";
    if (typeof expected !== "string" || expected.length < 24) return false;
    let difference = expected.length ^ actual.length;
    for (let index = 0; index < expected.length; index++) {
        difference |= expected.charCodeAt(index) ^ (actual.charCodeAt(index) || 0);
    }
    return difference === 0;
}

async function boundedBody(response) {
    if (Number(response.headers.get("Content-Length")) > MAX_BYTES) {
        await response.body?.cancel();
        throw new Error("Response exceeds pilot byte limit.");
    }
    const reader = response.body?.getReader(), chunks = [];
    let length = 0;
    if (reader) for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        length += value.byteLength;
        if (length > MAX_BYTES) {
            await reader.cancel();
            throw new Error("Response exceeds pilot byte limit.");
        }
        chunks.push(value);
    }
    const bytes = new Uint8Array(length);
    let offset = 0;
    for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.byteLength; }
    return bytes;
}

function base64(bytes) {
    let binary = "";
    for (let start = 0; start < bytes.length; start += 32768) {
        binary += String.fromCharCode(...bytes.subarray(start, start + 32768));
    }
    return btoa(binary);
}

export function createHandler(upstream = globalThis.fetch) {
    return async function fetch(request, env = {}) {
        const url = new URL(request.url);
        if (request.method !== "GET") return responseJSON({ error: "GET only." }, 405);
        if (url.search) return responseJSON({ error: "Query parameters are not accepted." }, 400);
        if (url.pathname === "/health") return responseJSON({
            ok: true, colo: request.cf?.colo ?? null, database_bindings: false,
            token_configured: typeof env.PILOT_TOKEN === "string" && env.PILOT_TOKEN.length >= 24,
        });
        if (!authorized(request, env)) return responseJSON({ error: "Pilot authorization required." }, 403);
        const key = url.pathname.match(/^\/probe\/([a-z0-9-]+)$/)?.[1];
        if (!key || !Object.hasOwn(TARGETS, key)) return responseJSON({ error: "Unknown fixed probe." }, 404);
        const selected = TARGETS[key], start = Date.now();
        const report = { key, url: selected.url, kind: selected.kind, colo: request.cf?.colo ?? null,
            upstream_requests: 1, transport_valid: false, domain_complete: null,
            timing_note: "Wall time only; not a Worker CPU measurement." };
        let timer;
        const controller = new AbortController();
        timer = setTimeout(() => controller.abort(), 20000);
        try {
            const isWta = selected.url.startsWith(WTA_API);
            const headers = {
                Accept: selected.kind === "json" ? "application/json, text/plain, */*" :
                    selected.kind === "pdf" ? "application/pdf" : "text/html",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36",
                Referer: key.startsWith("itf-") ?
                    "https://www.world.tennis/en/tournament-calendar/womens-world-tennis-tour-calendar/" :
                    "https://www.wtatennis.com/",
            };
            if (isWta) { headers.Origin = "https://www.wtatennis.com"; headers.account = "wta"; }
            const response = await upstream(selected.url, {
                headers, redirect: "manual", signal: controller.signal, cache: "no-store",
            });
            report.status = response.status;
            report.content_type = response.headers.get("Content-Type") || "";
            if (response.status >= 300 && response.status < 400) {
                report.redirect_location = response.headers.get("Location");
            }
            if (!response.ok) {
                await response.body?.cancel();
                throw new Error(response.status >= 300 && response.status < 400 ?
                    "Upstream redirect was not followed." : "Upstream did not return success.");
            }
            const bytes = await boundedBody(response);
            report.bytes = bytes.byteLength;
            report.sha256 = Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", bytes)),
                value => value.toString(16).padStart(2, "0")).join("");
            const text = new TextDecoder().decode(bytes);
            if (selected.kind === "json") {
                if (report.content_type.includes("text/html") || /^\s*</.test(text)) {
                    throw new Error("Expected JSON; provider returned HTML.");
                }
                const payload = JSON.parse(text);
                if (payload === null || typeof payload !== "object") throw new Error("Expected a JSON object or array.");
                report.top_level_keys = Array.isArray(payload) ? [] : Object.keys(payload);
                report.array_lengths = Object.fromEntries(Object.entries(payload)
                    .filter(([, value]) => Array.isArray(value)).map(([name, value]) => [name, value.length]));
                report.page_info = payload.pageInfo ?? null;
                report.body_text = text;
            } else if (selected.kind === "pdf") {
                if (!text.startsWith("%PDF-")) throw new Error("Expected a PDF signature.");
                report.body_base64 = base64(bytes);
            } else {
                if (!/<(?:!doctype|html|body|div|script)\b/i.test(text)) throw new Error("Expected an HTML document.");
                const challengeOnly = bytes.length < 4096 && /_Incapsula_Resource/i.test(text);
                if (challengeOnly || /Incapsula incident|Request unsuccessful|Access Denied|Pardon Our Interruption|verify you are human/i.test(text)) {
                    throw new Error("Provider returned a challenge/block page.");
                }
                report.body_text = text;
            }
            report.transport_valid = true;
        } catch (error) {
            report.error = error.name === "AbortError" ? "Pilot upstream timeout." : String(error.message);
        } finally { clearTimeout(timer); }
        report.wall_ms = Date.now() - start;
        return responseJSON(report);
    };
}

export default { fetch: createHandler() };
