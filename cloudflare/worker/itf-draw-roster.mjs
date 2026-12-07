const entries = { DA: "", WC: "WC", Q: "Q", LL: "LL", PR: "PR", SE: "SE", ALT: "ALT" };

export function itfDrawRoster(rounds) {
    const opening = rounds?.[0]?.matches;
    if (!Array.isArray(rounds) || rounds.length > 10 || !opening?.length ||
        !rounds.every(round => Array.isArray(round?.matches) && round.matches.length <= 256)) return null;
    const players = [], byes = [];
    for (const [slot, match] of opening.entries()) {
        if (!Array.isArray(match?.teams) || match.teams.length !== 2) continue;
        for (const [side, team] of match.teams.entries()) {
            const pos = slot * 2 + side + 1, player = team?.players?.[0];
            const id = String(player?.playerId || ""), first = String(player?.givenName || "").trim();
            const last = String(player?.familyName || "").trim().toUpperCase();
            if (/^[1-9]\d{0,14}$/.test(id) && (first || last)) {
                const entry = String(team.entryStatus || "");
                players.push({ pos, itf_id: id, name: [last, first].filter(Boolean).join(", ").slice(0, 120),
                    country: String(player.nationality || "").toUpperCase().slice(0, 3),
                    seed: team.seeding ? String(team.seeding).slice(0, 3) : "",
                    entry: Object.hasOwn(entries, entry) ? entries[entry] : entry.slice(0, 5) });
            } else if (match.resultStatusCode === "BYE") byes.push(pos);
        }
    }
    if (players.length < 2) return null;
    return { players, byes, draw_size: opening.length * 2 };
}
