import { fileURLToPath } from "node:url";
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

const path = (relative: string) => fileURLToPath(new URL(relative, import.meta.url));

export default defineConfig(({ mode }) => ({
  plugins: [react(), tailwindcss()],
  // Relative paths, so the demo also works below a path such as /devpilot/ on GitHub Pages.
  base: mode === "demo" ? "./" : "/",
  publicDir: mode === "demo" ? "demo" : false,
  build: {
    outDir: mode === "demo" ? path("./dist-demo") : path("../devpilot/web/static/app"),
    emptyOutDir: true,
  },
  server: { proxy: { "/api": "http://127.0.0.1:8000" } },
  test: { environment: "jsdom", setupFiles: ["./src/test-setup.ts"] },
}));
