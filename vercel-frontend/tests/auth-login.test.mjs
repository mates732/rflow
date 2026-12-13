import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import vm from "node:vm";
import ts from "typescript";
import { NextResponse } from "next/server.js";

const source = fs.readFileSync(
  path.join(path.dirname(fileURLToPath(import.meta.url)), "../src/app/api/auth/login/route.ts"),
  "utf8",
);
const code = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS },
}).outputText;

function routeWithBackend(status = 200, backendError = false) {
  const calls = [];
  const exports = {};
  vm.runInNewContext(code, {
    exports,
    require(name) {
      if (name === "next/server") return { NextResponse };
      throw new Error(`Unexpected dependency ${name}`);
    },
    process: { env: { NEXT_PUBLIC_API_BASE_URL: "https://api.example.test", NODE_ENV: "production" } },
    URL,
    fetch: async (...args) => {
      calls.push(args);
      if (backendError) throw new Error("backend unavailable");
      return new Response("{}", { status });
    },
  });
  return { post: exports.POST, calls };
}

function loginRequest(headers = {}) {
  return new Request("https://app.example.test/api/auth/login", {
    method: "POST",
    headers: {
      "content-type": "application/json",
      origin: "https://app.example.test",
      "sec-fetch-site": "same-origin",
      ...headers,
    },
    body: JSON.stringify({ token: "dashboard-token" }),
  });
}

test("login refuses cross-origin requests before contacting the backend", async () => {
  const { post, calls } = routeWithBackend();
  const response = await post(loginRequest({ origin: "https://attacker.example.test" }));
  assert.equal(response.status, 403);
  assert.equal(calls.length, 0);
});

test("login validates the dashboard token server-side before setting its cookie", async () => {
  const { post, calls } = routeWithBackend(401);
  const response = await post(loginRequest());
  assert.equal(response.status, 401);
  assert.equal(response.cookies.get("rflow_token"), undefined);
  assert.equal(calls.length, 1);
  assert.equal(calls[0][0], "https://api.example.test/api/auth/verify");
  assert.equal(calls[0][1].headers.Authorization, "Bearer dashboard-token");
});

test("login sets a secure HttpOnly cookie only after backend validation", async () => {
  const { post } = routeWithBackend();
  const response = await post(loginRequest());
  assert.equal(response.status, 200);
  assert.equal(response.cookies.get("rflow_token")?.value, "dashboard-token");
  const cookie = response.headers.get("set-cookie");
  assert.match(cookie, /HttpOnly/i);
  assert.match(cookie, /Secure/i);
});

test("login reports an unavailable backend without setting a cookie", async () => {
  const { post } = routeWithBackend(200, true);
  const response = await post(loginRequest());
  assert.equal(response.status, 502);
  assert.equal(response.cookies.get("rflow_token"), undefined);
});
