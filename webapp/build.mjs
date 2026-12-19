// Bundles the CPU/iGPU Photoreal Full-Body Live Swap Studio into one file served under a strict Content-Security-Policy.
import { build } from "esbuild";
import { copyFileSync } from "node:fs";

await build({
  entryPoints: ["src/facemesh/page.js"],
  bundle: true,
  minify: true,
  format: "iife",
  target: ["chrome110", "firefox110", "safari16"],
  legalComments: "none",
  outfile: "../src/realx/web/facemesh.bundle.js",
  logLevel: "info",
});
copyFileSync("src/facemesh/facemesh.html", "../src/realx/web/facemesh.html");

// Cloud NVIDIA H100 WebRTC Studio bundle (separate route /cloud so /facemesh stays 100% offline/zero-network)
await build({
  entryPoints: ["src/cloud/cloud.js"],
  bundle: true,
  minify: true,
  format: "iife",
  target: ["chrome110", "firefox110", "safari16"],
  legalComments: "none",
  outfile: "../src/realx/web/cloud.bundle.js",
  logLevel: "info",
});
copyFileSync("src/cloud/cloud.html", "../src/realx/web/cloud.html");

// Consumer SaaS Studio bundle (/app)
await build({
  entryPoints: ["src/app/app.js"],
  bundle: true,
  minify: true,
  format: "iife",
  target: ["chrome110", "firefox110", "safari16"],
  legalComments: "none",
  outfile: "../src/realx/web/app.bundle.js",
  logLevel: "info",
});
copyFileSync("src/app/app.html", "../src/realx/web/app.html");
