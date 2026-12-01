"use strict";

const assert = require("node:assert/strict");
const { test } = require("node:test");
const { Readable, Writable } = require("node:stream");
const { MAX_REQUEST_BYTES, MAX_RESPONSE_BYTES, validateStatement, validateRequest, readLines, runBridge } = require("./d1-bridge.cjs");

const query = (id = 1) => ({ id, op: "query", sql: "SELECT ?", params: ["value"] });

function fixture(commands, { failure = false, large = false, startupFailure = false, signal } = {}) {
    const calls = [], lines = [], diagnostics = [];
    let disposed = 0;
    const db = { prepare(sql) { return { bind(...params) { calls.push({ sql, params }); return { async run() {
        if (failure) throw new Error("Bearer PRIVATE-TOKEN must never escape");
        return large ? { result: "x".repeat(MAX_RESPONSE_BYTES) } : { success: true, results: [{ value: params[0] }] };
    } }; } }; }, async batch(statements) { calls.push({ batch: statements.length }); return [{ success: true }]; } };
    const input = Readable.from(commands.map(command => typeof command === "string" ? command : JSON.stringify(command) + "\n"));
    const output = new Writable({ write(chunk, _encoding, callback) { lines.push(chunk.toString()); callback(); } });
    const errorOutput = { write(message) { diagnostics.push(message); } };
    const running = runBridge({ input, output, errorOutput, signal, async createProxy() {
        if (startupFailure) throw new Error("PRIVATE-TOKEN startup error");
        return { env: { ENTRY_LISTS_DB: db }, async dispose() { disposed += 1; } };
    } });
    return { running, calls, lines, diagnostics, get disposed() { return disposed; } };
}

test("query, batch and close preserve IDs and dispose once without executing after close", async () => {
    const f = fixture([query(), { id: "batch", op: "batch", statements: [{ sql: "SELECT ?", params: [true] }] },
        { id: 3, op: "close" }, query(4)]);
    assert.equal(await f.running, true);
    const replies = f.lines.map(JSON.parse);
    assert.deepEqual(replies[0], { ready: true });
    assert.deepEqual(replies.slice(1).map(reply => [reply.id, reply.ok]), [[1, true], ["batch", true], [3, true]]);
    assert.deepEqual(f.calls, [{ sql: "SELECT ?", params: ["value"] }, { sql: "SELECT ?", params: [1] }, { batch: 1 }]);
    assert.equal(f.disposed, 1);
});

test("EOF accepts a final newline-free request and always disposes", async () => {
    const f = fixture([JSON.stringify(query())]);
    assert.equal(await f.running, true);
    assert.equal(f.lines.map(JSON.parse)[1].ok, true);
    assert.equal(f.disposed, 1);
});

test("database and oversized response failures return only a generic message", async () => {
    for (const options of [{ failure: true }, { large: true }]) {
        const f = fixture([query()], options);
        assert.equal(await f.running, true);
        assert.deepEqual(f.lines.map(JSON.parse)[1], { id: 1, ok: false, error: "D1 request failed." });
        assert.equal(f.disposed, 1);
        assert.equal(f.lines.join("").includes("PRIVATE-TOKEN"), false);
    }
});

test("malformed JSON and invalid requests never reach D1", async () => {
    const f = fixture(["not JSON\n", { ...query(2), extra: "not accepted" }, { id: 3, op: "unknown" }]);
    assert.equal(await f.running, true);
    assert.equal(f.lines.map(JSON.parse).slice(1).every(reply => reply.ok === false), true);
    assert.equal(f.calls.length, 0);
    assert.equal(f.disposed, 1);
});

test("SQL, parameter and batch limits reject nonfinite/nested/oversized values", () => {
    for (const request of [
        { ...query(), sql: "x".repeat(100001) }, { ...query(), params: Array(101).fill(0) },
        { ...query(), params: [Infinity] }, { ...query(), params: [NaN] }, { ...query(), params: [{}] },
        { ...query(), params: [[]] }, { ...query(), params: ["x".repeat(1900001)] },
        { ...query(), id: "x".repeat(257) }, { ...query(), id: {} },
        { id: 1, op: "batch", statements: [] },
        { id: 1, op: "batch", statements: Array(36).fill({ sql: "SELECT 1", params: [] }) },
    ]) assert.throws(() => validateRequest(request), /D1 request failed/);
    assert.doesNotThrow(() => validateStatement({ sql: "SELECT ?", params: [null, true, false, "", -1, 1.5] }));
});

test("request framing handles split UTF-8 and multiple lines while enforcing bytes", async () => {
    const raw = Buffer.from(JSON.stringify({ ...query(), params: ["é"] }) + "\n" + JSON.stringify(query(2)));
    const lines = [];
    for await (const line of readLines(Readable.from([raw.subarray(0, 20), raw.subarray(20)]))) lines.push(JSON.parse(line));
    assert.deepEqual(lines.map(line => line.id), [1, 2]);
    const oversize = fixture(["x".repeat(MAX_REQUEST_BYTES + 1)]);
    assert.equal(await oversize.running, false);
    assert.equal(oversize.disposed, 1);
    assert.equal(oversize.calls.length, 0);
    assert.deepEqual(oversize.diagnostics, ["D1 request failed.\n"]);
});

test("invalid UTF-8 fails closed and disposes", async () => {
    const input = Readable.from([Buffer.from([0xff, 10])]);
    let disposed = false;
    const diagnostics = [];
    const okay = await runBridge({ input, output: new Writable({ write(_c, _e, cb) { cb(); } }),
        errorOutput: { write(value) { diagnostics.push(value); } },
        createProxy: async () => ({ env: { ENTRY_LISTS_DB: { prepare() {}, batch() {} } },
            async dispose() { disposed = true; } }) });
    assert.equal(okay, false);
    assert.equal(disposed, true);
    assert.deepEqual(diagnostics, ["D1 request failed.\n"]);
});

test("startup failures are sanitized and an aborted session disposes its proxy", async () => {
    const failed = fixture([], { startupFailure: true });
    assert.equal(await failed.running, false);
    assert.deepEqual(failed.diagnostics, ["D1 request failed.\n"]);
    const controller = new AbortController();
    controller.abort();
    const aborted = fixture([query()], { signal: controller.signal });
    assert.equal(await aborted.running, true);
    assert.equal(aborted.calls.length, 0);
    assert.equal(aborted.disposed, 1);
    assert.equal(aborted.lines.length, 0);
});
