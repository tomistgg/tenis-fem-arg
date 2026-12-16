// Browser Run evaluates this source in a separate runtime from the bundled Worker.
const BROWSER_SCHEDULE = String.raw`async ({ page }, { url, key, today, tomorrow }) => {
    const api = "/tennis/api/TournamentApi/GetOrderOfPlay";
    const attempts = [], schedules = new Map();
    const onResponse = response => {
        const target = new URL(response.url());
        if (target.origin !== "https://www.world.tennis" || ![api, api + "Days"].includes(target.pathname)) return;
        const status = response.status();
        const contentType = response.headers()["content-type"] || "";
        const parameters = target.pathname === api ? { orderOfPlayDayId: target.searchParams.get("orderOfPlayDayId") }
            : { tournamentKey: target.searchParams.get("tournamentKey") };
        attempts.push({ path: target.pathname, parameters, status, contentType });
        if (target.pathname === api) schedules.set(target.searchParams.get("orderOfPlayDayId"), response);
    };
    page.on("response", onResponse);
    try {
        const responses = await Promise.all([
            page.waitForResponse(response => {
                const target = new URL(response.url());
                return target.origin === "https://www.world.tennis" && target.pathname === api + "Days" &&
                    target.searchParams.get("tournamentKey")?.toLowerCase() === key;
            }, { timeout: 12000 }),
            page.goto(url, { waitUntil: "domcontentloaded", timeout: 12000 }),
        ]);
        if (!responses[0].ok() || !responses[0].headers()["content-type"]?.includes("json")) return { attempts };
        const list = await responses[0].json();
        if (!Array.isArray(list)) return { attempts };
        await page.locator('a[href*="/order-of-play/print/"]').first()
            .waitFor({ state: "attached", timeout: 3500 }).catch(() => {});
        const days = [];
        for (const { playDate, orderOfPlayDayId: id } of list) {
            const date = playDate?.slice(0, 10);
            if (!date || date < today || date > tomorrow || !Number.isSafeInteger(id) || id < 1) continue;
            const initial = schedules.get(String(id));
            const courts = initial?.ok() && initial.headers()["content-type"]?.includes("json")
                ? await initial.json() : await page.evaluate(async path => {
                    const response = await fetch(path, { headers: { "Content-Type": "application/json" } });
                    return response.ok && response.headers.get("content-type")?.includes("json")
                        ? response.json() : null;
                }, api + "?orderOfPlayDayId=" + id);
            if (!Array.isArray(courts)) return { attempts };
            days.push({ date, id, courts });
        }
        return { attempts, days };
    } catch {
        return { attempts };
    } finally {
        page.off("response", onResponse);
    }
}`;

export function itfScheduleBrowser(binding) {
    let sessionId, targetId, deadline;
    return {
        async read(input) {
            const now = Date.now();
            deadline ||= now + 45000;
            const remaining = deadline - now;
            if (remaining < 8000) throw new Error("ITF schedule browser time allowance reached.");
            const options = sessionId ? { sessionId, targetId } : { keepAlive: 30000 };
            const code = `async (context) => (${BROWSER_SCHEDULE})(context, ${JSON.stringify(input)})`;
            const response = await binding.script(code, { ...options, library: "playwright",
                timeout: Math.min(18000, remaining) });
            sessionId ||= response.headers.get("cf-browser-session-id");
            targetId ||= response.headers.get("cf-browser-target-id");
            if (!response.ok) throw new Error(`ITF Browser Run session returned HTTP ${response.status}.`);
            return (await response.json()).result;
        },
        async close() {
            if (sessionId) await binding.closeSession(sessionId);
        },
    };
}
