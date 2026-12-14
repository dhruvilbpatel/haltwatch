import cases from "../../../server/tests/data/tool_rule_cases.json";
import { matchingTools, matchRule } from "@/lib/tool-match";

test.each(cases)("$name", ({ patterns, tool, expect: expected }) => {
  expect(matchRule(tool, patterns)).toBe(expected);
});

test("a star does not match a newline", () => {
  expect(matchRule("a\nb", ["a*b"])).toBeNull();
  expect(matchRule("a\nb", ["*"])).toBeNull();
  expect(matchRule("a\rb", ["a*b"])).toBe(0); // Python's `.` matches \r too
  expect(matchRule("a\u2028b", ["a*b"])).toBe(0);
});

test("matchingTools", () => {
  expect(matchingTools("send_*", ["send_email", "read", "send_sms"])).toEqual([
    "send_email",
    "send_sms",
  ]);
  expect(matchingTools("", ["a"])).toEqual([]);
});
