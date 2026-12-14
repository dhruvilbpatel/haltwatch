/** The tool-rule matcher, identical to the server's and the SDK's.
 * `*` matches any run of characters except a newline (the server's regex has no DOTALL). Only
 * "\n" is excluded, as in Python; JS's `.` also skips \r, U+2028 and U+2029, so the class is
 * spelled out. */

function escape(text: string): string {
  return text.replace(/[.*+?^${}()|[\]\\/-]/g, "\\$&");
}

export function patternMatches(pattern: string, tool: string): boolean {
  if (!pattern.includes("*")) return pattern === tool;
  const regex = new RegExp(`^${pattern.split("*").map(escape).join("[^\\n]*")}$`);
  return regex.test(tool);
}

/** The index of the winning pattern: exact first, then the most literal characters; a tie goes
 * to the earlier (first-created) pattern. */
export function matchRule(tool: string, patterns: string[]): number | null {
  let best: number | null = null;
  let bestRank: [number, number] = [-1, -1];
  patterns.forEach((pattern, index) => {
    if (!patternMatches(pattern, tool)) return;
    const rank: [number, number] = [
      pattern.includes("*") ? 0 : 1,
      pattern.replaceAll("*", "").length,
    ];
    if (rank[0] > bestRank[0] || (rank[0] === bestRank[0] && rank[1] > bestRank[1])) {
      best = index;
      bestRank = rank;
    }
  });
  return best;
}

export function matchingTools(pattern: string, names: string[]): string[] {
  return pattern ? names.filter((name) => patternMatches(pattern, name)) : [];
}

export const PATTERN = /^[A-Za-z0-9_.:/*-]{1,100}$/;
