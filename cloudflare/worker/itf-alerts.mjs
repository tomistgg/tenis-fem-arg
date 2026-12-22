const ALERT_DAY = 86400000;
const MINUTE = 60000;
const PREVIEW = "wtarg:itf_alert_preview";
const PENDING = "wtarg:itf_alert_pending";
const SENT = "wtarg:itf_alert_sent";
const DELIVERY = "wtarg:itf_alert_delivery";
const alertStamp = now => new Date(now).toISOString();
const emailAddress = /^[^<>\s@,;]+@[^<>\s@,;]+\.[^<>\s@,;]+$/;
class GmailAlertError extends Error {}

export function itfEntryAlertLines(previous, current) {
    const label = `${current.name} (${current.startDate})`;
    const lines = [];
    if (!previous) {
        const players = current.players.filter(player => player.player_id).length;
        lines.push(`Entry list published for ${label}. ${players} players listed.`);
    }
    const previouslyListed = new Set((previous?.players || []).map(row => row.player_id));
    const known = new Set((previous?.withdrawals || []).filter(row => !previouslyListed.has(row.player_id))
        .map(row => `${row.player_id}:${row.date}`));
    const listed = new Set(current.players.map(row => row.player_id));
    for (const row of current.withdrawals) {
        if (row.country === "ARG" && !listed.has(row.player_id) && !known.has(`${row.player_id}:${row.date}`)) {
            lines.push(`${row.name} withdrew from ${label} on ${row.date}.`);
        }
    }
    return lines;
}

export function itfCalendarAlertLines(records) {
    const labels = { name: "name", startDate: "start date", endDate: "end date", level: "category",
        surface: "surface", country: "country" };
    return records.map(({ action, before, after, fields }) => {
        const label = `${(after || before).name} (${(after || before).startDate})`;
        if (action === "added") return `Added to the ITF calendar: ${label}.`;
        if (action === "cancelled") return `Cancelled on the ITF calendar: ${label}.`;
        const changes = fields.map(field => `${labels[field]} from ${before[field] || "unknown"} to ${after[field] || "unknown"}`);
        return `Changed on the ITF calendar: ${label}, ${changes.join(", ")}.`;
    });
}

export function itfAlertCheckpoint(db, env, { kind, key, time, token, lines, calendar }) {
    if (!lines.length) return null;
    const beginsAt = Date.parse(env.WTARG_ITF_ALERTS_FROM || "");
    const live = time >= beginsAt;
    // Group updates across the one-tournament-per-minute entry queue for at most three minutes.
    const ready = calendar ? time : Math.ceil(time / (3 * MINUTE)) * 3 * MINUTE;
    return db.prepare(`INSERT OR IGNORE INTO wta_snapshots(kind,scope,payload_json,fetched_at,expires_at)
        SELECT ?,?,?,?,? WHERE EXISTS(SELECT 1 FROM wta_snapshots WHERE kind=? AND scope=? AND fetched_at=?)
        AND EXISTS(SELECT 1 FROM wta_refresh_state WHERE kind=? AND scope='global' AND lease_token=?)`)
        .bind(live ? PENDING : PREVIEW, `${alertStamp(time)}/${key}`, JSON.stringify({ lines }), alertStamp(ready),
            live ? null : time + 7 * ALERT_DAY, kind, key, alertStamp(time), kind, token);
}

function fromEnv(env) {
    const { WTARG_GMAIL_SENDER: from, WTARG_ALERT_RECIPIENT: to, WTARG_GMAIL_CLIENT_ID: client_id,
        WTARG_GMAIL_CLIENT_SECRET: client_secret, WTARG_GMAIL_REFRESH_TOKEN: refresh_token } = env;
    return emailAddress.test(from || "") && emailAddress.test(to || "") && client_id && client_secret && refresh_token
        ? { from, to, client_id, client_secret, refresh_token } : null;
}

function base64(value) {
    let bytes = "";
    for (const byte of new TextEncoder().encode(value)) bytes += String.fromCharCode(byte);
    return btoa(bytes);
}

async function gmailJson(fetcher, operation, url, options) {
    let response;
    try {
        response = await fetcher(url, { ...options, method: "POST", redirect: "manual", signal: AbortSignal.timeout(10000) });
    } catch (error) {
        const reason = error.name === "TimeoutError" || error.name === "AbortError" ? "timed out" : "could not reach Google";
        throw new GmailAlertError(`Gmail ${operation} ${reason}.`);
    }
    if (!response.ok) {
        if (operation === "delivery" && response.status === 403) {
            const body = await response.json().catch(() => null);
            const reasons = [...(body?.error?.details || []), ...(body?.error?.errors || [])];
            if (reasons.some(({ reason }) => reason === "SERVICE_DISABLED" || reason === "accessNotConfigured")) {
                throw new GmailAlertError("Gmail delivery could not proceed because the Gmail API is disabled.");
            }
        }
        throw new GmailAlertError(`Gmail ${operation} returned HTTP ${response.status}.`);
    }
    try {
        return await response.json();
    } catch {
        throw new GmailAlertError(`Gmail ${operation} returned invalid JSON.`);
    }
}

