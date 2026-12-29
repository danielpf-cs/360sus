"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { api, type FeatureCollection, type MapResponse, type Release, type Territory } from "@/lib/api";
import { approvedIndicators, compatibleMap, filterTerritories, joinMapCells, navigate, navigateToTerritory, returnToNational, simplificationForZoom, territoryShortcutAction } from "@/lib/map-data";
import { explorerRouteUrl, releaseYearRange } from "@/lib/explorer-route";
import { completeReleaseYears, observationForSnapshot, observationYearLabel, profileObservationsForTerritory, resolveCurrentRelease, resolveGeographyVersion, resolveTerritoryIdentity, retryTerritoryIdentityQueries } from "@/lib/profile-view-model";
import { StableMapView } from "@/components/map-view";
import { GeographyRetryButton, TerritoryProfile } from "@/components/territory-profile";
import { profileSnapshotQueryKey } from "@/lib/profile-data";

function ErrorCard({ message, retry }: { message: string; retry?: () => void }) {
  return <div className="notice notice-error"><span className="notice-mark">!</span><div><strong>Não foi possível carregar</strong><p>{message}</p>{retry && <button className="text-button" onClick={retry}>Tentar novamente</button>}</div></div>;
}

export function Explorer() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const stateParam = searchParams.get("state")?.trim() || null;
  const municipalityParam = searchParams.get("municipality")?.trim() || null;
  const navigation = useMemo(() => ({ state: stateParam, municipality: stateParam ? municipalityParam : null, level: stateParam ? "municipality" as const : "state" as const }), [stateParam, municipalityParam]);
  const view = searchParams.get("view") === "profile" ? "profile" : "map";
  const updateRoute = useCallback((nextNavigation: typeof navigation, nextView: typeof view, replace = false) => {
    const url = explorerRouteUrl({ navigation: nextNavigation, view: nextView });
    if (replace) router.replace(url, { scroll: false });
    else router.push(url, { scroll: false });
  }, [router]);
  const [selectedIndicator, setSelectedIndicator] = useState<string | null>(null);
  const [selectedYear, setSelectedYear] = useState<number | null>(null);
  const [municipalityLod, setMunicipalityLod] = useState<"low" | "medium" | "high">("medium");
  const [search, setSearch] = useState("");
  const [settledSearch, setSettledSearch] = useState("");
  const [searchOpen, setSearchOpen] = useState(false);
  const [navigationTargetId, setNavigationTargetId] = useState("");

  useEffect(() => {
    const timer = window.setTimeout(() => setSettledSearch(search.trim()), 180);
    return () => window.clearTimeout(timer);
  }, [search]);

  const releases = useQuery({ queryKey: ["releases"], queryFn: ({ signal }) => api.releases(signal) });
  const geographyVersions = useQuery({ queryKey: ["geographies"], queryFn: ({ signal }) => api.geographies(signal), staleTime: 24 * 60 * 60_000 });
  const releaseResolution = resolveCurrentRelease({ loading: releases.isLoading, error: releases.error, data: releases.data });
  const release: Release | undefined = releaseResolution.status === "ready" ? releaseResolution.release : undefined;
  const geographyResolution = resolveGeographyVersion({ loading: geographyVersions.isLoading, error: geographyVersions.error, data: geographyVersions.data?.data, preferred: release?.geo_version });
  const geoVersion = geographyResolution.status === "ready" ? geographyResolution.version.geo_version : null;
  const indicators = useQuery({ queryKey: ["indicators", release?.id], enabled: !!release, queryFn: ({ signal }) => api.indicators(release!.id, signal) });
  const availableIndicators = approvedIndicators(indicators.data?.data ?? []);
  const indicator = availableIndicators.find((item) => item.id === selectedIndicator)
    ?? availableIndicators[0];
  const profileRange = release ? releaseYearRange(release.period_start, release.period_end_exclusive) : null;
  const releaseYears = release ? completeReleaseYears(release.period_start, release.period_end_exclusive) : [];
  const year = selectedYear !== null && releaseYears.includes(selectedYear) ? selectedYear : releaseYears[0] ?? null;
  const profileYear = profileRange?.to ?? null;

  const states = useQuery({ queryKey: ["geography-territories", geoVersion, "state"], enabled: !!geoVersion, staleTime: Infinity,
    queryFn: ({ signal }) => api.territories(geoVersion!, "state", undefined, signal) });
  const stateFeatures = useQuery<FeatureCollection>({ queryKey: ["geography-features", geoVersion, "state"], enabled: !!geoVersion, staleTime: Infinity,
    queryFn: ({ signal }) => api.features(geoVersion!, "state", undefined, signal) });
  const municipalities = useQuery({ queryKey: ["geography-territories", geoVersion, "municipality", navigation.state], enabled: !!geoVersion && !!navigation.state && navigation.level === "municipality", staleTime: Infinity,
    queryFn: ({ signal }) => api.territories(geoVersion!, "municipality", navigation.state!, signal) });
  const nationalMunicipalitySearch = useQuery({
    queryKey: ["geography-search", geoVersion, "municipality", settledSearch],
    enabled: !!geoVersion && !navigation.state && settledSearch.length >= 2,
    staleTime: Infinity,
    queryFn: ({ signal }) => api.territories(geoVersion!, "municipality", undefined, signal, settledSearch, 10),
  });
  const municipalityFeatures = useQuery<FeatureCollection>({ queryKey: ["geography-features", geoVersion, "municipality", navigation.state, municipalityLod], enabled: !!geoVersion && !!navigation.state && navigation.level === "municipality", staleTime: Infinity,
    placeholderData: (previous, previousQuery) => {
      if (!previousQuery) return undefined;
      return previousQuery.queryKey[1] === geoVersion && previousQuery.queryKey[2] === "municipality" && previousQuery.queryKey[3] === navigation.state ? previous : undefined;
    },
    queryFn: ({ signal }) => api.features(geoVersion!, "municipality", navigation.state!, signal, municipalityLod) });
  const stateCatalogState = geographyResolution.status === "error" ? "error" : geographyResolution.status === "unavailable" ? "unavailable" : !geoVersion ? "pending" : states.isError ? "error" : states.data ? "ready" : "pending";
  const municipalityCatalogState = municipalities.isError ? "error" : municipalities.data ? "ready" : "pending";
  const territoryIdentity = resolveTerritoryIdentity(navigation, stateCatalogState, states.data?.data, municipalityCatalogState, municipalities.data?.data);
  const identityValid = territoryIdentity.status === "valid";
  const profile = useQuery({ queryKey: release && navigation.municipality && profileYear !== null ? profileSnapshotQueryKey(release.id, navigation.municipality, profileYear) : ["profile", release?.id, navigation.municipality, profileYear], enabled: view === "profile" && !!release && !!navigation.municipality && profileYear !== null && identityValid,
    staleTime: Infinity, queryFn: ({ signal }) => api.profile(release!.id, navigation.municipality!, profileYear!, signal) });
  const mapProfileSnapshot = useQuery({ queryKey: release && navigation.municipality && year !== null ? profileSnapshotQueryKey(release.id, navigation.municipality, year) : ["profile", release?.id, navigation.municipality, year], enabled: view === "map" && !!release && !!navigation.municipality && year !== null && identityValid,
    staleTime: Infinity, queryFn: ({ signal }) => api.profile(release!.id, navigation.municipality!, year!, signal) });
  const profileSources = useQuery({ queryKey: ["release-sources", release?.id], enabled: view === "profile" && !!release,
    staleTime: Infinity, queryFn: ({ signal }) => api.sources(release!.id, signal) });
  const mapQuery = useQuery<MapResponse>({ queryKey: ["map", release?.id, indicator?.id, indicator?.method_version, year], enabled: !!release && !!indicator && navigation.state !== null && navigation.level === "municipality" && identityValid && year !== null,
    queryFn: ({ signal }) => api.map(release!.id, indicator!.id, indicator!.method_version, year!, signal) });
  const geometryFeatures = useQuery({ queryKey: ["map-geometry", mapQuery.data?.data.geometry.geo_version, mapQuery.data?.data.geometry.sha256], enabled: !!mapQuery.data && !!release && compatibleMap(release, mapQuery.data), staleTime: Infinity,
    queryFn: ({ signal }) => api.mapFeatures(mapQuery.data!.data.geometry.url, mapQuery.data!.data.geometry.sha256, signal) });

  const viewLevel: "state" | "municipality" = navigation.state && navigation.level === "municipality" && municipalityFeatures.data ? "municipality" : "state";
  const thematicFeatures = geometryFeatures.data && mapQuery.data && release
    && compatibleMap(release, mapQuery.data)
    ? joinMapCells(geometryFeatures.data, mapQuery.data.data.cells) : undefined;
  const selectedThematicFeatures = useMemo(() => {
    if (!municipalityFeatures.data || !thematicFeatures) return undefined;
    const visibleIds = new Set(municipalityFeatures.data.features.map((feature) => feature.properties.territory_id));
    return { ...thematicFeatures, features: thematicFeatures.features.filter((feature) => visibleIds.has(feature.properties.territory_id)) };
  }, [municipalityFeatures.data, thematicFeatures]);

  const levelTerritories: Territory[] = useMemo(
    () => navigation.state ? municipalities.data?.data ?? [] : states.data?.data ?? [],
    [municipalities.data, navigation.state, states.data],
  );
  const navigationTarget = levelTerritories.find((item) => item.id === navigationTargetId);
  const visibleTerritories = useMemo(() => filterTerritories(levelTerritories, search), [levelTerritories, search]);
  const searchResults = useMemo(() => {
    if (navigation.state) return visibleTerritories.slice(0, 10);
    const matchingStates = filterTerritories(states.data?.data ?? [], search).slice(0, 6);
    const matchingMunicipalities = settledSearch.length >= 2 ? nationalMunicipalitySearch.data?.data ?? [] : [];
    return [...matchingStates, ...matchingMunicipalities].slice(0, 12);
  }, [navigation.state, visibleTerritories, states.data, search, settledSearch, nationalMunicipalitySearch.data]);
  const selectedState = states.data?.data.find((item) => item.id === navigation.state);
  const selectedMunicipality = municipalities.data?.data.find((item) => item.id === navigation.municipality);
  const profileTerritory: Pick<Territory, "id" | "name" | "level"> = territoryIdentity.status === "valid"
    ? territoryIdentity.territory
    : navigation.municipality
      ? { id: navigation.municipality, name: "Validando município…", level: "municipality" }
      : navigation.state
        ? { id: navigation.state, name: selectedState?.name ?? "Carregando estado…", level: "state" }
        : { id: "BR", name: "Brasil", level: "country" };
  const selectedStateFeature = stateFeatures.data?.features.find((feature) => feature.properties.territory_id === navigation.state);
  const selectedMunicipalityFeature = municipalityFeatures.data?.features.find((feature) => feature.properties.territory_id === navigation.municipality);
  const cameraTarget = navigation.municipality && selectedMunicipalityFeature
    ? { key: `${geoVersion}:municipality:${navigation.municipality}`, feature: selectedMunicipalityFeature, level: "municipality" as const }
    : !navigation.municipality && navigation.state && selectedStateFeature
      ? { key: `${geoVersion}:state:${navigation.state}`, feature: selectedStateFeature, level: "state" as const } : undefined;
  const currentTerritory = identityValid ? navigation.municipality ? selectedMunicipality : selectedState : undefined;
  const selectedObservation = identityValid && release && navigation.municipality && indicator && year !== null
    ? observationForSnapshot(mapProfileSnapshot.data, { releaseId: release.id, territoryId: navigation.municipality, indicator, year })
    : null;
  const profileObservations = identityValid && release && territoryIdentity.status === "valid"
    ? profileObservationsForTerritory(profile.data, release.id, territoryIdentity.territory.id)
    : null;
  const profileResponseMismatch = Boolean(profile.data && identityValid && profileObservations === null);
  const mapSnapshotMismatch = Boolean(mapProfileSnapshot.data && identityValid && release && navigation.municipality
    && profileObservationsForTerritory(mapProfileSnapshot.data, release.id, navigation.municipality) === null);
  const mapHasIndicator = Boolean(viewLevel === "municipality" && selectedThematicFeatures?.features.some((feature) => feature.properties.indicator_status === "observed") && release && mapQuery.data && compatibleMap(release, mapQuery.data));

  useEffect(() => {
    if (!navigation.state && (searchParams.has("state") || searchParams.has("municipality"))) {
      updateRoute(returnToNational(), view, true);
      return;
    }
    if (territoryIdentity.status === "invalid") {
      updateRoute(territoryIdentity.level === "state" ? returnToNational() : { ...navigation, municipality: null }, view, true);
    }
  }, [navigation, searchParams, territoryIdentity, updateRoute, view]);

  const enterTerritory = useCallback((item: Territory) => {
    updateRoute(navigateToTerritory(navigation, item), "map");
    setNavigationTargetId("");
    setSearch(item.level === "state" ? "" : item.name);
    setSearchOpen(false);
  }, [navigation, updateRoute]);

  const returnNational = useCallback(() => {
    updateRoute(returnToNational(), view);
    setNavigationTargetId("");
    setSearch("");
    setSearchOpen(false);
  }, [updateRoute, view]);

  const goBackOneLevel = useCallback(() => {
    const previous = navigation.municipality
      ? { ...navigation, municipality: null, level: "municipality" as const }
      : navigation.state ? returnToNational() : navigation;
    updateRoute(previous, view);
    setNavigationTargetId("");
    setSearch("");
    setSearchOpen(false);
  }, [navigation, updateRoute, view]);

  const selectMapTerritory = useCallback((id: string, level: "state" | "municipality") => {
    updateRoute(navigate(navigation, level, id), "map");
    setNavigationTargetId("");
    setSearch("");
    setSearchOpen(false);
  }, [navigation, updateRoute]);
  const onMapZoomEnd = useCallback((zoom: number) => {
    const next = simplificationForZoom(zoom);
    setMunicipalityLod((current) => current === next ? current : next);
  }, []);

  useEffect(() => {
    function onKeyDown(event: KeyboardEvent) {
      if (event.altKey || event.ctrlKey || event.metaKey) return;
      const target = event.target instanceof HTMLElement ? event.target : undefined;
      const action = territoryShortcutAction(event.key, {
        tagName: target?.tagName,
        isContentEditable: target?.isContentEditable,
      });
      if (!action) return;
      event.preventDefault();
      if (action === "enter" && navigationTarget && !navigation.municipality) enterTerritory(navigationTarget);
      if (action === "back") goBackOneLevel();
      if (action === "national") returnNational();
    }
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [enterTerritory, goBackOneLevel, navigation.municipality, navigationTarget, returnNational]);

  function chooseTerritory(item: Territory) {
    setNavigationTargetId(item.id);
    enterTerritory(item);
  }

  return <main className="app-shell min-h-screen w-full bg-white text-slate-900 antialiased">
    <header className="topbar">
      <Link className="brand" href="/" aria-label="360SUS início"><span className="brand-mark"><i /><i /><i /></span><span>360<span className="brand-light">SUS</span><small>INTELIGÊNCIA TERRITORIAL</small></span></Link>
      <div className="topbar-center"><span className="live-dot" />Geografia pública versionada</div>
      <div className="topbar-right"><span className="release-chip"><span className="release-spark">✳</span>{release ? `Release ${release.id.slice(0, 8)}` : "Aguardando release"}</span><span className="profile-button" aria-hidden="true">360</span></div>
    </header>

    <div className="workspace">
      <aside className={`sidebar${view === "profile" ? " sidebar-profile" : ""}`}>
        {view === "profile" ? <TerritoryProfile
          territory={profileTerritory}
          release={release}
          releaseState={releaseResolution.status}
          releaseError={releaseResolution.status === "error" ? releaseResolution.error : releaseResolution.status === "ready" ? releaseResolution.refreshError : undefined}
          onRetryRelease={() => void releases.refetch()}
          identityStatus={territoryIdentity.status}
          identityError={territoryIdentity.status === "error" ? geographyResolution.status === "error" ? geographyResolution.error : states.error ?? municipalities.error ?? undefined : undefined}
          identityRetrying={geographyVersions.isFetching && !geoVersion}
          onRetryIdentity={() => void retryTerritoryIdentityQueries(geographyResolution,
            () => geographyVersions.refetch(),
            async () => { await Promise.all([states.refetch(), ...(navigation.municipality ? [municipalities.refetch()] : [])]); },
          )}
          dataMismatch={profileResponseMismatch}
          definitions={availableIndicators}
          definitionsLoading={indicators.isLoading}
          definitionsError={indicators.error}
          onRetryDefinitions={() => void indicators.refetch()}
          observations={profileObservations ?? []}
          sources={profileSources.data?.data ?? []}
          sourcesLoading={profileSources.isLoading}
          sourcesError={profileSources.error}
          profileLoading={Boolean(navigation.municipality && identityValid && profile.isLoading)}
          profileError={profile.error}
          historicalEnabled={profileTerritory.level === "municipality"}
          annualPeriodAvailable={Boolean(profileRange)}
          parentName={selectedState?.name}
          onCountry={() => updateRoute(returnToNational(), "profile")}
          onState={navigation.state ? () => updateRoute({ state: navigation.state, municipality: null, level: "municipality" }, "profile") : undefined}
          onRetry={() => void profile.refetch()}
        /> : <>
        <div className="side-heading"><div><span className="eyebrow">EXPLORAÇÃO</span><h1>Saúde em contexto.</h1></div></div>
        <p className="intro">Navegue pelos territórios e explore indicadores públicos do SUS.</p>

        <div className="field-label">TERRITÓRIO</div>
        <div className="search-wrap"><span className="search-icon">⌕</span><input value={search} onChange={(event) => { setSearch(event.target.value); setSearchOpen(true); }} onFocus={() => setSearchOpen(true)} onKeyDown={(event) => { if (event.key === "Escape") setSearchOpen(false); if (event.key === "Enter" && visibleTerritories[0]) chooseTerritory(visibleTerritories[0]); }} placeholder="Buscar estado ou município" aria-label="Buscar território" />{search && <button className="clear-search" onClick={() => { setSearch(""); setSearchOpen(true); }}>×</button>}
          {searchOpen && search && <div className="search-results" role="listbox" aria-label="Resultados da busca territorial">
            {searchResults.map((item) => <button key={`${item.level}:${item.id}`} role="option" aria-selected="false" onClick={() => chooseTerritory(item)}><span>{item.name}</span><small>{item.level === "state" ? "Estado" : "Município"}{item.level === "municipality" ? ` · ${states.data?.data.find((state) => state.id === item.parent_id)?.name ?? item.parent_id}` : ""}</small></button>)}
            {settledSearch.length < 2 && !navigation.state && <p>Digite ao menos duas letras para buscar municípios no Brasil.</p>}
            {(settledSearch !== search.trim() || (nationalMunicipalitySearch.isFetching && !navigation.state)) && settledSearch.length >= 2 && <p>Buscando municípios…</p>}
            {searchResults.length === 0 && settledSearch === search.trim() && settledSearch.length >= 2 && !nationalMunicipalitySearch.isFetching && <p>Nenhum território corresponde à busca.</p>}
          </div>}
        </div>

      <div className="breadcrumbs"><button onClick={returnNational}>Brasil</button>{selectedState && <><span>/</span><button onClick={() => { updateRoute({ state: selectedState.id, municipality: null, level: "municipality" }, view); setNavigationTargetId(""); }}>{selectedState.name}</button></>}{selectedMunicipality && <><span>/</span><strong>{selectedMunicipality.name}</strong></>}</div>

        <div className="divider" />
        <div className="field-label">INDICADOR</div>
        <label className="select-wrap"><select value={indicator?.id ?? ""} onChange={(event) => setSelectedIndicator(event.target.value || null)} disabled={!availableIndicators.length} aria-label="Selecionar indicador">
          {!availableIndicators.length && <option value="">Sem indicador disponível</option>}
          {availableIndicators.map((item) => <option key={item.id} value={item.id}>{item.id} · {item.title}</option>)}
        </select><span className="select-chevron">⌄</span></label>
        {indicators.error ? <ErrorCard message={indicators.error.message} retry={() => void indicators.refetch()} /> : indicator ? <div className="indicator-card"><div className="indicator-code">{indicator.id}</div><div><strong>{indicator.title}</strong><p>{indicator.unit} · {indicator.temporal_basis.replaceAll("_", " ")}</p></div></div> : <div className="inline-muted">{indicators.isLoading ? "Carregando catálogo aprovado…" : "Sem indicador aprovado para este release."}</div>}
        {releaseYears.length > 1 && <label className="year-select"><span>ANO</span><select value={year} onChange={(event) => setSelectedYear(Number(event.target.value))}>{releaseYears.map((item) => <option key={item} value={item}>{item}</option>)}</select></label>}

        <div className="divider" />
        <div className="field-label">DISPONIBILIDADE</div>
        {releases.isLoading ? <div className="skeleton-line" /> : releases.error ? <ErrorCard message={releases.error.message} retry={() => void releases.refetch()} /> : !release ? <div className="notice"><span className="notice-mark">i</span><div><strong>Nenhum release aprovado</strong><p>A navegação geográfica pode continuar, mas os indicadores estão indisponíveis.</p></div></div> : <div className="availability"><div><span className="availability-dot" />Release aprovado</div><p>Período {release.period_start.slice(0, 4)} · cobertura de dados restrita ao piloto aprovado.</p></div>}

        {currentTerritory && <section className="territory-card"><div className="territory-card-top"><span className="eyebrow">{currentTerritory.level === "state" ? "ESTADO" : "MUNICÍPIO"}</span><span className="territory-code">{currentTerritory.id}</span></div><h2>{currentTerritory.name}</h2><p>{currentTerritory.level === "state" ? "Geometria disponível. Indicador estadual não publicado no piloto." : "Perfil territorial · dados aprovados"}</p>
          {navigation.municipality && identityValid && mapProfileSnapshot.isLoading && <div className="skeleton-line" />}
          {navigation.municipality && identityValid && mapProfileSnapshot.error && <ErrorCard message={mapProfileSnapshot.error.message} retry={() => void mapProfileSnapshot.refetch()} />}
          {navigation.municipality && mapProfileSnapshot.data && mapSnapshotMismatch && <div className="indicator-unavailable"><strong>Resposta inconsistente</strong><span>A API retornou dados de outro território ou release; o valor foi ocultado.</span></div>}
          {navigation.municipality && identityValid && mapProfileSnapshot.data && !mapSnapshotMismatch && !selectedObservation && <div className="indicator-unavailable"><strong>Indicador indisponível</strong><span>Não há observação anual exata para este município, indicador e ano. Ausência não representa zero.</span></div>}
          {selectedObservation && <div className="metric-value"><strong>{selectedObservation.status === "observed" && selectedObservation.value !== null ? selectedObservation.value : "—"}</strong><span>{selectedObservation.status === "observed" ? selectedObservation.unit : selectedObservation.reason_code ?? selectedObservation.status} · {observationYearLabel(selectedObservation)}</span></div>}
          {selectedObservation && selectedObservation.status !== "observed" && <p className="data-note">Valor indisponível; o status foi preservado pela API.</p>}
        </section>}

        <div className="sidebar-foot"><span>360SUS</span><span>Dados abertos, contexto claro.</span></div>
        </>}
      </aside>

      <section className="map-stage">
        <div className="map-toolbar"><div><span className="eyebrow">VISÃO TERRITORIAL</span><h2>{selectedMunicipality?.name ?? selectedState?.name ?? "Brasil"}<span className="map-subtitle">{viewLevel === "state" ? "Estados" : "Municípios"}</span></h2></div><div className="toolbar-actions"><span className="map-lod"><span className="availability-dot" />Geometria {geoVersion ? "aprovada" : "indisponível"}{viewLevel === "municipality" ? ` · LOD ${municipalityLod}` : ""}</span><button type="button" className="profile-toggle" aria-pressed={view === "profile"} onClick={() => updateRoute(navigation, view === "profile" ? "map" : "profile")}>{view === "profile" ? "Explorar mapa" : "Perfil territorial"}</button><div className="territory-selector">
          <label className="sr-only" htmlFor="territory-navigation-target">Território para entrar</label>
          <select id="territory-navigation-target" value={navigationTargetId} disabled={!levelTerritories.length || Boolean(navigation.municipality)} onChange={(event) => setNavigationTargetId(event.target.value)} aria-label={navigation.state ? "Selecionar município para entrar" : "Selecionar estado para entrar"} title={navigation.state ? "Selecione um município para entrar" : "Selecione um estado para entrar"}>
            <option value="">{navigation.municipality ? "No nível mais detalhado" : navigation.state ? "Escolha um município" : "Escolha um estado"}</option>
            {levelTerritories.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
          </select>
        </div></div></div>
        {!geoVersion && geographyResolution.status !== "loading" && <div className="map-banner"><strong>Geometria indisponível</strong><span>{geographyResolution.status === "error" ? geographyResolution.error.message : "Nenhuma versão geográfica aprovada está disponível."}</span><GeographyRetryButton isFetching={geographyVersions.isFetching} onRetry={() => void geographyVersions.refetch()} /></div>}
        {geoVersion && release && indicator && navigation.state && (mapQuery.error || geometryFeatures.error) && <div className="map-banner"><strong>{mapQuery.error instanceof Error && "code" in mapQuery.error && mapQuery.error.code === "GEOMETRY_UNAVAILABLE" ? "Indicador sem geometria compatível" : "Dados temáticos indisponíveis"}</strong><span>{(mapQuery.error ?? geometryFeatures.error)?.message}</span><button className="text-button" onClick={() => void (mapQuery.error ? mapQuery.refetch() : geometryFeatures.refetch())}>Tentar novamente</button></div>}
        {municipalityFeatures.error && municipalityFeatures.data && <div className="map-banner"><strong>LOD {municipalityLod} indisponível.</strong><span>A geometria anterior da mesma versão e estado permanece visível.</span><button className="text-button" onClick={() => void municipalityFeatures.refetch()}>Tentar novamente</button></div>}
        {viewLevel === "municipality" && selectedThematicFeatures && !mapHasIndicator && <div className="map-banner"><strong>Indicador indisponível nesta seleção.</strong><span>Não há valor observado para exibir. Geometria disponível não implica cobertura de indicadores.</span></div>}
        {geoVersion && release && indicator && navigation.state && mapHasIndicator && <div className="map-banner map-banner-info"><strong>Escopo do indicador: Goiânia e Uberlândia.</strong><span>Os demais municípios exibem apenas a geometria. Cor neutra não significa valor zero.</span></div>}
        <div className="map-wrap">
          <StableMapView contextData={stateFeatures.data} municipalityData={navigation.state ? municipalityFeatures.data : undefined} thematic={viewLevel === "municipality" ? selectedThematicFeatures : undefined} loading={stateFeatures.isLoading || (!!navigation.state && municipalityFeatures.isLoading)} error={stateFeatures.error?.message ?? (navigation.state ? municipalityFeatures.error?.message : undefined)} onRetry={() => void (stateFeatures.error ? stateFeatures.refetch() : navigation.state ? municipalityFeatures.refetch() : stateFeatures.refetch())} selectedStateId={navigation.state} selectedMunicipalityId={navigation.municipality} onSelect={selectMapTerritory} onZoomEnd={onMapZoomEnd} cameraTarget={cameraTarget} national={!navigation.state} />
          <div className="territory-nav-position"><div className="territory-navigation" role="group" aria-label="Navegação territorial" aria-describedby="territory-navigation-help">
            <button type="button" className="territory-nav-button" onClick={() => navigationTarget && enterTerritory(navigationTarget)} disabled={!navigationTarget || Boolean(navigation.municipality)} aria-label={navigationTarget ? `Entrar em ${navigationTarget.name}` : navigation.state ? "Selecione um município para entrar" : "Selecione um estado para entrar"} title={navigationTarget ? `Entrar em ${navigationTarget.name} (+)` : "Selecione um território para entrar (+)"} aria-keyshortcuts="+ Add">+</button>
            <span className="territory-nav-divider" aria-hidden="true" />
            <button type="button" className="territory-nav-button" onClick={goBackOneLevel} disabled={!navigation.state} aria-label={navigation.municipality ? `Voltar ao estado ${selectedState?.name ?? "atual"}` : "Voltar ao Brasil"} title={navigation.municipality ? `Voltar para ${selectedState?.name ?? "estado"} (−)` : "Voltar para Brasil (−)"} aria-keyshortcuts="- Subtract">−</button>
            <span className="sr-only" id="territory-navigation-help">Mais entra no território selecionado, menos volta ao nível anterior e Home retorna ao Brasil.</span>
          </div></div>
          <div className="map-caption"><div className="north-indicator">N <span>↑</span></div><div><strong>{geoVersion ? `Geografia ${geoVersion}` : "Sem versão geográfica"}</strong><span>{geoVersion ? "Limites com fonte e hash versionados" : "A API não retornou uma geografia aprovada"}</span></div></div>
          <div className="sr-only" role="status" aria-live="polite" aria-atomic="true">Território atual: {selectedMunicipality?.name ?? selectedState?.name ?? "Brasil"}</div>
          {mapHasIndicator && <div className="legend"><span>Indicador · {indicator?.unit}</span><div><i className="legend-observed" /><small>Valor observado</small></div><div className="legend-labels"><small>Neutro: sem valor disponível</small></div></div>}
          {navigation.state && municipalityFeatures.isFetching && <div className="loading-pill"><span className="spinner small" />{viewLevel === "state" ? `Carregando municípios de ${selectedState?.name ?? "estado"}` : `Ajustando resolução ${municipalityLod}`}</div>}
        </div>
        <div className="map-status"><span>Arraste para mover · role para ampliar</span><span>{viewLevel === "state" ? states.data?.data.length ?? 0 : municipalities.data?.data.length ?? 0} territórios nesta camada</span></div>
      </section>
    </div>
  </main>;
}
