import { act, render, screen } from "@testing-library/react";
import { applyTheme, ThemeProvider, useTheme } from "@/lib/theme";
import { THEME_KEY } from "@/lib/storage";

function Probe() {
  const { theme, resolved, setTheme } = useTheme();
  return (
    <button type="button" onClick={() => setTheme("dark")}>
      {theme}/{resolved}
    </button>
  );
}

test("applyTheme toggles the dark class", () => {
  applyTheme("dark");
  expect(document.documentElement).toHaveClass("dark");
  applyTheme("light");
  expect(document.documentElement).not.toHaveClass("dark");
});

test("the provider reads, applies and stores the choice", () => {
  window.localStorage.setItem(THEME_KEY, "light");
  render(
    <ThemeProvider>
      <Probe />
    </ThemeProvider>,
  );
  expect(screen.getByRole("button")).toHaveTextContent("light/light");
  act(() => screen.getByRole("button").click());
  expect(screen.getByRole("button")).toHaveTextContent("dark/dark");
  expect(window.localStorage.getItem(THEME_KEY)).toBe("dark");
  expect(document.documentElement).toHaveClass("dark");
});
