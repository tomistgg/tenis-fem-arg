            // Road to GS: shared lookups (initialised once, reused by renderRoadToGS + computeBest18)
            const _rtgs_roundOrder = {'QR1':1,'QR2':2,'QR3':3,'QR4':4,'Round Robin':4.5,'1st Round':5,'2nd Round':6,'3rd Round':7,'4th Round':8,'5th Round':9,'Quarter Finals':10,'Quarter-finals':10,'Semi-finals':11,'Final':12};
            const _rtgs_categoryToDesc = {
                'GS':'Grand Slam','WTA 1000':'WTA 1000 (56M, 32Q)','WTA 500':'WTA 500 (30/28M, 24/16Q)',
                'WTA 250':'WTA 250 (32M, 24/16Q)','WTA 125':'WTA 125 (32M, 8Q)',
                '125K':'WTA 125 (32M, 8Q)','125K Series':'WTA 125 (32M, 8Q)',
                'W100':'W100 (32M, 32Q)','W75':'W75 (32M, 32Q)','W50':'W50 (32M, 32Q)',
                'W35':'W35 (32M, 64/48/32/24Q)','W15':'W15 (32M, 64/48/32/24Q)'
            };
            const _rtgs_categoryDrawSize = {'GS':128,'WTA 1000':64,'WTA 500':32,'WTA 250':32,'WTA 125':32,'125K':32,'125K Series':32,'W100':32,'W75':32,'W50':32,'W35':32,'W15':32};
            const _rtgs_mandatory1000Names = ['Indian Wells','Miami','Madrid','Rome','Toronto','Montreal','Cincinnati','Beijing'];
            const _rtgs_optional1000Names  = ['Doha','Dubai','Wuhan'];
            // Drop-date and threshold constants â€” single source of truth for the Road-to-GS logic.
            //   2W:      GS / genuine WTA-1000 two-week events drop after 54 weeks.
            //   DEFAULT: every other tournament drops after 53 weeks.
            //   W15W35_DELAY_DAYS: extra ranking-publication week for W15/W35 after the tournament ends.
            //   GS_THRESHOLD_*:    points needed to qualify (Q) / make main draw (MD) at a Grand Slam.
            const _RTGS_DROP_WEEKS_2W = 54;
            const _RTGS_DROP_WEEKS_DEFAULT = 53;
            const _RTGS_W15W35_DELAY_DAYS = 7;
            const _RTGS_GS_THRESHOLD_Q = window.WTARG_DATA.gsThresholdQ;
            const _RTGS_GS_THRESHOLD_MD = window.WTARG_DATA.gsThresholdMd;
            // ITF women's tier categories â€” TWO flavours, used for different decisions:
            //   ALL:         every ITF women's tier. Used to gate "is this a 2-week WTA event?"
            //                â€” an ITF tournament whose name contains e.g. "Madrid" must NOT be
            //                classified as a 2-week WTA-1000 event.
            //   WITH_POINTS: ITF tiers that have rows in the points-distribution / draw-size
            //                lookup tables. Used to choose ITF vs WTA points lookup. Tiers
            //                W40 / W10 / W80 are deliberately excluded here because no point
            //                table exists for them â€” they fall through to the WTA branch fallback.
            const _RTGS_ITF_CATS_ALL = ['W100','W75','W60','W50','W40','W35','W25','W15','W10','W80'];
            const _RTGS_ITF_CATS_WITH_POINTS = ['W100','W75','W60','W50','W35','W25','W15'];
            let _rtgs_pointsLookup = null, _rtgs_itfDrawLookup = null, _rtgs_wtaDrawLookup = null;
            let _rtgsFreezeHistory = null, _rtgsSizeHistory = null;
            const _rtgsLiveDrawSizes = new Map();
            const _rtgsArchivePlayers = new Map();
            const _rtgsArchiveSearch = new Map();
            let _rtgsArchive, _rtgsArchivePending;
            const _rtgsCupMatches = new Map();
            let _rtgsCupHistory;

            function roadToGSArchiveSelection(value, country) {
                const term = slugStateValue(value);
                return _rtgsArchiveSearch.get(country ? `${country}:${term}` : term) || '';
            }

            function _rtgsPrepareArchive(archive, {applyRankingNotes = true} = {}) {
                const byPlayer = archive.players.map(() => []);
                for (const [index, row] of archive.matches.entries()) {
                    // The profile details are optional and separate from the seven scoring fields.
                    const match = archive.matchDetails ? [...row, archive.matchDetails[index]] : row;
                    byPlayer[match[4]].push(match);
                    byPlayer[match[5]].push(match);
                }
                for (const [index, event] of archive.events.entries()) {
                    // Sunday main-draw starts belong to the incoming tournament week.
                    const start = new Date(event.start);
                    if (start.getUTCDay() === 0) start.setUTCDate(start.getUTCDate() + 1);
                    event.index = index;
                    event.week = event.id === '2084' ? _rtgs_monday(event.end) : _rtgs_monday(start);
                    event.twoWeek = event.type === 'GS' || (event.category === 'WTA 1000'
                        && new Date(event.end) - start >= 7 * 86400000);
                }
                const freezeWeeks = new Set(archive.events.filter(event => event.twoWeek)
                    .flatMap(event => [event.week, _rtgsShiftDays(event.week, 7)]));
                const rankingAwards = new Map();
                archive.players.forEach((player, index) => {
                    player.matches = byPlayer[index];
                    _rtgsArchivePlayers.set(player.key, player);
                    // The reviewed awards are keyed by tournament edition and can include zero.
                    const note = player.rankingNote;
                    if (applyRankingNotes && note?.events?.length && note.events.length === note.projectionPoints?.length) {
                        rankingAwards.set(player.key, new Map(note.events.map((key, i) => [key, note.projectionPoints[i]])));
                    }
                });
                _rtgsCupMatches.clear();
                _rtgsCupHistory = null;
                _rtgsArchive = { events: archive.events, players: archive.players, freezeWeeks,
                    rankingDate: archive.rankingDate, rankingAwards };
            }

            function _rtgsUpdateUnitedCup(rows) {
                if (_rtgsCupHistory === rows) return;
                _rtgsCupHistory = rows;
                const results = rows.filter(row => row.MATCH_TYPE === 'WTA' && row.TOURNAMENT_ID === '2084' &&
                    row.DRAW === 'M' && row._eventStartDate && row._eventEndDate && row._matchId &&
                    row.DATE >= row._eventStartDate && row.DATE <= row._eventEndDate && row.SCORE &&
                    row._winnerId && row._loserId && row._winnerId !== row._loserId);
                if (!results.length) return;
                const {events, players} = _rtgsArchive;
                const ids = new Map();
                players.forEach((player, index) => player.wtaIds.forEach(id => ids.set(id, index)));
                const playerIndex = (id, name, country) => {
                    if (ids.has(id)) return ids.get(id);
                    const saved = playerDirectory.resolve(name, {source: 'wta', id, country});
                    const key = saved?.player_key || 'wta:' + id;
                    const existing = players.findIndex(player => player.key === key ||
                        saved?.itf_id && player.itfIds.includes(saved.itf_id));
                    if (existing >= 0) {
                        players[existing].wtaIds.push(id);
                        ids.set(id, existing);
                        return existing;
                    }
                    const player = {key, name: saved?.display_name || name, country, wtaIds: [id],
                        itfIds: saved?.itf_id ? [saved.itf_id] : [], aliases: saved?.aliases || [], matches: []};
                    _rtgsArchivePlayers.set(key, player);
                    ids.set(id, players.length);
                    return players.push(player) - 1;
                };
                for (const row of results) {
                    const start = row._eventStartDate, end = row._eventEndDate;
                    const key = `wta:2084:${start.slice(0, 4)}:${start}`;
                    let event = events.find(item => item.key === key);
                    // The verified weekly archive supersedes live results for the entire edition.
                    if (event && !event.liveCup) continue;
                    if (!event) {
                        event = {key, id: '2084', index: events.length, type: 'WTA', name: 'United Cup',
                            category: 'WTA 500', start, end, week: _rtgs_monday(end), twoWeek: false,
                            surface: row.SURFACE, country: row.TOURNAMENT_COUNTRY, liveCup: true};
                        events.push(event);
                    }
                    const winner = playerIndex(row._winnerId, row._winnerName, row._winnerCountry);
                    const loser = playerIndex(row._loserId, row._loserName, row._loserCountry);
                    const id = key + '|' + row._matchId;
                    const previous = _rtgsCupMatches.get(id);
                    if (previous) {
                        for (const index of previous.slice(4, 6)) {
                            const matches = players[index].matches;
                            matches.splice(matches.indexOf(previous), 1);
                        }
                    }
                    const match = [event.index, 'M', row.DATE, row.ROUND, winner, loser,
                        row.SCORE === 'W/O', [row.DATE, row.SCORE, '', '', '', '', row._winnerRank, row._loserRank]];
                    _rtgsCupMatches.set(id, match);
                    players[winner].matches.push(match);
                    players[loser].matches.push(match);
                }
            }

            function loadRoadToGSArchive() {
                const path = document.querySelector('meta[name="wtarg-points-archive"]')?.content;
                if (!path) return;
                const recent = checkRecentHistory();
                if (!_rtgsArchivePending) _rtgsArchivePending = _rtgsLoadArchive(path);
                return Promise.all([_rtgsArchivePending, recent]).then(([, rows]) => {
                    if (_rtgsArchive) _rtgsUpdateUnitedCup(rows);
                });
            }

            function _rtgsLoadArchive(path) {
                const loadBundled = () => fetch(path, { cache: 'no-cache' }).then(response => {
                    if (!response.ok) throw new Error(`Singles archive returned HTTP ${response.status}`);
                    return response.json();
                });
                const remote = window.WTARG_READ_API?.loadPointsArchive;
                return (remote ? remote().catch(loadBundled) : loadBundled()).then(archive => {
                    _rtgsPrepareArchive(archive);
                    archive.players.forEach(player => {
                        const countryLabel = player.country ? `${player.name} (${player.country})` : player.name;
                        const terms = [player.key, player.name, countryLabel, ...player.aliases,
                            ...player.wtaIds.flatMap(id => [id, `wta:${id}`]),
                            ...player.itfIds.flatMap(id => [id, `itf:${id}`])];
                        const slugs = terms.map(slugStateValue).filter(Boolean);
                        for (const term of [...slugs, ...slugs.map(term => `${player.country}:${term}`)]) {
                            const existing = _rtgsArchiveSearch.get(term);
                            _rtgsArchiveSearch.set(term, existing === undefined || existing === player.key ? player.key : '');
                        }
                    });
                }).catch(error => {
                    _rtgsArchivePending = null;
                    console.error('Failed to load the Points Breakdown archive:', error);
                });
            }

            function _rtgsShiftDays(date, days) {
                const shifted = new Date(date);
                shifted.setUTCDate(shifted.getUTCDate() + days);
                return shifted.toISOString().slice(0, 10);
            }

            function _rtgsHistoryRows() {
                if (typeof historyData === 'undefined') return null;
                return typeof combinedHistory !== 'undefined' && combinedHistory?.base === historyData
                    ? combinedHistory.rows : historyData;
            }

            function _rtgsEditionKey(type, id, date) {
                return [type, id, date?.slice(0, 4)].join('|');
            }

            function _rtgsMatchDate(row) {
                // A late ITF result still counts for its tournament week.
                const date = row.DATE || '';
                const end = row._eventEndDate;
                return row.MATCH_TYPE === 'ITF' && /^\d{4}-\d{2}-\d{2}$/.test(end) && end < date ? end : date;
            }

            function _rtgs_initLookups() {
                if (!_rtgs_pointsLookup) {
                    _rtgs_pointsLookup = {};
                    pointsDistribution.forEach(p => { _rtgs_pointsLookup[p.Description] = p; });
                    const standard1000 = _rtgs_pointsLookup['WTA 1000 (96M, 48Q)'];
                    const compact1000 = 'WTA 1000 (96M, 32Q)';
                    // Sites built from an earlier release may lack the July 2026 table.
                    if (standard1000 && !_rtgs_pointsLookup[compact1000]) {
                        _rtgs_pointsLookup[compact1000] = {
                            ...standard1000, Description: compact1000, QLFR: 20, QR2: null,
                        };
                    }
                    _rtgs_itfDrawLookup = {};
                    itfDrawSizes.forEach(t => {
                        const key = (t.tournamentName||'') + '|' + (t.date||'');
                        _rtgs_itfDrawLookup[key] = {description:t.description, mainDrawSize:t.mainDrawSize};
                        const wm = (t.tournamentName||'').match(/^(.+?)\s*\(Week \d+\)$/);
                        if (wm) _rtgs_itfDrawLookup[wm[1].trim()+'|'+(t.date||'')] = _rtgs_itfDrawLookup[key];
                    });
                    _rtgs_wtaDrawLookup = {};
                    wtaDrawSizes.forEach(t => {
                        if (!t.description || !t.tournamentId) return;
                        _rtgs_wtaDrawLookup[String(parseInt(t.tournamentId)||t.tournamentId)] = {description:t.description, mainDrawSize:t.mainDrawSize};
                    });
                }

                const live = typeof recentHistoryRows !== 'undefined' ? recentHistoryRows : null;
                if (_rtgsSizeHistory !== live) {
                    _rtgsSizeHistory = live;
                    _rtgsLiveDrawSizes.clear();
                    for (const row of live || []) {
                        if (!row._mainDrawSize && !row._qualifyingDrawSize) continue;
                        const key = _rtgsEditionKey(row.MATCH_TYPE, row.TOURNAMENT_ID, _rtgsMatchDate(row));
                        const sizes = _rtgsLiveDrawSizes.get(key) || {};
                        if (row._mainDrawSize) sizes.main = Math.max(sizes.main || 0, row._mainDrawSize);
                        if (row._qualifyingDrawSize) sizes.qual = Math.max(sizes.qual || 0, row._qualifyingDrawSize);
                        _rtgsLiveDrawSizes.set(key, sizes);
                    }
                }

                const history = _rtgsHistoryRows();
                if (!_rtgs_twoWeekFreezeMondays || _rtgsFreezeHistory !== history) {
                    _rtgsFreezeHistory = history;
                    const s = new Set();
                    (Array.isArray(history) ? history : []).forEach(r => {
                        const tName = r['TOURNAMENT'] || '';
                        const draw = (r['DRAW'] || '').toUpperCase();
                        const cat = (r['CATEGORY'] || '').trim();
                        const mt = (r['MATCH_TYPE'] || '').trim();
                        const isGenuine2Week = mt === 'GS' || cat === 'WTA 1000' || cat === 'Premier Mandatory' || cat === 'Premier 5';
                        if (draw === 'M' && isGenuine2Week && _rtgs_twoWeekNames.some(n => tName.includes(n))) {
                            const ds = r['DATE'] || '';
                            let mon = _rtgs_monday(ds);
                            // For freeze detection only: if a 2-week event's first main-draw match is
                            // on Sunday, treat it as part of the upcoming Monday week.
                            const d0 = new Date(ds);
                            if (mon && d0.getUTCDay() === 0) {
                                const m2 = new Date(mon);
                                m2.setUTCDate(m2.getUTCDate() + 7);
                                mon = m2.toISOString().slice(0, 10);
                            }
                            if (mon) {
                                s.add(mon);
                                const w2 = new Date(mon);
                                w2.setUTCDate(w2.getUTCDate() + 7);
                                s.add(w2.toISOString().slice(0, 10));
                            }
                        }
                    });
                    _rtgs_twoWeekFreezeMondays = s;
                }
            }

            function _rtgsDrawInfo(t) {
                const itf = _RTGS_ITF_CATS_WITH_POINTS.includes(t.category);
                const wta = ['WTA 1000', 'WTA 500', 'WTA 250', 'WTA 125', '125K', '125K Series'].includes(t.category);
                const id = String(parseInt(t.tournamentId) || t.tournamentId || '');
                const saved = itf ? _rtgs_itfDrawLookup[t.tournament + '|' + t.date] : wta ? _rtgs_wtaDrawLookup[id] : null;
                const live = t.drawSizes || _rtgsLiveDrawSizes.get(_rtgsEditionKey(t.matchType, t.tournamentId, t.date));
                let description = saved?.description || _rtgs_categoryToDesc[t.category] || '';
                let size = saved?.mainDrawSize || _rtgs_categoryDrawSize[t.category] || 32;
                if (itf && live?.main) {
                    const table = Object.keys(_rtgs_pointsLookup).map(label => {
                        const match = /^(\w+) \((\d+)M, ([\d/]+)Q\)$/.exec(label);
                        return match?.[1] === t.category ? { label, main: Number(match[2]),
                            qual: Math.max(...match[3].split('/').map(Number)) } : null;
                    }).filter(row => row && row.main >= live.main && row.qual >= (live.qual || 0))
                        .sort((a, b) => a.main - b.main || a.qual - b.qual)[0];
                    if (table) {
                        description = table.label;
                        size = table.main;
                    }
                } else if (wta && live) {
                    if (live.main) size = live.main;
                    if (t.category === 'WTA 1000' && live.main) {
                        description = live.main > 64
                            ? (live.qual === 32 ? 'WTA 1000 (96M, 32Q)' : 'WTA 1000 (96M, 48Q)')
                            : 'WTA 1000 (56M, 32Q)';
                    } else if (t.category === 'WTA 500' && live.main) {
                        description = live.main >= 48 ? 'WTA 500 (48M, 24Q)' : 'WTA 500 (30/28M, 24/16Q)';
                    } else if (['WTA 125', '125K', '125K Series'].includes(t.category) && live.qual > 8) {
                        description = 'WTA 125 (32M, 16Q)';
                    }
                }
                return { description, drawSize: size > 64 ? 128 : size > 32 ? 64 : 32 };
            }

            function _rtgs_monday(dateStr) {
                const d = new Date(dateStr), day = d.getUTCDay();
                const m = new Date(d);
                m.setUTCDate(d.getUTCDate() + (day===0 ? -6 : 1-day));
                return m.toISOString().slice(0,10);
            }

            function _rtgsUnitedCupDropDate(event) {
                return _rtgsShiftDays(_rtgs_monday(event.end), 52 * 7);
            }

            // Single source of truth for drop-date computation. Both renderRoadToGS and
            // computeBest18 used to inline this; an out-of-sync edit on one side caused the
            // 767-vs-797 ACC PTS regression that motivated extracting it.
            //
            // Caller must guarantee t.date is set (truthy YYYY-MM-DD); behaviour on a falsy
            // t.date is undefined (Invalid Date arithmetic).
            function _rtgs_computeDropDate(t) {
                const monday = new Date(t.date + 'T00:00:00Z');
                const isW15W35 = t.category === 'W15' || t.category === 'W35';
                const effectiveMonday = new Date(monday);
                if (isW15W35) effectiveMonday.setUTCDate(monday.getUTCDate() + _RTGS_W15W35_DELAY_DAYS);
                const effectiveDateStr = effectiveMonday.toISOString().slice(0, 10);
                // Keep the expiry anchor separate from the later W15/W35 publication date.
                const publicationMonday = new Date(effectiveMonday);
                if (isW15W35) publicationMonday.setUTCDate(publicationMonday.getUTCDate() + 7);
                const publicationDateStr = publicationMonday.toISOString().slice(0, 10);
                const is2WeekEvent = t.archiveEvent?.twoWeek ?? (t.isGS || (!_RTGS_ITF_CATS_ALL.includes(t.category)
                    && _rtgs_twoWeekNames.some(n => t.tournament.includes(n))));
                const freezeMondays = t.archiveEvent ? _rtgsArchive.freezeWeeks : _rtgs_twoWeekFreezeMondays;
                const isConcurrentFreeze = !is2WeekEvent && freezeMondays.has(effectiveDateStr);
                const dropDate = new Date(effectiveMonday);
                if (t.isUnitedCup && t.archiveEvent) {
                    dropDate.setTime(Date.parse(_rtgsUnitedCupDropDate(t.archiveEvent)));
                } else if (is2WeekEvent) {
                    dropDate.setUTCDate(effectiveMonday.getUTCDate() + _RTGS_DROP_WEEKS_2W * 7);
                } else if (isConcurrentFreeze) {
                    // Share week1Mon of the concurrent two-week event so all concurrent
                    // tournaments drop on the same date as that event.
                    const prevMon = new Date(effectiveMonday);
                    prevMon.setUTCDate(effectiveMonday.getUTCDate() - 7);
                    const week1Mon = freezeMondays.has(prevMon.toISOString().slice(0, 10)) ? prevMon : effectiveMonday;
                    dropDate.setTime(week1Mon.getTime());
                    dropDate.setUTCDate(dropDate.getUTCDate() + _RTGS_DROP_WEEKS_2W * 7);
                } else {
                    dropDate.setUTCDate(effectiveMonday.getUTCDate() + _RTGS_DROP_WEEKS_DEFAULT * 7);
                }
                return { effectiveMonday, effectiveDateStr, publicationDateStr, dropDate, is2WeekEvent, isConcurrentFreeze };
            }

            function _rtgs_keepLatestGrandSlamEditions(entries) {
                if (!Array.isArray(entries) || entries.length < 2) {
                    return Array.isArray(entries) ? entries.slice() : [];
                }

                const latestByKey = new Map();
                entries.forEach(t => {
                    if (!t || !t.isGS) return;
                    const key = String(t.tournament || '').trim().toUpperCase() || String(t.tournamentId || '').trim();
                    if (!key) return;
                    const prev = latestByKey.get(key);
                    const tDate = String(t.date || '');
                    const prevDate = prev ? String(prev.date || '') : '';
                    const tMainMonday = String(t.mainMonday || '');
                    const prevMainMonday = prev ? String(prev.mainMonday || '') : '';
                    if (!prev || tDate > prevDate || (tDate === prevDate && tMainMonday > prevMainMonday)) {
                        latestByKey.set(key, t);
                    }
                });

                if (!latestByKey.size) {
                    return entries.slice();
                }

                const keep = new Set(latestByKey.values());
                return entries.filter(t => !t || !t.isGS || keep.has(t));
            }

            // 2-week tournaments that freeze rankings for 2 consecutive weeks
            const _rtgs_twoWeekNames = ['Australian Open','Roland Garros','Wimbledon','US Open','Indian Wells','Miami','Madrid','Internazionali','Rome'];
            // Main-draw mondays of genuine 2-week tournaments (GS + WTA 1000 only).
            // Computed lazily once match history is loaded.
            let _rtgs_twoWeekFreezeMondays = null;

            function _rtgs_mdKey(round, result, drawSize) {
                if (round==='Final') return result==='W'?'W':'F';
                if (result==='W') {
                    const _n32 ={'1st Round':'2nd Round','2nd Round':'Quarter-finals','Quarter-finals':'Semi-finals','Semi-finals':'Final'};
                    const _n64 ={'1st Round':'2nd Round','2nd Round':'3rd Round','3rd Round':'Quarter-finals','Quarter-finals':'Semi-finals','Semi-finals':'Final'};
                    const _n128={'1st Round':'2nd Round','2nd Round':'3rd Round','3rd Round':'4th Round','4th Round':'Quarter-finals','Quarter-finals':'Semi-finals','Semi-finals':'Final'};
                    const _nm=drawSize>=128?_n128:(drawSize>=64?_n64:_n32);
                    const _nr=_nm[round]; if (_nr) return _rtgs_mdKey(_nr,'L',drawSize);
                }
                if (round==='Semi-finals') return 'SF';
                if (round==='Quarter-finals') return 'QF';
                if (drawSize===128) { if (round==='4th Round') return 'R16'; if (round==='3rd Round') return 'R32'; if (round==='2nd Round') return 'R64'; if (round==='1st Round') return 'R128'; }
                else if (drawSize===64) { if (round==='3rd Round') return 'R16'; if (round==='2nd Round') return 'R32'; if (round==='1st Round') return 'R64'; }
                else { if (round==='2nd Round') return 'R16'; if (round==='1st Round') return 'R32'; }
                return null;
            }

            function _rtgs_qKey(round, result, hasMain, pTable) {
                if (hasMain) return 'QLFR';
                if (result === 'W') {
                    // Only the final qualifying round upgrades to QLFR.
                    // Earlier qualifying wins should advance to the next QR bucket.
                    const finalQR = pTable ? (pTable['QR3'] != null ? 'QR3' : (pTable['QR2'] != null ? 'QR2' : 'QR1')) : null;
                    if (round === finalQR) return 'QLFR';
                    const nextQual = {'QR1':'QR2','QR2':'QR3'};
                    return nextQual[round] || null;
                }
                return round;
            }

            function _rtgsMainPointsKey(t, drawSize, hasQualPoints) {
                if (!t.bestMainRound) return null;
                let { bestMainRound: round, bestMainResult: result } = t;
                if (!t.playedMainWins) {
                    if (result === 'L' && (t.bestMainWalkover || hasQualPoints)) return null;
                    if (t.mainWalkoverWins) {
                        if (t.matchType === 'ITF' && (t.category !== 'W50' || round !== '2nd Round' || result !== 'L')) return null;
                        if (result === 'L') {
                            const rounds = ['1st Round', '2nd Round'];
                            if (drawSize >= 64) rounds.push('3rd Round');
                            if (drawSize >= 128) rounds.push('4th Round');
                            rounds.push('Quarter-finals', 'Semi-finals', 'Final');
                            round = rounds[rounds.indexOf(round) - 1];
                        }
                        result = 'L';
                    } else if (result === 'L' && (t.archiveEvent || t.matchType === 'WTA' && round === '2nd Round')) {
                        round = '1st Round';
                    }
                }
                return _rtgs_mdKey(round, result, drawSize);
            }

            function _rtgsQualPointsKey(t, table) {
                if (t.wtaDirectEntry) return null;
                // ITF main draws identify qualifiers even when their qualifying rounds have no scored match.
                if (t.itfQualifier && t.playedMainMatch && !t.playedQualMatches) return 'QLFR';
                if (!t.playedQualMatches) return null;
                if (t.itfQualifier && t.bestQualResult === 'W' && !t.bestMainRound) return 'QLFR';
                const luckyLoser = t.bestQualResult === 'L' && t.bestMainRound;
                if (luckyLoser && t.matchType === 'ITF' && !t.playedQualWins) return null;
                if (t.bestQualResult === 'L' && !t.playedQualWins) {
                    if (t.matchType === 'ITF' && t.qualWalkoverWins) return null;
                    const round = Number(t.bestQualRound.slice(2));
                    return t.qualWalkoverWins && round > 1 ? 'QR' + (round - 1) : 'QR1';
                }
                if (luckyLoser) return t.bestQualRound;
                return _rtgs_qKey(t.bestQualRound, t.bestQualResult, !!t.bestMainRound, table);
            }

            function _rtgsEmptyBreakdown() {
                return { countable: [], nonCountable: [], totalPoints: 0 };
            }

            function _rtgsCommitmentRows(player, cutoff, extra) {
                const recorded = (player.commitmentZeros || []).map(index => ({ index, roundDisplay: 'DNP' }));
                for (const [index, count] of Object.entries(player.commitment500Zeros || {})) {
                    for (let i = 0; i < count; i++) {
                        recorded.push({ index: Number(index), roundDisplay: 'DNP', shortfall: true });
                    }
                }
                if (!recorded.length && !extra.length) return [];
                const rows = [...recorded, ...extra].map(({ index, roundDisplay, shortfall }) => {
                    const event = _rtgsArchive.events[index];
                    return { date: event.week, tournament: event.name, tournamentId: event.id, category: event.category,
                        matchType: event.type, isGS: event.type === 'GS', archiveEvent: event, points: 0,
                        displayName: shortfall ? 'WTA 500 commitment' : '', commitmentZero: true, roundDisplay };
                }).sort((a, b) => a.date.localeCompare(b.date));
                const replacements = [...new Set(player.matches.filter(match => !match[6]).map(match => match[0]))]
                    .map(index => _rtgsArchive.events[index]).filter(event => event.category === 'WTA 500')
                    .sort((a, b) => a.end.localeCompare(b.end));
                const next500 = new Map();
                return rows.filter(row => {
                    const event = row.archiveEvent;
                    const year = event.start.slice(0, 4);
                    const availableOn = _rtgsShiftDays(_rtgs_monday(event.end), 7);
                    const { dropDate } = _rtgs_computeDropDate(row);
                    row.dropDate = dropDate.toISOString().slice(0, 10);
                    if (row.category === 'WTA 500') {
                        const pointer = next500.get(year) || 0;
                        const next = replacements.filter(t => t.start.slice(0, 4) === String(Number(year) + 1))[pointer];
                        if (next) {
                            const replacedOn = _rtgsShiftDays(_rtgs_monday(next.end), 7);
                            if (replacedOn < row.dropDate) {
                                row.dropDate = replacedOn;
                                next500.set(year, pointer + 1);
                            }
                        }
                    }
                    return availableOn <= cutoff && cutoff < row.dropDate;
                });
            }

            function _rtgsReconcileCommitments(player) {
                if (!player.commitmentCheck) return [];
                if (player.reconciledCommitments) return player.reconciledCommitments;
                const { date, points, events, shortfall, last500 } = player.commitmentCheck;
                const baseline = _rtgsComputeBreakdown(player.key, date, []);
                const reconciled = player.reconciledCommitments = [];
                if (baseline.totalPoints <= points) return reconciled;
                const ledger = baseline.countable.concat(baseline.nonCountable);
                const named = events.map(index => ({ index, roundDisplay: 'PEN' }));
                const unnamed = { index: last500, roundDisplay: 'Estimated shortfall', shortfall: true };

                function* choose(start, count, selected) {
                    if (count === 0) {
                        yield selected;
                        return;
                    }
                    for (let i = start; i <= named.length - count; i++) {
                        yield* choose(i + 1, count - 1, [...selected, named[i]]);
                    }
                }

                // Use the smallest supported explanation and leave competing explanations unresolved.
                for (let count = 1; count <= named.length + shortfall; count++) {
                    let match = null;
                    for (let slots = Math.max(0, count - named.length); slots <= Math.min(count, shortfall); slots++) {
                        for (const entries of choose(0, count - slots, [])) {
                            const proposed = entries.concat(Array(slots).fill(unnamed));
                            const withZeros = _rtgsApplyCommitments(ledger, player, date, proposed);
                            if (_rtgsSelectCountable(withZeros).totalPoints !== points) continue;
                            if (match) return reconciled;
                            match = proposed;
                        }
                    }
                    if (match) {
                        reconciled.push(...match);
                        break;
                    }
                }
                return reconciled;
            }

            function _rtgsApplyCommitments(entries, player, cutoff, extra) {
                const rows = _rtgsCommitmentRows(player, cutoff, extra);
                if (!rows.length) return entries;
                const missedEditions = new Set(rows.filter(row => !row.displayName).map(row => row.archiveEvent));
                return entries.filter(row => !missedEditions.has(row.archiveEvent)).concat(rows);
            }

            function _rtgsComputeBreakdown(selectedPlayer, windowEndStr, reconciledCommitments, projection, savedMatches,
                live = false) {
                _rtgs_initLookups();
                const archivePlayer = _rtgsArchivePlayers.get(selectedPlayer);
                const awards = _rtgsArchive?.rankingAwards?.get(selectedPlayer);
                const history = archivePlayer ? archivePlayer.matches.map(match => {
                    const [index, draw, date, round, winner, loser, walkover] = match;
                    const event = _rtgsArchive.events[index];
                    return { MATCH_TYPE: event.type, TOURNAMENT: event.name, TOURNAMENT_ID: event.id,
                        DATE: date, CATEGORY: event.category, DRAW: draw, ROUND: round,
                        _archiveEvent: event, _walkover: walkover,
                        _winnerKey: _rtgsArchive.players[winner].key, _loserKey: _rtgsArchive.players[loser].key };
                }) : projection ? [] : savedMatches ?? _rtgsHistoryRows();
                if (!Array.isArray(history)) return _rtgsEmptyBreakdown();
                const windowEnd = new Date(windowEndStr);
                const windowStart = new Date(windowEnd);
                windowStart.setUTCDate(windowStart.getUTCDate() - 385);

                const matches = history.concat(projection?.matches || []).filter(row => {
                    const mt = (row['MATCH_TYPE']||'').trim();
                    if (mt==='Fed/BJK Cup') return false;
                    const wn = row._winnerKey ?? getDisplayName(String(row._winnerName || '').toUpperCase()).toUpperCase();
                    const ln = row._loserKey ?? getDisplayName(String(row._loserName || '').toUpperCase()).toUpperCase();
                    if (wn!==selectedPlayer && ln!==selectedPlayer) return false;
                    const ds = _rtgsMatchDate(row); if (!ds) return false;
                    const md = new Date(ds);
                    return md >= windowStart && md <= windowEnd && (!projection || ds <= projection.asOf);
                });
                const tMap = new Map();
                matches.forEach(row => {
                    const tName=row['TOURNAMENT']||'', ds=_rtgsMatchDate(row);
                    const mt=(row['MATCH_TYPE']||'').trim(), cat=(row['CATEGORY']||'').trim();
                    const isGS=mt==='GS', isUC=tName.toUpperCase().includes('UNITED CUP');
                    const mon=_rtgs_monday(ds), draw=(row['DRAW']||'').toUpperCase();
                    const round=row['ROUND']||'', rOrd=_rtgs_roundOrder[round]||0;
                    const wn = row._winnerKey ?? getDisplayName(String(row._winnerName || '').toUpperCase()).toUpperCase();
                    const res=wn===selectedPlayer?'W':'L';
                    const walkover = row._walkover ?? /^(?:w\s*\/?\s*o|walkover)(?:\b|$)/i.test(String(row.SCORE || '').trim());
                    const tid=(row['TOURNAMENT_ID']||'').trim();
                    const yr=ds.slice(0,4);
                    const archiveEvent = row._archiveEvent;
                    // Group by tournamentId+year when available so annual editions stay separate
                    // (e.g. Roland Garros 2025 vs Roland Garros 2026), while still combining
                    // qualifying + main-draw weeks of the same edition.
                    const key = archiveEvent?.key || (tid ? tid+'|'+yr+'|'+tName
                        : (isGS||isUC) ? mt+'|'+yr+'|'+tName : mon+'|'+tName);
                    if (!tMap.has(key)) tMap.set(key, {date:mon,tournament:tName,tournamentId:tid,category:cat,matchType:mt,isGS:isGS,isUnitedCup:isUC,bestMainRound:'',bestMainOrder:0,bestMainResult:'',bestQualRound:'',bestQualOrder:0,bestQualResult:'',qualMonday:'',mainMonday:'',ucWins:0,ucTotal:0,ucHasKnockout:false});
                    const e=tMap.get(key);
                    e.country ||= archiveEvent?.country || row.TOURNAMENT_COUNTRY;
                    if (archiveEvent) {
                        e.archiveEvent = archiveEvent;
                        e.drawSizes = archiveEvent;
                        e.wtaFinals = cat === 'Finals';
                        e.pointsExclusion = archivePlayer?.pointsExclusions?.[archiveEvent.index];
                        e.itfQualifier ||= archivePlayer?.itfQualifiers?.includes(archiveEvent.index) || row._entry === 'Q';
                        e.wtaDirectEntry ||= archivePlayer?.wtaDirectEntries?.includes(archiveEvent.index)
                            || row._entry === 'DIRECT';
                        e.wtaUnmarkedEntry ||= row._entry === 'UNMARKED';
                        if (isUC || e.wtaFinals) e.displayName = tName;
                        if (e.wtaFinals && res === 'W') {
                            const points = { 'Round Robin': 200, 'Semi-finals': 400, Final: 500 };
                            e.finalsPoints = (e.finalsPoints || 0) + points[round];
                        }
                    }
                    if (isUC && !walkover) {
                        e.ucTotal++;
                        if (res === 'W') e.ucWins++;
                        if (round !== 'Round Robin' && res === 'W') e.ucHasKnockout = true;
                    }
                    if (draw==='Q') {
                        if (!walkover) {
                            e.playedQualMatches = true;
                            if (res === 'W') e.playedQualWins = (e.playedQualWins || 0) + 1;
                        } else if (res === 'W') {
                            e.qualWalkoverWins = true;
                        }
                        if (rOrd>e.bestQualOrder) {e.bestQualRound=round;e.bestQualOrder=rOrd;e.bestQualResult=res;}
                        if (!e.qualMonday||mon<e.qualMonday) e.qualMonday=mon;
                    } else {
                        if (!walkover) e.playedMainMatch = true;
                        if (res === 'W') {
                            if (walkover) e.mainWalkoverWins = true;
                            else e.playedMainWins = true;
                        }
                        if (rOrd>e.bestMainOrder) {
                            e.bestMainRound=round;e.bestMainOrder=rOrd;e.bestMainResult=res;e.bestMainWalkover=walkover;
                        }
                        if (!e.mainMonday||mon<e.mainMonday) e.mainMonday=mon;
                    }
                });

                tMap.forEach(t => {
                    if (t.archiveEvent) t.date = t.archiveEvent.week;
                    else if (t.isGS) {
                        if (t.mainMonday) { t.date=t.mainMonday; }
                        else if (t.qualMonday) { const q=new Date(t.qualMonday); q.setUTCDate(q.getUTCDate()+7); t.date=q.toISOString().slice(0,10); }
                    } else if (t.isUnitedCup&&t.mainMonday) { t.date=t.mainMonday; }
                    else if (t.mainMonday) { t.date=t.mainMonday; } // set to main-draw week for multi-week tournaments
                });

                // Filter: only include tournaments whose points are still live at windowEnd.
                // publicationDateStr > windowEndStr means points are not yet live at cutoff.
                // dropDate > windowEnd â†’ points still on the rolling 12-month ranking.
                const editions = Array.from(tMap.values());
                // Only the player's live breakdown shows provisional Cup points. Ranking
                // projections use the same publication date as every other tournament.
                const activeCup = !projection && live && editions.find(t => t.archiveEvent?.liveCup && t.ucTotal > 0);
                const inWindow = (projection ? editions : _rtgs_keepLatestGrandSlamEditions(editions)).filter(t => {
                    if (!t.date) return false;
                    const { publicationDateStr, dropDate } = _rtgs_computeDropDate(t);
                    if (t === activeCup) return dropDate > windowEnd;
                    if (t.isUnitedCup && !t.ucTotal) return false;
                    if (t.isUnitedCup && activeCup && dropDate <= new Date(activeCup.date)) return false;
                    if (projection && t.archiveEvent) {
                        const dates = projection.dates.get(t.archiveEvent.key);
                        if (dates) return dates.publish <= windowEndStr && dates.drop > windowEndStr;
                    }
                    if (t.archiveEvent && _rtgsShiftDays(_rtgs_monday(t.archiveEvent.end), 7) > windowEndStr) return false;
                    if (publicationDateStr > windowEndStr) return false;
                    return dropDate > windowEnd;
                });
                const ts = projection ? _rtgs_keepLatestGrandSlamEditions(inWindow) : inWindow;
                ts.forEach(t => {
                    if (t.wtaFinals) {
                        t.points = t.finalsPoints || 0;
                        t.roundDisplay = t.bestMainRound === 'Final' && t.bestMainResult === 'W'
                            ? 'W' : abbrevRound(t.bestMainRound);
                    } else if (t.isUnitedCup) {
                        const uc=_rtgs_pointsLookup['United Cup']; t.points=0;
                        t.roundDisplay=t.ucWins+'W-'+(t.ucTotal-t.ucWins)+'L';
                        if (uc) { const w=t.ucWins,ko=t.ucHasKnockout;
                            if(w>=5)t.points=uc['5W']; else if(w===4)t.points=uc['4W']; else if(w===3)t.points=uc['3W'];
                            else if(w===2&&ko)t.points=uc['2W_KO']; else if(w===2)t.points=uc['2W_RR'];
                            else if(w===1&&ko)t.points=uc['1W_KO']; else if(w===1)t.points=uc['1W_RR'];
                            else t.points=uc['0W']; }
                    } else {
                        const { description, drawSize } = _rtgsDrawInfo(t);
                        const playedRound = _rtgs_mdKey(t.bestMainRound, t.bestMainResult, drawSize);
                        const pt=_rtgs_pointsLookup[description]; t.points=0;
                        const finalQualRound = pt ? (pt.QR3 != null ? 'QR3' : pt.QR2 != null ? 'QR2' : 'QR1') : null;
                        // Live WTA main draws may omit the qualifier entry code.
                        if (t.wtaUnmarkedEntry && !(t.bestQualRound === finalQualRound && t.bestQualResult === 'W')) {
                            t.wtaDirectEntry = true;
                        }
                        if (pt) {
                            const qualKey = _rtgsQualPointsKey(t, pt);
                            const mainKey = _rtgsMainPointsKey(t, drawSize, !!qualKey);
                            t.points = (pt[qualKey] ?? 0) + (pt[mainKey] ?? 0);
                            const mainBefore = pt[playedRound] ?? 0;
                            const mainAfter = pt[mainKey] ?? 0;
                            if (mainBefore > mainAfter && !t.playedMainWins) {
                                const reason = t.bestMainWalkover ? 'Withdrawal before a played main-draw match'
                                    : t.mainWalkoverWins ? 'Walkover before a played main-draw win'
                                    : t.bestMainRound !== '1st Round' && !qualKey ? 'Opening loss after a bye' : '';
                                if (reason) t.roundPointsDeduction = { reason, points: mainBefore - mainAfter };
                            }
                            if (t.bestMainResult === 'L' && t.bestMainWalkover && t.points === 0
                                && (t.isGS || t.category === 'WTA 1000')) t.commitmentZero = true;
                        }

                        const wonFinalQualRound = t.bestQualResult === 'W' && !t.bestMainRound
                            && (t.itfQualifier || t.bestQualRound === finalQualRound);
                        const qualified = (t.bestQualRound && t.bestMainRound && t.bestQualResult !== 'L')
                            || wonFinalQualRound || (t.itfQualifier && t.playedMainMatch && !t.bestQualRound);
                        const nextQualRound={'QR1':'QR2','QR2':'QR3'};
                        const advancedQual=!!t.bestQualRound&&t.bestQualResult==='W'&&!t.bestMainRound&&!wonFinalQualRound;
                        const qualDisplay = t.wtaDirectEntry ? '' : (qualified ? 'QLFR'
                            : advancedQual ? nextQualRound[t.bestQualRound] || t.bestQualRound : t.bestQualRound);
                        if (playedRound) t.roundCode = qualDisplay ? playedRound + ' + ' + qualDisplay : playedRound;
                        let mainDisplay=t.bestMainRound;
                        if(t.bestMainRound==='Final'&&t.bestMainResult==='W') mainDisplay='WINNER';
                        t.roundDisplay=t.bestMainRound&&qualDisplay
                            ? abbrevRound(mainDisplay)+' + '+qualDisplay
                            : abbrevRound(mainDisplay||qualDisplay||'');
                        if(t.bestMainResult==='W'&&t.bestMainRound&&t.bestMainRound!=='Final') {
                            const next32={'1st Round':'2nd Round','2nd Round':'Quarter-finals','Quarter-finals':'Semi-finals','Semi-finals':'Final'};
                            const next64={'1st Round':'2nd Round','2nd Round':'3rd Round','3rd Round':'Quarter-finals','Quarter-finals':'Semi-finals','Semi-finals':'Final'};
                            const next128={'1st Round':'2nd Round','2nd Round':'3rd Round','3rd Round':'4th Round','4th Round':'Quarter-finals','Quarter-finals':'Semi-finals','Semi-finals':'Final'};
                            const nextMap=drawSize>=128?next128:(drawSize>=64?next64:next32);
                            const nextRound=nextMap[t.bestMainRound];
                            if(nextRound) t.roundDisplay=qualDisplay?abbrevRound(nextRound)+' + '+qualDisplay:abbrevRound(nextRound);
                        }
                    }
                    const { dropDate }=_rtgs_computeDropDate(t);
                    t.dropDate = projection?.dates.get(t.archiveEvent?.key)?.drop || dropDate.toISOString().slice(0,10);
                    if (t.pointsExclusion) {
                        t.excludedPoints = t.points;
                        t.points = 0;
                    } else {
                        const key = t.archiveEvent?.key;
                        const official = awards?.get(key) ?? projection?.adjustments?.[key];
                        if (Number.isInteger(official) && official >= 0) t.points = official;
                    }
                });

                if (archivePlayer) {
                    const extras = reconciledCommitments ?? _rtgsReconcileCommitments(archivePlayer);
                    return _rtgsSelectCountable(_rtgsApplyCommitments(ts, archivePlayer, windowEndStr, extras));
                }
                return _rtgsSelectCountable(ts);
            }

            // Shared by the points ledger and hypothetical tournament/schedule results.
            function _rtgsSelectCountable(ts) {
                const mGS=[],m1000=[],opt=[],rest=[],finals=[],excluded=[];
                ts.forEach(t => {
                    const hasMD=!!t.bestMainRound || t.commitmentZero, up=t.tournament.toUpperCase();
                    if(t.pointsExclusion) excluded.push(t);
                    else if(t.wtaFinals) finals.push(t);
                    else if(t.isGS&&hasMD) mGS.push(t);
                    else if(t.category==='WTA 1000'&&hasMD&&_rtgs_mandatory1000Names.some(n=>up.includes(n.toUpperCase()))) m1000.push(t);
                    else if(t.category==='WTA 1000'&&hasMD&&_rtgs_optional1000Names.some(n=>up.includes(n.toUpperCase()))) opt.push(t);
                    else rest.push(t);
                });
                const byPriority = (a,b) => Number(!!b.commitmentZero) - Number(!!a.commitmentZero)
                    || b.points-a.points || (a.archiveEvent && b.archiveEvent ? a.date.localeCompare(b.date) : 0);
                m1000.sort(byPriority); opt.sort(byPriority);
                const c1000=m1000.slice(0,6), cOpt=opt.slice(0,1);
                mGS.sort((a,b)=>b.points-a.points);
                const mandatory1000=[...c1000,...cOpt].sort((a,b)=>b.points-a.points);
                const mandatory=[...mGS,...mandatory1000];
                const fillPool=[...m1000.slice(6),...opt.slice(1),...rest];
                fillPool.sort(byPriority);
                const filledCountable=fillPool.slice(0,Math.max(0,18-mandatory.length));
                const countable=[...mandatory,...filledCountable,...finals.sort((a,b)=>b.date.localeCompare(a.date)).slice(0,1)];
                const nonCountable=[...fillPool.slice(filledCountable.length), ...excluded];
                return {
                    countable,
                    nonCountable,
                    totalPoints: countable.reduce((sum,t)=>sum+t.points,0)
                };
            }

            function computeBest18(selectedPlayer, windowEndStr, savedMatches) {
                return _rtgsComputeBreakdown(selectedPlayer, windowEndStr, undefined, undefined, savedMatches).totalPoints;
            }

            function updateGSCutoffTables(selectedPlayer, savedMatches) {
                gsCutoffs.forEach(gs => {
                    ['q','md'].forEach(type => {
                        const cutoff = type==='q' ? gs.qCutoff : gs.mdCutoff;
                        const accEl = document.getElementById('gs-acc-'+type+'-'+gs.id);
                        const estEl = document.getElementById('gs-est-'+type+'-'+gs.id);
                        if (!accEl||!estEl) return;
                        if (!selectedPlayer||cutoff==='N/A') { accEl.textContent='-'; estEl.textContent='-'; estEl.style.color=''; estEl.style.fontWeight=''; return; }
                        const pts = computeBest18(selectedPlayer, cutoff, savedMatches);
                        accEl.textContent = pts;
                        const est = pts - (type==='q' ? _RTGS_GS_THRESHOLD_Q : _RTGS_GS_THRESHOLD_MD);
                        estEl.textContent = est;
                        estEl.style.fontWeight = 'bold';
                        estEl.style.color = est > 0 ? '#1a7a1a' : est >= -10 ? '#b8860b' : est >= -25 ? '#cc5500' : '#cc0000';
                    });
                });
            }

            // Road to GS
            function abbrevRound(r) {
                return r
                    .replace('WINNER', 'W')
                    .replace('Final', 'F')
                    .replace('Semi-finals', 'SF')
                    .replace('Quarter-finals', 'QF')
                    .replace('4th Round', '4th')
                    .replace('3rd Round', '3rd')
                    .replace('2nd Round', '2nd')
                    .replace('1st Round', '1st');
            }

            function _rtgsSelectedCutoff() {
                const select = document.getElementById('roadtogs-cutoff-select');
                const value = select ? select.value : 'live';
                if (!value || value === 'live') return null;
                const separator = value.lastIndexOf('-');
                if (separator < 1) return null;
                const gsId = value.slice(0, separator);
                const drawType = value.slice(separator + 1);
                const gs = gsCutoffs.find(item => item.id.toLowerCase() === gsId.toLowerCase());
                if (!gs || (drawType !== 'md' && drawType !== 'q')) return null;
                const cutoff = drawType === 'md' ? gs.mdCutoff : gs.qCutoff;
                if (!cutoff || cutoff === 'N/A') return null;
                return { cutoff, drawType, gs };
            }

            function _rtgsDropClass(dropDateStr) {
                if (!dropDateStr) return '';
                const today = new Date();
                today.setUTCHours(0,0,0,0);
                const in14 = new Date(today);
                in14.setUTCDate(today.getUTCDate() + 14);
                const in28 = new Date(today);
                in28.setUTCDate(today.getUTCDate() + 28);
                const dropDate = new Date(dropDateStr);
                if (dropDate <= in14) return ' class="rtgs-warn-14d"';
                if (dropDate <= in28) return ' class="rtgs-warn-28d"';
                return '';
            }

            function _rtgsCategoryKey(t) {
                if (t.isGS || t.category === 'GS') return 'GS';
                if (t.category === 'WTA 1000') return 'WTA 1000';
                if (t.category === 'WTA 500') return 'WTA 500';
                if (t.category === 'WTA 250') return 'WTA 250';
                if (t.category === 'WTA 125' || t.category === '125K' || t.category === '125K Series') return 'WTA 125';
                if (_RTGS_ITF_CATS_ALL.includes(t.category)) return 'ITF';
                return 'OTHER';
            }

            function _rtgsCategoryLabel(key) {
                if (key === 'GS') return 'Grand Slams';
                if (key === 'WTA 1000') return 'WTA 1000';
                if (key === 'WTA 500') return 'WTA 500';
                if (key === 'WTA 250') return 'WTA 250';
                if (key === 'WTA 125') return 'WTA 125';
                if (key === 'ITF') return 'ITF';
                return 'Other';
            }

            function _rtgsIsLocked(t) {
                const hasMainDraw = !!t.bestMainRound;
                return (t.isGS && hasMainDraw) || (t.category === 'WTA 1000' && hasMainDraw);
            }

            function _rtgsTournamentName(t) {
                return t.displayName || _formatTournName(t.tournament, t.category, t.matchType);
            }

            function _rtgsTournamentLabel(t, flaggedEvents) {
                const name = _rtgsTournamentName(t);
                if (!name) return '';
                let flag = '';
                if (flaggedEvents?.includes(t.archiveEvent?.key)) {
                    const cited = 'Result cited in ranking note';
                    const label = escapeHtml(window.WTARG_I18N?.translate(cited) ?? cited);
                    flag = ` <strong class="rtgs-ranking-flag" title="${label}" aria-label="${label}">!</strong>`;
                }
                const lock = _rtgsIsLocked(t)
                    ? ' <span class="rtgs-lock" title="Locked tournament" aria-label="Locked tournament">&#128274;&#65038;</span>' : '';
                return `${escapeHtml(name)}${flag}${lock}`;
            }

            function _rtgsAppendCategories(parts, list, tournamentLabel = _rtgsTournamentLabel) {
                const order = ['GS', 'WTA 1000', 'WTA 500', 'WTA 250', 'WTA 125', 'ITF', 'OTHER'];
                const groups = new Map();
                list.forEach(t => {
                    const key = _rtgsCategoryKey(t);
                    if (!groups.has(key)) groups.set(key, []);
                    groups.get(key).push(t);
                });
                order.forEach(key => {
                    const rows = groups.get(key) || [];
                    if (!rows.length) return;
                    parts.push(`<tr class="roadtogs-category-separator"><td colspan="5">${_rtgsCategoryLabel(key)}</td></tr>`);
                    rows.forEach(t => {
                        parts.push(`<tr><td>${escapeHtml(t.date)}</td><td>${tournamentLabel(t)}</td><td>${escapeHtml(t.roundDisplay)}</td><td>${escapeHtml(t.points)}</td><td${_rtgsDropClass(t.dropDate)}>${escapeHtml(t.dropDate)}</td></tr>`);
                    });
                });
            }

            function _rtgsRenderBreakdown(tbody, breakdown, includeNonCountable, tournamentLabel = _rtgsTournamentLabel) {
                if (!breakdown.countable.length && (!includeNonCountable || !breakdown.nonCountable.length)) {
                    tbody.innerHTML = '<tr><td colspan="5" class="cell-state-info">No countable tournaments found for this cutoff.</td></tr>';
                    return;
                }
                const parts = [];
                _rtgsAppendCategories(parts, breakdown.countable, tournamentLabel);
                if (includeNonCountable && breakdown.nonCountable.length) {
                    parts.push('<tr class="roadtogs-separator"><td colspan="5">NON-COUNTABLE TOURNAMENTS</td></tr>');
                    breakdown.nonCountable.forEach(t => {
                        const reason = t.pointsExclusion ? ` title="${escapeHtml(t.pointsExclusion)}"` : '';
                        parts.push(`<tr><td>${escapeHtml(t.date)}</td><td>${tournamentLabel(t)}</td><td>${escapeHtml(t.roundDisplay)}</td><td${reason}>${escapeHtml(t.points)}</td><td${_rtgsDropClass(t.dropDate)}>${escapeHtml(t.dropDate)}</td></tr>`);
                    });
                }
                tbody.innerHTML = parts.join('');
            }

            function _rtgsRankingGapNote(player, breakdown, cutoff, isLive) {
                const rankingDate = _rtgsArchive?.rankingDate;
                if (!rankingDate || !Number.isInteger(player?.rankingPoints) || cutoff < rankingDate
                    || (!isLive && cutoff !== rankingDate)) return null;

                const comparable = cutoff === rankingDate ? breakdown : _rtgsComputeBreakdown(player.key, rankingDate);
                const difference = player.rankingPoints - comparable.totalPoints;
                const note = !difference || player.rankingNote?.difference === difference ? player.rankingNote : null;
                const events = note?.events ?? [];
                const i18n = window.WTARG_I18N;
                const detail = (i18n?.language === 'es' ? note?.textEs : null) ?? note?.text;
                if (!difference) {
                    const hasReviewedResult = [...comparable.countable, ...comparable.nonCountable]
                        .some(t => events.includes(t.archiveEvent?.key));
                    return hasReviewedResult ? { text: detail, events } : null;
                }

                const points = Math.abs(difference);
                const comparison = `The WTA ranking gives ${player.name} ${points} ${points === 1 ? 'point' : 'points'} `
                    + `${difference > 0 ? 'more' : 'fewer'} than our breakdown calculates.`;
                const unconfirmed = 'The reason for the gap is still unconfirmed.';
                const summary = i18n?.translate(comparison) ?? comparison;
                const explanation = detail ?? i18n?.translate(unconfirmed) ?? unconfirmed;
                return { text: `${summary} ${explanation}`, events, missingEvent: note?.missingEvent };
            }

            function initRoadToGS() {
                window.addEventListener('wtarg-language-change', () => {
                    if (!document.getElementById('roadtogs-ranking-note').hidden) renderRoadToGS(true);
                });
                const cutoffSelect = document.getElementById('roadtogs-cutoff-select');
                if (cutoffSelect) {
                    $(cutoffSelect).select2({ minimumResultsForSearch: Infinity, width: '100%' });
                    $(cutoffSelect).on('change', () => {
                        if (profilePointsSelection) {
                            const url = new URL(location.href);
                            if (cutoffSelect.value === 'live') url.searchParams.delete('cutoff');
                            else url.searchParams.set('cutoff', cutoffSelect.value);
                            history.replaceState(history.state, '', url);
                        }
                        void renderRoadToGS();
                    });
                }
                const infoButton = document.querySelector('#profile-points .roadtogs-info-summary');
                const infoPanel = document.getElementById('roadtogs-info-panel');
                if (infoButton && infoPanel) {
                    infoButton.addEventListener('click', () => {
                        const expanded = infoButton.getAttribute('aria-expanded') === 'true';
                        infoButton.setAttribute('aria-expanded', String(!expanded));
                        infoPanel.hidden = expanded;
                    });
                }
            }

            let _rtgsRenderRequestSeq = 0;
            async function renderRoadToGS(quiet = false) {
                const requestSeq = ++_rtgsRenderRequestSeq;
                const selectedPlayer = profilePointsSelection?.key;
                const savedMatches = profilePointsSelection?.matches;
                const archivePlayer = _rtgsArchivePlayers.get(selectedPlayer);
                const tbody = document.getElementById('roadtogs-body');
                const rankingNote = document.getElementById('roadtogs-ranking-note');
                rankingNote.hidden = true;
                const selectedCutoff = _rtgsSelectedCutoff();
                const cutoff = selectedCutoff?.cutoff ?? new Date().toISOString().slice(0, 10);

                if (!selectedPlayer) {
                    tbody.replaceChildren();
                    document.getElementById('roadtogs-points-total').textContent = 'Points: 0';
                    updateGSCutoffTables('');
                    return;
                }

                if (quiet !== true) tbody.innerHTML = '<tr><td colspan="5" class="cell-state-info">Loading match history...</td></tr>';
                try {
                    if (!archivePlayer && !savedMatches) await loadMatchHistory();
                } catch (err) {
                    if (quiet === true || requestSeq !== _rtgsRenderRequestSeq) return;
                    console.error('Failed to load match history:', err);
                    tbody.innerHTML = '<tr><td colspan="5" class="cell-state-error">Failed to load match history. Please refresh and try again.</td></tr>';
                    document.getElementById('roadtogs-points-total').textContent = 'Points: 0';
                    updateGSCutoffTables('');
                    return;
                }
                if (requestSeq !== _rtgsRenderRequestSeq) return;
                const breakdown = _rtgsComputeBreakdown(selectedPlayer, cutoff, undefined, undefined, savedMatches,
                    !selectedCutoff);
                document.getElementById('roadtogs-points-total').textContent = 'Points: ' + breakdown.totalPoints;
                updateGSCutoffTables(selectedPlayer, savedMatches);
                renderPointsRows(tbody, rankingNote, archivePlayer, breakdown, cutoff, !selectedCutoff);
            }

            function renderPointsRows(tbody, rankingNote, archivePlayer, breakdown, cutoff, isLive) {
                const note = _rtgsRankingGapNote(archivePlayer, breakdown, cutoff, isLive);
                _rtgsRenderBreakdown(tbody, breakdown, true, t => _rtgsTournamentLabel(t, note?.events));
                const caption = rankingNote.firstElementChild;
                caption.textContent = note?.text ?? '';
                const missingAt = note?.missingEvent ? note.text.indexOf(note.missingEvent) : -1;
                if (missingAt >= 0) {
                    const end = missingAt + note.missingEvent.length;
                    const flag = document.createElement('strong');
                    flag.className = 'rtgs-ranking-flag';
                    flag.title = 'Result missing from match archive';
                    flag.textContent = ' !';
                    caption.replaceChildren(note.text.slice(0, end), flag, note.text.slice(end));
                }
                rankingNote.hidden = !note;
            }

            if (['interactive', 'complete'].includes(document.readyState)) initRoadToGS();
            else document.addEventListener('DOMContentLoaded', initRoadToGS);
