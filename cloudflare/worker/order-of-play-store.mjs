import { payloadBytes, requireWtargStorage, storageCharge } from "./wtarg-storage.mjs";

const KIND = "wtarg:order_of_play";
const SCOPE = "global";
const DATE = /^\d{4}-\d{2}-\d{2}$/;
const ITF_KEY = /^w-itf-[a-z]{3}-\d{4}-\d{1,6}$/;
const WTA_KEY = /^https:\/\/www\.wtatennis\.com\/tournaments\/(\d{1,10})\/[\w-]+\/(\d{4})\/player-list$/;
const ITF_SOURCE = /^https:\/\/www\.world\.tennis\/en\/tournament\/[\w-]+\/[a-z]{3}\/\d{4}\/(w-itf-[\w-]+)\/order-of-play\/$/;
const ITF_PDF = /^https:\/\/www\.world\.tennis\/en\/tournament\/order-of-play\/print\/\?tournamentid=\d+&orderOfPlayDayId=\d+$/;
const record = value => value && typeof value === "object" && !Array.isArray(value);
const fail = (message, status) => Object.assign(new Error(message), { status });
const rows = db => db.prepare("SELECT payload_json,fetched_at FROM wta_snapshots WHERE kind=? AND scope=?").bind(KIND, SCOPE);

function validSchedule(key, event) {
    if (!record(event) || typeof event.name !== "string" || !event.name.trim() ||
        typeof event.timeZone !== "string" || !DATE.test(event.start) || !DATE.test(event.end) ||
        event.start > event.end || !Array.isArray(event.days)) return false;
    const wta = WTA_KEY.exec(key);
    if (wta ? event.source !== `https://wtafiles.wtatennis.com/pdf/draws/${wta[2]}/${wta[1]}/OP.pdf` :
        !ITF_KEY.test(key) || ITF_SOURCE.exec(event.source)?.[1] !== key) return false;
    return event.days.every(day => record(day) && DATE.test(day.date) && day.date >= event.start &&
        day.date <= event.end && (wta ? day.pdf === event.source : ITF_PDF.test(day.pdf)) &&
        Array.isArray(day.courts) && day.courts.length && day.courts.every(court =>
            record(court) && typeof court.name === "string" && Array.isArray(court.matches) &&
            court.matches.every(match => record(match) &&
                (/^M(?:D|SQ?)$/.test(match.event) ? match.teams === undefined : Array.isArray(match.teams)))));
}

export async function readOrderOfPlay(db) {
    const row = await rows(db).first();
    return { snapshot: row ? JSON.parse(row.payload_json) : null, version: row?.fetched_at || null };
}

export async function saveOrderOfPlay(db, env, { snapshot, version }, now) {
    const entries = record(snapshot) && Object.entries(snapshot);
    if (!entries?.length || entries.length > 200 || !entries.every(([key, event]) => validSchedule(key, event))) {
        throw fail("Invalid Order of Play catalogue.", 400);
    }
    const payload = JSON.stringify(snapshot);
    if (payloadBytes(payload) > 1024 * 1024) throw fail("Order of Play catalogue is too large.", 413);
    const current = await rows(db).first();
    if (current?.payload_json === payload) return { changed: false };
    if ((current?.fetched_at || null) !== version) throw fail("Order of Play changed during collection.", 409);
    await requireWtargStorage(db, env, storageCharge(payloadBytes(payload)));
    const result = await db.prepare(`INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at) VALUES(?,?,?,?)
        ON CONFLICT(kind,scope) DO UPDATE SET payload_json=excluded.payload_json,fetched_at=excluded.fetched_at
        WHERE wta_snapshots.fetched_at=?`)
        .bind(KIND, SCOPE, payload, new Date(now).toISOString(), version).run();
    if (result.meta?.changes !== 1) throw fail("Order of Play changed during collection.", 409);
    return { changed: true };
}
