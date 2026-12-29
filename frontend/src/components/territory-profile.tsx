"use client";

import { useMemo, useState, type ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import type { Definition, Observation, Release, Source, Territory } from "@/lib/api";
import { api, ApiError } from "@/lib/api";
import { releaseYearRange } from "@/lib/explorer-route";
import { formatIndicatorValue, historicalObservationQueryKey, observedSegments } from "@/lib/profile-data";
import { canLoadTerritoryHistory, isProfileScopeNotApproved, releasePeriodLabel, type ReleaseResolution, type TerritoryIdentity } from "@/lib/profile-view-model";

export function TerritoryHeader({ territory, release, releaseState = "ready", releaseError, onCountry, onState, parentName }: {
  territory: Pick<Territory, "id" | "name" | "level">;
  release?: Release;
  releaseState?: ReleaseResolution["status"];
  releaseError?: Error;
  onCountry: () => void;
  onState?: () => void;
  parentName?: string;
}) {
  return <header className="profile-header">
    <nav className="profile-breadcrumbs" aria-label="Navegação territorial">
      <button type="button" onClick={onCountry}>Brasil</button>
      {territory.level !== "country" && <><span aria-hidden="true">/</span>{territory.level === "municipality" && onState ? <button type="button" onClick={onState}>{parentName ?? "Estado"}</button> : <span aria-current="page">{territory.name}</span>}</>}
      {territory.level === "municipality" && <><span aria-hidden="true">/</span><span aria-current="page">{territory.name}</span></>}
    </nav>
    <div className="profile-title-row"><div><span className="eyebrow">{territoryLevelName(territory.level)}</span><h2 id="territory-profile-title">{territory.name}</h2><p>Código territorial <code>{territory.id}</code></p></div><div className="profile-release">{release ? <><span>Release <code>{release.id.slice(0, 8)}</code></span><span>Período {releasePeriodLabel(release.period_start, release.period_end_exclusive)}</span>{releaseError && <span role="status">Falha ao atualizar; exibindo release disponível.</span>}</> : releaseState === "loading" ? <span>Verificando release aprovado…</span> : releaseState === "error" ? <span>Falha ao consultar release aprovado</span> : releaseState === "empty" ? <span>Sem release aprovado</span> : <span>Release indisponível</span>}</div></div>
  </header>;
}

function territoryLevelName(level: string) {
  if (level === "country") return "BRASIL";
  if (level === "state") return "ESTADO";
  if (level === "municipality") return "MUNICÍPIO";
  return level.toLocaleUpperCase("pt-BR");
}

export function DataAvailability({ children, tone = "muted" }: { children: ReactNode; tone?: "muted" | "warning" | "error" }) {
  return <div className={`profile-availability profile-availability-${tone}`} role={tone === "error" ? "alert" : undefined}>{children}</div>;
}

export function GeographyRetryButton({ isFetching, onRetry }: { isFetching: boolean; onRetry: () => void }) {
  return <button type="button" className="text-button" onClick={onRetry} disabled={isFetching} aria-label={isFetching ? "Atualizando versão geográfica" : "Tentar carregar a versão geográfica novamente"}>{isFetching ? "Consultando…" : "Tentar novamente"}</button>;
}

export function LoadingSkeleton({ label = "Carregando perfil territorial" }: { label?: string }) {
  return <div className="profile-loading" role="status" aria-label={label}><span /><span /><span /></div>;
}

export function EmptyState({ title, children }: { title: string; children: ReactNode }) {
  return <div className="profile-empty"><strong>{title}</strong><p>{children}</p></div>;
}

export function ErrorState({ title = "Não foi possível carregar os dados", detail, onRetry }: { title?: string; detail: string; onRetry?: () => void }) {
  return <div className="profile-error" role="alert"><strong>{title}</strong><p>{detail}</p>{onRetry && <button type="button" className="text-button" onClick={onRetry}>Tentar novamente</button>}</div>;
}

export function IndicatorGrid({ definitions, observations, release, territoryId, historicalEnabled, historicalUnavailableMessage }: {
  definitions: Definition[];
  observations: Observation[];
  release?: Release;
  territoryId: string;
  historicalEnabled: boolean;
  historicalUnavailableMessage?: string;
}) {
  if (!definitions.length) return <EmptyState title="Catálogo sem indicadores aprovados">Nenhuma definição aprovada foi retornada para este release.</EmptyState>;
  return <div className="indicator-grid">{definitions.map((definition) => <IndicatorCard key={`${definition.id}:${definition.method_version}`} definition={definition} observations={observations.filter((item) => item.indicator_id === definition.id && item.method_version === definition.method_version)} release={release} territoryId={territoryId} historicalEnabled={historicalEnabled} historicalUnavailableMessage={historicalUnavailableMessage} />)}</div>;
}

export function IndicatorCategoryNavigation({ definition, value, onChange }: { definition: Definition; value: string; onChange: (value: string) => void }) {
  const categories = definition.categories.length ? definition.categories : [{ code: "all", label: "Total" }];
  if (categories.length < 2) return null;
  return <label className="indicator-category"><span>Categoria</span><select value={value} onChange={(event) => onChange(event.target.value)} aria-label={`Categoria de ${definition.title}`}>
    {categories.map((category) => <option value={category.code} key={category.code}>{category.label}</option>)}
  </select></label>;
}

export function IndicatorCard({ definition, observations, release, territoryId, historicalEnabled, historicalUnavailableMessage }: {
  definition: Definition;
  observations: Observation[];
  release?: Release;
  territoryId: string;
  historicalEnabled: boolean;
  historicalUnavailableMessage?: string;
}) {
  const [expanded, setExpanded] = useState(false);
  const [selectedCategory, setSelectedCategory] = useState(definition.categories[0]?.code ?? "all");
  const categories = definition.categories.length ? definition.categories : [{ code: "all", label: "Total" }];
  const categoryCode = categories.some((item) => item.code === selectedCategory) ? selectedCategory : categories[0].code;
  const category = categories.find((item) => item.code === categoryCode)!;
  const summary = observations.filter((item) => item.category_code === categoryCode).sort((a, b) => b.period.start.localeCompare(a.period.start))[0];
  const range = release ? releaseYearRange(release.period_start, release.period_end_exclusive) : undefined;
  const historical = useQuery({
    queryKey: release && range ? historicalObservationQueryKey(release.id, territoryId, definition.id, definition.method_version, categoryCode, range.from, range.to) : ["territory-observations", release?.id, territoryId, definition.id, definition.method_version, categoryCode, range?.from, range?.to],
    enabled: canLoadTerritoryHistory({ expanded, territoryAuthorized: historicalEnabled, hasRelease: !!release }) && !!range,
    staleTime: Infinity,
    queryFn: ({ signal }) => api.observations(release!.id, territoryId, definition, categoryCode, range!.from, range!.to, signal),
  });
  const availableHistoricalData = historicalEnabled ? historical.data : undefined;
  const availableHistoricalError = historicalEnabled ? historical.error : null;
  const points = availableHistoricalData?.data ?? [];
  const latest = points.length ? [...points].sort((a, b) => b.period.start.localeCompare(a.period.start))[0] : summary;
  return <article className="indicator-profile-card">
    <div className="indicator-profile-head"><div><span className="eyebrow">{definition.id} · {definition.method_version}</span><h3>{definition.title}</h3></div><span className="indicator-period">{definition.period_kind === "year" ? "Anual" : definition.period_kind}</span></div>
    <p className="indicator-description">{definition.description}</p>
    <div className="indicator-summary">
      <div><span>Período mais recente retornado</span><strong>{latest ? latest.period.start.slice(0, 4) : "—"}</strong></div>
      <div><span>Valor</span><strong className={latest?.status === "observed" ? "" : "indicator-value-unavailable"}>{latest ? formatIndicatorValue(latest.value, latest.status, latest.reason_code) : "Sem observação"}</strong></div>
      <div><span>Unidade</span><strong>{latest?.unit ?? definition.unit}</strong></div>
    </div>
    {latest && latest.status !== "observed" && <DataAvailability>{`Status: ${latest.status}${latest.reason_code ? ` · ${latest.reason_code}` : ""}. Ausência não é zero.`}</DataAvailability>}
    {!summary && observations.length > 0 && <DataAvailability>Não há observação para esta categoria no período retornado.</DataAvailability>}
    <IndicatorCategoryNavigation definition={definition} value={categoryCode} onChange={setSelectedCategory} />
    <button type="button" className="series-toggle" aria-expanded={expanded} onClick={() => setExpanded((current) => !current)}>{expanded ? "Ocultar série histórica" : "Ver série histórica"}<span aria-hidden="true">{expanded ? "−" : "+"}</span></button>
    <HistoricalObservationPanel expanded={expanded} territoryAuthorized={historicalEnabled} loading={historicalEnabled && historical.isLoading} error={availableHistoricalError} observations={availableHistoricalData?.data} unit={definition.unit} categoryLabel={category.label} from={range?.from ?? 0} to={range?.to ?? 0} rangeAvailable={!!range} unavailableMessage={historicalUnavailableMessage} onRetry={() => { if (historicalEnabled) void historical.refetch(); }} />
    <MethodologyPanel definition={definition} />
  </article>;
}

export function HistoricalObservationPanel({ expanded, territoryAuthorized, loading, error, observations, unit, categoryLabel, from, to, rangeAvailable, unavailableMessage, onRetry }: {
  expanded: boolean;
  territoryAuthorized: boolean;
  loading: boolean;
  error?: Error | null;
  observations?: Observation[];
  unit: string;
  categoryLabel: string;
  from: number;
  to: number;
  rangeAvailable: boolean;
  unavailableMessage?: string;
  onRetry: () => void;
}) {
  if (!expanded) return null;
  if (!territoryAuthorized) return <EmptyState title="Série indisponível para este território">{unavailableMessage ?? "A série não pode ser exibida enquanto as observações deste território estiverem indisponíveis."}</EmptyState>;
  if (!rangeAvailable) return <EmptyState title="Série anual indisponível">O período do release não contém um ano civil completo para consulta.</EmptyState>;
  if (loading) return <LoadingSkeleton label={`Carregando série de ${categoryLabel}`} />;
  if (error instanceof ApiError && error.code === "TERRITORY_NOT_FOUND") return <DataAvailability tone="warning">A API não retornou observações para este território neste release; nenhum valor foi inferido.</DataAvailability>;
  if (error) return <ErrorState detail={error instanceof ApiError ? error.message : "A API não retornou a série histórica."} onRetry={onRetry} />;
  if (observations) return <HistoricalSeries observations={observations} unit={unit} categoryLabel={categoryLabel} from={from} to={to} />;
  return null;
}

export function HistoricalSeries({ observations, unit, categoryLabel, from, to }: { observations: Observation[]; unit: string; categoryLabel: string; from: number; to: number }) {
  const ordered = useMemo(() => [...observations].sort((a, b) => a.period.start.localeCompare(b.period.start)), [observations]);
  const observed = ordered.filter((item) => item.status === "observed" && item.value !== null);
  const hasObserved = observed.length > 0;
  const numbers = observed.map((item) => Number(item.value));
  const min = hasObserved ? Math.min(...numbers) : 0;
  const max = hasObserved ? Math.max(...numbers) : 1;
  const spread = max - min || Math.abs(max) * 0.12 || 1;
  const low = min - spread * 0.08;
  const high = max + spread * 0.08;
  const x = (year: number) => from === to ? 190 : 18 + ((year - from) / Math.max(1, to - from)) * 344;
  const y = (value: number) => 104 - ((value - low) / (high - low)) * 86;
  const byYear = new Map(observed.map((item) => [Number(item.period.start.slice(0, 4)), item]));
  const segments = observedSegments(observations);
  return <section className="historical-series" aria-label={`Série histórica de ${categoryLabel}`}>
    {hasObserved ? <div className="series-chart-wrap"><svg viewBox="0 0 380 128" role="img" aria-label={`${observed.length} valores observados entre ${from} e ${to}, unidade ${unit}. A tabela abaixo apresenta os valores exatos.`}>
      <line x1="18" y1="108" x2="362" y2="108" className="series-axis" />
      {segments.map(({ from: a, to: b }) => <line key={`${a.period.start}:${b.period.start}`} x1={x(Number(a.period.start.slice(0, 4)))} y1={y(Number(a.value))} x2={x(Number(b.period.start.slice(0, 4)))} y2={y(Number(b.value))} className="series-line" />)}
      {[...byYear.entries()].map(([year, item]) => <circle key={`${year}:${item.category_code}`} cx={x(year)} cy={y(Number(item.value))} r="4" className="series-point"><title>{`${year}: ${formatIndicatorValue(item.value, item.status, item.reason_code)} ${unit}`}</title></circle>)}
      <text x="18" y="123">{from}</text><text x="362" y="123" textAnchor="end">{to}</text>
    </svg></div> : <EmptyState title="Série sem valores observados">O endpoint não retornou valores publicados para {categoryLabel.toLocaleLowerCase("pt-BR")} entre {from} e {to}. Os estados retornados permanecem listados abaixo.</EmptyState>}
    <table className="series-table"><caption>Valores publicados por ano · {categoryLabel}</caption><thead><tr><th scope="col">Período</th><th scope="col">Valor</th><th scope="col">Status</th></tr></thead><tbody>{ordered.length ? ordered.map((item) => <tr key={`${item.period.start}:${item.category_code}:${item.method_version}`}><th scope="row">{item.period.start.slice(0, 4)}</th><td>{item.status === "observed" && item.value !== null ? `${formatIndicatorValue(item.value, item.status, item.reason_code)} ${item.unit}` : "—"}</td><td>{statusLabel(item.status, item.reason_code)}</td></tr>) : <tr><td colSpan={3}>Nenhum registro retornado pela API.</td></tr>}</tbody></table>
  </section>;
}

export function MethodologyPanel({ definition }: { definition: Definition }) {
  return <details className="methodology-panel"><summary>Metodologia e limitações</summary><dl><dt>Fórmula</dt><dd>{definition.formula}</dd><dt>Regra de agregação</dt><dd>{definition.aggregation_rule}</dd><dt>Base temporal e papel territorial</dt><dd>{definition.temporal_basis} · {definition.territorial_role}</dd>{definition.limitations.length > 0 && <><dt>Limitações</dt><dd><ul>{definition.limitations.map((item, index) => <li key={`${index}:${item}`}>{item}</li>)}</ul></dd></>}</dl></details>;
}

export function SourceAttribution({ sources, loading, error }: { sources: Source[]; loading: boolean; error?: Error | null }) {
  return <section className="source-attribution"><h3>Fontes do release</h3><p>A API não associa fontes a indicadores individuais; esta lista é do release.</p>{loading ? <LoadingSkeleton label="Carregando fontes aprovadas" /> : error ? <ErrorState title="Fontes indisponíveis" detail={error.message} /> : sources.length === 0 ? <EmptyState title="Nenhuma fonte listada">O catálogo do release não retornou fontes.</EmptyState> : <ul>{sources.map((source) => <li key={source.id}><a href={source.url} target="_blank" rel="noreferrer">{source.agency} · {source.dataset}</a><span>{source.attribution}</span>{source.license && <small>Licença: {source.license}</small>}</li>)}</ul>}</section>;
}

export function TerritoryProfile({ territory, release, releaseState = "ready", releaseError, onRetryRelease, identityStatus = "valid", identityError, onRetryIdentity, identityRetrying = false, dataMismatch = false, definitions, definitionsLoading, definitionsError, onRetryDefinitions, observations, sources, sourcesLoading, sourcesError, profileLoading, profileError, historicalEnabled, annualPeriodAvailable, onCountry, onState, parentName, onRetry }: {
  territory: Pick<Territory, "id" | "name" | "level">;
  release?: Release;
  releaseState?: ReleaseResolution["status"];
  releaseError?: Error;
  onRetryRelease?: () => void;
  identityStatus?: TerritoryIdentity["status"];
  identityError?: Error;
  onRetryIdentity?: () => void;
  identityRetrying?: boolean;
  dataMismatch?: boolean;
  definitions: Definition[];
  definitionsLoading: boolean;
  definitionsError?: Error | null;
  onRetryDefinitions: () => void;
  observations: Observation[];
  sources: Source[];
  sourcesLoading: boolean;
  sourcesError?: Error | null;
  profileLoading: boolean;
  profileError?: Error | null;
  historicalEnabled: boolean;
  annualPeriodAvailable: boolean;
  onCountry: () => void;
  onState?: () => void;
  parentName?: string;
  onRetry?: () => void;
}) {
  const scopeMessage = isProfileScopeNotApproved(profileError)
    ? "Este território não está incluído no escopo analítico aprovado neste release."
    : undefined;
  const profileUnavailable = Boolean(profileError || scopeMessage || dataMismatch);
  const canShowMetadata = Boolean(release && identityStatus === "valid");
  const canShowTerritorialObservations = canShowMetadata && !profileLoading && !profileUnavailable;
  const cannotAggregate = !historicalEnabled && !profileUnavailable;
  return <section className="territory-profile" aria-labelledby="territory-profile-title">
    <div className="profile-mode-row"><span className="eyebrow">PERFIL TERRITORIAL</span></div>
    <TerritoryHeader territory={territory} release={release} releaseState={releaseState} releaseError={releaseError} onCountry={onCountry} onState={onState} parentName={parentName} />
    {releaseState === "loading" && <LoadingSkeleton label="Verificando release aprovado" />}
    {releaseState === "error" && <ErrorState title="Não foi possível verificar o release aprovado" detail={releaseError?.message ?? "A consulta falhou."} onRetry={onRetryRelease} />}
    {releaseState === "empty" && <DataAvailability>Não há release aprovado para apresentar indicadores neste momento.</DataAvailability>}
    {identityStatus === "pending" && <LoadingSkeleton label="Validando território selecionado" />}
    {identityStatus === "error" && <ErrorState title="Não foi possível validar o território" detail={identityError?.message ?? "O catálogo territorial falhou."} onRetry={onRetryIdentity} />}
    {identityStatus === "unavailable" && <div className="profile-availability profile-availability-warning" role="status"><span>A API não retornou uma versão geográfica disponível. A seleção da URL foi mantida.</span>{onRetryIdentity && <GeographyRetryButton isFetching={identityRetrying} onRetry={onRetryIdentity} />}</div>}
    {dataMismatch && <ErrorState title="Resposta territorial inconsistente" detail="A API retornou dados de outro território ou release. Os valores foram ocultados." onRetry={onRetry} />}
    {profileError && !scopeMessage && !dataMismatch && <ErrorState title="Dados territoriais indisponíveis" detail={profileError.message} onRetry={onRetry} />}
    {scopeMessage && <DataAvailability tone="warning">Este município está fora do escopo analítico publicado para o release. O catálogo e as fontes abaixo descrevem o release e não representam observações municipais.</DataAvailability>}
    {release && identityStatus === "valid" && profileLoading && <LoadingSkeleton label="Carregando observações do território" />}
    {canShowMetadata && <><h3 className="profile-section-title">Indicadores do catálogo</h3>{definitionsLoading ? <LoadingSkeleton label="Carregando catálogo de indicadores" /> : definitionsError ? <ErrorState title="Catálogo indisponível" detail={definitionsError.message} onRetry={onRetryDefinitions} /> : <IndicatorGrid definitions={definitions} observations={canShowTerritorialObservations ? observations : []} release={release} territoryId={territory.id} historicalEnabled={canShowTerritorialObservations && historicalEnabled} historicalUnavailableMessage={scopeMessage ?? (dataMismatch ? "Resposta territorial inconsistente; os valores e a série foram ocultados." : profileError ? "A consulta das observações territoriais falhou; metadados do release continuam disponíveis." : "A API não publica agregações para Brasil ou estados; valores municipais não são somados para criar totais.")} />}{cannotAggregate && <DataAvailability>O catálogo e as definições são do release. A API não publica agregações para Brasil ou estados; valores municipais não são somados para criar totais.</DataAvailability>}{canShowTerritorialObservations && !historicalEnabled && !annualPeriodAvailable && <DataAvailability>Este release não contém um ano civil completo; a API de observações aceita apenas períodos anuais completos.</DataAvailability>}<SourceAttribution sources={sources} loading={sourcesLoading} error={sourcesError} /></>}
  </section>;
}

function statusLabel(status: Observation["status"], reason: string | null) {
  const labels: Record<Observation["status"], string> = { observed: "Observado", missing: "Ausente", not_applicable: "Não aplicável", provisional: "Provisório", suppressed: "Suprimido", invalid: "Inválido" };
  return `${labels[status]}${reason ? ` · ${reason}` : ""}`;
}

