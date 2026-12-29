import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// The build is committed, so running RootTrace needs no Node.js. Fixed names keep its diffs small.
export default defineConfig({
  base: "./",
  plugins: [react()],
  build: {
    outDir: "../backend/src/cloudrca_backend/console",
    emptyOutDir: true,
    rollupOptions: { output: { entryFileNames: "app.js", assetFileNames: "app.[ext]" } },
  },
  server: {
    proxy: {
      "/api": "http://127.0.0.1:8000",
      "/auth": "http://127.0.0.1:8000",
      "/ui": "http://127.0.0.1:8000",
      "/readyz": "http://127.0.0.1:8000",
    },
  },
});
