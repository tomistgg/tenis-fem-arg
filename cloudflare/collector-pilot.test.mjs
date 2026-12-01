import assert from "node:assert/strict";
import test from "node:test";
import { createHandler, TARGETS } from "./collector-pilot.mjs";

const env = { PILOT_TOKEN: "random-test-token-with-at-least-24-characters" };
const request = (path, options = {}) => new Request(`https://pilot.invalid${path}`, {
    headers: { "x-pilot-token": env.PILOT_TOKEN }, ...options,
});

test("no upstream request for missing authorization, methods, queries or unknown targets", async () => {
    const handler = createHandler(() => assert.fail("Unexpected upstream request"));
    assert.equal((await handler(new Request("https://pilot.invalid/probe/wta-calendar"), env)).status, 403);
    assert.equal((await handler(request("/probe/wta-calendar"), {})).status, 403);
    assert.equal((await handler(request("/probe/wta-calendar", { method: "POST" }), env)).status, 405);
    assert.equal((await handler(request("/probe/wta-calendar?url=https://other.invalid"), env)).status, 400);
    assert.equal((await handler(request("/probe/unknown"), env)).status, 404);
    assert.equal((await handler(request("/probe/constructor"), env)).status, 404);
    assert.equal((await (await handler(request("/health"))).json()).database_bindings, false);
});

test("only the fixed URL and approved request headers reach upstream", async () => {
    let calls = 0;
    const handler = createHandler(async (url, options) => {
        calls++;
        assert.equal(url, TARGETS["wta-calendar"].url);
        assert.equal(options.redirect, "manual");
        assert.equal(options.cache, "no-store");
        assert.equal(options.headers.account, "wta");
        assert.equal(options.headers["x-pilot-token"], undefined);
        assert.equal(options.headers.Cookie, undefined);
        return Response.json({ content: [{ id: 1 }], pageInfo: { numEntries: 1 } });
    });
    const result = await (await handler(request("/probe/wta-calendar"), env)).json();
    assert.equal(calls, 1);
    assert.equal(result.transport_valid, true);
    assert.equal(result.domain_complete, null);
    assert.equal(result.array_lengths.content, 1);
    assert.equal(result.sha256.length, 64);
    assert.deepEqual(JSON.parse(result.body_text).content, [{ id: 1 }]);
});

test("redirects, error statuses, invalid JSON and HTML never become successful JSON data", async () => {
    for (const response of [
        new Response(null, { status: 302, headers: { Location: "https://other.invalid" } }),
        new Response("blocked", { status: 403 }),
        new Response("<html>challenge</html>", { headers: { "Content-Type": "text/html" } }),
        new Response("invalid JSON"), Response.json(null),
    ]) {
        let calls = 0;
        const handler = createHandler(async () => { calls++; return response; });
        const result = await (await handler(request("/probe/itf-calendar"), env)).json();
        assert.equal(calls, 1);
        assert.equal(result.transport_valid, false);
        assert.equal(result.body_text, undefined);
        assert.ok(result.error);
    }
});

test("oversized response streams stop before parsing or returning a body", async () => {
    for (const response of [
        new Response("{}", { headers: { "Content-Length": "8000001" } }),
        new Response(new ReadableStream({ start(controller) {
            controller.enqueue(new Uint8Array(8_000_001)); controller.close();
        } })),
    ]) {
        const handler = createHandler(async () => response);
        const result = await (await handler(request("/probe/itf-calendar"), env)).json();
        assert.equal(result.transport_valid, false);
        assert.match(result.error, /byte limit/);
        assert.equal(result.body_text, undefined);
    }
});

test("PDFs retain exact bytes and HTML profiles preserve their parser input", async () => {
    const pdf = "%PDF-1.7\nexample";
    let handler = createHandler(async () => new Response(pdf));
    let result = await (await handler(request("/probe/wta-pdf-qs"), env)).json();
    assert.equal(result.transport_valid, true);
    assert.equal(Buffer.from(result.body_base64, "base64").toString(), pdf);
    handler = createHandler(async () => new Response("<html>no PDF</html>"));
    result = await (await handler(request("/probe/wta-pdf-mds"), env)).json();
    assert.equal(result.transport_valid, false);
    assert.equal(result.body_base64, undefined);
    handler = createHandler(async () => new Response("<html><script>var props={\"wtnSingles\":12.3};</script></html>"));
    result = await (await handler(request("/probe/itf-wtn"), env)).json();
    assert.equal(result.transport_valid, true);
    assert.match(result.body_text, /wtnSingles/);
    handler = createHandler(async () => new Response("<html>Incapsula incident ID</html>"));
    result = await (await handler(request("/probe/itf-wtn"), env)).json();
    assert.equal(result.transport_valid, false);
    assert.equal(result.body_text, undefined);
    handler = createHandler(async () => new Response(
        `<html><script src="/_Incapsula_Resource"></script>${" ".repeat(4096)}` +
        '<script>var props={"wtnSingles":12.3};</script></html>',
    ));
    result = await (await handler(request("/probe/itf-wtn"), env)).json();
    assert.equal(result.transport_valid, true);
});

test("upstream failure or abort is reported without retrying", async () => {
    for (const error of [new Error("Network unavailable"), new DOMException("Aborted", "AbortError")]) {
        let calls = 0;
        const handler = createHandler(async () => { calls++; throw error; });
        const result = await (await handler(request("/probe/itf-mds"), env)).json();
        assert.equal(calls, 1);
        assert.equal(result.transport_valid, false);
        assert.ok(result.error);
    }
});
