import { addDays } from "./entry-utils.mjs";

const baseline = players => players.map(({ id, name, country, rank }, index) => ({ id, name, country, rank, pos: index + 1 }));

function signature(date, change) {
    const name = change.name.normalize("NFKD").replace(/[\u0300-\u036f]/g, "")
        .toUpperCase().replace(/[^\p{L}\p{N}]+/gu, " ").trim();
    return [date, change.draw, change.action, name].join("|");
}

export function withLegacyHistory(model, legacy, savedAt) {
    const changes = model.changes || [];
    const known = new Set(changes.flatMap(change => [change.date, change.at.slice(0, 10)]
        .map(date => signature(date, change))));
    // The log's tournament IDs were reused; only this edition's deadline onward belongs to its history.
    const deadline = model.entry_rank_date ? addDays(model.dates.mainAvailable, -4) : model.dates.main;
    const imported = legacy.filter(change => change.date >= deadline && change.at <= savedAt &&
        !known.has(signature(change.date, change)));
    return { ...model, changes: [...changes, ...imported].sort((a, b) => b.at.localeCompare(a.at)) };
}

export function previousEntryModels(snapshot) {
    return snapshot?.models || [];
}

export function wtaEntryAlerts(models, previous) {
    if (!previous) return [];
    const edition = model => `${model.wta_id || model.id}:${model.year}:${model.week}`;
    const saved = new Map(previousEntryModels(previous).map(model => [edition(model), model]));
    const events = [];
    for (const model of models) {
        // A newly saved PDF or a Grand Slam roster is not a WTA entry-list announcement.
        if (model.retained || model.sources || model.level === "Grand Slam") continue;
        const old = saved.get(edition(model));
        const complete = model.complete || model.verified || {};
        const current = [...model.main, ...model.qualifying];
        const prior = [...(old?.main || []), ...(old?.qualifying || [])];
        const hadList = prior.length || old?.change_baselines?.main?.length || old?.change_baselines?.qualifying?.length;
        const label = `${model.label} (week of ${model.week})`;
        const key = "https://www.wtatennis.com" + model.player_list_path;
        if (!hadList && (complete.main || complete.qualifying)) {
            events.push({ action: "entry", key, text: `Entry list published for ${label}. ${current.length} players listed.` });
        }
        // A missing section, a retained list or a move between sections cannot establish a withdrawal.
        if (!prior.length || model.main_retained || ["main", "qualifying"].some(side =>
            (old[side]?.length || model[side].length) && !complete[side])) continue;
        const listed = new Set(current.map(player => player.id));
        for (const player of prior) {
            if (player.country !== "ARG" || listed.has(player.id)) continue;
            events.push({ action: "wta-withdrawal", key, player: player.name,
                text: `${player.name} withdrew from ${label}.` });
        }
    }
    return events;
}

export function withEntryHistory(models, previous, detectedAt) {
    const at = new Date(detectedAt).toISOString();
    const parts = Object.fromEntries(new Intl.DateTimeFormat("en", {
        timeZone: "Europe/Madrid", year: "numeric", month: "2-digit", day: "2-digit",
    }).formatToParts(new Date(at)).map(part => [part.type, part.value]));
    const date = `${parts.year}-${parts.month}-${parts.day}`;
    const saved = new Map(previousEntryModels(previous).map(model => [model.id + ":" + model.week, model]));
    return models.map(model => {
        if (model.retained) return model;
        const old = saved.get(model.id + ":" + model.week);
        const changes = [], baselines = {};
        for (const draw of ["main", "qualifying"]) {
            const before = old?.change_baselines?.[draw] || baseline(old?.[draw] || []);
            const current = model[draw];
            // An absent list is not evidence that every player withdrew.
            if (!current.length || draw === "main" && model.main_retained) {
                baselines[draw] = before.length ? before : baseline(current);
                continue;
            }
            if (before.length) {
                const previousIds = new Set(before.map(player => player.id));
                const currentIds = new Set(current.map(player => player.id));
                const record = (player, action) => {
                    const withdrawals = draw === "main" ? model.mainWithdrawals : model.withdrawals;
                    const withdrawal = action === "removed" && withdrawals?.find(row => row.player_id === player.id);
                    changes.push({ id: `${at}:${draw}:${action}:${player.id}`,
                        at, date: withdrawal?.date || date, draw, action, player_id: player.id, name: player.name,
                        country: player.country, rank: player.rank, pos: withdrawal?.pos ?? player.pos,
                        confirmed: model.verified?.[draw] === true });
                };
                for (const player of before) if (!currentIds.has(player.id)) record(player, "removed");
                for (const player of current) if (!previousIds.has(player.id)) record(player, "added");
            }
            baselines[draw] = baseline(current);
        }
        return { ...model, changes: [...changes, ...(old?.changes || [])], change_baselines: baselines };
    });
}