async function gmailSend(config, lines, reference, fetcher) {
    const { from, to, ...credentials } = config;
    const { access_token } = await gmailJson(fetcher, "authorization", "https://oauth2.googleapis.com/token", {
        headers: { "Content-Type": "application/x-www-form-urlencoded" },
        body: new URLSearchParams({ ...credentials, grant_type: "refresh_token" }).toString(),
    });
    if (typeof access_token !== "string" || !access_token) throw new GmailAlertError("Gmail authorization did not return an access token.");
    const body = base64([...lines, "", "https://wtarg.com"].join("\r\n")).match(/.{1,76}/g).join("\r\n");
    const mail = [`From: WTARG <${from}>`, `To: ${to}`, "Subject: WTARG ITF update",
        `Message-ID: <itf-alert-${reference.replace(/[^\w.-]/g, "-")}@wtarg.com>`,
        "MIME-Version: 1.0", "Content-Type: text/plain; charset=UTF-8", "Content-Transfer-Encoding: base64", "", body];
    const { id } = await gmailJson(fetcher, "delivery", "https://gmail.googleapis.com/gmail/v1/users/me/messages/send", {
        headers: { Authorization: `Bearer ${access_token}`, "Content-Type": "application/json" },
        body: JSON.stringify({ raw: base64(mail.join("\r\n")).replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "") }),
    });
    if (typeof id !== "string" || !id) throw new GmailAlertError("Gmail delivery did not return a message ID.");
    return id;
}

export async function sendPendingItfAlerts(env, { now = Date.now(), fetcher = (url, options) => fetch(url, options) } = {}) {
    const db = env.ENTRY_LISTS_DB;
    const config = fromEnv(env);
    if (!db || !config) return;
    const token = crypto.randomUUID();
    const lease = await db.prepare(`INSERT INTO wta_refresh_state(kind,scope,lease_until,lease_token)
        SELECT ?,'global',?,? WHERE EXISTS(SELECT 1 FROM wta_snapshots WHERE kind=? AND fetched_at<=?)
        ON CONFLICT(kind,scope) DO UPDATE SET lease_until=excluded.lease_until,lease_token=excluded.lease_token
        WHERE lease_until<=? AND next_refresh_at<=? RETURNING job_json`)
        .bind(DELIVERY, now + 90_000, token, PENDING, alertStamp(now), now, now).first();
    if (!lease) return;
    const finish = (retry, error, success) => db.prepare(`UPDATE wta_refresh_state SET lease_token=NULL,lease_until=0,
        next_refresh_at=?,error=?,last_success_at=coalesce(?,last_success_at),job_json=CASE WHEN ? THEN NULL ELSE job_json END,
        job_expires_at=CASE WHEN ? THEN 0 ELSE job_expires_at END WHERE kind=? AND scope='global' AND lease_token=?`)
        .bind(retry, error, success, !retry, !retry, DELIVERY, token);
    let accepted = false;
    try {
        const retry = JSON.parse(lease.job_json || "null");
        const { results } = retry ? await db.prepare(`SELECT scope,payload_json FROM wta_snapshots
            WHERE kind=? AND scope IN (SELECT value FROM json_each(?)) ORDER BY scope`).bind(PENDING, lease.job_json).all()
            : await db.prepare(`SELECT scope,payload_json FROM wta_snapshots WHERE kind=? AND fetched_at<=?
                ORDER BY scope LIMIT 12`).bind(PENDING, alertStamp(now)).all();
        if (!results.length) {
            await finish(0, null, null).run();
            return;
        }
        if (!retry) await db.prepare(`UPDATE wta_refresh_state SET job_json=?,job_expires_at=?
            WHERE kind=? AND scope='global' AND lease_token=?`)
            .bind(JSON.stringify(results.map(row => row.scope)), now + 7 * ALERT_DAY, DELIVERY, token).run();
        const lines = results.flatMap(row => JSON.parse(row.payload_json).lines);
        const gmailId = await gmailSend(config, lines, results[0].scope, fetcher);
        accepted = true;
        await db.batch([
            ...results.map(row => db.prepare(`UPDATE wta_snapshots SET kind=?,payload_json=?,expires_at=?
                WHERE kind=? AND scope=?`).bind(SENT, JSON.stringify({ lines: JSON.parse(row.payload_json).lines, gmailId }),
                now + 7 * ALERT_DAY, PENDING, row.scope)),
            finish(0, null, alertStamp(now)),
        ]);
        return results.length;
    } catch (error) {
        // Keep the exact pending batch on rejection or timeout. A lost Gmail response can still cause a duplicate.
        const reason = accepted ? "Gmail accepted the alert, but D1 could not save its receipt."
            : error instanceof GmailAlertError ? error.message : "The saved ITF alert batch could not be sent.";
        await finish(now + 5 * MINUTE, reason, null).run();
        console.warn(reason);
    }
}
