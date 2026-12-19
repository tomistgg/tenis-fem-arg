export async function tournamentScanDeferred(db, kind, scope, now) {
    return !!await db.prepare("SELECT 1 FROM wta_snapshots WHERE kind=? AND scope=? AND expires_at>?")
        .bind(kind, scope, now).first();
}

export async function deferTournamentScan(db, kind, scope, now, retryAt) {
    await db.prepare(`INSERT INTO wta_snapshots(kind,scope,payload_json,fetched_at,expires_at) VALUES(?,?,'{}',?,?)
        ON CONFLICT(kind,scope) DO UPDATE SET fetched_at=excluded.fetched_at,expires_at=excluded.expires_at
        WHERE wta_snapshots.expires_at<excluded.expires_at`)
        .bind(kind, scope, new Date(now).toISOString(), retryAt).run();
}
