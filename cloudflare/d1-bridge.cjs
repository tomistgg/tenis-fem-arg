"use strict";

const { readFileSync, realpathSync } = require("node:fs");
const { isAbsolute, dirname, resolve } = require("node:path");

const MAX_REQUEST_BYTES = 1_100_000;
const MAX_RESPONSE_BYTES = 5_000_000;
const FAILURE = "D1 request failed.";

function object(value) {
    return value !== null && typeof value === "object" && !Array.isArray(value);
}

function keys(value, expected) {
    return object(value) && Object.keys(value).length === expected.length && expected.every(key => Object.hasOwn(value, key));
}

function validateStatement(statement) {
    if (!keys(statement, ["sql", "params"]) || typeof statement.sql !== "string" || !statement.sql.trim() ||
        Buffer.byteLength(statement.sql) > 100_000 || !Array.isArray(statement.params) || statement.params.length > 100 ||
        statement.params.some(value => !(value === null || typeof value === "boolean" ||
            typeof value === "number" && Number.isFinite(value) ||
            typeof value === "string" && Buffer.byteLength(value) <= 1_900_000))) {
        throw new Error(FAILURE);
    }
    return statement;
}

function validateRequest(request) {
    if (!object(request) || !(typeof request.id === "string" && Buffer.byteLength(request.id) <= 256 ||
        Number.isSafeInteger(request.id))) throw new Error(FAILURE);
    if (request.op === "close" && keys(request, ["id", "op"])) return request;
    if (request.op === "query" && keys(request, ["id", "op", "sql", "params"])) {
        validateStatement({ sql: request.sql, params: request.params });
        return request;
    }
    if (request.op === "batch" && keys(request, ["id", "op", "statements"]) &&
        Array.isArray(request.statements) && request.statements.length > 0 && request.statements.length <= 35) {
        request.statements.forEach(validateStatement);
        return request;
    }
    throw new Error(FAILURE);
}

async function* readLines(input) {
    let pending = [], bytes = 0;
    for await (const chunk of input) {
        const data = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
        let start = 0;
        for (let end = data.indexOf(10, start); ; end = data.indexOf(10, start)) {
            const segment = data.subarray(start, end < 0 ? data.length : end);
            bytes += segment.length;
            if (bytes > MAX_REQUEST_BYTES) throw new Error(FAILURE);
            pending.push(segment);
            if (end < 0) break;
            yield new TextDecoder("utf-8", { fatal: true }).decode(Buffer.concat(pending, bytes));
            pending = [];
            bytes = 0;
            start = end + 1;
        }
    }
    if (bytes) yield new TextDecoder("utf-8", { fatal: true }).decode(Buffer.concat(pending, bytes));
}

function send(output, value) {
    const line = JSON.stringify(value) + "\n";
    if (Buffer.byteLength(line) > MAX_RESPONSE_BYTES) throw new Error(FAILURE);
    return new Promise((resolveWrite, rejectWrite) => output.write(line, error => error ? rejectWrite(error) : resolveWrite()));
}

async function runBridge({ input, output, errorOutput, createProxy, signal }) {
    let proxy, disposal;
    const dispose = () => proxy ? disposal ||= Promise.resolve().then(() => proxy.dispose()) : Promise.resolve();
    const abort = () => {
        input.destroy();
        void dispose().catch(() => {});
    };
    signal?.addEventListener("abort", abort, { once: true });
    try {
        proxy = await createProxy();
        if (signal?.aborted) return true;
        const db = proxy.env.ENTRY_LISTS_DB;
        if (!db?.prepare || !db?.batch) throw new Error(FAILURE);
        await send(output, { ready: true });
        for await (const line of readLines(input)) {
            if (signal?.aborted) break;
            let id = null;
            try {
                const parsed = JSON.parse(line);
                if (object(parsed) && (typeof parsed.id === "string" && Buffer.byteLength(parsed.id) <= 256 ||
                    Number.isSafeInteger(parsed.id))) id = parsed.id;
                const request = validateRequest(parsed);
                if (request.op === "close") {
                    await send(output, { id, ok: true, result: null });
                    break;
                }
                const prepare = statement => db.prepare(statement.sql).bind(
                    ...statement.params.map(value => typeof value === "boolean" ? Number(value) : value));
                const result = request.op === "batch" ? await db.batch(request.statements.map(prepare)) :
                    await prepare(request).run();
                if (!signal?.aborted) await send(output, { id, ok: true, result });
            } catch {
                if (!signal?.aborted) await send(output, { id, ok: false, error: FAILURE });
            }
        }
        return true;
    } catch {
        errorOutput.write(FAILURE + "\n");
        return false;
    } finally {
        signal?.removeEventListener("abort", abort);
        try { await dispose(); } catch { errorOutput.write(FAILURE + "\n"); }
    }
}

function cliArguments(args) {
    if (args.length !== 4 || args[0] !== "--wrangler" || args[2] !== "--config" ||
        !isAbsolute(args[1]) || !isAbsolute(args[3])) throw new Error(FAILURE);
    const entry = realpathSync(args[1]);
    const config = realpathSync(args[3]);
    const metadata = JSON.parse(readFileSync(resolve(dirname(entry), "../package.json"), "utf8"));
    if (metadata.name !== "wrangler" || metadata.version !== "4.160.1") throw new Error(FAILURE);
    return { entry, config };
}

async function main() {
    const controller = new AbortController();
    const onSignal = () => controller.abort();
    process.once("SIGINT", onSignal);
    process.once("SIGTERM", onSignal);
    try {
        const { entry, config } = cliArguments(process.argv.slice(2));
        process.env.WRANGLER_LOG = "error";
        process.env.WRANGLER_LOG_SANITIZE = "true";
        process.env.WRANGLER_SEND_METRICS = "false";
        // Wrangler must never add diagnostics or credential details to the JSON protocol.
        const diagnostic = () => process.stderr.write("Cloudflare transport diagnostic.\n");
        for (const method of ["log", "info", "warn", "error", "debug"]) console[method] = diagnostic;
        const { getPlatformProxy } = require(entry);
        const okay = await runBridge({ input: process.stdin, output: process.stdout, errorOutput: process.stderr,
            signal: controller.signal, createProxy: () => getPlatformProxy({ configPath: config, envFiles: [],
                persist: false, remoteBindings: true }) });
        if (!okay) process.exitCode = 1;
    } catch {
        process.stderr.write(FAILURE + "\n");
        process.exitCode = 1;
    } finally {
        process.removeListener("SIGINT", onSignal);
        process.removeListener("SIGTERM", onSignal);
    }
}

module.exports = { MAX_REQUEST_BYTES, MAX_RESPONSE_BYTES, validateStatement, validateRequest, readLines, runBridge, cliArguments };
if (require.main === module) void main();
