"use client";

import { setWorkerUrl } from "maplibre-gl";
import { memo, useEffect, useRef, useState } from "react";
import * as maplibregl from "maplibre-gl";
import type { Map as MlMap, MapMouseEvent } from "maplibre-gl";
import type { Feature, FeatureCollection } from "@/lib/api";

type Props = {
  contextData?: FeatureCollection;
  municipalityData?: FeatureCollection;
  thematic?: FeatureCollection;
  selectedStateId?: string | null;
  selectedMunicipalityId?: string | null;
  onSelect: (id: string, level: "state" | "municipality") => void;
  onZoomEnd?: (zoom: number) => void;
  onRetry?: () => void;
  cameraTarget?: { key: string; feature: Feature; level: "state" | "municipality" };
  national: boolean;
  loading?: boolean;
  error?: string;
};

export function MapView({ contextData, municipalityData, thematic, selectedStateId, selectedMunicipalityId, onSelect, onZoomEnd, onRetry, cameraTarget, national, loading = false, error }: Props) {
  const element = useRef<HTMLDivElement>(null);
  const mapRef = useRef<MlMap | null>(null);
  const callbackRef = useRef(onSelect);
  const zoomCallbackRef = useRef(onZoomEnd);
  const lastCameraTarget = useRef<string | null>(null);
  const hoveredFeature = useRef<{ source: string; id: string | number; mirrorMunicipality: boolean } | null>(null);
  const tooltipPosition = useRef<HTMLDivElement>(null);
  const sourcesReady = useRef(false);
  const contextDataRef = useRef(contextData);
  const municipalityDataRef = useRef(municipalityData);
  const thematicRef = useRef(thematic);
  const selectedStateRef = useRef(selectedStateId);
  const selectedMunicipalityRef = useRef(selectedMunicipalityId);
  const [hover, setHover] = useState<{ name: string; metric?: string } | null>(null);
  const [mapReady, setMapReady] = useState(false);
  const [mapError, setMapError] = useState<string | null>(null);
  const [perfEnabled, setPerfEnabled] = useState(false);
  const [perf, setPerf] = useState({ fps: 0, transferBytes: 0, decodedBytes: 0, latencyMs: 0, heapBytes: null as number | null });

  useEffect(() => {
    callbackRef.current = onSelect;
    zoomCallbackRef.current = onZoomEnd;
    contextDataRef.current = contextData;
    municipalityDataRef.current = municipalityData;
    thematicRef.current = thematic;
    selectedStateRef.current = selectedStateId;
    selectedMunicipalityRef.current = selectedMunicipalityId;
  }, [contextData, municipalityData, onSelect, onZoomEnd, selectedMunicipalityId, selectedStateId, thematic]);

  useEffect(() => {
    setWorkerUrl("/maplibre-gl-worker.mjs");

    if (!element.current || mapRef.current) return;
    let map: MlMap;
    try {
      map = new maplibregl.Map({
        container: element.current,
        style: { version: 8, sources: {}, layers: [{ id: "background", type: "background", paint: { "background-color": "#f7f9f7" } }] },
        center: [-52, -14], zoom: 3.35, minZoom: 2.4, maxZoom: 12,
        attributionControl: false,
      });
    } catch (cause) {
      const message = cause instanceof Error ? cause.message : "Falha ao inicializar o MapLibre.";
      console.error("[360SUS MapLibre] initialization failed", cause);
      queueMicrotask(() => setMapError(message));
      return;
    }
    const enabled = new URLSearchParams(window.location.search).get("mapPerf") === "1";
    const resizeObserver = new ResizeObserver(() => {
      const container = element.current;
      if (container?.clientWidth && container.clientHeight) map.resize();
    });
    resizeObserver.observe(element.current);
    map.addControl(new maplibregl.AttributionControl({ compact: true }), "bottom-right");
    map.on("error", (event) => {
      console.error("[360SUS MapLibre] map error", event.error);
      setMapError(event.error.message);
    });
    map.on("load", () => {
      if (enabled) setPerfEnabled(true);
      map.addSource("state-geometry", { type: "geojson", data: { type: "FeatureCollection", features: [] } });
      map.addSource("municipality-geometry", { type: "geojson", data: { type: "FeatureCollection", features: [] } });
      map.addSource("indicator-geometry", { type: "geojson", data: { type: "FeatureCollection", features: [] } });
      map.addLayer({ id: "state-context-fill", type: "fill", source: "state-geometry", paint: {
        "fill-color": "#e8ece9",
        "fill-opacity": selectedStateRef.current
          ? ["case", ["==", ["get", "territory_id"], selectedStateRef.current], 0.88, 0.2]
          : 0.86,
      } });
      map.addLayer({ id: "state-context-line", type: "line", source: "state-geometry", paint: {
        "line-color": ["case", ["boolean", ["feature-state", "hover"], false], "#0f6154", "#aebbb5"],
        "line-width": ["case", ["==", ["get", "territory_id"], selectedStateRef.current ?? ""], 1.5, 0.8],
      } });
      map.addLayer({ id: "municipality-fill", type: "fill", source: "municipality-geometry", paint: {
        "fill-color": "#dce8e2",
        "fill-opacity": selectedMunicipalityRef.current
          ? ["case", ["==", ["get", "territory_id"], selectedMunicipalityRef.current], 0.94, 0.3]
          : 0.86,
      } });
      map.addLayer({ id: "indicator-fill", type: "fill", source: "indicator-geometry",
        filter: ["==", ["get", "indicator_status"], "observed"],
        paint: { "fill-color": "#176c5b", "fill-opacity": 0.9 } });
      map.addLayer({ id: "municipality-line", type: "line", source: "municipality-geometry", paint: {
        "line-color": ["case", ["boolean", ["feature-state", "hover"], false], "#0f6154", "#aebbb5"],
        "line-width": ["case", ["==", ["get", "territory_id"], selectedMunicipalityRef.current ?? ""], 1.5, 0.8],
      } });
      for (const layerId of ["state-context-fill", "municipality-fill"]) {
        map.setPaintProperty(layerId, "fill-opacity-transition", { duration: 250, delay: 0 });
      }
      sourcesReady.current = true;
      (map.getSource("state-geometry") as maplibregl.GeoJSONSource).setData(
        contextDataRef.current ?? { type: "FeatureCollection", features: [] },
      );
      (map.getSource("municipality-geometry") as maplibregl.GeoJSONSource).setData(
        municipalityDataRef.current ?? { type: "FeatureCollection", features: [] },
      );
      (map.getSource("indicator-geometry") as maplibregl.GeoJSONSource).setData(
        thematicRef.current ?? { type: "FeatureCollection", features: [] },
      );
      map.on("click", (event: MapMouseEvent) => {
        const feature = map.queryRenderedFeatures(event.point, {
          layers: ["indicator-fill", "municipality-fill", "state-context-fill"],
        })[0];
        const id = feature?.properties?.territory_id;
        if (typeof id === "string") {
          callbackRef.current(id, feature.layer.id === "state-context-fill" ? "state" : "municipality");
        }
      });
      map.on("zoomend", () => zoomCallbackRef.current?.(map.getZoom()));
      map.on("mousemove", (event: MapMouseEvent) => {
        if (tooltipPosition.current) {
          tooltipPosition.current.style.left = `${event.point.x + 18}px`;
          tooltipPosition.current.style.top = `${event.point.y + 14}px`;
        }
        const feature = map.queryRenderedFeatures(event.point, {
          layers: ["indicator-fill", "municipality-fill", "state-context-fill"],
        })[0];
        if (!feature) {
          if (hoveredFeature.current) {
            const { source, id, mirrorMunicipality } = hoveredFeature.current;
            map.setFeatureState({ source, id }, { hover: false });
            if (mirrorMunicipality) map.setFeatureState({ source: "municipality-geometry", id }, { hover: false });
            hoveredFeature.current = null;
          }
          setHover(null);
          map.getCanvas().style.cursor = "";
          return;
        }
        const name = feature?.properties?.name;
        const source = feature.layer.id === "state-context-fill" ? "state-geometry"
          : feature.layer.id === "indicator-fill" ? "indicator-geometry" : "municipality-geometry";
        const nextId = feature.id;
        if (nextId === undefined) return;
        if (hoveredFeature.current?.source === source && hoveredFeature.current.id === nextId) return;
        if (hoveredFeature.current) {
          const previous = hoveredFeature.current;
          map.setFeatureState({ source: previous.source, id: previous.id }, { hover: false });
          if (previous.mirrorMunicipality) map.setFeatureState({ source: "municipality-geometry", id: previous.id }, { hover: false });
        }
        const mirrorMunicipality = source === "indicator-geometry";
        map.setFeatureState({ source, id: nextId }, { hover: true });
        if (mirrorMunicipality) map.setFeatureState({ source: "municipality-geometry", id: nextId }, { hover: true });
        hoveredFeature.current = { source, id: nextId, mirrorMunicipality };
        const value = feature?.properties?.indicator_value;
        const status = feature?.properties?.indicator_status;
        const metric = status === "observed" && typeof value === "string" ? value : status === "unavailable" ? "Indicador indisponível" : undefined;
        if (typeof name === "string") setHover({ name, metric });
        map.getCanvas().style.cursor = "pointer";
      });
      map.resize();
      setMapReady(true);
    });
    mapRef.current = map;
    let frames = 0;
    let interval: number | undefined;
    const onRender = () => { frames += 1; };
    if (enabled) {
      map.on("render", onRender);
      interval = window.setInterval(() => {
        const sampledFrames = frames;
        frames = 0;
        const resources = performance.getEntriesByType("resource").filter((entry) =>
          entry.name.includes("/api/backend/v1/geographies/") && entry.name.includes("/features"));
        const browserPerformance = performance as Performance & { memory?: { usedJSHeapSize?: number } };
        setPerf({
          fps: sampledFrames,
          transferBytes: resources.reduce((sum, entry) => sum + (entry as PerformanceResourceTiming).transferSize, 0),
          decodedBytes: resources.reduce((sum, entry) => sum + (entry as PerformanceResourceTiming).decodedBodySize, 0),
          latencyMs: Math.round(resources.at(-1)?.duration ?? 0),
          heapBytes: browserPerformance.memory?.usedJSHeapSize ?? null,
        });
      }, 1000);
    }
    return () => {
      if (interval !== undefined) window.clearInterval(interval);
      if (enabled) map.off("render", onRender);
      resizeObserver.disconnect();
      sourcesReady.current = false;
      map.remove();
      mapRef.current = null;
    };
  }, []);

  useEffect(() => {
    const map = mapRef.current;
    if (!map || !sourcesReady.current) return;
    const source = map.getSource("state-geometry") as maplibregl.GeoJSONSource | undefined;
    source?.setData(contextData ?? { type: "FeatureCollection", features: [] });
  }, [contextData]);

  useEffect(() => {
    const map = mapRef.current;
    if (!map || !sourcesReady.current) return;
    const source = map.getSource("municipality-geometry") as maplibregl.GeoJSONSource | undefined;
    source?.setData(municipalityData ?? { type: "FeatureCollection", features: [] });
  }, [municipalityData]);

  useEffect(() => {
    const map = mapRef.current;
    if (!map || !sourcesReady.current) return;
    const source = map.getSource("indicator-geometry") as maplibregl.GeoJSONSource | undefined;
    source?.setData(thematic ?? { type: "FeatureCollection", features: [] });
  }, [thematic]);

  useEffect(() => {
    const map = mapRef.current;
    if (!map?.getLayer("state-context-fill") || !map.getLayer("municipality-fill")) return;
    map.setPaintProperty("state-context-fill", "fill-opacity", selectedStateId
      ? ["case", ["==", ["get", "territory_id"], selectedStateId], 0.88, 0.2]
      : 0.86);
    map.setPaintProperty("state-context-line", "line-width", ["case", ["==", ["get", "territory_id"], selectedStateId ?? ""], 1.5, 0.8]);
    map.setPaintProperty("municipality-fill", "fill-opacity", selectedMunicipalityId
      ? ["case", ["==", ["get", "territory_id"], selectedMunicipalityId], 0.94, 0.3]
      : 0.86);
    map.setPaintProperty("municipality-line", "line-width", ["case", ["==", ["get", "territory_id"], selectedMunicipalityId ?? ""], 1.5, 0.8]);
  }, [selectedStateId, selectedMunicipalityId]);

  useEffect(() => {
    const map = mapRef.current;
    if (map && !selectedMunicipalityId && hoveredFeature.current
      && (hoveredFeature.current.source === "municipality-geometry" || hoveredFeature.current.mirrorMunicipality)) {
      const previous = hoveredFeature.current;
      map.setFeatureState({ source: previous.source, id: previous.id }, { hover: false });
      if (previous.mirrorMunicipality) map.setFeatureState({ source: "municipality-geometry", id: previous.id }, { hover: false });
      hoveredFeature.current = null;
    }
  }, [selectedMunicipalityId]);

  useEffect(() => {
    const map = mapRef.current;
    if (!map || !mapReady) return;
    const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (national) {
      const key = "national";
      if (lastCameraTarget.current !== key) {
        map.fitBounds([[-74.0, -34.0], [-34.0, 6.0]], { padding: 100, maxZoom: 3.5, duration: reducedMotion ? 0 : 800 });
        lastCameraTarget.current = key;
      }
      return;
    }
    if (!cameraTarget) return;
    const key = cameraTarget.key;
    if (lastCameraTarget.current === key) return;
    const feature = cameraTarget.feature;
    const coords = feature.geometry.type === "Polygon" ? feature.geometry.coordinates.flat(1) : feature.geometry.type === "MultiPolygon" ? feature.geometry.coordinates.flat(2) : [];
    if (!coords.length) return;
    const bounds = new maplibregl.LngLatBounds();
    coords.forEach((pair) => bounds.extend(pair as [number, number]));
    map.fitBounds(bounds, cameraTarget.level === "state"
      ? { padding: 110, maxZoom: 6, duration: reducedMotion ? 0 : 700 }
      : { padding: 120, maxZoom: 8, duration: reducedMotion ? 0 : 650 });
    lastCameraTarget.current = key;
  }, [national, cameraTarget, mapReady]);

  return <div className="map-frame" aria-label="Mapa interativo do Brasil">
    <div ref={element} className="map-canvas" />
    {hover && <div ref={tooltipPosition} className="map-tooltip"><strong>{hover.name}</strong>{hover.metric && <span>{hover.metric}</span>}</div>}
    {!contextData && loading && <div className="map-overlay"><span className="spinner" />Carregando geometria aprovada…</div>}
    {!contextData && error && <div className="map-overlay map-error-overlay"><strong>Geometria indisponível</strong><span>{error}</span>{onRetry && <button className="text-button" onClick={onRetry}>Tentar novamente</button>}</div>}
    {mapError && <div className="map-overlay map-error-overlay"><strong>Falha no mapa</strong><span>{mapError}</span></div>}
    {contextData && contextData.features.length === 0 && <div className="map-overlay">Nenhuma geometria aprovada disponível.</div>}
    <div className="map-credit">Fronteiras oficiais · {contextData?.geo_version ?? municipalityData?.geo_version ?? "geografia versionada"}</div>
    {perfEnabled && <output className="map-perf" aria-live="polite">
      <strong>Medidas locais</strong>
      <span>Render FPS: {perf.fps}</span>
      <span>Payload transferido: {(perf.transferBytes / 1024).toFixed(1)} KB</span>
      <span>Payload decodificado: {(perf.decodedBytes / 1024).toFixed(1)} KB</span>
      <span>Última latência: {perf.latencyMs} ms</span>
      <span>Heap JS: {perf.heapBytes === null ? "indisponível" : `${(perf.heapBytes / 1024 / 1024).toFixed(1)} MiB`}</span>
    </output>}
  </div>;
}

export const StableMapView = memo(MapView);
