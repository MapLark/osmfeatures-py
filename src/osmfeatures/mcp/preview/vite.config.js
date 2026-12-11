import { defineConfig } from "vite";
import { viteSingleFile } from "vite-plugin-singlefile";

// One HTML input per build so the shared map module is inlined.
// vite-plugin-singlefile leaves a shared chunk when both pages build together,
// and the preview host only serves the HTML document.
const input = process.env.INPUT;
if (!input) {
  throw new Error("Set INPUT to browser.html or app.html");
}

export default defineConfig({
  plugins: [viteSingleFile()],
  build: {
    outDir: "dist",
    emptyOutDir: false,
    minify: false,
    cssMinify: false,
    modulePreload: false,
    rollupOptions: {
      input,
      output: {
        inlineDynamicImports: true,
      },
    },
  },
});
