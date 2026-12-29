import { copyFileSync, mkdirSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const frontendRoot = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const workerSource = resolve(frontendRoot, "node_modules/maplibre-gl/dist/maplibre-gl-worker.mjs");
const publicDirectory = resolve(frontendRoot, "public");
const workerDestination = resolve(publicDirectory, "maplibre-gl-worker.mjs");

mkdirSync(publicDirectory, { recursive: true });
copyFileSync(workerSource, workerDestination);
console.log("Prepared the MapLibre worker for same-origin loading.");
