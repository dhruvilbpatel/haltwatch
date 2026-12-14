import "@/lib/zod-config"; // first, before any schema is used
import "@/styles/globals.css";
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { createDashboard } from "@/app";
import { applyStoredTheme } from "@/lib/theme";

applyStoredTheme(); // before the first paint, so dark mode doesn't flash

const root = document.getElementById("root");
if (!root) throw new Error("index.html has no #root element");

const { Dashboard } = createDashboard();
createRoot(root).render(
  <StrictMode>
    <Dashboard />
  </StrictMode>,
);
