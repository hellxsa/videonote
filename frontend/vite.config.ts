import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// Dev proxy: /api and /healthz go to the FastAPI backend (port 8000, see
// docs/CONTRACTS.md). Production serving (nginx) lands in WP-8.
export default defineConfig({
  plugins: [react(), tailwindcss()],
  server: {
    port: 5173,
    // Fail fast if the port is taken instead of silently moving to 5174
    // (run.sh and the e2e suite assume 5173).
    strictPort: true,
    proxy: {
      "/api": "http://localhost:8000",
      "/healthz": "http://localhost:8000",
    },
  },
});
