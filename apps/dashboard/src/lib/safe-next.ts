/** A post-sign-in redirect target, or "/" if it could leave the dashboard. */
export function safeNext(next: string | null | undefined): string {
  if (!next || !next.startsWith("/") || next.startsWith("//") || next.startsWith("/\\")) {
    return "/";
  }
  for (let i = 0; i < next.length; i += 1) {
    if (next.charCodeAt(i) < 32) return "/";
  }
  if (next === "/login" || next.startsWith("/login?") || next.startsWith("/login/")) return "/";
  return next;
}
