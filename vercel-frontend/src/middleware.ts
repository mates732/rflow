import { NextResponse } from "next/server";
import type { NextRequest } from "next/server";

export function middleware(request: NextRequest) {
  const token = request.cookies.get("rflow_token")?.value;
  const pathname = request.nextUrl.pathname;

  // Public routes
  if (pathname === "/login" || pathname === "/api/auth/login") {
    if (token) {
      return NextResponse.redirect(new URL("/dashboard", request.url));
    }
    return NextResponse.next();
  }

  // Protected routes: require token
  if (!token) {
    return NextResponse.redirect(new URL("/login", request.url));
  }

  return NextResponse.next();
}

export const config = {
  matcher: ["/((?!_next|_vercel|api/.*|favicon.ico|.*\\..*).*)"],
};
