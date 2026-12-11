import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";

/**
 * In development the app runs on :5173 and the API on :8000, so every path the
 * backend owns is proxied. The list is explicit rather than a catch-all because a
 * catch-all would also swallow Vite's own client and HMR endpoints.
 *
 * In production there is no proxy: the built bundle is served by FastAPI itself from
 * the same origin, so these paths resolve directly. That is why every request in
 * `lib/api.ts` is same-origin and relative — one origin means no CORS configuration
 * to get wrong, and no second thing to deploy.
 */
const API_PATHS = [
  "/auth",
  "/admin",
  "/orders",
  "/accounts",
  "/positions",
  "/instruments",
  "/market",
  "/options",
  "/leaderboard",
  "/health",
  "/docs",
  "/openapi.json",
];

export default defineConfig({
  plugins: [react(), tailwindcss()],
  // Relative asset URLs, so the bundle works wherever it is mounted.
  base: "./",
  server: {
    port: 5173,
    proxy: {
      ...Object.fromEntries(
        API_PATHS.map((path) => [path, { target: "http://localhost:8000", changeOrigin: true }]),
      ),
      "/ws": { target: "ws://localhost:8000", ws: true },
    },
  },
  build: {
    outDir: "dist",
    sourcemap: true,
  },
});
