import { NextResponse } from "next/server";
import { cookies } from "next/headers";

const API_BASE = process.env.NEXT_PUBLIC_API_BASE_URL || "http://127.0.0.1:5555";

async function getPath(params: Promise<{ path: string[] }>) {
  const resolved = await params;
  return resolved.path.join("/");
}

// Keep the query string: the dashboard API filters with it (for example
// /conversations?awaiting=1). Dropping it silently changed the response.
function targetUrl(request: Request, path: string) {
  const search = new URL(request.url).search;
  return `${API_BASE}/api/${path}${search}`;
}

function sameOriginMutation(request: Request) {
  const origin = request.headers.get("origin");
  const site = request.headers.get("sec-fetch-site");
  return origin === new URL(request.url).origin && (!site || site === "same-origin");
}

export async function GET(
  request: Request,
  { params }: { params: Promise<{ path: string[] }> }
) {
  const path = await getPath(params);
  const url = targetUrl(request, path);

  const cookieStore = await cookies();
  const token = cookieStore.get("rflow_token")?.value;

  const headers: HeadersInit = {};
  if (token) headers["Authorization"] = `Bearer ${token}`;

  try {
    const resp = await fetch(url, {
      method: "GET",
      headers,
      cache: "no-store",
    });
    const data = await resp.text();
    return new NextResponse(data, {
      status: resp.status,
      headers: { "content-type": resp.headers.get("content-type") || "application/json" },
    });
  } catch (err) {
    return NextResponse.json({ error: "Proxy error", detail: String(err) }, { status: 502 });
  }
}

export async function POST(
  request: Request,
  { params }: { params: Promise<{ path: string[] }> }
) {
  if (!sameOriginMutation(request)) {
    return NextResponse.json({ error: "Cross-origin request refused" }, { status: 403 });
  }
  const path = await getPath(params);
  const url = targetUrl(request, path);
  const body = await request.text();

  const cookieStore = await cookies();
  const token = cookieStore.get("rflow_token")?.value;

  const headers: HeadersInit = { "content-type": "application/json" };
  if (token) headers["Authorization"] = `Bearer ${token}`;

  try {
    const resp = await fetch(url, {
      method: "POST",
      headers,
      body,
    });
    const data = await resp.text();
    return new NextResponse(data, {
      status: resp.status,
      headers: { "content-type": resp.headers.get("content-type") || "application/json" },
    });
  } catch (err) {
    return NextResponse.json({ error: "Proxy error", detail: String(err) }, { status: 502 });
  }
}

export async function PUT(
  request: Request,
  { params }: { params: Promise<{ path: string[] }> }
) {
  if (!sameOriginMutation(request)) {
    return NextResponse.json({ error: "Cross-origin request refused" }, { status: 403 });
  }
  const path = await getPath(params);
  const url = targetUrl(request, path);
  const body = await request.text();

  const cookieStore = await cookies();
  const token = cookieStore.get("rflow_token")?.value;

  const headers: HeadersInit = { "content-type": "application/json" };
  if (token) headers["Authorization"] = `Bearer ${token}`;

  try {
    const resp = await fetch(url, {
      method: "PUT",
      headers,
      body,
    });
    const data = await resp.text();
    return new NextResponse(data, {
      status: resp.status,
      headers: { "content-type": resp.headers.get("content-type") || "application/json" },
    });
  } catch (err) {
    return NextResponse.json({ error: "Proxy error", detail: String(err) }, { status: 502 });
  }
}

export async function DELETE(
  request: Request,
  { params }: { params: Promise<{ path: string[] }> }
) {
  if (!sameOriginMutation(request)) {
    return NextResponse.json({ error: "Cross-origin request refused" }, { status: 403 });
  }
  const path = await getPath(params);
  const url = targetUrl(request, path);

  const cookieStore = await cookies();
  const token = cookieStore.get("rflow_token")?.value;

  const headers: HeadersInit = {};
  if (token) headers["Authorization"] = `Bearer ${token}`;

  try {
    const resp = await fetch(url, {
      method: "DELETE",
      headers,
    });
    const data = await resp.text();
    return new NextResponse(data, {
      status: resp.status,
      headers: { "content-type": resp.headers.get("content-type") || "application/json" },
    });
  } catch (err) {
    return NextResponse.json({ error: "Proxy error", detail: String(err) }, { status: 502 });
  }
}
