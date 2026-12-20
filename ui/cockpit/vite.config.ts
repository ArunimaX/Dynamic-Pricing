import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// The UI never talks to the database. Every /api/* call is forwarded to FastAPI (MVP-1).
export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: { "/api": "http://localhost:8000" },
  },
});
