                    (function() {
                        var tsData = window.WTARG_DATA.tstrength;
                        var wtnData = window.WTARG_DATA.wtnTournamentGm || [];
                        var tsMode = 'wta';
                        var tsSort = 'date';
                        var tsView = 'MD'; // 'MD' or 'Q'
                        window.__wtargTStrengthSort = tsSort;
                        window.__wtargTStrengthView = tsView;
                        window.__wtargTStrengthMode = tsMode;
                        var levelColors = {"WTA 1000":"#d946ef55","WTA 500":"#aa00ff88","WTA 250":"#0055ff88","WTA 125":"#ffaa0088",
                            "W100":"#f9731688","W75":"#f59e0b88","W50":"#84cc1688","W35":"#22c55e88","W15":"#06b6d488"};
                        var surfaceColors = {"Hard":"#0055ff88","Clay":"#ff550088","Grass":"#00bb3388","Carpet":"#aa00ff88"};
                        var regionColors = {"Europe":"#0055ff88","North America":"#ff111188","South America":"#00bb3388","Asia":"#ffaa0088","Oceania":"#aa00ff88","Middle East":"#ff660088","Africa":"#ff330088"};

                        function tsEscapeHtml(value) {
                            return String(value ?? '').replace(/[&<>"']/g, ch => ({
                                '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
                            }[ch]));
                        }

                        function tsGradient(val, minV, maxV) {
                            if (maxV <= minV) return '#f1f5f9';
                            var t = (val - minV) / (maxV - minV);
                            t = Math.max(0, Math.min(1, t));
                            var r, g, b;
                            if (t < 0.5) {
                                var p = t * 2;
                                r = Math.round(0 + p * (255 - 0));
                                g = Math.round(200 + p * (220 - 200));
                                b = Math.round(0 + p * (0 - 0));
                            } else {
                                var p = (t - 0.5) * 2;
                                r = Math.round(255 + p * (220 - 255));
                                g = Math.round(220 + p * (0 - 220));
                                b = Math.round(0 + p * (0 - 0));
                            }
                            return 'rgba(' + r + ',' + g + ',' + b + ',0.50)';
                        }

                        window.tsToggleSort = function() {
                            tsSort = tsSort === 'strength' ? 'date' : 'strength';
                            window.__wtargTStrengthSort = tsSort;
                            document.getElementById('ts-sort-toggle').textContent = tsSort === 'strength' ? 'Order by Date' : 'Order by Strength';
                            tsRender();
                        };

                        function tsUpdateViewToggle() {
                            var btn = document.getElementById('ts-view-toggle');
                            if (!btn) return;
                            btn.textContent = (tsView === 'MD') ? 'View Qualy' : 'View MD';
                        }

                        window.tsToggleView = function() {
                            tsView = (tsView === 'MD') ? 'Q' : 'MD';
                            window.__wtargTStrengthView = tsView;
                            tsUpdateViewToggle();
                            tsRender();
                        };

                        window.tsSetMode = function(mode) {
                            tsMode = mode === 'wtn' ? 'wtn' : 'wta';
                            window.__wtargTStrengthMode = tsMode;
                            var year = document.getElementById('ts-filter-year');
                            var level = document.getElementById('ts-filter-level');
                            var data = tsMode === 'wtn' ? wtnData : tsData;
                            var years = [...new Set(data.map(t => t.year).filter(Boolean))].sort().reverse();
                            var levels = [...new Set(data.map(t => t.level).filter(Boolean))].sort();
                            year.innerHTML = years.map(y => '<option value="' + tsEscapeHtml(y) + '">' + tsEscapeHtml(y) + '</option>').join('');
                            level.innerHTML = '<option value="">All Levels</option>' + levels.map(l => '<option value="' + tsEscapeHtml(l) + '">' + tsEscapeHtml(l) + '</option>').join('');
                            document.getElementById('ts-mode-wta').classList.toggle('active', tsMode === 'wta');
                            document.getElementById('ts-mode-wtn').classList.toggle('active', tsMode === 'wtn');
                            document.getElementById('ts-mode-wta').setAttribute('aria-pressed', tsMode === 'wta');
                            document.getElementById('ts-mode-wtn').setAttribute('aria-pressed', tsMode === 'wtn');
                            document.querySelector('#view-tstrength .ts-explanation').hidden = tsMode === 'wtn';
                            document.getElementById('tstrength-table').classList.toggle('wtn-mode', tsMode === 'wtn');
                            document.getElementById('tstrength-headings').innerHTML = tsMode === 'wtn'
                                ? '<th>#</th><th>GM</th><th>Date</th><th>Tournament</th><th>Level</th><th>Region</th>'
                                : '<th>#</th><th>GM</th><th>HM</th><th>Date</th><th>Tournament</th><th>Level</th><th>Region</th><th data-i18n-key="WTA Tournament Strength|Draw">Draw</th>';
                            tsRender();
                        };

                        window.__restoreTStrengthState = function(params) {
                            window.tsSetMode(params.get('mode'));
                            function setSelectFromParam(id, paramName) {
                                var el = document.getElementById(id);
                                if (!el || !params.has(paramName)) return;
                                if (window.setSelectValueFromSlug) {
                                    setSelectValueFromSlug(el, params.get(paramName));
                                    return;
                                }
                                el.value = params.get(paramName) || el.value;
                            }
                            setSelectFromParam('ts-filter-year', 'year');
                            setSelectFromParam('ts-filter-level', 'level');
                            setSelectFromParam('ts-filter-surface', 'surface');
                            setSelectFromParam('ts-filter-region', 'region');
                            var draw = (params.get('draw') || '').toUpperCase();
                            if (draw === 'Q' || draw === 'QUALY') tsView = 'Q';
                            else if (draw === 'MD' || draw === 'M') tsView = 'MD';
                            var sort = (params.get('sort') || '').toLowerCase();
                            if (sort === 'strength' || sort === 'date') tsSort = sort;
                            window.__wtargTStrengthSort = tsSort;
                            window.__wtargTStrengthView = tsView;
                            document.getElementById('ts-sort-toggle').textContent = tsSort === 'strength' ? 'Order by Date' : 'Order by Strength';
                            tsUpdateViewToggle();
                            tsRender();
                        };

                        window.tsRender = function() {
                            var fy = document.getElementById('ts-filter-year').value;
                            var fl = document.getElementById('ts-filter-level').value;
                            var fs = document.getElementById('ts-filter-surface').value;
                            var fr = document.getElementById('ts-filter-region').value;
                            var filtered = (tsMode === 'wtn' ? wtnData : tsData).filter(function(t) {
                                if ((t.year || '2025') !== fy) return false;
                                if (fl && t.level !== fl) return false;
                                if (fs && t.surface !== fs) return false;
                                if (fr && t.region !== fr) return false;
                                var d = (t.draw || 'MD');
                                if (tsView === 'Q') return d === 'Q' || d === 'QUALY';
                                return d === 'MD' || d === 'M' || d === 'MAIN';
                            });
                            if (tsSort === 'strength') {
                                filtered.sort(function(a, b) { return a.gm - b.gm; });
                            } else {
                                filtered.sort(function(a, b) { return a.startDate < b.startDate ? -1 : a.startDate > b.startDate ? 1 : 0; });
                            }
                            var gmVals = filtered.map(function(t) { return t.gm; });
                            var hmVals = filtered.map(function(t) { return t.hm; });
                            var gmMin = Math.min.apply(null, gmVals), gmMax = Math.max.apply(null, gmVals);
                            var hmMin = Math.min.apply(null, hmVals), hmMax = Math.max.apply(null, hmVals);
                            var tbody = document.getElementById('tstrength-tbody');
                            var html = '';
                            var isMobile = window.innerWidth <= 768;
                            var regionShort = {"North America":"NA","South America":"SA","Central America":"CA","Caribbean":"Carib","Middle East":"ME","Europe":"EU","Asia":"AS","Oceania":"OC","Africa":"AF"};
                            var months = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
                            function ordinal(d) { var s = ['th','st','nd','rd']; var v = d % 100; return d + (s[(v-20)%10] || s[v] || s[0]); }
                            function fmtDate(ds) {
                                var p = ds.split('-'); var m = parseInt(p[1],10)-1; var d = parseInt(p[2],10);
                                return months[m] + ' ' + ordinal(d);
                            }
                            function cleanName(n) {
                                var cleaned = n.replace(/\s*\d{3}\s*/g, ' ').replace(/\s+/g,' ').trim();
                                var hashMatch = n.match(/#\d+/);
                                if (hashMatch && cleaned.indexOf(hashMatch[0]) === -1) cleaned += ' ' + hashMatch[0];
                                return cleaned;
                            }
                            if (tsMode === 'wtn') {
                                for (var j = 0; j < filtered.length; j++) {
                                    var wt = filtered[j];
                                    var wtGm = tsGradient(wt.gm, gmMin, gmMax);
                                    var wtSurface = surfaceColors[wt.surface] || '';
                                    var wtLevel = levelColors[wt.level] || '';
                                    var wtRegion = regionColors[wt.region] || '';
                                    var wtLevelText = isMobile ? wt.level.replace('WTA ', '') : wt.level;
                                    var wtRegionText = isMobile ? (regionShort[wt.region] || wt.region || '') : (wt.region || '');
                                    html += '<tr><td class="ts-rank-num">' + (j + 1) + '</td>';
                                    html += '<td class="ts-gm" style="background:' + wtGm + '">' + tsEscapeHtml(wt.gm.toFixed(2));
                                    if (wt.status !== 'complete') {
                                        var coverage = 'Estimated (' + wt.wtnPlayerCount + '/' + wt.playerCount + ' WTNs)';
                                        html += '<br><small>' + tsEscapeHtml(coverage) + '</small>';
                                    }
                                    html += '</td>';
                                    html += '<td>' + tsEscapeHtml(wt.startDate ? fmtDate(wt.startDate) : '') + '</td>';
                                    html += '<td class="ts-name" style="background:' + wtSurface + '">' + tsEscapeHtml(wt.name) + '</td>';
                                    html += '<td style="background:' + wtLevel + '">' + tsEscapeHtml(wtLevelText) + '</td>';
                                    html += '<td style="background:' + wtRegion + '">' + tsEscapeHtml(wtRegionText) + '</td></tr>';
                                }
                                tbody.innerHTML = html || '<tr><td colspan="6">No saved GM values for these filters.</td></tr>';
                                if (window.syncUrlStateForTab) window.syncUrlStateForTab('tstrength');
                                return;
                            }
                            for (var i = 0; i < filtered.length; i++) {
                                var t = filtered[i];
                                var lc = levelColors[t.level] || '';
                                var sc = surfaceColors[t.surface] || '';
                                var rc = regionColors[t.region] || '';
                                var gmBg = tsGradient(t.gm, gmMin, gmMax);
                                var hmBg = tsGradient(t.hm, hmMin, hmMax);
                                var dateStr = fmtDate(t.startDate);
                                var levelStr = isMobile ? t.level.replace('WTA ','') : t.level;
                                var regionStr = isMobile ? (regionShort[t.region] || t.region || '') : (t.region || '');
                                var nameStr = cleanName(t.name);
                                html += '<tr>';
                                html += '<td class="ts-rank-num">' + (i + 1) + '</td>';
                                html += '<td class="ts-gm" style="background:' + gmBg + '">' + tsEscapeHtml(t.gm) + '</td>';
                                html += '<td class="ts-hm" style="background:' + hmBg + '">' + tsEscapeHtml(t.hm) + '</td>';
                                html += '<td>' + tsEscapeHtml(dateStr) + '</td>';
                                html += '<td class="ts-name" style="background:' + sc + '">' + tsEscapeHtml(nameStr) + '</td>';
                                html += '<td style="background:' + lc + '">' + tsEscapeHtml(levelStr) + '</td>';
                                html += '<td style="background:' + rc + '">' + tsEscapeHtml(regionStr) + '</td>';
                                html += '<td>' + tsEscapeHtml(t.playerCount) + '</td>';
                                html += '</tr>';
                            }
                            tbody.innerHTML = html;
                            window.__wtargTStrengthSort = tsSort;
                            window.__wtargTStrengthView = tsView;
                            if (window.syncUrlStateForTab) window.syncUrlStateForTab('tstrength');
                        };
                        tsUpdateViewToggle();
                        window.tsSetMode('wta');
                    })();
                    
