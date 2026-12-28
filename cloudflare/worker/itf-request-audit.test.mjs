import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import test from "node:test";
import { browserItfData } from "./itf-calendar-entries.mjs";
import { appendItfBrowserAttempts, itfBrowserScript } from "./itf-request-audit.mjs";

const origin = "https://www.world.tennis";
const calendar = new URL("/tennis/api/TournamentApi/GetCalendar?skip=125", origin);
const start = Date.parse("2026-12-28T15:00:00Z");

function browserPage() {
    const cdp = new EventEmitter();
    let enabled = false, offset = 0;
    cdp.send = async method => {
        assert.equal(method, "Network.enable");
        enabled = true;
    };
    cdp.detach = async () => { enabled = false; };
    const request = (requestId, url, type, redirectResponse) => {
        assert.ok(enabled);
        cdp.emit("Network.requestWillBeSent", { requestId, request: { url, method: "GET" },
            wallTime: (start + offset++ * 125) / 1000, type, redirectResponse });
    };
    const respond = (requestId, mimeType, extra = {}) => {
        cdp.emit("Network.responseReceived", { requestId, response: { status: 200, mimeType, ...extra } });
        cdp.emit("Network.loadingFinished", { requestId });
    };
    const page = {
        context: () => ({ newCDPSession: async () => cdp }),
        async goto(url) {
            request("page", url, "Document");
            respond("page", "text/html");
            request("asset", "https://cdn-assets-general.world.tennis/file?token=private", "Script");
            request("asset", "https://www.itftennis.com/file.js", "Script", { status: 302 });
            respond("asset", "text/javascript", { fromDiskCache: true });
            request("style", origin + "/style.css", "Stylesheet");
            cdp.emit("Network.requestServedFromCache", { requestId: "style" });
            respond("style", "text/css");
            request("excluded", "https://world.tennis.example.org/other", "Image");
            request("lost", origin + "/missing.png", "Image");
            cdp.emit("Network.loadingFailed", { requestId: "lost", errorText: "net::ERR_CONNECTION_RESET" });
            request("timeout", origin + "/slow", "Fetch");
            cdp.emit("Network.loadingFailed", { requestId: "timeout", errorText: "net::ERR_TIMED_OUT" });
            return { headers: () => ({}), ok: () => true };
        },
        async evaluate(_fetch, path) {
            request("api", origin + path, "Fetch");
            respond("api", "text/html");
            return { status: 200, contentType: "text/html", sample: "<html>Access denied private</html>" };
        },
    };
    return { page, detached: () => !enabled };
}

test("the browser records every ITF start once and keeps the sampled API failure for the alert", async () => {
    const { page, detached } = browserPage();
    const browser = { async script(code) {
        return Response.json({ result: await Function("return " + code)()({ page }) });
    } };
    const attempts = [];
    await assert.rejects(browserItfData(browser, calendar, start, attempts), { blocked: true });
    assert.ok(detached());
    assert.deepEqual(attempts.map(r => [r.operation, r.outcome, r.http_status]), [
        ["Page", "http_success", 200], ["Other", "redirects", 302], ["Other", "cache_hits", 200],
        ["Other", "cache_hits", 200], ["Other", "network_errors", null], ["Other", "timeouts", null],
        ["GetCalendar", "html_blocks", 200],
    ]);
    assert.deepEqual(attempts.map(r => Date.parse(r.timestamp) - start), [0, 125, 250, 375, 625, 750, 875]);
    assert.equal(attempts.at(-1).reason, "access_denied");
    assert.deepEqual(attempts.at(-1).parameters, { skip: "125" });
    assert.doesNotMatch(JSON.stringify(attempts), /private|token|example\.org/);
});

test("a failed browser task still exports its observed requests with the schedule purpose", async () => {
    const { page, detached } = browserPage();
    const code = itfBrowserScript("async ({ page }, url) => { await page.goto(url); throw new Error(); }", origin);
    const result = await Function("return " + code)()({ page });
    const attempts = [];
    appendItfBrowserAttempts(attempts, result, "order_of_play");
    assert.ok(detached());
    assert.equal(attempts.length, 6);
    assert.ok(attempts.every(r => r.purpose === "order_of_play"));
});
