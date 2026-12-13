import { NextResponse } from "next/server";

  const API_BASE = process.env.NEXT_PUBLIC_API_BASE_URL || "http://127.0.0.1:5555";

function sameOriginMutation(request: Request) {
  const origin = request.headers.get("origin");
  const site = request.headers.get("sec-fetch-site");
  return origin === new URL(request.url).origin && (!site || site === "same-origin");
}

export async function POST(request: Request) {
  if (!sameOriginMutation(request)) {
    return NextResponse.json({ error: "Cross-origin request refused" }, { status: 403 });
  }

  let payload: { token?: unknown };
  try {
    payload = await request.json();
  } catch {
    return NextResponse.json({ error: "Invalid request body" }, { status: 400 });
  }

  const token = typeof payload.token === "string" ? payload.token.trim() : "";
  if (!token) {
    return NextResponse.json({ error: "Token je vyžadován" }, { status: 400 });
  }

  let validation: Response;
  try {
  validation = await fetch(`${API_BASE}/api/auth/verify`, {
      method: "GET",
      headers: { Authorization: `Bearer ${token}` },
      cache: "no-store",
  });
  } catch {
    return NextResponse.json({ error: "Dashboard backend unavailable" }, { status: 502 });
  }

  if (validation.status === 401 || validation.status === 403) {
    return NextResponse.json({ error: "Invalid dashboard token" }, { status: 401 });
  }
  if (!validation.ok) {
    return NextResponse.json({ error: "Dashboard backend unavailable" }, { status: 502 });
  }

  const response = NextResponse.json({ success: true });

  response.cookies.set("rflow_token", token, {
    httpOnly: true,
    secure: process.env.NODE_ENV === "production",
    sameSite: "lax",
    path: "/",
    maxAge: 60 * 60 * 24 * 7, // 7 days
  });

  return response;
}
