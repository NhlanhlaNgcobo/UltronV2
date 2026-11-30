import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// The dashboard talks only to the local UltronV2 backend. It never talks to a
// broker directly and never receives broker secrets or tokens.
export default defineConfig({
  plugins: [react()],
  server: {
    host: "127.0.0.1",
    port: 5173,
    proxy: {
      "/api": { target: "http://127.0.0.1:8000", changeOrigin: false },
    },
  },
});
