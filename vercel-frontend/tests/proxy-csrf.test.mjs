import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import vm from "node:vm";
import ts from "typescript";
import { NextResponse } from "next/server.js";

const source = fs.readFileSync(
  path.join(path.dirname(fileURLToPath(import.meta.url)), "../src/app/api/proxy/[...path]/route.ts"), "utf8",
);
const code = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS },
}).outputText;

function routeWithFakeBackend() {
  const calls = [];
  const exports = {};
  vm.runInNewContext(code, {
    exports,
    require(name) {
      if (name === "next/server") return { NextResponse };
      if (name === "next/headers") {
        return { cookies: async () => ({ get: () => ({ value: "test-token" }) }) };
      }
      throw new Error(`Unexpected dependency ${name}`);
    },
    process, URL,
    fetch: async (...args) => {
      calls.push(args);
      return new Response("{}", { status: 200 });
    },
  });
  return { exports, calls };
}

for (const method of ["POST", "PUT", "DELETE"]) {
  test(`${method} refuses sibling origins before reaching the backend`, async () => {
    const { exports, calls } = routeWithFakeBackend();
    const params = { params: Promise.resolve({ path: ["outbox", "approve-all"] }) };
    for (const headers of [
      { origin: "https://sibling.example.test", "sec-fetch-site": "same-site" },
      { origin: "https://app.example.test", "sec-fetch-site": "cross-site" },
      {},
    ]) {
      const request = new Request("https://app.example.test/api/proxy/outbox/approve-all", {
        method, headers,
      });
      assert.equal((await exports[method](request, params)).status, 403);
    }
    assert.equal(calls.length, 0);

    const sameOrigin = new Request("https://app.example.test/api/proxy/outbox/approve-all", {
      method,
      headers: { origin: "https://app.example.test", "sec-fetch-site": "same-origin" },
    });
    assert.equal((await exports[method](sameOrigin, params)).status, 200);
    assert.equal(calls.length, 1);
  });
}

test("GET remains available without an Origin header", async () => {
  const { exports, calls } = routeWithFakeBackend();
  const request = new Request("https://app.example.test/api/proxy/outbox");
  const params = { params: Promise.resolve({ path: ["outbox"] }) };
  assert.equal((await exports.GET(request, params)).status, 200);
  assert.equal(calls.length, 1);
});
